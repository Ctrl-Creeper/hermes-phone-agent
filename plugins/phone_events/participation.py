"""Host-only notification batching and turn scope for WeChat conversations.

All scheduler methods run on the gateway loop. Receiving a notification never
reads the phone or calls a model. Started batches run to completion.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from collections import OrderedDict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable

from .event_filter import PhoneEvent
from .redact import redact_sensitive, truncate_notification_body

logger = logging.getLogger(__name__)

# Observations the agent stayed silent on are re-offered with the next batch
# unless the conversation went quiet for this long in between.
CARRY_SILENCE_SECONDS = 300.0

# A reply may be split into a few messages; more is a runaway turn.
DEFAULT_MAX_SENDS_PER_TURN = 3

# Final-response marker: the agent pauses a conversation that keeps pushing
# requests it already declined (private) or asks it to quiet down (group
# uninvited backoff, liftable by an @ mention).
COOLDOWN_MARKER = 'COOLDOWN'
# "COOLDOWN 120" carries the quiet time, in minutes, that a message asked for.
_COOLDOWN_RESPONSE = re.compile(COOLDOWN_MARKER + r'(?:\s+([0-9]{1,9})(?:\s*min(?:ute)?s?)?)?')
# Chat text chooses the duration, so bound it.
MAX_REQUESTED_COOLDOWN_MINUTES = 24 * 60

# Exponential decay applied to uninvited group reply_tendency per recent
# uninvited reply (within 5 minutes) so the first chime-in is fast but the
# agent naturally yields the floor afterwards.
UNINVITED_REPLY_DECAY = 0.45

# Upper multiplier on quiet_seconds when accumulating context across
# consecutive uninvited NO_REPLY turns (still capped by max_wait_seconds).
MAX_SILENT_QUIET_MULTIPLIER = 8

_UNREAD_PREFIX = re.compile(r'^\[\d+(?:条)?\]')
# Muted WeChat groups may replace the original @ token with this system notice.
_WECHAT_MENTION_NOTICE = re.compile(
    r'[^\n:]{1,40} mentioned you in a group chat\.?', re.IGNORECASE,
)


@dataclass(frozen=True)
class ParticipationSettings:
    enabled: bool = False
    conversation_type: str = 'group'
    mention_names: tuple[str, ...] = ()
    quiet_seconds: float = 2.0
    max_wait_seconds: float = 8.0
    min_interval_seconds: float = 30.0
    max_messages: int = 64
    # Group titles to classify as groups when WeChat omits isGroupConversation.
    titles: tuple[str, ...] = ()
    # Owner-set 0..1 inclination to reply to uninvited batches: 0 holds them
    # until an invitation, 1 answers every batch. Optional per-title overrides.
    reply_tendency: float = 0.5
    reply_tendencies: tuple[tuple[str, float], ...] = ()
    cooldown_minutes: float = 5.0
    max_sends_per_turn: int = DEFAULT_MAX_SENDS_PER_TURN

    @classmethod
    def from_config(cls, raw: Any, *, conversation_type: str = 'group') -> ParticipationSettings:
        if conversation_type not in {'group', 'private'}:
            raise ValueError('participation conversation_type must be group or private')
        defaults = (cls(conversation_type='private', quiet_seconds=.75,
                        max_wait_seconds=3, min_interval_seconds=0)
                    if conversation_type == 'private' else cls())
        label = f'{conversation_type}_participation'
        if raw is None:
            return defaults
        if not isinstance(raw, dict):
            raise ValueError(f'{label} must be a mapping')
        if raw.get('enabled', False) is not True:
            return defaults
        names = raw.get('mention_names', [])
        if (not isinstance(names, list) or (conversation_type == 'group' and not names)
                or any(not isinstance(n, str) or not n.strip().lstrip('@') for n in names)):
            raise ValueError(f'{label}.mention_names must name your WeChat account')
        values = {}
        for key in ('quiet_seconds', 'max_wait_seconds', 'min_interval_seconds', 'cooldown_minutes'):
            value = raw.get(key, getattr(defaults, key))
            if isinstance(value, bool):
                raise ValueError(f'{label}.{key} must be a finite number')
            try:
                value = float(value)
            except (ValueError, TypeError):
                raise ValueError(f'{label}.{key} must be a finite number') from None
            if not math.isfinite(value) or value < 0 or (key != 'min_interval_seconds' and value == 0):
                raise ValueError(f'{label}.{key} must be positive (interval may be zero)')
            values[key] = value
        count = raw.get('max_messages', defaults.max_messages)
        if type(count) is not int or not 1 <= count <= 256:
            raise ValueError(f'{label}.max_messages must be between 1 and 256')
        max_sends = raw.get('max_sends_per_turn', defaults.max_sends_per_turn)
        if type(max_sends) is not int or max_sends < 1:
            raise ValueError(f'{label}.max_sends_per_turn must be a positive integer')
        if values['max_wait_seconds'] < values['quiet_seconds']:
            raise ValueError(f'{label}.max_wait_seconds must be at least quiet_seconds')
        titles = raw.get('titles', [])
        if (not isinstance(titles, list) or (titles and conversation_type != 'group')
                or any(not isinstance(t, str) or not t.strip() for t in titles)):
            raise ValueError(f'{label}.titles must list group conversation titles')
        tendency, tendencies = _parse_reply_tendency(raw.get('reply_tendency', defaults.reply_tendency),
                                                     label, conversation_type)
        return cls(enabled=True, conversation_type=conversation_type, mention_names=tuple(n.strip().lstrip('@') for n in names),
                   max_messages=count, titles=tuple(t.strip() for t in titles),
                   reply_tendency=tendency, reply_tendencies=tendencies, max_sends_per_turn=max_sends, **values)

    def tendency_for(self, title: str) -> float:
        key = title.strip().casefold()
        return next((v for t, v in self.reply_tendencies if t == key), self.reply_tendency)

    def is_invited(self, text: str) -> bool:
        if self.conversation_type == 'private':
            return True
        # An @ mention is the access signal. The authenticated WeChat notice
        # is equivalent when the group is muted and the @ token is omitted.
        return (
            any(re.search(r'@' + re.escape(name) + r'(?![\w])', text, re.IGNORECASE)
                for name in self.mention_names)
            or bool(_WECHAT_MENTION_NOTICE.fullmatch(str(text or '').strip()))
        )


def _tendency_value(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(f'{label}.reply_tendency values must be numbers from 0 to 1')
    return float(value)


def _parse_reply_tendency(raw: Any, label: str, conversation_type: str):
    """Accept ``0.6`` or ``{default: 0.4, "Group title": 0.8}``."""
    if isinstance(raw, dict):
        if conversation_type != 'group':
            raise ValueError(f'{label}.reply_tendency per-title values are group-only')
        default = _tendency_value(raw.get('default', 0.5), label)
        overrides = tuple((str(t).strip().casefold(), _tendency_value(v, label))
                          for t, v in raw.items() if t != 'default')
        if any(not t for t, _ in overrides):
            raise ValueError(f'{label}.reply_tendency titles must be non-empty')
        return default, overrides
    return _tendency_value(raw, label), ()


def effective_reply_tendency(base: float, recent_uninvited_replies: int) -> float:
    """Decay mid-range uninvited tendency after recent uninvited replies."""
    if base <= 0.0 or base >= 1.0 or recent_uninvited_replies <= 0:
        return float(base)
    return round(base * (UNINVITED_REPLY_DECAY ** recent_uninvited_replies), 2)


def describe_reply_tendency(value: float) -> str:
    """Map 0..1 reply tendency to calibrated behavioral anchors."""
    if value <= 0.0:
        return '0 (invite-only)'
    if value >= 1.0:
        return '1 (reply once to every batch; never return NO_REPLY)'
    if value < 0.25:
        band = 'very low: mostly silent; speak only for a clear, high-value answer or direct help'
    elif value < 0.45:
        band = 'low: selective; stay quiet on routine chatter, chime in when you have a useful point or sharp joke'
    elif value < 0.65:
        band = 'moderate: natural group member; chime in on interesting topics, technical points or good banter, while letting routine chatter pass'
    elif value < 0.85:
        band = 'active: lively group member; readily join discussions and banter, yielding the floor after speaking'
    else:
        band = 'very active: join most new topics; skip only pure emoji or duplicate confirmations'
    return f'{value:g} ({band})'


class KnownGroups:
    """WeChat chat titles seen as groups, persisted across restarts.

    Group notifications without a "Sender: text" body ("X recalled a
    message") must not fall back to the unmentioned-is-private heuristic.
    """

    _LIMIT = 1024

    def __init__(self, path: Any = None) -> None:
        self._path = path
        self._titles: OrderedDict[str, None] = OrderedDict()
        try:
            if path is not None and path.exists():
                self._titles.update((t, None) for t in json.loads(path.read_text(encoding='utf-8'))
                                    if isinstance(t, str))
        except (OSError, ValueError, TypeError) as exc:
            logger.warning('Ignoring unreadable known WeChat groups: %s', exc)

    def __contains__(self, title: str) -> bool:
        return title in self._titles

    def add(self, title: str) -> None:
        if not title or title in self._titles:
            return
        self._titles[title] = None
        while len(self._titles) > self._LIMIT:
            self._titles.popitem(last=False)
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix('.tmp')
            tmp.write_text(json.dumps(list(self._titles), ensure_ascii=False), encoding='utf-8')
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning('Could not persist known WeChat groups: %s', exc)


class HotReplyTendency:
    """Read group_participation.reply_tendency from config.yaml when it changes.

    Lets the owner retune groups without a gateway restart. An unreadable or
    invalid edit keeps the last good values.
    """

    def __init__(self, path: Any, fallback: ParticipationSettings) -> None:
        self._path = path
        self._mtime: float | None = None
        self._values = (fallback.reply_tendency, fallback.reply_tendencies)

    def __call__(self, title: str) -> float:
        try:
            mtime = self._path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime is not None and mtime != self._mtime:
            self._mtime = mtime
            try:
                try:
                    from hermes_plugins.phone_use.policy import safe_load_yaml
                except ImportError:
                    from plugins.phone_use.policy import safe_load_yaml
                raw = safe_load_yaml(self._path.read_text(encoding='utf-8')) or {}
                group = (((raw.get('platforms') or {}).get('phone_events') or {})
                         .get('extra') or {}).get('group_participation') or {}
                if 'reply_tendency' in group:
                    self._values = _parse_reply_tendency(
                        group['reply_tendency'], 'group_participation', 'group')
            except Exception as exc:
                logger.warning('Keeping previous reply_tendency; config reload failed: %s', exc)
        default, overrides = self._values
        key = title.strip().casefold()
        return next((v for t, v in overrides if t == key), default)


@dataclass
class ConversationBatch:
    lane: str
    events: tuple[PhoneEvent, ...]
    decisions: tuple[Any, ...]
    invited: bool
    metrics: dict[str, Any]
    replied: bool = False
    sends: int = 0
    # The model ran to completion (it replied or chose NO_REPLY).
    evaluated: bool = False
    # The model ended the turn with COOLDOWN_MARKER.
    cooldown: bool = False
    # True on the first batch after a group cooldown expired or was lifted.
    cooldown_just_ended: bool = False
    # Cooldown duration: configured, or the one a message asked for.
    cooldown_minutes: float = 5.0
    # Leading events repeated from earlier batches the agent stayed silent on.
    carried: int = 0
    conversation_type: str = 'group'
    reply_tendency: float = 0.5
    # Kept only for host policy revalidation, never formatted into model input.
    policy_inputs: tuple[dict[str, str], ...] = field(default=(), repr=False)
    max_sends_per_turn: int = DEFAULT_MAX_SENDS_PER_TURN

    @property
    def destination(self) -> str:
        return str(self.events[-1].meta.get('conversation_title') or self.events[-1].title).strip()


@dataclass(frozen=True)
class _Observation:
    event: PhoneEvent
    decision: Any
    invited: bool
    policy_input: dict[str, str] = field(repr=False)
    at: float = 0  # Loop time of arrival.


@dataclass
class _Lane:
    title: str
    pending: list[_Observation] = field(default_factory=list)
    seen: OrderedDict[str, None] = field(default_factory=OrderedDict)
    previous_lines: list[str] = field(default_factory=list)
    arrivals: deque[float] = field(default_factory=lambda: deque(maxlen=512))
    replies: deque[float] = field(default_factory=lambda: deque(maxlen=128))
    uninvited_replies: deque[float] = field(default_factory=lambda: deque(maxlen=128))
    first_at: float = 0
    last_at: float = 0
    last_completed: float = float('-inf')
    omitted: int = 0
    carried: list[_Observation] = field(default_factory=list)
    carried_last_at: float = 0
    silent_streak: int = 0
    muted_until: float = float('-inf')
    cooldown_pending_resume: bool = False
    timer: asyncio.TimerHandle | None = None
    running: asyncio.Task | None = None


class ConversationParticipation:
    def __init__(self, settings: ParticipationSettings,
                 dispatch: Callable[[ConversationBatch], Awaitable[None]], *, redact_otp: bool = True,
                 tendency: Callable[[str], float] | None = None) -> None:
        self._redact_otp = redact_otp
        self.settings = settings
        self._tendency = tendency or settings.tendency_for
        self._dispatch = dispatch
        self._lanes: dict[str, _Lane] = {}
        self._closed = False

    def observe(self, lane: str, event: PhoneEvent, decision: Any,
                policy_input: dict[str, str] | None = None) -> bool:
        if self._closed:
            return False
        loop = asyncio.get_running_loop()
        title = str(event.meta.get('conversation_title') or event.title).strip()
        state = self._lanes.get(lane)
        if state is None:
            if len(self._lanes) >= 128:
                # Evict idle lanes, including chatter held at reply_tendency 0;
                # never running, scheduled or invited work.
                idle = next((k for k, s in self._lanes.items()
                             if s.running is None and s.timer is None
                             and not any(o.invited for o in s.pending)), None)
                if idle is None:
                    logger.warning('Conversation participation capacity reached; observation not admitted')
                    return False
                self._lanes.pop(idle)
            state = self._lanes[lane] = _Lane(title=title)
        if state.title != title:
            logger.warning('Conflicting conversation titles for one notification identity; not merging')
            return False
        policy_input = dict(policy_input) if policy_input is not None else {
            'package': event.package, 'event_type': event.event_type,
            'title': event.title, 'body': event.body, 'conversation_type': self.settings.conversation_type,
        }
        identity = hashlib.sha256(json.dumps([
            event.meta.get('notification_key'), event.timestamp,
            policy_input['title'], policy_input['body'],
        ], ensure_ascii=False).encode()).hexdigest()
        if identity in state.seen:
            return True
        state.seen[identity] = None
        if len(state.seen) > 512:
            state.seen.popitem(last=False)

        # Android can replace one notification with overlapping message lines.
        lines = policy_input['body'].splitlines()
        delta = lines
        if len(lines) > 1:
            overlap = 0
            for size in range(1, min(len(lines), len(state.previous_lines)) + 1):
                if state.previous_lines[-size:] == lines[:size]:
                    overlap = size
            delta = lines[overlap:]
        state.previous_lines = lines
        if not delta:
            return True
        now = loop.time()
        # WeChat prefixes unread counts ('[5]Name: text'); they are not message content.
        new_body = '\n'.join(_UNREAD_PREFIX.sub('', line) for line in delta)
        invited = self.settings.is_invited(new_body)
        if now < state.muted_until:
            if self.settings.conversation_type == 'private':
                logger.info('Conversation %s is cooling down; notification dropped', lane)
                return True
            if invited:
                state.muted_until = float('-inf')
                state.silent_streak = 0
                logger.info('Conversation %s uninvited cooldown lifted by @ mention', lane)
        observed = replace(event, body=truncate_notification_body(
            redact_sensitive(new_body, enable_otp=self._redact_otp)), meta=dict(event.meta))
        state.arrivals.append(now)
        if not state.pending:
            state.first_at = now
            if state.silent_streak and now - state.carried_last_at > CARRY_SILENCE_SECONDS:
                state.silent_streak = 0
        state.last_at = now
        state.pending.append(_Observation(observed, decision, invited, policy_input, now))
        if len(state.pending) > self.settings.max_messages:
            index = next((i for i, observation in enumerate(state.pending) if not observation.invited), 0)
            state.pending.pop(index)
            state.omitted += 1
        self._schedule(lane, state)
        return True

    def _schedule(self, lane: str, state: _Lane) -> None:
        if state.timer is not None:
            state.timer.cancel()
            state.timer = None
        if self._closed or state.running is not None or not state.pending:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        invited = any(observation.invited for observation in state.pending)
        if not invited and self.settings.conversation_type == 'group':
            if now < state.muted_until or self._tendency(state.title) <= 0:
                return  # Hold uninvited chatter (bounded by max_messages) as context for the next invitation.
        if invited and self.settings.conversation_type == 'group':
            due = min(state.first_at + .25, state.last_at + self.settings.quiet_seconds)
        else:
            quiet = self.settings.quiet_seconds
            if self.settings.conversation_type == 'group' and state.silent_streak > 0:
                quiet = min(
                    self.settings.max_wait_seconds,
                    quiet * min(MAX_SILENT_QUIET_MULTIPLIER, 2 ** state.silent_streak),
                )
            due = max(min(state.first_at + self.settings.max_wait_seconds,
                          state.last_at + quiet),
                      state.last_completed + self.settings.min_interval_seconds)
        state.timer = loop.call_later(max(0, due - now), self._start, lane)

    def _start(self, lane: str) -> None:
        state = self._lanes[lane]
        state.timer = None
        if self._closed or state.running is not None or not state.pending:
            return
        now = asyncio.get_running_loop().time()
        for times in (state.arrivals, state.replies, state.uninvited_replies):
            while times and times[0] < now - 300:
                times.popleft()
        fresh, state.pending = state.pending, []
        if state.carried and state.first_at - state.carried_last_at > CARRY_SILENCE_SECONDS:
            state.carried = []
            state.silent_streak = 0
        budget = max(0, self.settings.max_messages - len(fresh))
        carried = state.carried[-budget:] if budget else []  # [-0:] would keep everything
        state.carried = []
        pending = carried + fresh
        base_tendency = self._tendency(state.title)
        eff_tendency = (
            effective_reply_tendency(base_tendency, len(state.uninvited_replies))
            if self.settings.conversation_type == 'group'
            else base_tendency
        )
        metrics: dict[str, Any] = {
            'observed_notifications': len(fresh),
            'notifications_last_minute': sum(t >= now - 60 for t in state.arrivals),
            'seconds_since_last_notification': round(now - state.last_at, 2),
            'replies_last_five_minutes': len(state.replies),
            'omitted_notifications': state.omitted,
        }
        if self.settings.conversation_type == 'group':
            metrics['uninvited_replies_last_five_minutes'] = len(state.uninvited_replies)
            if eff_tendency != base_tendency:
                metrics['base_reply_tendency'] = base_tendency
        cooldown_just_ended = False
        if self.settings.conversation_type == 'group' and state.cooldown_pending_resume:
            state.cooldown_pending_resume = False
            cooldown_just_ended = True
        batch = ConversationBatch(
            carried=len(carried),
            max_sends_per_turn=self.settings.max_sends_per_turn,
            lane=lane, conversation_type=self.settings.conversation_type, events=tuple(o.event for o in pending),
            reply_tendency=eff_tendency,
            cooldown_just_ended=cooldown_just_ended,
            cooldown_minutes=self.settings.cooldown_minutes,
            decisions=tuple(o.decision for o in pending),
            invited=any(o.invited for o in fresh),
            policy_inputs=tuple(o.policy_input for o in pending),
            metrics=metrics,
        )
        state.omitted = 0
        state.running = asyncio.create_task(self._run(lane, state, batch, pending))

    async def _run(self, lane: str, state: _Lane, batch: ConversationBatch,
                   observations: list[_Observation] = ()) -> None:
        try:
            await self._dispatch(batch)
        except Exception:
            # A failed batch must not strand another group or cause a retry loop.
            logger.exception('Conversation participation batch failed')
        finally:
            now = asyncio.get_running_loop().time()
            state.last_completed = now
            if batch.cooldown:
                state.silent_streak = 0
                state.carried = []
                if self.settings.conversation_type == 'group' and any(o.invited for o in state.pending):
                    state.muted_until = float('-inf')
                    state.cooldown_pending_resume = True
                    logger.info('Conversation %s group cooldown lifted by pending @ mention', lane)
                else:
                    # Drop what arrived during the turn too; nothing replays afterwards.
                    state.muted_until = now + batch.cooldown_minutes * 60
                    if self.settings.conversation_type == 'group':
                        state.cooldown_pending_resume = True
                    state.pending.clear()
                    logger.info('Conversation %s cooling down for %g minutes', lane, batch.cooldown_minutes)
            elif batch.replied:
                state.replies.append(now)
                if not batch.invited:
                    state.uninvited_replies.append(now)
                state.silent_streak = 0
            elif batch.evaluated and not self._closed:
                # Silence keeps the discussion open: re-offer it with what comes next.
                state.carried = list(observations)[-self.settings.max_messages:]
                state.carried_last_at = observations[-1].at if observations else now
                if self.settings.conversation_type == 'group' and not batch.invited:
                    state.silent_streak += 1
                else:
                    state.silent_streak = 0
            state.running = None
            self._schedule(lane, state)

    def close(self) -> None:
        """Discard unsent observations and timers; never cancel a started turn."""
        self._closed = True
        for state in self._lanes.values():
            if state.timer is not None:
                state.timer.cancel()
                state.timer = None
            state.pending.clear()
            state.carried.clear()


_conversation_turn: ContextVar[ConversationBatch | None] = ContextVar('phone_conversation_turn', default=None)


@contextmanager
def bind_conversation_turn(batch: ConversationBatch | None):
    token = _conversation_turn.set(batch)
    try:
        yield
    finally:
        _conversation_turn.reset(token)


_BRIDGE_READ_TOOLS = frozenset({'tool_search', 'tool_describe'})
_BRIDGE_TOOLS = frozenset({'tool_search', 'tool_describe', 'tool_call'})


def _unwrap_tool_call_entries(args: dict[str, Any]) -> list[tuple[str, dict[str, Any]]] | None:
    """Parse Hermes Tool Search ``tool_call`` arguments into ``(name, args)`` pairs.

    Returns ``None`` on malformed payloads or nested bridge calls so guards fail closed.
    """
    raw_calls = args.get('calls')
    if raw_calls is None and 'name' in args:
        # Hermes also accepts the legacy single shape {"name", "arguments"}.
        raw_calls = [{'name': args.get('name'), 'arguments': args.get('arguments')}]
    if isinstance(raw_calls, str):
        try:
            raw_calls = json.loads(raw_calls, strict=False)
        except (ValueError, TypeError):
            return None
    if isinstance(raw_calls, dict):
        raw_calls = [raw_calls]
    if not isinstance(raw_calls, list) or not raw_calls:
        return None
    entries: list[tuple[str, dict[str, Any]]] = []
    for raw in raw_calls:
        if not isinstance(raw, dict):
            return None
        name = raw.get('name')
        if not isinstance(name, str):
            return None
        name = name.strip()
        if not name or name in _BRIDGE_TOOLS:
            return None
        raw_args = raw.get('arguments')
        if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
            parsed_args: dict[str, Any] = {}
        elif isinstance(raw_args, str):
            try:
                parsed_args = json.loads(raw_args, strict=False)
            except (ValueError, TypeError):
                return None
            if not isinstance(parsed_args, dict):
                return None
        elif isinstance(raw_args, dict):
            parsed_args = raw_args
        else:
            return None
        entries.append((name, parsed_args))
    return entries


def guard_conversation_tool(tool_name: str, args: dict | None = None, **kwargs):
    batch = _conversation_turn.get()
    if batch is None:
        return None
    args = args if isinstance(args, dict) else {}
    if tool_name in _BRIDGE_READ_TOOLS:
        return None
    if tool_name == 'tool_call':
        entries = _unwrap_tool_call_entries(args)
        if entries is None:
            return {'action': 'block', 'message': 'Malformed tool_call payload in conversation turn.'}
        planned_sends = 0
        for entry_name, entry_args in entries:
            verdict = guard_conversation_tool(entry_name, entry_args)
            if verdict is not None:
                return verdict
            if entry_name == 'phone_use' and entry_args.get('action') == 'wechat_reply':
                planned_sends += 1
                if batch.sends + planned_sends > batch.max_sends_per_turn:
                    return {'action': 'block', 'message': (
                        f'This turn already sent {batch.max_sends_per_turn} messages; finish without sending more.')}
        return None
    if tool_name in {'web_search', 'web_extract'}:
        if batch.invited:
            return None
    elif tool_name == 'phone_use':
        action = args.get('action')
        if action == 'wechat_reply' and batch.sends >= batch.max_sends_per_turn:
            return {'action': 'block', 'message': (
                f'This turn already sent {batch.max_sends_per_turn} messages; finish without sending more.')}
        allowed = action == 'wechat_reply' or (batch.invited and action == 'wechat_collect_context')
        target = args.get('chat')
        if allowed and isinstance(target, str) and target.strip() == batch.destination:
            return None
    return {'action': 'block', 'message': (
        'This turn may reply only to its bound conversation. '
        'Only private or @-mentioned group turns may read that conversation, view images or research; '
        'ordinary participation must use the observed notification context. If someone asked you to look at '
        'something, reply naturally that they should @ you first, or remain silent.'
    )}


def apply_conversation_cooldown(response_text: str = '', **kwargs):
    """Turn a final COOLDOWN marker into a lane cooldown and an owner notice."""
    batch = _conversation_turn.get()
    match = _COOLDOWN_RESPONSE.fullmatch((response_text or '').strip())
    if batch is None or match is None:
        return None
    if match[1]:
        batch.cooldown_minutes = float(min(max(int(match[1]), 1), MAX_REQUESTED_COOLDOWN_MINUTES))
    if batch.conversation_type == 'private':
        batch.cooldown = True
        return f'已暂停与 {batch.destination} 的自动回复（对方反复提出不当请求）。'
    if batch.conversation_type == 'group':
        batch.cooldown = True
        return f'群「{batch.destination}」已静默退避 {batch.cooldown_minutes:g} 分钟（到期自动恢复，期间 @ 提及可提前解除）。'
    return None


def record_conversation_reply(tool_name: str, args: dict | None = None, result: Any = None, **kwargs):
    batch = _conversation_turn.get()
    if batch is None or tool_name != 'phone_use' or not isinstance(args, dict):
        return
    target = args.get('chat')
    if (args.get('action') != 'wechat_reply' or not isinstance(target, str)
            or target.strip() != batch.destination):
        return
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, TypeError):
            return
    meta = result.get('meta') if isinstance(result, dict) else None
    if isinstance(meta, dict) and meta.get('delivery_attempted') and not meta.get('duplicate_suppressed'):
        batch.replied = True
        batch.sends += 1
