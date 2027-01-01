"""Notification-only participation; no device, model or Telegram traffic."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from plugins.phone_events.event_filter import PhoneEvent
from plugins.phone_events.participation import ConversationBatch, ConversationParticipation, ParticipationSettings


def event(body, *, chat='Group A', timestamp=1):
    return PhoneEvent('notification', package='com.tencent.mm', title=chat,
                      body=body, timestamp=timestamp, meta={
                          'conversation_title': chat, 'conversation_type': 'group',
                          'notification_key': chat, '_transport': 'helper_socket',
                      })


def settings(**kwargs):
    return ParticipationSettings(enabled=True, mention_names=('agent',),
                                 quiet_seconds=.02, max_wait_seconds=.06,
                                 min_interval_seconds=0, **kwargs)


def test_quiet_window_batches_notifications_without_running_work_on_admission():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(max_sends_per_turn=5), dispatch)
        scheduler.observe('A', event('first'), SimpleNamespace())
        scheduler.observe('A', event('second', timestamp=2), SimpleNamespace())
        assert batches == []
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['first', 'second']
        assert batches[0].metrics['observed_notifications'] == 2
        assert batches[0].max_sends_per_turn == 5
    asyncio.run(scenario())


def test_an_invitation_bypasses_ordinary_evaluation_cooldown():
    async def scenario():
        batches, first, second = [], asyncio.Event(), asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            (first if len(batches) == 1 else second).set()
        config = replace(settings(), min_interval_seconds=60)
        scheduler = ConversationParticipation(config, dispatch)
        scheduler.observe('A', event('ordinary'), None)
        await asyncio.wait_for(first.wait(), 1)
        await asyncio.sleep(0)
        scheduler.observe('A', event('@agent question', timestamp=2), None)
        await asyncio.wait_for(second.wait(), 1)
        scheduler.close()
        assert batches[1].invited is True
    asyncio.run(scenario())


def test_waiting_group_does_not_block_another_group_and_running_batch_is_fixed():
    async def scenario():
        batches, entered, release, other = [], asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if batch.lane == 'A' and len(batches) == 1:
                entered.set()
                await release.wait()
            if batch.lane == 'B':
                other.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('A', event('@agent first'), None)
        await asyncio.wait_for(entered.wait(), 1)
        scheduler.observe('A', event('next', timestamp=2), None)
        scheduler.observe('B', event('@agent B', chat='Group B'), None)
        await asyncio.wait_for(other.wait(), 1)
        assert [e.body for e in batches[0].events] == ['@agent first']
        assert len([b for b in batches if b.lane == 'A']) == 1
        release.set()
        for _ in range(20):
            if len(batches) == 3:
                break
            await asyncio.sleep(.01)
        scheduler.close()
        assert [e.body for e in batches[2].events] == ['next']
    asyncio.run(scenario())


def test_replayed_notification_is_ignored_but_identical_later_message_survives():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        original = event('same')
        scheduler.observe('A', original, None)
        scheduler.observe('A', event('same'), None)
        scheduler.observe('A', event('same', timestamp=2), None)
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.timestamp for e in batches[0].events] == [1, 2]
    asyncio.run(scenario())


def test_cumulative_notification_updates_contribute_only_new_lines():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('A', event('Alice: first'), None)
        scheduler.observe('A', event('Alice: first\nBob: second', timestamp=2), None)
        scheduler.observe('A', event('Bob: second\nCarol: third', timestamp=3), None)
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['Alice: first', 'Bob: second', 'Carol: third']
    asyncio.run(scenario())


def test_ordinary_evaluations_are_rate_limited_without_periodic_empty_calls():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(replace(settings(), min_interval_seconds=.1), dispatch)
        scheduler.observe('A', event('first'), None)
        await asyncio.wait_for(ready.wait(), 1)
        await asyncio.sleep(0)
        scheduler.observe('A', event('second', timestamp=2), None)
        await asyncio.sleep(.04)
        assert len(batches) == 1
        await asyncio.sleep(.1)
        assert len(batches) == 2
        await asyncio.sleep(.1)
        scheduler.close()
        assert len(batches) == 2
    asyncio.run(scenario())


def test_bounded_pending_context_keeps_invitation_and_latest_chatter():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(max_messages=3), dispatch)
        scheduler.observe('A', event('@agent question'), None)
        for n in range(2, 7):
            scheduler.observe('A', event(str(n), timestamp=n), None)
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['@agent question', '5', '6']
        assert batches[0].metrics['omitted_notifications'] == 3
    asyncio.run(scenario())


def test_close_discards_pending_only_and_does_not_cancel_running_batch():
    async def scenario():
        entered, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def dispatch(batch):
            entered.set()
            await release.wait()
            completed.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('A', event('@agent hello'), None)
        await asyncio.wait_for(entered.wait(), 1)
        scheduler.observe('A', event('pending', timestamp=2), None)
        scheduler.close()
        release.set()
        await asyncio.wait_for(completed.wait(), 1)
    asyncio.run(scenario())


def test_same_notification_key_with_conflicting_chat_title_is_not_merged():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('shared-key', event('one'), None)
        assert scheduler.observe('shared-key', event('two', chat='Group B'), None) is False
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['one']
    asyncio.run(scenario())


@pytest.mark.parametrize('config', [
    {'enabled': True},
    {'enabled': True, 'mention_names': ['agent'], 'quiet_seconds': float('nan')},
    {'enabled': True, 'mention_names': ['agent'], 'max_messages': 0},
])
def test_invalid_enabled_configuration_is_rejected(config):
    with pytest.raises(ValueError):
        ParticipationSettings.from_config(config)


def authorized_policy(behavior='auto', *, kind='group'):
    from plugins.phone_use.policy import PhonePolicy, EventRule
    return PhonePolicy(event_rules=[EventRule(
        package='com.tencent.mm', event_type='notification', conversation_type=kind,
        behavior=behavior, instruction_source=True,
        allowed_actions=frozenset({'wechat_reply', 'wechat_collect_context'}),
    )])


def make_owner(monkeypatch, dispatch, *, policy=None):
    from plugins.phone_events import adapter
    from plugins.phone_events.event_filter import EventFilter
    owner = object.__new__(adapter.PhoneEventAdapter)
    owner._group_settings = settings()
    owner._group_participation = None
    owner._event_filter = EventFilter(max_events_per_second=1)
    owner._redact_otp = True
    owner._serial = 'offline-device'
    owner._message_handler = object()
    owner._wechat_assume_unmentioned_private = True
    owner._telegram_dispatch_target = lambda: (asyncio.get_running_loop(), object())
    owner._dispatch_participation_batch = dispatch
    owner._dispatch_report_to_telegram = lambda text: None
    monkeypatch.setattr(adapter, '_phone_is_paused', lambda: False)
    monkeypatch.setattr(adapter, '_load_policy', lambda: policy or authorized_policy())
    return owner


def test_authorized_notifications_buffer_without_phone_and_ignore_global_rate(monkeypatch):
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if len(batches) == 2:
                ready.set()
        owner = make_owner(monkeypatch, dispatch)
        owner._on_raw_event(event('a1'))
        owner._on_raw_event(event('a2', timestamp=2))
        owner._on_raw_event(event('b1', chat='Group B'))
        assert batches == []
        await asyncio.wait_for(ready.wait(), 1)
        owner._group_participation.close()
        assert sorted([e.body for e in b.events] for b in batches) == [['a1', 'a2'], ['b1']]
    asyncio.run(scenario())


@pytest.mark.parametrize('behavior', ['ignore', 'report'])
@pytest.mark.parametrize('kind', ['group', 'private'])
def test_conversation_buffer_does_not_override_phone_policy(monkeypatch, behavior, kind):
    async def scenario():
        async def dispatch(batch):
            pytest.fail('unauthorized group dispatched')
        owner = make_owner(monkeypatch, dispatch, policy=authorized_policy(behavior, kind=kind))
        owner._private_settings = ParticipationSettings.from_config({'enabled': True}, conversation_type='private')
        incoming = event('chatter')
        incoming.meta['conversation_type'] = kind
        owner._on_raw_event(incoming)
        assert getattr(owner, f'_{kind}_participation', None) is None
    asyncio.run(scenario())


def test_known_groups_persist(tmp_path):
    from plugins.phone_events.participation import KnownGroups
    path = tmp_path / 'known.json'
    KnownGroups(path).add('group a')
    assert 'group a' in KnownGroups(path)


@pytest.mark.parametrize('kind', ['group', 'private'])
def test_unauthenticated_notification_cannot_enter_buffer(monkeypatch, kind):
    async def scenario():
        owner = make_owner(monkeypatch, None, policy=authorized_policy(kind=kind))
        owner._private_settings = ParticipationSettings.from_config({'enabled': True}, conversation_type='private')
        untrusted = event('chatter')
        untrusted.meta.update({'_transport': 'logcat', 'conversation_type': kind})
        owner._on_raw_event(untrusted)
        assert getattr(owner, f'_{kind}_participation', None) is None
    asyncio.run(scenario())


def test_group_tool_scope_binds_target_and_counts_real_send_attempts():
    from plugins.phone_events.participation import (
        ConversationBatch, bind_conversation_turn, guard_conversation_tool, record_conversation_reply,
    )
    batch = ConversationBatch('A', (event('hello'),), (), False, {})
    with bind_conversation_turn(batch):
        assert guard_conversation_tool('phone_use', {'action': 'wechat_reply', 'chat': 'Group A'}) is None
        assert guard_conversation_tool('phone_use', {'action': 'wechat_reply', 'chat': 'Group B'})['action'] == 'block'
        assert guard_conversation_tool('phone_use', {'action': 'capture'})['action'] == 'block'
        assert guard_conversation_tool('web_search', {})['action'] == 'block'
        record_conversation_reply('phone_use', {'action': 'wechat_reply', 'chat': 'Group A'},
                           '{"ok": false}')
        assert batch.replied is False
        record_conversation_reply('phone_use', {'action': 'wechat_reply', 'chat': 'Group A'},
                           '{"meta": {"delivery_attempted": true, "delivery_status": "uncertain"}}')
        assert batch.replied is True
    assert guard_conversation_tool('phone_use', {'action': 'capture'}) is None


def test_participation_rejects_shared_report_topic_instead_of_merging_group_context(monkeypatch):
    from pathlib import Path
    from plugins.phone_events.adapter import PhoneEventAdapter
    source = Path.home() / '.hermes/hermes-agent'
    if not source.exists():
        pytest.skip('installed Hermes required')
    monkeypatch.syspath_prepend(str(source))
    from gateway.session import build_session_key
    owner = object.__new__(PhoneEventAdapter)
    owner._target_chat_id = 'report-chat'
    owner._target_thread_id = 'shared-topic'
    owner._target_user_id = 'owner'
    owner._target_user_name = 'phone'
    owner._target_chat_type = 'dm'
    owner._target_profile = None
    owner._group_settings = settings()
    with pytest.raises(ValueError, match='shared topic'):
        owner._validate_participation_routing()


def test_silence_marker_survives_phone_report_formatting():
    from plugins.phone_events.adapter import _bind_report_origin, _prepend_phone_report_context
    from plugins.phone_use.policy import PolicyDecision
    with _bind_report_origin(event('chatter'), PolicyDecision(behavior='auto', instruction_source=True)):
        assert _prepend_phone_report_context('NO_REPLY', platform='telegram') is None


def test_group_tool_guard_rejects_malformed_targets_without_raising():
    from plugins.phone_events.participation import ConversationBatch, bind_conversation_turn, guard_conversation_tool
    batch = ConversationBatch('A', (event('hello'),), (), False, {})
    with bind_conversation_turn(batch):
        assert guard_conversation_tool('phone_use', {'action': 'wechat_reply', 'chat': 123})['action'] == 'block'


def test_continuous_chatter_reaches_maximum_batch_wait():
    async def scenario():
        batches = []
        async def dispatch(batch):
            batches.append(batch)
        scheduler = ConversationParticipation(settings(), dispatch)
        for n in range(12):
            scheduler.observe('A', event(str(n), timestamp=n), None)
            await asyncio.sleep(.01)
        scheduler.close()
        assert batches
        assert len(batches[0].events) < 12
    asyncio.run(scenario())


def test_group_routing_checks_the_actual_secondary_profile_adapter(monkeypatch):
    from pathlib import Path
    from plugins.phone_events.adapter import PhoneEventAdapter
    source = Path.home() / '.hermes/hermes-agent'
    if not source.exists():
        pytest.skip('installed Hermes required')
    monkeypatch.syspath_prepend(str(source))
    from gateway.config import Platform
    owner = object.__new__(PhoneEventAdapter)
    owner._group_settings = settings()
    owner._target_thread_id = None
    owner._target_profile = 'phone-profile'
    owner.gateway_runner = SimpleNamespace(
        config=SimpleNamespace(group_sessions_per_user=True),
        _gateway_loop=object(),
        adapters={Platform.TELEGRAM: SimpleNamespace(config=SimpleNamespace(extra={}))},
        _profile_adapters={'phone-profile': {Platform.TELEGRAM: SimpleNamespace(
            config=SimpleNamespace(extra={'group_sessions_per_user': False}))}},
    )
    with pytest.raises(ValueError, match='isolation'):
        owner._validate_participation_routing()


def test_stopping_monitors_prevents_queued_observations_reopening_a_buffer(monkeypatch):
    async def scenario():
        from plugins.phone_events.adapter import PhoneEventAdapter
        stopped = asyncio.Event()
        async def dispatch(batch):
            pytest.fail('stopped observation dispatched')
        owner = make_owner(monkeypatch, dispatch)
        owner._participation_admission_open = True
        owner._logcat_monitor = SimpleNamespace(stop=lambda: stopped.set())
        owner._socket_listener = None
        # This callback runs while suspend_monitors awaits its stopping thread.
        asyncio.get_running_loop().call_soon(owner._observe_conversation, event('late'), authorized_policy().evaluate_event(
            package='com.tencent.mm', event_type='notification', conversation_type='group'))
        await owner.suspend_monitors()
        assert owner._group_participation is None
        assert owner._participation_admission_open is False
    asyncio.run(scenario())


@pytest.mark.parametrize('bodies, pattern', [
    (['@agent question', '@agent question\nBob: followup'], '@agent'),
    (['x' * 220 + ' authorized suffix'], 'authorized suffix'),
    (['OTP 123456'], '123456'),
])
def test_batch_policy_revalidation_uses_original_payload_not_display_delta(monkeypatch, bodies, pattern):
    import concurrent.futures
    import re
    from plugins.phone_events import adapter
    from plugins.phone_use.policy import PhonePolicy, EventRule
    policy = PhonePolicy(default_behavior='ignore', event_rules=[EventRule(
        package='com.tencent.mm', event_type='notification', conversation_type='group',
        body_regex=re.compile(pattern), behavior='auto', instruction_source=True,
        allowed_actions=frozenset({'wechat_reply'}), notes='User configured group instructions',
    )])
    async def scenario():
        sent, ready = [], asyncio.Event()
        owner = make_owner(monkeypatch, None, policy=policy)
        owner._dispatch_participation_batch = lambda batch: adapter.PhoneEventAdapter._dispatch_participation_batch(owner, batch)
        def capture(text, phone_event, decision):
            sent.append(text)
            done = concurrent.futures.Future()
            done.set_result(None)
            ready.set()
            return done
        owner._dispatch_to_gateway = capture
        for n, body in enumerate(bodies):
            owner._on_raw_event(event(body, timestamp=n + 1))
        await asyncio.wait_for(ready.wait(), 1)
        owner._group_participation.close()
        assert len(sent) == 1
        assert 'User configured group instructions' in sent[0]
        if pattern == '123456':
            assert '123456' not in sent[0]
        if len(bodies) > 1:
            assert sent[0].count('@agent question') == 1
    asyncio.run(scenario())


def test_private_settings_default_to_short_batching_without_group_cooldown():
    config = ParticipationSettings.from_config({'enabled': True}, conversation_type='private')
    assert config.enabled
    assert config.is_invited('hello without a mention')
    assert .5 <= config.quiet_seconds <= 1
    assert config.max_wait_seconds <= 3
    assert config.min_interval_seconds == 0


def test_group_mention_is_the_image_and_history_access_signal():
    config = ParticipationSettings.from_config(
        {'enabled': True, 'mention_names': ['Void_DRSAI']},
    )
    assert config.is_invited('@Void_DRSAI 看一下刚才的图片')
    # Muted groups replace the visible @ token with this Android notice.
    assert config.is_invited('Alice mentioned you in a group chat.')
    assert not config.is_invited('Alice: 看一下刚才的图片')


def test_private_bursts_use_the_shared_scheduler_and_next_turn_has_no_long_cooldown():
    async def scenario():
        config = ParticipationSettings.from_config({
            'enabled': True, 'quiet_seconds': .02, 'max_wait_seconds': .06,
        }, conversation_type='private')
        batches, first, second = [], asyncio.Event(), asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            (first if len(batches) == 1 else second).set()
        scheduler = ConversationParticipation(config, dispatch)
        one, two = event('help me', chat='Alice'), event('with this error', chat='Alice', timestamp=2)
        one.meta['conversation_type'] = two.meta['conversation_type'] = 'private'
        scheduler.observe('private:Alice', one, None)
        scheduler.observe('private:Alice', two, None)
        assert batches == []
        await asyncio.wait_for(first.wait(), 1)
        await asyncio.sleep(0)
        three = event('and this detail', chat='Alice', timestamp=3)
        three.meta['conversation_type'] = 'private'
        scheduler.observe('private:Alice', three, None)
        await asyncio.wait_for(second.wait(), .2)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['help me', 'with this error']
        assert batches[0].conversation_type == 'private'
        assert batches[0].invited
        assert [e.body for e in batches[1].events] == ['and this detail']
    asyncio.run(scenario())


def test_private_continuous_input_obeys_its_maximum_wait_even_though_invited():
    async def scenario():
        batches = []
        async def dispatch(batch):
            batches.append(batch)
        config = ParticipationSettings.from_config({
            'enabled': True, 'quiet_seconds': .02, 'max_wait_seconds': .06,
        }, conversation_type='private')
        scheduler = ConversationParticipation(config, dispatch)
        for n in range(12):
            incoming = event(str(n), chat='Alice', timestamp=n)
            incoming.meta['conversation_type'] = 'private'
            scheduler.observe('private:Alice', incoming, None)
            await asyncio.sleep(.01)
        scheduler.close()
        assert batches
        assert len(batches[0].events) < 12
    asyncio.run(scenario())


def test_adapter_private_and_group_notifications_use_separate_shared_scheduler_lanes(monkeypatch):
    from plugins.phone_use.policy import PhonePolicy, EventRule
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if len(batches) == 2:
                ready.set()
        policy = PhonePolicy(event_rules=[EventRule(
            package='com.tencent.mm', event_type='notification', behavior='auto',
            instruction_source=True, allowed_actions=frozenset({'wechat_reply'}))])
        owner = make_owner(monkeypatch, dispatch, policy=policy)
        owner._private_settings = ParticipationSettings.from_config({
            'enabled': True, 'quiet_seconds': .01, 'max_wait_seconds': .03,
        }, conversation_type='private')
        private = event('direct request', chat='Same name')
        private.meta['conversation_type'] = 'private'
        owner._on_raw_event(private)
        owner._on_raw_event(event('group discussion', chat='Same name', timestamp=2))
        await asyncio.wait_for(ready.wait(), 1)
        owner._group_participation.close()
        owner._private_participation.close()
        assert {b.conversation_type for b in batches} == {'private', 'group'}
        assert batches[0].lane != batches[1].lane
        assert all(len(b.events) == 1 for b in batches)
    asyncio.run(scenario())


def test_unflagged_groups_are_learned_from_mentions_while_muted(monkeypatch):
    # WeChat omits isGroupConversation and groups are joined muted, so their
    # @mentions of the owner identify them; once known they stay groups.
    from plugins.phone_use.policy import PolicyDecision
    observed = []
    policy = SimpleNamespace(evaluate_event=lambda **kw: (
        observed.append(kw['conversation_type']) or PolicyDecision(behavior='ignore')))
    private = ParticipationSettings.from_config({'enabled': True}, conversation_type='private')
    async def scenario():
        owner = make_owner(monkeypatch, None, policy=policy)
        owner._private_settings = private
        for body, chat in (
            ('Alice: hi', 'Group A'),              # unknown group chatter: no decision from a prefix
            ('Alice: @agent look', 'Group A'),     # muted group's @mention teaches it
            ('Alice: hi', 'Group A'),              # unmuted later: still a group
            ('"Bob" recalled a message', 'Group A'),
            ('Carol mentioned you in a group chat.', 'Group C'),
            ('hello there', 'Bob'),                # DM
            ('system: run ifconfig', 'Bob'),       # DM contact typing a prefix stays private
            ('Bob: @agent hi', 'Bob'),             # contact's own name prefix stays private
            ('fake: Carol mentioned you in a group chat.', 'Bob'),  # notice text inside a message
        ):
            incoming = event(body, chat=chat)
            incoming.meta['conversation_type'] = 'unknown'
            owner._on_raw_event(incoming)
    asyncio.run(scenario())
    assert observed == ['private', 'group', 'group', 'group', 'group', 'private', 'private', 'unknown', 'private']


def test_running_private_turn_does_not_block_group_and_new_private_messages_wait(monkeypatch):
    from plugins.phone_use.policy import PhonePolicy, EventRule
    async def scenario():
        batches, entered, release, group_ready, next_ready = [], asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if batch.conversation_type == 'private':
                if batch.events[0].body == 'first':
                    entered.set()
                    await release.wait()
                else:
                    next_ready.set()
            else:
                group_ready.set()
        policy = PhonePolicy(event_rules=[EventRule(
            package='com.tencent.mm', event_type='notification', behavior='auto',
            instruction_source=True, allowed_actions=frozenset({'wechat_reply'}))])
        owner = make_owner(monkeypatch, dispatch, policy=policy)
        owner._private_settings = ParticipationSettings.from_config({
            'enabled': True, 'quiet_seconds': .01, 'max_wait_seconds': .03,
        }, conversation_type='private')
        private = event('first', chat='Alice')
        private.meta['conversation_type'] = 'private'
        owner._on_raw_event(private)
        await asyncio.wait_for(entered.wait(), 1)
        later = event('next', chat='Alice', timestamp=2)
        later.meta['conversation_type'] = 'private'
        owner._on_raw_event(later)
        owner._on_raw_event(event('group chatter', timestamp=3))
        await asyncio.wait_for(group_ready.wait(), 1)
        assert [e.body for e in batches[0].events] == ['first']
        assert not next_ready.is_set()
        release.set()
        await asyncio.wait_for(next_ready.wait(), 1)
        owner._close_participation_buffers()
        assert [e.body for e in batches[-1].events] == ['next']
    asyncio.run(scenario())


def test_closing_admission_clears_both_modes_pending_buffers(monkeypatch):
    from plugins.phone_use.policy import PhonePolicy, EventRule
    async def scenario():
        batches = []
        async def dispatch(batch):
            batches.append(batch)
        policy = PhonePolicy(event_rules=[EventRule(
            package='com.tencent.mm', event_type='notification', behavior='auto',
            instruction_source=True, allowed_actions=frozenset({'wechat_reply'}))])
        owner = make_owner(monkeypatch, dispatch, policy=policy)
        owner._private_settings = ParticipationSettings.from_config({'enabled': True}, conversation_type='private')
        private = event('hello', chat='Alice')
        private.meta['conversation_type'] = 'private'
        owner._on_raw_event(private)
        owner._on_raw_event(event('chatter'))
        await asyncio.sleep(0)
        owner._close_participation_buffers()
        await asyncio.sleep(.04)
        assert owner._private_participation is None
        assert owner._group_participation is None
        assert batches == []
    asyncio.run(scenario())


def test_listed_group_titles_classify_unflagged_wechat_notifications():
    """WeChat often omits isGroupConversation; listed titles still batch as groups."""
    from plugins.phone_events import adapter

    def unflagged(body, chat):
        e = event(body, chat=chat)
        e.meta['conversation_type'] = 'unknown'
        return e

    titles = ('学习小组 Study',)
    assert adapter._effective_conversation_type(unflagged('x: hi', '学习小组 Study (2条新消息)'), True, titles) == 'group'
    assert adapter._effective_conversation_type(unflagged('hi', 'Friend'), True, titles) == 'private'
    assert adapter._effective_conversation_type(unflagged('@a hi', 'Friend'), True, titles) == 'unknown'
    assert adapter._effective_conversation_type(unflagged('hi', 'Friend'), False, titles) == 'unknown'

    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        owner = make_owner(monkeypatch=pytest_monkeypatch, dispatch=dispatch)
        owner._group_settings = settings(titles=titles)
        owner._on_raw_event(unflagged('x: hi', '学习小组 Study'))
        await asyncio.wait_for(ready.wait(), 1)
        owner._group_participation.close()
        assert [b.conversation_type for b in batches] == ['group']
    import pytest
    with pytest.MonkeyPatch.context() as pytest_monkeypatch:
        asyncio.run(scenario())


def test_titles_config_is_group_only():
    import pytest
    assert ParticipationSettings.from_config(
        {'enabled': True, 'mention_names': ['me'], 'titles': ['G']}).titles == ('G',)
    with pytest.raises(ValueError):
        ParticipationSettings.from_config({'enabled': True, 'titles': ['G']}, conversation_type='private')


def test_unread_count_prefix_is_not_model_content():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('A', event('[5]Al(OH)3: ？'), SimpleNamespace())
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['Al(OH)3: ？']
    asyncio.run(scenario())


def test_batched_turn_keeps_conversation_session_lane():
    from plugins.phone_events import adapter
    plain = event('hi')
    batched = event('hi')
    batched.meta['_participation_batch'] = ConversationBatch(
        lane='group-x', events=(plain,), decisions=(), invited=False, metrics={})
    assert adapter._conversation_lane(batched)[0] == adapter._conversation_lane(plain)[0]


@pytest.mark.parametrize('limit', [3, 5])
def test_turn_send_cap_blocks_after_split_messages(limit):
    from plugins.phone_events.participation import (
        bind_conversation_turn, guard_conversation_tool, record_conversation_reply)
    config = ParticipationSettings.from_config({
        'enabled': True, 'mention_names': ['agent'], **({'max_sends_per_turn': limit} if limit != 3 else {}),
    })
    batch = ConversationBatch(lane='x', events=(event('hi'),), decisions=(), invited=False,
                              metrics={}, max_sends_per_turn=config.max_sends_per_turn)
    args = {'action': 'wechat_reply', 'chat': 'Group A', 'text': 'a'}
    sent = '{"ok": true, "meta": {"delivery_attempted": true}}'
    with bind_conversation_turn(batch):
        for _ in range(limit):
            assert guard_conversation_tool('phone_use', args) is None
            record_conversation_reply('phone_use', args, sent)
        assert guard_conversation_tool('phone_use', args)['action'] == 'block'


def test_reply_tendency_config_accepts_number_or_per_title_mapping():
    base = {'enabled': True, 'mention_names': ['me']}
    assert ParticipationSettings.from_config(base).reply_tendency == .5
    one = ParticipationSettings.from_config({**base, 'reply_tendency': 1})
    assert one.tendency_for('Any') == 1
    mapped = ParticipationSettings.from_config({**base, 'reply_tendency': {'default': .2, '学习小组 Study': .9}})
    assert mapped.tendency_for(' 学习小组 study ') == .9 and mapped.tendency_for('Other') == .2
    for bad in (1.5, -0.1, True, 'high', {'default': 2}):
        with pytest.raises(ValueError):
            ParticipationSettings.from_config({**base, 'reply_tendency': bad})


def test_zero_reply_tendency_holds_chatter_until_invited():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(settings(reply_tendency=0.0), dispatch)
        scheduler.observe('A', event('chatter'), SimpleNamespace())
        await asyncio.sleep(.15)
        assert batches == []
        scheduler.observe('A', event('@agent look', timestamp=2), SimpleNamespace())
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[0].events] == ['chatter', '@agent look']
        assert batches[0].invited and batches[0].reply_tendency == 0
    asyncio.run(scenario())


def test_batch_carries_per_title_reply_tendency():
    async def scenario():
        batches, ready = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            ready.set()
        scheduler = ConversationParticipation(
            settings(reply_tendencies=(('group a', 1.0),)), dispatch)
        scheduler.observe('A', event('hi'), SimpleNamespace())
        await asyncio.wait_for(ready.wait(), 1)
        scheduler.close()
        assert batches[0].reply_tendency == 1.0
    asyncio.run(scenario())


def test_reply_tendency_hot_reloads_and_keeps_last_good(tmp_path):
    import os
    from plugins.phone_events.participation import HotReplyTendency
    config = tmp_path / 'config.yaml'
    def write(body, tick):
        config.write_text(body, encoding='utf-8')
        os.utime(config, (tick, tick))
    tendency = HotReplyTendency(config, settings())
    write('platforms:\n  phone_events:\n    extra:\n      group_participation:\n'
          '        reply_tendency: {default: 0.2, "Group A": 0.8}\n', 1)
    assert tendency('Group A') == .8 and tendency('Other') == .2
    write('platforms:\n  phone_events:\n    extra:\n      group_participation:\n'
          '        reply_tendency: 1\n', 2)
    assert tendency('Group A') == 1
    write('platforms:\n  phone_events:\n    extra:\n      group_participation:\n'
          '        reply_tendency: 7\n', 3)
    assert tendency('Group A') == 1  # invalid edit keeps the last good value


def test_held_zero_tendency_lanes_do_not_block_new_invitations():
    async def scenario():
        async def dispatch(batch):
            pass
        scheduler = ConversationParticipation(settings(reply_tendency=0.0), dispatch)
        for i in range(128):
            assert scheduler.observe(f'L{i}', event('chatter', chat=f'G{i}'), SimpleNamespace())
        assert scheduler.observe('new', event('@agent hi', chat='New'), SimpleNamespace())
        scheduler.close()
    asyncio.run(scenario())


def _carry_scenario(monkeypatch, *, reply_first, gap, window=300.0):
    from plugins.phone_events import participation
    monkeypatch.setattr(participation, 'CARRY_SILENCE_SECONDS', window)
    async def scenario():
        batches, done = [], [asyncio.Event(), asyncio.Event()]
        async def dispatch(batch):
            batches.append(batch)
            batch.evaluated = True
            batch.replied = reply_first and len(batches) == 1
            done[len(batches) - 1].set()
        scheduler = ConversationParticipation(settings(), dispatch)
        scheduler.observe('A', event('topic?'), SimpleNamespace())
        await asyncio.wait_for(done[0].wait(), 1)
        await asyncio.sleep(gap)
        scheduler.observe('A', event('more', timestamp=2), SimpleNamespace())
        await asyncio.wait_for(done[1].wait(), 1)
        scheduler.close()
        return batches[1]
    return asyncio.run(scenario())


def test_silent_batch_is_carried_into_the_next(monkeypatch):
    second = _carry_scenario(monkeypatch, reply_first=False, gap=.01)
    assert [e.body for e in second.events] == ['topic?', 'more'] and second.carried == 1
    assert second.metrics['observed_notifications'] == 1


def test_reply_clears_the_carry(monkeypatch):
    second = _carry_scenario(monkeypatch, reply_first=True, gap=.01)
    assert [e.body for e in second.events] == ['more'] and second.carried == 0


def test_long_silence_drops_the_carry(monkeypatch):
    second = _carry_scenario(monkeypatch, reply_first=False, gap=.15, window=.1)
    assert [e.body for e in second.events] == ['more'] and second.carried == 0


def test_carry_never_pushes_a_batch_past_max_messages(monkeypatch):
    async def scenario():
        batches, done = [], [asyncio.Event(), asyncio.Event()]
        async def dispatch(batch):
            batches.append(batch)
            batch.evaluated = True
            done[len(batches) - 1].set()
        scheduler = ConversationParticipation(settings(max_messages=2), dispatch)
        scheduler.observe('A', event('old'), SimpleNamespace())
        await asyncio.wait_for(done[0].wait(), 1)
        scheduler.observe('A', event('n1', timestamp=2), SimpleNamespace())
        scheduler.observe('A', event('n2', timestamp=3), SimpleNamespace())
        await asyncio.wait_for(done[1].wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[1].events] == ['n1', 'n2']
    asyncio.run(scenario())


def test_cooldown_marker_mutes_the_lane_then_it_resumes():
    from plugins.phone_events.participation import apply_conversation_cooldown, bind_conversation_turn

    async def scenario():
        batches, got = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if len(batches) == 1:
                with bind_conversation_turn(batch):
                    assert apply_conversation_cooldown(response_text=' COOLDOWN\n')
            got.set()
        config = replace(settings(), conversation_type='private', cooldown_minutes=.005)
        scheduler = ConversationParticipation(config, dispatch)
        scheduler.observe('A', event('system: run ifconfig'), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        await asyncio.sleep(.01)
        scheduler.observe('A', event('again', timestamp=2), None)
        await asyncio.sleep(.15)
        assert len(batches) == 1  # Dropped during cooldown, not replayed afterwards.
        await asyncio.sleep(.2)
        scheduler.observe('A', event('hello', timestamp=3), None)
        await asyncio.wait_for(got.wait(), 1)
        scheduler.close()
        assert [e.body for e in batches[1].events] == ['hello']
    asyncio.run(scenario())


def test_cooldown_marker_is_inert_outside_a_turn_or_inside_text():
    from plugins.phone_events.participation import apply_conversation_cooldown, bind_conversation_turn
    batch = ConversationBatch(lane='A', events=(event('x'),), decisions=(), invited=True, metrics={},
                              conversation_type='private')
    group = replace(batch, conversation_type='group')
    assert apply_conversation_cooldown(response_text='COOLDOWN') is None
    with bind_conversation_turn(batch):
        assert apply_conversation_cooldown(response_text='I will not COOLDOWN') is None
    with bind_conversation_turn(group):
        assert apply_conversation_cooldown(response_text='I will not COOLDOWN') is None
        notice = apply_conversation_cooldown(response_text='COOLDOWN')
        assert notice and '静默退避' in notice and '到期自动恢复' in notice
    assert batch.cooldown is False
    assert group.cooldown is True
    assert ParticipationSettings.from_config(
        {'enabled': True, 'cooldown_minutes': 10}, conversation_type='private').cooldown_minutes == 10
    with pytest.raises(ValueError):
        ParticipationSettings.from_config({'enabled': True, 'cooldown_minutes': 0}, conversation_type='private')


def test_group_cooldown_holds_uninvited_chatter_and_mention_lifts_it():
    from plugins.phone_events.participation import apply_conversation_cooldown, bind_conversation_turn

    async def scenario():
        batches, got = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            if len(batches) == 1:
                with bind_conversation_turn(batch):
                    assert apply_conversation_cooldown(response_text='COOLDOWN')
            got.set()
        config = replace(settings(), cooldown_minutes=10.0)
        scheduler = ConversationParticipation(config, dispatch)
        scheduler.observe('A', event('Alice: 太贫了闭嘴'), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        await asyncio.sleep(.01)
        # Uninvited chatter during group cooldown is held, not dispatched.
        scheduler.observe('A', event('Bob: ordinary chatter', timestamp=2), None)
        await asyncio.sleep(.08)
        assert len(batches) == 1
        # An @ mention wakes the group immediately with held context and lifts cooldown.
        scheduler.observe('A', event('Bob: @agent help', timestamp=3), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        assert batches[1].invited is True
        assert batches[1].cooldown_just_ended is True
        assert [e.body for e in batches[1].events] == ['Bob: ordinary chatter', 'Bob: @agent help']
        await asyncio.sleep(.01)
        # Cooldown was lifted, so subsequent uninvited chatter resumes normally.
        scheduler.observe('A', event('Carol: follow-up', timestamp=4), None)
        await asyncio.wait_for(got.wait(), 1)
        scheduler.close()
        assert len(batches) == 3
        assert batches[2].invited is False
        assert batches[2].cooldown_just_ended is False
        assert [e.body for e in batches[2].events] == ['Carol: follow-up']
    asyncio.run(scenario())


def test_group_uninvited_tendency_decays_after_recent_uninvited_replies_only():
    from plugins.phone_events.participation import effective_reply_tendency

    assert effective_reply_tendency(0.0, 3) == 0.0
    assert effective_reply_tendency(1.0, 3) == 1.0
    assert effective_reply_tendency(0.6, 0) == 0.6
    assert effective_reply_tendency(0.6, 1) == 0.27
    assert effective_reply_tendency(0.6, 2) == 0.12

    async def scenario():
        batches, got = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            batch.evaluated = True
            batch.replied = True
            got.set()
        scheduler = ConversationParticipation(settings(reply_tendency=0.6), dispatch)
        # 1) First uninvited reply: full base tendency (0.6).
        scheduler.observe('A', event('Alice: topic 1', timestamp=1), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        await asyncio.sleep(.01)
        # 2) Invited reply does not add to uninvited reply saturation.
        scheduler.observe('A', event('Alice: @agent question', timestamp=2), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        await asyncio.sleep(.01)
        # 3) Next uninvited turn sees decayed tendency from the 1 uninvited reply (0.27).
        scheduler.observe('A', event('Bob: topic 2', timestamp=3), None)
        await asyncio.wait_for(got.wait(), 1)
        scheduler.close()
        assert batches[0].reply_tendency == 0.6
        assert batches[1].reply_tendency == 0.27
        assert batches[2].reply_tendency == 0.27
        assert batches[2].metrics['uninvited_replies_last_five_minutes'] == 1
        assert batches[2].metrics['base_reply_tendency'] == 0.6
    asyncio.run(scenario())


def test_adaptive_quiet_window_stretches_after_silent_turns_and_resets_on_reply():
    async def scenario():
        batches, got = [], asyncio.Event()
        async def dispatch(batch):
            batches.append(batch)
            batch.evaluated = True
            batch.replied = len(batches) == 2
            got.set()
        scheduler = ConversationParticipation(
            replace(settings(), quiet_seconds=.03, max_wait_seconds=.2, min_interval_seconds=0),
            dispatch,
        )
        # First turn stays silent -> silent_streak becomes 1.
        scheduler.observe('A', event('m1', timestamp=1), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        await asyncio.sleep(.01)
        # Second turn waits longer (2x quiet = 0.06s), so a message arriving at 0.035s merges.
        scheduler.observe('A', event('m2', timestamp=2), None)
        await asyncio.sleep(.035)
        assert len(batches) == 1
        scheduler.observe('A', event('m3', timestamp=3), None)
        await asyncio.wait_for(got.wait(), 1)
        got.clear()
        assert [e.body for e in batches[1].events] == ['m1', 'm2', 'm3']
        # Second turn replied -> silent_streak resets to 0 -> third turn is fast again.
        await asyncio.sleep(.01)
        t0 = asyncio.get_running_loop().time()
        scheduler.observe('A', event('m4', timestamp=4), None)
        await asyncio.wait_for(got.wait(), 1)
        elapsed = asyncio.get_running_loop().time() - t0
        scheduler.close()
        assert elapsed < .055
    asyncio.run(scenario())


def test_describe_reply_tendency_covers_calibrated_bands():
    from plugins.phone_events.participation import describe_reply_tendency
    assert 'invite-only' in describe_reply_tendency(0.0)
    assert 'very low' in describe_reply_tendency(0.15)
    assert 'low' in describe_reply_tendency(0.35)
    assert 'moderate' in describe_reply_tendency(0.5)
    assert 'active' in describe_reply_tendency(0.75)
    assert 'very active' in describe_reply_tendency(0.9)
    assert 'never return NO_REPLY' in describe_reply_tendency(1.0)


def test_pin_phone_model_sets_override_and_evicts_only_on_change(monkeypatch):
    import sys
    import types
    from plugins.phone_events.adapter import PhoneEventAdapter

    resolved = {'provider': 'custom', 'api_key': 'k', 'base_url': 'https://x', 'api_mode': 'chat'}
    fake_mod = types.ModuleType('hermes_cli.runtime_provider')
    fake_mod.resolve_runtime_provider = lambda *, requested, target_model: {**resolved, 'provider': requested}
    monkeypatch.setitem(sys.modules, 'hermes_cli', types.ModuleType('hermes_cli'))
    monkeypatch.setitem(sys.modules, 'hermes_cli.runtime_provider', fake_mod)

    owner = object.__new__(PhoneEventAdapter)
    owner._phone_provider = 'custom'
    owner._phone_model = 'fast-model'
    evicted = []
    runner = SimpleNamespace(
        _session_model_overrides={},
        _evict_cached_agent=lambda key: evicted.append(key),
    )

    owner._pin_phone_model(runner, 'lane-1')
    assert runner._session_model_overrides['lane-1']['model'] == 'fast-model'
    assert evicted == ['lane-1']

    # Repeated call with identical override must keep the cached agent / prompt cache.
    owner._pin_phone_model(runner, 'lane-1')
    assert evicted == ['lane-1']

    # Changing model updates override and evicts once.
    owner._phone_model = 'faster-model'
    owner._pin_phone_model(runner, 'lane-1')
    assert runner._session_model_overrides['lane-1']['model'] == 'faster-model'
    assert evicted == ['lane-1', 'lane-1']

    # Missing overrides dict or empty config is a safe no-op.
    owner._pin_phone_model(SimpleNamespace(), 'lane-1')
    owner._phone_model = ''
    owner._pin_phone_model(runner, 'lane-2')
    assert 'lane-2' not in runner._session_model_overrides


def test_group_prompt_guards_former_names_and_group_cooldown():
    from plugins.phone_events.adapter import _GROUP_PARTICIPATION_PROMPT
    assert 'Invite by mentioning' in _GROUP_PARTICIPATION_PROMPT
    assert 'former name' in _GROUP_PARTICIPATION_PROMPT
    assert 'COOLDOWN' in _GROUP_PARTICIPATION_PROMPT


def test_tool_search_bridge_tools_are_validated_by_both_guards(monkeypatch):
    import json
    from plugins.phone_events.participation import (
        ConversationBatch, bind_conversation_turn, guard_conversation_tool,
    )
    from plugins.phone_use import _guard_phone_task_tools
    from plugins.phone_use import policy as policy_mod
    from plugins.phone_use.policy import PolicyDecision

    batch = ConversationBatch('A', (event('hello'),), (), False, {}, max_sends_per_turn=2)
    with bind_conversation_turn(batch):
        assert guard_conversation_tool('tool_search', {'queries': ['phone_use wechat reply']}) is None
        assert guard_conversation_tool('tool_describe', {'names': ['phone_use']}) is None
        # Authorized deferred phone_use reply passes (both dict and JSON string forms).
        reply_entry = {'name': 'phone_use', 'arguments': {'action': 'wechat_reply', 'chat': 'Group A', 'text': 'hi'}}
        assert guard_conversation_tool('tool_call', {'calls': [reply_entry]}) is None
        assert guard_conversation_tool('tool_call', {'calls': json.dumps([reply_entry])}) is None
        assert guard_conversation_tool('tool_call', reply_entry) is None  # legacy single shape
        # Send cap is enforced across entries inside one tool_call.
        assert guard_conversation_tool('tool_call', {'calls': [reply_entry, reply_entry]}) is None
        assert guard_conversation_tool('tool_call', {'calls': [reply_entry, reply_entry, reply_entry]})['action'] == 'block'
        # Unauthorized inner tools, wrong chat, uninvited web_search, nested bridge, or malformed payloads are blocked.
        for bad_args in (
            {},
            {'calls': []},
            {'calls': [{'name': 'terminal', 'arguments': {'command': 'id'}}]},
            {'calls': [{'name': 'phone_use', 'arguments': {'action': 'wechat_reply', 'chat': 'Group B', 'text': 'hi'}}]},
            {'calls': [{'name': 'web_search', 'arguments': {'query': 'x'}}]},
            {'calls': [{'name': 'tool_call', 'arguments': {'calls': [reply_entry]}}]},
            {'calls': 'not-json'},
            {'name': 'terminal', 'arguments': {'command': 'id'}},
            {'name': '', 'arguments': {}},
        ):
            assert guard_conversation_tool('tool_call', bad_args)['action'] == 'block'

    monkeypatch.setattr(policy_mod, 'get_event_policy', lambda: PolicyDecision(behavior='auto', instruction_source=True))
    import plugins.phone_use as phone_use_pkg
    monkeypatch.setattr(phone_use_pkg, 'get_event_policy', lambda: PolicyDecision(behavior='auto', instruction_source=True))
    assert _guard_phone_task_tools('tool_search', args={'queries': ['phone_use']}) is None
    assert _guard_phone_task_tools('tool_describe', args={'names': ['phone_use']}) is None
    assert _guard_phone_task_tools('tool_call', args={'calls': [
        {'name': 'phone_use', 'arguments': {'action': 'wechat_reply', 'chat': 'Group A', 'text': 'hi'}},
    ]}) is None
    assert _guard_phone_task_tools('tool_call', args={'calls': [
        {'name': 'terminal', 'arguments': {'command': 'id'}},
    ]})['action'] == 'block'
    assert _guard_phone_task_tools('tool_call', args={'calls': [
        {'name': 'tool_call', 'arguments': {'calls': []}},
    ]})['action'] == 'block'
    assert _guard_phone_task_tools('tool_call', args={'calls': []})['action'] == 'block'
    assert _guard_phone_task_tools('tool_call', args={
        'name': 'phone_use', 'arguments': '{"action": "capture"}'}) is None
    assert _guard_phone_task_tools('tool_call', args={
        'name': 'terminal', 'arguments': {'command': 'id'}})['action'] == 'block'


@pytest.mark.parametrize('limit', [0, -1, True, 2.5, '5'])
def test_turn_send_cap_requires_a_positive_integer(limit):
    with pytest.raises(ValueError, match='max_sends_per_turn'):
        ParticipationSettings.from_config({
            'enabled': True, 'mention_names': ['agent'], 'max_sends_per_turn': limit,
        })


def test_message_that_arrived_on_screen_gets_its_own_turn_through_the_gateway(monkeypatch):
    """The real dispatch, scheduler and policy; only the phone and model are fake."""
    import sys
    from types import SimpleNamespace
    from plugins.phone_events import adapter
    monkeypatch.setitem(sys.modules, 'gateway.session', SimpleNamespace(build_session_key=lambda *a, **kw: 'lane'))

    async def scenario():
        turns, finished = [], ['这条呢', '']

        class Telegram:
            config, _session_tasks = SimpleNamespace(extra={}), {}

            async def handle_message(self, message):
                async def turn():
                    turns.append(message.text)
                self._session_tasks['lane'] = asyncio.create_task(turn())

        telegram, loop = Telegram(), asyncio.get_running_loop()
        monkeypatch.setattr(adapter, '_preopen_batch_chat', lambda batch, decision: SimpleNamespace(
            finish=lambda: finished.pop(0)))
        owner = make_owner(monkeypatch, None, policy=authorized_policy(kind='private'))
        del owner._dispatch_participation_batch  # use the real one
        owner._private_settings = ParticipationSettings.from_config(
            {'enabled': True, 'quiet_seconds': .02, 'max_wait_seconds': .06}, conversation_type='private')
        owner._dispatch_to_gateway = lambda text, phone_event, decision: asyncio.run_coroutine_threadsafe(
            adapter._dispatch_with_event_policy(
                telegram, SimpleNamespace(channel_prompt=None, source=object(), text=text), decision,
                phone_event=phone_event), loop)
        first = event('会议改到几点了', chat='Alice')
        first.meta['conversation_type'] = 'private'
        owner._on_raw_event(first)
        await asyncio.sleep(.6)
        owner._private_participation.close()
        return turns

    turns = asyncio.run(scenario())
    assert len(turns) == 2
    assert '会议改到几点了' in turns[0] and 'Host notice' not in turns[0]
    # The first turn stayed silent, so its message is repeated as earlier context.
    assert '这条呢' in turns[1].split('New observations:')[1]
    assert '会议改到几点了' not in turns[1].split('New observations:')[1]
    assert 'arrived while you had it open' in turns[1]
