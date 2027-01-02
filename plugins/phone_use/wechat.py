"""Deterministic WeChat flows built on the phone backend."""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from difflib import SequenceMatcher
from typing import Callable, Optional

from .backend import ActionResult, CaptureResult, PhoneBackend, UIElement
from .host_ocr import recognize_text

logger = logging.getLogger(__name__)

WECHAT_PACKAGE = "com.tencent.mm"
_MESSAGE_INPUT_CLASS = "host.ocr.MessageInput"
_SEARCH_CONTROL_CLASS = "host.ocr.WeChatSearch"
_SEND_LABELS = frozenset({"发送", "send", "发送消息", "send message"})
_VOICE_INPUT_LABELS = frozenset({"hold to talk", "按住说话"})
_VOICE_TRANSCRIPTION_PREFIXES = ("tap to convert to text", "轻触转文字")
_MIN_TITLE_SIMILARITY = 0.80
_LONG_TITLE_OCR_SIMILARITY = 0.60
_SEARCH_RESULT_SECTIONS = frozenset({
    "top hits", "最佳匹配", "最常使用",
    "contacts", "联系人",
    "group chats", "群聊",
    "official accounts", "公众号",
    "mini programs", "小程序",
    "chat history", "chat histories", "聊天记录",
    "search results", "搜索结果",
})
# Group results list matching members under the group name; never a chat name.
_MEMBER_LINE = re.compile(r"^\s*(?:members|包含|群成员|成员)\s*[:：]", re.IGNORECASE)
_CHAT_RESULT_SECTIONS = frozenset({
    "top hits", "最佳匹配", "最常使用", "contacts", "联系人", "group chats", "群聊",
})
_TOP_HIT_LABELS = frozenset({"top hits", "最佳匹配", "最常使用"})
_CONTACT_LABELS = frozenset({"contacts", "通讯录"})
_CONVERSATION_TAB_LABELS = frozenset({"wechat", "微信", "chats", "聊天"})
_NEW_FRIENDS_LABELS = frozenset({"new friends", "新的朋友"})
_ACCEPT_LABELS = frozenset({"accept", "接受", "添加"})
_ADDED_LABELS = frozenset({"added", "accepted", "已添加", "已通过"})
_VIEW_REQUEST_LABELS = frozenset({"view", "查看"})
_CONFIRM_REQUEST_LABELS = frozenset({"confirm friend request", "通过朋友验证", "朋友验证"})
_DONE_LABELS = frozenset({"done", "完成"})
_SYMBOL_CHAT_HINT_TTL_SECONDS = 120.0
_symbol_chat_hint: Optional[tuple[str, str, float]] = None
_EMOJI_PLACEHOLDER = re.compile(r"\[(?:emoji|sticker|表情)\]", re.IGNORECASE)
def _has_emoji(value: str) -> bool:
    return any(unicodedata.category(c) == "So" for c in value)


def _matches_placeholder_title(observed: str, requested: str) -> bool:
    """An unknown emoji may match symbols, never missing text or another name."""
    parts = _EMOJI_PLACEHOLDER.split(_normalize_chat_title(requested))
    if len(parts) < 2 or not any(any(c.isalnum() for c in p) for p in parts):
        return False
    match = re.fullmatch("(.+?)".join(re.escape(p) for p in parts),
                         _normalize_chat_title(observed))
    if match is None:
        return False
    return all(_has_emoji(group) and all(
        unicodedata.category(c) in {"So", "Sk", "Mn", "Me"}
        or c == "\u200d" for c in group
    ) for group in match.groups())


def _label(element: UIElement) -> str:
    return (element.text or element.content_desc or "").strip()


def _title_ocr_matches(wanted: str, observed: str) -> bool:
    """Match a long title when OCR drops a middle fragment.

    WeChat's narrow title bar can preserve the beginning and end of a long
    title while omitting several middle glyphs. Keep the normal strict ratio
    for ordinary names; the relaxed path requires both distinctive anchors and
    only applies to long, non-emoji titles so it cannot turn a short prefix
    into a destination match.
    """
    if not wanted or not observed or len(wanted) < 16 or len(observed) < 9:
        return False
    if _has_emoji(wanted):
        return False
    prefix_len = min(5, len(wanted) // 3)
    suffix_len = min(4, len(wanted) // 4)
    if prefix_len < 4 or suffix_len < 3:
        return False
    prefix = wanted[:prefix_len]
    suffix = wanted[-suffix_len:]
    prefix_pos = observed.find(prefix)
    suffix_pos = observed.rfind(suffix)
    # A back arrow/member count may precede the OCR title, and a menu glyph
    # may trail it. Permit only a short amount of such chrome around the two
    # anchors; the title itself must still be in order.
    if (prefix_pos < 0 or suffix_pos < prefix_pos + prefix_len
            or prefix_pos > 6
            or len(observed) - (suffix_pos + suffix_len) > 2):
        return False
    core = observed[prefix_pos:suffix_pos + suffix_len]
    return SequenceMatcher(None, wanted, core).ratio() >= _LONG_TITLE_OCR_SIMILARITY


def _find_text(elements: list[UIElement], text: str) -> Optional[UIElement]:
    if _EMOJI_PLACEHOLDER.search(text):
        matches = [e for e in elements if _matches_placeholder_title(_label(e), text)]
        return matches[0] if len(matches) == 1 else None
    wanted = _normalize_chat_title(text)
    exact = [
        element for element in elements
        if _normalize_chat_title(_label(element)) == wanted
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None

    # Short names are too collision-prone for fuzzy matching. For longer chat
    # titles, accept OCR substitutions only when one candidate is clearly best.
    if len(wanted) < 5 or _has_emoji(wanted):
        return None
    matches = [
        (
            SequenceMatcher(
                None, wanted, _normalize_chat_title(_label(element)),
            ).ratio(),
            element,
        )
        for element in elements
        if _normalize_chat_title(_label(element))
    ]
    matches.sort(key=lambda match: match[0], reverse=True)
    if not matches or matches[0][0] < _MIN_TITLE_SIMILARITY:
        return None
    if len(matches) > 1 and matches[0][0] - matches[1][0] < 0.05:
        return None
    return matches[0][1]


def _search_section_name(value: str) -> str:
    """Recognize OCR-decorated WeChat search section labels."""
    label = re.sub(r"\s+", " ", _label_value(value).casefold()).strip()
    for section in sorted(_SEARCH_RESULT_SECTIONS, key=len, reverse=True):
        if label == section or label.endswith(" " + section):
            return section
    return ""


def _label_value(value: str) -> str:
    """Normalize a raw label for helpers that do not receive a UI element."""
    return str(value or "").strip()


def _normalize_search_result_title(value: str) -> str:
    """Remove host-OCR bullets and visual ellipses from a chat result."""
    label = _label_value(value)
    label = re.sub(r"^.*?[•·]\s*", "", label)
    label = re.sub(r"[.…]{2,}", "", label)
    return _normalize_chat_title(label)


def _find_chat_search_result(elements: list[UIElement], chat: str) -> Optional[UIElement]:
    """Match a chat row after removing result-row decoration and truncation."""
    wanted = _normalize_chat_title(chat)
    candidates = [
        (SequenceMatcher(None, wanted, _normalize_search_result_title(_label(e))).ratio(), e)
        for e in elements
        if _normalize_search_result_title(_label(e))
    ]
    candidates.sort(key=lambda item: item[0], reverse=True)
    if not candidates or candidates[0][0] < _MIN_TITLE_SIMILARITY:
        return None
    if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < 0.05:
        return None
    return candidates[0][1]


def _normalize_chat_title(value: str) -> str:
    """Normalize WeChat group counts and common OCR punctuation noise."""
    normalized = re.sub(r"\s+", "", value).casefold()
    normalized = normalized.translate(str.maketrans({"（": "(", "）": ")"}))
    # WeChat appends a volatile member count to group titles. Depending on
    # locale and OCR, this may be `(24)`, `(24人)`, `(24 members)`, have a
    # missing closing bracket, or carry stray glyphs after it. Remove that
    # metadata before applying the 80% title similarity threshold.
    normalized = re.sub(
        r"[\(\[【]\d{1,4}(?:(?:member|people)s?|人)?[\)\]】]?.*$",
        "",
        normalized,
    )
    return normalized


def _is_symbol_only_title(value: str) -> bool:
    normalized = _normalize_chat_title(value)
    return bool(normalized) and not any(char.isalnum() for char in normalized)


def _symbol_header_signature(capture: CaptureResult) -> str:
    title_limit = max(220, int(capture.height * 0.12))
    candidates = [
        element for element in capture.elements
        if element.bounds[1] < title_limit
        and int(capture.width * 0.18) <= element.center()[0] <= int(capture.width * 0.82)
        and _normalize_chat_title(_label(element))
    ]
    if not candidates:
        return ""
    centered = min(
        candidates,
        key=lambda element: abs(element.center()[0] - capture.width // 2),
    )
    return _normalize_chat_title(_label(centered))


def _remember_symbol_chat(chat: str, capture: CaptureResult) -> None:
    global _symbol_chat_hint
    if not _is_symbol_only_title(chat) or _find_input(capture.elements) is None:
        return
    signature = _symbol_header_signature(capture)
    if signature:
        _symbol_chat_hint = (
            _normalize_chat_title(chat), signature, time.monotonic(),
        )


def _clear_symbol_chat_hint(chat: str = "") -> None:
    global _symbol_chat_hint
    if (
        not chat
        or _symbol_chat_hint is None
        or _symbol_chat_hint[0] == _normalize_chat_title(chat)
    ):
        _symbol_chat_hint = None


def _matches_recent_symbol_chat(chat: str, capture: CaptureResult) -> bool:
    global _symbol_chat_hint
    if _symbol_chat_hint is None or not _is_symbol_only_title(chat):
        return False
    wanted, signature, observed_at = _symbol_chat_hint
    if time.monotonic() - observed_at > _SYMBOL_CHAT_HINT_TTL_SECONDS:
        _symbol_chat_hint = None
        return False
    if wanted != _normalize_chat_title(chat):
        return False
    observed = _symbol_header_signature(capture)
    return bool(observed) and observed == signature


def _find_chat_header(capture: CaptureResult, chat: str) -> Optional[UIElement]:
    """Find the conversation title, as opposed to a list row or message body."""
    if _EMOJI_PLACEHOLDER.search(chat):
        return None  # Resolve through search, never trust the current chat alone.
    wanted = _normalize_chat_title(chat)
    if not wanted:
        return None
    # The title bar ends near 8.5% of the height; the first message's sender
    # name sits just below it and must not count as the title.
    title_limit = int(capture.height * 0.085)
    candidates = [
        element for element in capture.elements
        if element.bounds[1] < title_limit
        and int(capture.width * 0.18) <= element.center()[0] <= int(capture.width * 0.82)
    ]
    for element in candidates:
        observed = _normalize_chat_title(_label(element))
        if observed == wanted or (
            len(wanted) >= 5
            and not _has_emoji(wanted)
            and SequenceMatcher(None, wanted, observed).ratio()
            >= _MIN_TITLE_SIMILARITY
        ) or _title_ocr_matches(wanted, observed):
            return element
    if _matches_recent_symbol_chat(chat, capture):
        return min(
            candidates,
            key=lambda element: abs(element.center()[0] - capture.width // 2),
            default=None,
        )
    return None


def _find_input(elements: list[UIElement]) -> Optional[UIElement]:
    return next(
        (element for element in elements if element.class_name == _MESSAGE_INPUT_CLASS),
        None,
    )


def _is_conversation_list(capture: CaptureResult) -> bool:
    title_limit = max(220, int(capture.height * 0.12))
    return any(
        element.bounds[1] < title_limit
        and _normalize_chat_title(_label(element)) in {"wechat", "微信"}
        for element in capture.elements
    ) and _find_input(capture.elements) is None


def _find_conversation_tab(capture: CaptureResult) -> Optional[UIElement]:
    """Find the bottom Chats/WeChat tab on any top-level WeChat page."""
    min_y = int(capture.height * 0.84)
    return next((
        element for element in capture.elements
        if element.bounds[1] >= min_y
        and element.center()[0] < capture.width * .25
        and _normalize_chat_title(_label(element)) in _CONVERSATION_TAB_LABELS
    ), None)


def _find_search_control(capture: CaptureResult) -> Optional[UIElement]:
    semantic = next(
        (
            element for element in capture.elements
            if element.class_name == _SEARCH_CONTROL_CLASS
        ),
        None,
    )
    if semantic is not None:
        return semantic
    title_limit = max(220, int(capture.height * 0.12))
    return next(
        (
            element for element in capture.elements
            if element.bounds[1] < title_limit
            and element.center()[0] > int(capture.width * 0.72)
            and _label(element).strip().casefold() in {"q", "search", "搜索"}
        ),
        None,
    )


def _is_search_page(capture: CaptureResult) -> bool:
    labels = " ".join(_label(element).casefold() for element in capture.elements)
    title_limit = max(220, int(capture.height * 0.12))
    has_result_section = any(
        element.bounds[1] >= title_limit
        and element.bounds[1] < int(capture.height * 0.7)
        # Headings start at the screen edge. Text inside a message is indented
        # past the avatar: a forwarded chat card is also labelled "Chat History".
        and element.bounds[0] < capture.width * 0.15
        and _label(element).casefold() in _SEARCH_RESULT_SECTIONS
        for element in capture.elements
    )
    return has_result_section or (
        "search local or internet results" in labels
        or "搜索本地或互联网结果" in labels
    )


# How long WeChat gets to react to a Send tap before the host concludes the tap
# was dropped. A wall-clock floor, not a capture count: once captures got fast,
# a count-based wait shrank and a slow-but-real send could be tapped twice.
_SEND_REACTION_SECONDS = 3.0


def _settle_capture(
    backend: PhoneBackend,
    capture: CaptureResult,
    predicate: Callable[[CaptureResult], bool],
    attempts: int = 2,
    until: float = 0.0,
) -> CaptureResult:
    """Re-capture until *predicate* holds, for *attempts* captures and, if
    given, at least until the ``time.monotonic()`` deadline *until*."""
    current = capture
    tries = 0
    while not predicate(current) and (tries < attempts or time.monotonic() < until):
        if tries >= attempts:
            time.sleep(0.25)
        try:
            current = backend.capture(mode="hierarchy")
        except Exception as exc:
            logger.warning("WeChat settle capture failed: %s", exc)
            break
        tries += 1
    return current


# Longest a chat-list or search-result tap may take to open the chat.
_LIST_TAP_REACTION_SECONDS = 5.0


def _retap_if_still_on_list(
    backend: PhoneBackend,
    capture: CaptureResult,
    target: UIElement,
    done: Callable[[CaptureResult], bool],
) -> CaptureResult:
    """Repeat a list tap once if WeChat dropped it.

    A list that stays on screen briefly is not proof: a cold-started WeChat
    takes up to ~4 s to open a chat after a row tap (measured 2.8-4.0 s on
    the emulator), and tapping again then lands inside the opening chat.
    Wait on the wall clock before concluding the tap was dropped, and wait for
    *done* itself: leaving the list is not enough, because the chat then
    slides in over it for a few frames that are neither list nor chat.
    """
    capture = _settle_capture(
        backend, capture, done,
        attempts=0, until=time.monotonic() + _LIST_TAP_REACTION_SECONDS,
    )
    if done(capture) or not _is_conversation_list(capture):
        return capture
    x, y = target.center()
    logger.warning("WeChat ignored a list tap; retrying at (%d, %d)", x, y)
    retry = _run_and_capture(backend, "tap", lambda: backend.tap(x=x, y=y))
    if not retry.ok or retry.capture is None:
        return capture
    return _settle_capture(backend, retry.capture, done,
                           attempts=0, until=time.monotonic() + _LIST_TAP_REACTION_SECONDS)


def _return_to_conversation_list(
    backend: PhoneBackend,
    capture: CaptureResult,
    *,
    max_steps: int = 4,
) -> ActionResult:
    """Normalize arbitrary WeChat state to the conversation list."""
    current = capture
    for _ in range(max_steps):
        if _is_conversation_list(current):
            return ActionResult(
                ok=True, action="wechat_open_chat", capture=current,
                message="WeChat conversation list is ready",
            )

        # Contacts, Discover/Moments, and Me expose the stable bottom tab.
        # Prefer it over Back because Back can leave WeChat or merely dismiss
        # a keyboard without changing pages.
        conversation_tab = _find_conversation_tab(current)
        if current.current_package and current.current_package != WECHAT_PACKAGE:
            # A repeated Back can exit WeChat; Back never returns from there.
            moved = _run_and_capture(
                backend, "launch_app", lambda: backend.launch_app(WECHAT_PACKAGE),
            )
        elif conversation_tab is not None:
            moved = _run_and_capture(
                backend, "tap",
                lambda target=conversation_tab: backend.tap(element=target.index),
            )
        elif (current.current_activity.casefold().endswith("launcherui")
              # WeChat 8 hosts chats in LauncherUI too; there this spot is
              # the composer's voice button, so leave a chat with Back.
              and _find_input(current.elements) is None):
            moved = _run_and_capture(
                backend, "tap",
                lambda: backend.tap(
                    x=int(current.width * 0.125),
                    y=int(current.height * 0.95),
                ),
            )
        else:
            moved = _run_and_capture(
                backend, "keyevent", lambda: backend.keyevent("BACK"),
            )
        if not moved.ok or moved.capture is None:
            return ActionResult(
                ok=False, action="wechat_open_chat",
                message=moved.message or "could not return to WeChat conversation list",
                capture=moved.capture or current,
            )
        current = moved.capture

    if _is_conversation_list(current):
        return ActionResult(
            ok=True, action="wechat_open_chat", capture=current,
            message="WeChat conversation list is ready",
        )
    return ActionResult(
        ok=False, action="wechat_open_chat",
        message="could not reach the WeChat conversation list after recovery",
        capture=current,
    )


def _chat_is_open(capture: CaptureResult, chat: str) -> bool:
    return (
        # Only WeChat's own page counts: another app (say, opened from a
        # notification that copies the chat's name) must never receive a reply.
        capture.current_package in ("", WECHAT_PACKAGE)
        # Search screens (FTSMainUI, web search MMFTSSOSHomeWebViewUI) have a
        # composer-like search box that echoes the chat title.
        and "fts" not in capture.current_activity.rsplit(".", 1)[-1].casefold()
        and not _is_search_page(capture)
        and _find_conversation_tab(capture) is None
        and _find_chat_header(capture, chat) is not None
        and _find_input(capture.elements) is not None
    )


def _conversation_rows(capture: CaptureResult) -> list[UIElement]:
    """Exclude header and navigation without dropping the first chat row."""
    return [e for e in capture.elements
            if e.bounds[1] >= max(200, int(capture.height * .085))
            and e.bounds[3] < int(capture.height * .9)
            and e.class_name not in {_MESSAGE_INPUT_CLASS, _SEARCH_CONTROL_CLASS}]


def _find_label(
    capture: CaptureResult,
    labels: frozenset[str],
    *,
    min_y: int = 0,
) -> Optional[UIElement]:
    return next((
        element for element in capture.elements
        if element.bounds[1] >= min_y and _label(element).casefold() in labels
    ), None)


def _find_row_action(
    capture: CaptureResult,
    row: UIElement,
    labels: frozenset[str],
) -> Optional[UIElement]:
    row_y = row.center()[1]
    candidates = [
        element for element in capture.elements
        if _label(element).casefold() in labels
        and element.enabled
        and element.center()[0] >= capture.width * 0.7
        and row.bounds[1] - capture.height * 0.015
        <= element.center()[1] <= row.bounds[3] + capture.height * 0.015
    ]
    return min(
        candidates,
        key=lambda element: abs(element.center()[1] - row_y),
        default=None,
    )


def _friend_request_row(capture: CaptureResult, requester: str) -> Optional[UIElement]:
    # Approval applies to one exact person, not the fuzzy chat-search match.
    # Preserve punctuation and reject duplicate names instead of choosing first.
    def normalize(value: str) -> str:
        return re.sub(r"\s+", "", value).casefold()
    matches = [e for e in capture.elements
               if normalize(_label(e)) == normalize(requester)
               and capture.height * 0.12 < e.center()[1] < capture.height * 0.9
               and e.center()[0] < capture.width * 0.7]
    return matches[0] if len(matches) == 1 else None


def _friend_page(capture: CaptureResult, labels: frozenset[str]) -> bool:
    return capture.current_package == WECHAT_PACKAGE and any(
        _label(e).casefold() in labels and e.bounds[3] < capture.height * 0.1
        and capture.width * 0.2 <= e.center()[0] <= capture.width * 0.8
        for e in capture.elements
    )


def _new_friends_entry(capture: CaptureResult) -> Optional[UIElement]:
    entry = _find_label(capture, _NEW_FRIENDS_LABELS)
    if entry is not None:
        return entry
    if not _friend_page(capture, _CONTACT_LABELS):
        return None
    recommended = _find_label(capture, frozenset({"recommended", "推荐"}))
    groups = _find_label(capture, frozenset({"group chats", "群聊"}))
    if recommended is None or groups is None:
        return None
    # WeChat replaces the New Friends label with the latest request preview.
    # Only this bounded section is a navigation entry, never an ordinary contact.
    candidates = [e for e in capture.elements
                  if e.enabled and _label(e)
                  and recommended.bounds[3] < e.bounds[1] < groups.bounds[1]
                  and capture.width * 0.12 < e.bounds[0] < capture.width * 0.5]
    return min(candidates, key=lambda e: e.bounds[1], default=None)


def _friend_added(capture: CaptureResult, requester: str) -> bool:
    row = _friend_request_row(capture, requester)
    return (_friend_page(capture, _NEW_FRIENDS_LABELS)
            and row is not None
            and _find_row_action(capture, row, _ADDED_LABELS) is not None)


def _find_top_hit(capture: CaptureResult) -> Optional[UIElement]:
    """Find the first exact-search hit when OCR cannot read its symbol title."""
    header = next((
        element for element in capture.elements
        if _label(element).casefold() in _TOP_HIT_LABELS
    ), None)
    if header is None:
        return None

    next_section_y = min((
        element.bounds[1] for element in capture.elements
        if element.bounds[1] > header.bounds[3]
        and _label(element).casefold() in _SEARCH_RESULT_SECTIONS
    ), default=int(capture.height * 0.7))
    candidates = [
        element for element in capture.elements
        if element.bounds[1] > header.bounds[3]
        and element.bounds[3] < next_section_y
        and _label(element).casefold() not in _SEARCH_RESULT_SECTIONS
    ]
    return min(candidates, key=lambda element: element.bounds[1], default=None)


def _search_keywords(chat: str) -> list[str]:
    """Words of a chat name to search when WeChat finds nothing for all of it.

    Names often come from OCR'd notifications ("Al" for "AI"), so the whole
    string can miss while one of its words still finds the chat.
    """
    words: list[str] = []
    for word in re.split(r"\W+", chat):
        long_enough = len(word) >= (3 if word.isascii() else 2)
        if long_enough and word != chat.strip() and word not in words:
            words.append(word)
    return words[:2]


def _search_for_chat(
    backend: PhoneBackend,
    capture: CaptureResult,
    chat: str,
) -> ActionResult:
    placeholder = bool(_EMOJI_PLACEHOLDER.search(chat))
    query = chat
    if placeholder:
        # Keep a contiguous text fragment; joining both sides of an emoji can
        # produce a query which is not present in WeChat's name index.
        anchors = [part.strip() for part in _EMOJI_PLACEHOLDER.split(chat)
                   if any(c.isalnum() for c in part)]
        if not anchors:
            return ActionResult(ok=False, action="wechat_open_chat",
                                message="Emoji placeholder has no searchable name text; provide the original name or a unique WeChat remark")
        query = max(anchors, key=len)
    resolved_chat = chat
    search_control = _find_search_control(capture)
    if search_control is None:
        return ActionResult(
            ok=False,
            action="wechat_open_chat",
            message=f"chat {chat!r} is not visible and WeChat search was not found",
            capture=capture,
        )

    opened_search = _run_and_capture(
        backend, "tap", lambda: backend.tap(element=search_control.index),
    )
    if not opened_search.ok or opened_search.capture is None:
        return ActionResult(
            ok=False, action="wechat_open_chat",
            message=opened_search.message or "could not open WeChat search",
            capture=opened_search.capture,
        )
    search_page = _settle_capture(
        backend, opened_search.capture, _is_search_page,
    )
    search_page = _retap_if_still_on_list(
        backend, search_page, search_control, _is_search_page,
    )
    if not _is_search_page(search_page):
        return ActionResult(
            ok=False, action="wechat_open_chat",
            message="WeChat search page did not become ready", capture=search_page,
        )

    def chat_results(value: CaptureResult) -> tuple[list[UIElement], bool]:
        sections = sorted((e for e in value.elements
                           if _search_section_name(_label(e))),
                          key=lambda e: e.bounds[1])

        def is_chat_result(element: UIElement) -> bool:
            if _search_section_name(_label(element)):
                return False
            preceding = [e for e in sections if e.bounds[1] <= element.bounds[1]]
            # Some hierarchy/OCR frames omit all section labels. Preserve that
            # path; when sections exist, never treat history snippets as names.
            return not sections or bool(
                preceding and _search_section_name(_label(preceding[-1])) in _CHAT_RESULT_SECTIONS
            )

        return [
            element for element in value.elements
            if element.bounds[1] >= max(220, int(value.height * 0.12))
            # The query keyboard can echo the exact chat name as a suggestion.
            and element.bounds[3] < int(value.height * .58)
            and not _MEMBER_LINE.match(_label(element))
            and is_chat_result(element)
        ], bool(sections)

    def find_result(value: CaptureResult) -> Optional[UIElement]:
        # Always match the full requested name, even after a keyword search.
        result_elements = chat_results(value)[0]
        matched = _find_chat_search_result(result_elements, chat)
        if matched is None:
            matched = _find_text(result_elements, chat)
        if matched is not None:
            return matched
        if _is_symbol_only_title(chat):
            return _find_top_hit(value)
        return None

    def desired_chat_is_open(value: CaptureResult) -> bool:
        if _chat_is_open(value, resolved_chat):
            return True
        # Exact search is still trustworthy for a pure-symbol title even when
        # Vision renders the glyph as a letter on both the result and header.
        return (
            _is_symbol_only_title(chat)
            and not _is_search_page(value)
            and _find_input(value.elements) is not None
        )

    queries = [query]
    if not placeholder and not _is_symbol_only_title(chat):
        queries += _search_keywords(chat)
    shown: list[str] = []
    target = None
    for attempt in queries:
        typed = _run_and_capture(
            backend, "set_text", lambda attempt=attempt: backend.set_text(attempt),
        )
        if not typed.ok or typed.capture is None:
            return ActionResult(
                ok=False, action="wechat_open_chat",
                message=typed.message or "could not enter the WeChat search query",
                capture=typed.capture,
            )
        results = _settle_capture(
            backend, typed.capture, lambda value: find_result(value) is not None,
        )
        target = find_result(results)
        if target is not None:
            break
        elements, has_sections = chat_results(results)
        if has_sections:
            for element in elements:
                name = re.sub(r"\s*[（(]\d+[)）]\s*$", "", _label(element).strip())
                if name and name not in shown:
                    shown.append(name)
    if target is None:
        message = f"WeChat search found no unambiguous chat {chat!r}"
        if shown:
            # Let the agent retry with an exact name instead of guessing one.
            message += f"; WeChat showed: {shown[:5]}"
        return ActionResult(
            ok=False, action="wechat_open_chat", message=message, capture=results,
        )

    if placeholder:
        resolved_chat = _label(target)

    selected = _run_and_capture(
        backend, "tap", lambda: backend.tap(element=target.index),
    )
    if not selected.ok or selected.capture is None:
        return ActionResult(
            ok=False, action="wechat_open_chat",
            message=selected.message or f"could not open search result {chat!r}",
            capture=selected.capture,
        )
    selected_capture = selected.capture
    if not desired_chat_is_open(selected_capture) and _is_search_page(selected_capture):
        # OCR can make the query field look like a chat header and can add a
        # synthetic input region to result pages. If the first tap was a no-op,
        # locate the row again from the fresh capture and retry it once.
        retry_target = find_result(selected_capture)
        if retry_target is not None:
            retried = _run_and_capture(
                backend, "tap", lambda: backend.tap(element=retry_target.index),
            )
            if not retried.ok or retried.capture is None:
                return ActionResult(
                    ok=False, action="wechat_open_chat",
                    message=retried.message or f"could not retry search result {chat!r}",
                    capture=retried.capture,
                )
            selected_capture = retried.capture
    selected_capture = _settle_capture(
        backend, selected_capture, desired_chat_is_open,
    )
    if not desired_chat_is_open(selected_capture):
        return ActionResult(
            ok=False, action="wechat_open_chat",
            message=f"search result did not open the requested WeChat chat {chat!r}",
            capture=selected_capture,
        )
    _remember_symbol_chat(chat, selected_capture)
    return ActionResult(
        ok=True, action="wechat_open_chat",
        message=f"opened WeChat chat {chat!r} via search",
        capture=selected_capture,
        meta={"resolved_chat": resolved_chat} if placeholder else {},
    )


def _labelled_send(capture: CaptureResult) -> Optional[UIElement]:
    return next(
        (element for element in capture.elements if _label(element).casefold() in _SEND_LABELS),
        None,
    )


def _find_send(capture: CaptureResult) -> Optional[UIElement]:
    elements = capture.elements
    labelled = _labelled_send(capture)
    if labelled is not None:
        return labelled

    # Host OCR can garble the short label while still returning its text box.
    # The send button sits at the right edge immediately above the keyboard.
    # Use screen-relative bounds so this fallback works across resolutions.
    candidates = [
        element for element in elements
        if element.clickable
        and element.bounds[0] >= int(capture.width * 0.72)
        and int(capture.height * 0.45) <= element.bounds[1]
        < int(capture.height * 0.67)
        and element.bounds[2] <= capture.width
    ]
    return min(candidates, key=lambda element: element.bounds[1], default=None)


def _reply_key(text: str) -> str:
    # OCR cannot read emoji and garbles punctuation/accents (～ vs ~, é vs e).
    # Compare letters and digits only, or most such replies read as uncertain.
    decomposed = unicodedata.normalize("NFKD", text)
    return re.sub(r"[\W_]+", "", decomposed).casefold()


def _mostly_contains(observed: str, wanted: str) -> bool:
    """Find ``wanted`` in one place of ``observed`` despite a few OCR misreads."""
    if wanted in observed:
        return True
    if len(wanted) < 8:
        return False  # One wrong glyph is too large a share of a short reply.
    blocks = [block for block in SequenceMatcher(
        None, wanted, observed, autojunk=False).get_matching_blocks() if block.size >= 2]
    if not blocks:
        return False
    span = blocks[-1].b + blocks[-1].size - blocks[0].b
    return (sum(block.size for block in blocks) >= len(wanted) * 0.85
            and span <= len(wanted) * 1.25)


def _reply_delivered(capture: CaptureResult, text: str, *, tolerant: bool = False) -> bool:
    """The reply shows as a message and the composer no longer holds it.

    WeChat shows the Send button only while the composer has text, and the
    composer's position moves with the keyboard, so a draft can read as a
    visible reply. A labelled Send button means the draft is still unsent.
    """
    return _labelled_send(capture) is None and _contains_reply(capture, text, tolerant=tolerant)


def _contains_reply(capture: CaptureResult, text: str, *, tolerant: bool = False) -> bool:
    """Check that the sent reply is visible in the post-send chat capture.

    ``tolerant`` accepts a few misread characters, and the end of a reply too
    long to fit above the keyboard.
    """
    elements = capture.elements
    wanted = _reply_key(text)
    if not wanted:
        return False

    input_bounds = [
        element.bounds for element in elements
        if element.class_name == _MESSAGE_INPUT_CLASS
    ]

    def overlaps_input(element: UIElement) -> bool:
        left, top, right, bottom = element.bounds
        return any(
            left < input_right
            and right > input_left
            and top < input_bottom
            and bottom > input_top
            for input_left, input_top, input_right, input_bottom in input_bounds
        )

    candidates = []
    for element in elements:
        observed = _reply_key(_label(element))
        if (
            not observed
            or element.class_name == _MESSAGE_INPUT_CLASS
            or element.bounds[1] >= int(capture.height * 0.92)
            or overlaps_input(element)
            or observed in _SEND_LABELS
        ):
            continue
        if wanted in observed:
            return True
        candidates.append((element, observed))

    # Host OCR returns a wrapped outgoing bubble as one element per visual
    # line. Reassemble only adjacent, horizontally overlapping lines so text
    # from unrelated messages cannot satisfy the delivery check.
    candidates.sort(key=lambda item: (item[0].bounds[1], item[0].bounds[0]))
    groups: list[list[tuple[UIElement, str]]] = []
    for candidate in candidates:
        element = candidate[0]
        if not groups:
            groups.append([candidate])
            continue
        previous = groups[-1][-1][0]
        previous_height = max(1, previous.bounds[3] - previous.bounds[1])
        current_height = max(1, element.bounds[3] - element.bounds[1])
        vertical_gap = element.bounds[1] - previous.bounds[3]
        overlap = min(previous.bounds[2], element.bounds[2]) - max(
            previous.bounds[0], element.bounds[0],
        )
        same_block = (
            -min(previous_height, current_height) <= vertical_gap
            <= max(40, previous_height, current_height)
            and overlap >= min(
                previous.bounds[2] - previous.bounds[0],
                element.bounds[2] - element.bounds[0],
            ) * 0.4
        )
        if same_block:
            groups[-1].append(candidate)
        else:
            groups.append([candidate])

    blocks = ["".join(observed for _, observed in group) for group in groups]
    if any(wanted in block for block in blocks):
        return True
    return tolerant and any(
        _mostly_contains(block, wanted)
        or (len(wanted) >= 120 and _mostly_contains(block, wanted[-60:]))
        for block in blocks
    )


def _find_voice_input_control(capture: CaptureResult) -> Optional[UIElement]:
    """Find the center control when WeChat is not in keyboard input mode."""
    bottom_threshold = int(capture.height * 0.75)
    for element in capture.elements:
        label = _label(element).casefold()
        if element.bounds[1] < bottom_threshold:
            continue
        if label in _VOICE_INPUT_LABELS or label.startswith(
            _VOICE_TRANSCRIPTION_PREFIXES
        ):
            return element
    return None


def _run_and_capture(
    backend: PhoneBackend,
    action: str,
    operation: Callable[[], ActionResult],
) -> ActionResult:
    """Run one state change and observe its resulting screen even on failure."""
    try:
        result = operation()
    except Exception as exc:
        result = ActionResult(ok=False, action=action, message=str(exc))
    try:
        result.capture = backend.capture(mode="hierarchy")
    except Exception as exc:
        logger.warning("WeChat follow-up OCR failed after %s: %s", action, exc)
        if result.ok:
            result.ok = False
            result.message = f"{action} succeeded but follow-up OCR failed: {exc}"
    return result


def _prepare_text_input(
    backend: PhoneBackend,
    capture: CaptureResult,
) -> ActionResult:
    """Focus WeChat's text field, switching out of either voice mode first."""
    current = capture
    for _ in range(3):
        voice_control = _find_voice_input_control(current)
        if voice_control is None:
            break
        label = _label(voice_control).casefold()
        if label.startswith(_VOICE_TRANSCRIPTION_PREFIXES):
            target_x, target_y = voice_control.center()
        else:
            target_x = int(current.width * 0.052)
            target_y = voice_control.center()[1]
        switched = _run_and_capture(
            backend,
            "tap",
            lambda x=target_x, y=target_y: backend.tap(x=x, y=y),
        )
        if not switched.ok or switched.capture is None:
            return switched
        current = switched.capture

    if _find_voice_input_control(current) is not None:
        return ActionResult(
            ok=False,
            action="tap",
            message="could not switch WeChat from voice input to text input",
            capture=current,
        )

    message_input = _find_input(current.elements)
    if message_input is None:
        return ActionResult(
            ok=False,
            action="tap",
            message="WeChat message input was not found",
            capture=current,
        )

    if current is not capture:
        return ActionResult(ok=True, action="tap", capture=current)

    try:
        focused = backend.tap(element=message_input.index)
    except Exception as exc:
        return ActionResult(
            ok=False, action="tap", message=str(exc), capture=current,
        )
    focused.capture = current
    return focused


# A cold start shows the launcher for ~1.3 s and WeChat's splash for ~2 s before
# any UI (measured 3.4 s on the 2 GB emulator, whose low-memory killer stops
# WeChat in the background). Deciding on those frames starts needless recovery.
_WECHAT_DRAW_SECONDS = 8.0


def _has_title_bar(capture: CaptureResult) -> bool:
    top, bottom = int(capture.height * 0.03), int(capture.height * 0.085)
    return any(
        top <= element.bounds[1] < bottom
        and int(capture.width * 0.25) <= element.center()[0] <= int(capture.width * 0.75)
        and _label(element).strip()
        for element in capture.elements
    )


def _wechat_ui_drawn(capture: CaptureResult, chat: str = "") -> bool:
    """WeChat's own UI is on screen, not the launcher or splash still showing.

    The target's chat-list row also counts: neither of those shows it there.
    """
    if capture.current_package and capture.current_package != WECHAT_PACKAGE:
        return False
    if chat and _find_chat_header(capture, chat) is not None and _find_input(capture.elements) is None:
        return False  # the target chat's title bar is painted, its body not yet
    # Only what WeChat itself draws: the composer region is inferred from the
    # layout (host_ocr), so it is not evidence that WeChat's UI is on screen.
    return (_is_conversation_list(capture) or _is_search_page(capture)
            or _find_conversation_tab(capture) is not None or _has_title_bar(capture)
            or bool(chat and _find_text(_conversation_rows(capture), chat) is not None))


def _wait_until_wechat_drawn(backend: PhoneBackend, capture: CaptureResult,
                             chat: str = "") -> CaptureResult:
    deadline = time.monotonic() + _WECHAT_DRAW_SECONDS
    while not _wechat_ui_drawn(capture, chat) and time.monotonic() < deadline:
        time.sleep(0.25)
        try:
            capture = backend.capture(mode="hierarchy")
        except Exception as exc:
            logger.warning("WeChat draw wait capture failed: %s", exc)
            break
    return capture


# Android's heads-up banner: "<chat> • now" on its first line, near the top.
_BANNER_SUFFIX = re.compile(r"\s*[•·・]\s*(?:now|\d+\s*m(?:in)?|刚刚|\d+\s*分钟前)?\s*$", re.IGNORECASE)


def _notification_banner(capture: CaptureResult, chat: str) -> Optional[UIElement]:
    """The heads-up banner's title line for *chat*, if one is on screen.

    Only over another app: WeChat in front shows its own in-app banner.
    """
    if not capture.elements or capture.current_package == WECHAT_PACKAGE:
        return None
    top, bottom = int(capture.height * 0.04), int(capture.height * 0.11)
    titles = []
    for element in capture.elements:
        label = _label(element)
        if not (top <= element.bounds[1] < bottom and _BANNER_SUFFIX.search(label)):
            continue
        title = _BANNER_SUFFIX.sub("", label).strip()
        if title and not title.endswith(("…", "...")):  # never match a truncated name
            titles.append(UIElement(index=element.index, class_name=element.class_name,
                                    text=title, bounds=element.bounds, clickable=True))
    return _find_text(titles, chat)


def _open_from_notification_banner(backend: PhoneBackend, chat: str) -> Optional[CaptureResult]:
    """Tap the target's heads-up banner; WeChat then opens that chat itself.

    Returns the open chat, or None to fall back to navigating (no banner,
    an unreadable screen, or a tap that did not open the verified chat).
    """
    try:
        screen = backend.capture(mode="screenshot")
        if not screen.png_b64 or screen.current_package == WECHAT_PACKAGE:
            return None
        screen.elements = recognize_text(screen.png_b64)
    except Exception as exc:
        logger.warning("WeChat banner check failed: %s", exc)
        return None
    banner = _notification_banner(screen, chat)
    if banner is None:
        return None
    x, y = banner.center()
    tapped = _run_and_capture(backend, "tap", lambda: backend.tap(x=x, y=y))
    if tapped.capture is None:
        return None
    # Any app can post a notification with the chat's name: accept the result
    # only when the tap verifiably landed in WeChat itself.
    def in_wechat_chat(value: CaptureResult) -> bool:
        return value.current_package == WECHAT_PACKAGE and _chat_is_open(value, chat)

    opened = _settle_capture(backend, tapped.capture, in_wechat_chat,
                             attempts=0, until=time.monotonic() + _LIST_TAP_REACTION_SECONDS)
    if in_wechat_chat(opened):
        logger.info("WeChat opened %r from its notification banner", chat)
        return opened
    logger.info("WeChat banner tap did not open %r; navigating instead", chat)
    return None


def _is_other_chat(capture: CaptureResult, chat: str) -> bool:
    """A conversation page, but not *chat*'s: Back from it lands on the list."""
    return (
        capture.current_package in ("", WECHAT_PACKAGE)
        and _find_input(capture.elements) is not None
        and _has_title_bar(capture)
        and _find_chat_header(capture, chat) is None
        and _find_conversation_tab(capture) is None
        and not _is_search_page(capture)
        and "fts" not in capture.current_activity.rsplit(".", 1)[-1].casefold()
    )


def open_visible_chat(backend: PhoneBackend, chat: str) -> ActionResult:
    """Open *chat* only when it is already open or a row on the chat list.

    For speculative navigation: no Back, swipe or search recovery, so an
    unexpected screen ends the attempt instead of a run of recovery gestures.
    Callers that must reach the chat use :func:`open_chat`.
    """
    chat = chat.strip()

    def failed(message: str, capture: Optional[CaptureResult] = None) -> ActionResult:
        return ActionResult(ok=False, action="wechat_open_chat", message=message, capture=capture)

    def opened(capture: CaptureResult) -> ActionResult:
        return ActionResult(ok=True, action="wechat_open_chat",
                            message=f"opened WeChat chat {chat!r}", capture=capture)

    if not chat or _EMOJI_PLACEHOLDER.search(chat):
        return failed("chat is not a plain visible title")
    # Like a person would: tap the notification and WeChat jumps to the chat.
    from_banner = _open_from_notification_banner(backend, chat)
    if from_banner is not None:
        return opened(from_banner)
    launch = _run_and_capture(backend, "launch_app", lambda: backend.launch_app(WECHAT_PACKAGE))
    capture = launch.capture
    if not launch.ok or capture is None:
        return failed(launch.message or "could not launch WeChat", capture)
    # Android reports WeChat while the launcher or splash is still on screen.
    capture = _wait_until_wechat_drawn(backend, capture, chat)
    if _chat_is_open(capture, chat):
        return opened(capture)
    if not _is_conversation_list(capture):
        # WeChat resumes where it was left, usually the chat of the previous
        # reply. Leave a verified chat with Back; a second Back only if the
        # first merely closed the keyboard. Anything else ends the attempt.
        for _ in range(2):
            if not _is_other_chat(capture, chat):
                break
            back = _run_and_capture(backend, "keyevent", lambda: backend.keyevent("BACK"))
            if back.capture is None:
                return failed(back.message or "Back failed")
            capture = _wait_until_wechat_drawn(backend, back.capture, chat)
            if _is_conversation_list(capture):
                break
    if not _is_conversation_list(capture):
        return failed("WeChat is not on the chat list", capture)
    target = _find_text(_conversation_rows(capture), chat)
    if target is None:
        return failed("chat is not a visible chat-list row", capture)
    tapped = _run_and_capture(backend, "tap", lambda: backend.tap(element=target.index))
    if tapped.capture is None:
        return failed(tapped.message or "chat-list tap failed")
    def done(value: CaptureResult) -> bool:
        return _chat_is_open(value, chat)

    settled = _settle_capture(backend, tapped.capture, done)  # the chat may still be sliding in
    # WeChat often ignores the first list tap after a resume; repeat it once,
    # only while the same list is still on screen.
    settled = _retap_if_still_on_list(backend, settled, target, done)
    if done(settled):
        return opened(settled)
    return failed("tapping the chat-list row did not open the chat", settled)


def open_chat(backend: PhoneBackend, chat: str) -> ActionResult:
    """Launch WeChat and open one visible conversation using host OCR."""
    chat = chat.strip()
    if not chat:
        return ActionResult(ok=False, action="wechat_open_chat", message="chat is required")

    launch = _run_and_capture(
        backend,
        "launch_app",
        lambda: backend.launch_app(WECHAT_PACKAGE),
    )
    if not launch.ok or launch.capture is None:
        return ActionResult(
            ok=False,
            action="wechat_open_chat",
            message=launch.message or "could not launch WeChat",
            capture=launch.capture,
        )

    # Never run recovery gestures against a launcher or splash frame: Android
    # reports WeChat in front well before a cold start has drawn any UI.
    capture = _wait_until_wechat_drawn(backend, launch.capture, chat)
    if capture.current_package and capture.current_package != WECHAT_PACKAGE:
        return ActionResult(
            ok=False, action="wechat_open_chat",
            message="WeChat did not become the foreground app after launch",
            capture=capture,
        )

    if _EMOJI_PLACEHOLDER.search(chat):
        # Search all returned candidates even when one matching list row or
        # current conversation is visible: the lost emoji is not an identity.
        if not _is_conversation_list(capture):
            recovered = _return_to_conversation_list(backend, capture)
            if not recovered.ok or recovered.capture is None:
                return recovered
            capture = recovered.capture
        return _search_for_chat(backend, capture, chat)

    input_element = _find_input(capture.elements)
    if _chat_is_open(capture, chat):
        return ActionResult(
            ok=True,
            action="wechat_open_chat",
            message=f"opened WeChat chat {chat!r}",
            capture=capture,
        )

    # WeChat often exposes a partially rendered chat frame while LauncherUI
    # resumes. Never navigate away from a chat based on that transient title.
    if input_element is not None:
        try:
            settled = backend.capture(mode="hierarchy")
        except Exception as exc:
            logger.warning("WeChat settle capture failed: %s", exc)
        else:
            capture = settled
            input_element = _find_input(capture.elements)
            if _chat_is_open(capture, chat):
                return ActionResult(
                    ok=True,
                    action="wechat_open_chat",
                    message=f"opened WeChat chat {chat!r}",
                    capture=capture,
                )

    list_elements = _conversation_rows(capture)
    target = _find_text(list_elements, chat)
    page_needs_recovery = (
        _is_search_page(capture)
        or _find_input(capture.elements) is not None
        or _find_conversation_tab(capture) is not None
    )
    if not _is_conversation_list(capture) and (page_needs_recovery or target is None):
        recovered = _return_to_conversation_list(backend, capture)
        if not recovered.ok or recovered.capture is None:
            return recovered
        capture = recovered.capture

    # Only use a fresh list-row match. A message body or notification preview
    # with the same text must never be treated as a conversation target.
    list_elements = _conversation_rows(capture)
    target = _find_text(list_elements, chat)
    if target is None:
        return _search_for_chat(backend, capture, chat)

    opened = _run_and_capture(
        backend,
        "tap",
        lambda: backend.tap(element=target.index),
    )
    if not opened.ok or opened.capture is None:
        return ActionResult(
            ok=False,
            action="wechat_open_chat",
            message=opened.message or f"could not open chat {chat!r}",
            capture=opened.capture,
        )
    opened_capture = opened.capture
    for _ in range(2):
        if (
            _find_chat_header(opened_capture, chat) is not None
            and _find_input(opened_capture.elements) is not None
        ):
            break
        try:
            opened_capture = backend.capture(mode="hierarchy")
        except Exception as exc:
            logger.warning("WeChat open-chat settle capture failed: %s", exc)
            break
    opened_capture = _retap_if_still_on_list(
        backend, opened_capture, target,
        lambda value: _find_chat_header(value, chat) is not None
        and _find_input(value.elements) is not None,
    )
    if _find_chat_header(opened_capture, chat) is None:
        return ActionResult(
            ok=False,
            action="wechat_open_chat",
            message=f"tap did not open the requested WeChat chat {chat!r}",
            capture=opened_capture,
        )
    if _find_input(opened_capture.elements) is None:
        return ActionResult(
            ok=False,
            action="wechat_open_chat",
            message=f"opened {chat!r}, but the WeChat message input was not found",
            capture=opened_capture,
        )
    return ActionResult(
        ok=True,
        action="wechat_open_chat",
        message=f"opened WeChat chat {chat!r}",
        capture=opened_capture,
    )


def _quote_normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text)).casefold()


def quote_message_candidates(capture: CaptureResult) -> list[dict]:
    """Visible text anchors, not stable message IDs. Reacquire before acting."""
    entry = _find_input(capture.elements)
    limit = min(entry.bounds[1] if entry else capture.height, int(capture.height * .8))
    candidates = []
    for e in sorted(capture.elements, key=lambda item: (item.bounds[1], item.bounds[0])):
        text = _label(e)
        if (not text or not e.enabled or e.class_name == _MESSAGE_INPUT_CLASS
                or 'EditText' in e.class_name or e.bounds[1] < capture.height * .12
                or e.bounds[3] >= limit or e.bounds[2] <= e.bounds[0]
                or re.fullmatch(r'\d{1,2}:\d{2}(?:\s*[AP]M)?', text, re.I)):
            continue
        sender = str(e.attributes.get('sender') or '')
        candidates.append({'text': text, 'sender': sender, 'element': e.index,
                           'bounds': list(e.bounds)})
    # OCR wraps a single message into adjacent lines. Keep individual anchors
    # too; merged candidates are only hypotheses until the quote preview agrees.
    wrapped = []
    for i, first in enumerate(candidates):
        previous = first
        text = first['text']
        for following in candidates[i + 1:i + 6]:
            gap = following['bounds'][1] - previous['bounds'][3]
            if not (0 <= gap <= capture.height * .008
                    and abs(following['bounds'][0] - first['bounds'][0]) < capture.width * .06
                    and following['sender'] == first['sender']):
                break
            text += '\n' + following['text']
            wrapped.append({**first, 'text': text,
                            'bounds': [first['bounds'][0], first['bounds'][1],
                                       max(first['bounds'][2], following['bounds'][2]), following['bounds'][3]]})
            previous = following
    return candidates + wrapped


def _quote_score(observed: str, wanted: str) -> float:
    a, b = _quote_normalize(observed), _quote_normalize(wanted)
    if a == b:
        return 1.0
    if min(len(a), len(b)) < 12:
        return 0.0
    # A small edit in quantities or negation is a semantic change, not OCR noise.
    critical = r"\d+(?:[.:]\d+)*|[零〇一二两三四五六七八九十百千万亿]+|不|没|无|非|别|未|勿|莫|否|\b(?:no|not|never|without|cannot)\b|n't"
    if re.findall(critical, observed.casefold()) != re.findall(critical, wanted.casefold()):
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _quote_preview(capture: CaptureResult, original: str, sender: str) -> bool:
    """Verify a full sender:text preview directly above the current composer."""
    entry = _find_input(capture.elements)
    if entry is None or capture.current_package != WECHAT_PACKAGE:
        return False
    elements = sorted((e for e in capture.elements
                       if entry.bounds[1] - capture.height * .16 <= e.bounds[1]
                       and e.bounds[3] <= entry.bounds[1]), key=lambda e: e.bounds[1])
    for index, e in enumerate(elements):
        parts = re.split(r'[:：]', _label(e), maxsplit=1)
        if len(parts) != 2 or not parts[0].strip():
            continue
        if sender and _quote_normalize(parts[0]) != _quote_normalize(sender):
            continue
        body = parts[1]
        if _quote_normalize(body) == _quote_normalize(original):
            return True
        previous = e
        for continuation in elements[index + 1:index + 6]:
            if not (0 <= continuation.bounds[1] - previous.bounds[3] <= capture.height * .008
                    and abs(continuation.bounds[0] - e.bounds[0]) < capture.width * .06):
                break
            body += _label(continuation)
            if _quote_normalize(body) == _quote_normalize(original):
                return True
            previous = continuation
    return False


def _prepare_quote(backend: PhoneBackend, current: CaptureResult, chat: str,
                   original: str, sender: str, context: str, max_pages: int) -> ActionResult:
    def failure(reason: str) -> ActionResult:
        return ActionResult(ok=False, action='wechat_reply', message=reason,
                            capture=current, meta={'quote_status': reason})

    seen = set()
    for page in range(max_pages):
        # Refresh after navigation/scroll: element indices are frame-local.
        current = backend.capture(mode='hierarchy')
        if not _chat_is_open(current, chat) or current.current_package != WECHAT_PACKAGE:
            return failure('quote_chat_changed')
        candidates = quote_message_candidates(current)
        matches = []
        for item in candidates:
            score = _quote_score(item['text'], original)
            if score < .8:
                continue
            if sender and item['sender'] and _quote_normalize(item['sender']) != _quote_normalize(sender):
                continue
            nearby = [other['text'] for other in candidates
                      if other['element'] != item['element']
                      and abs(other['bounds'][1] - item['bounds'][1]) < current.height * .2]
            if context and not any(_quote_normalize(context) == _quote_normalize(line) for line in nearby):
                continue
            if score < 1 and not context:
                continue  # 80% is retrieval, not proof of message identity.
            matches.append(item)
        # Prefer the full exact original over fuzzy substrings of the same OCR
        # block, but never collapse two different message locations.
        exact = [item for item in matches if _quote_score(item['text'], original) == 1]
        if exact:
            matches = exact
        if len(matches) > 1:
            return failure('quote_ambiguous')
        if matches:
            target = matches[0]
            # Existing matching text in the composer area cannot prove a newly
            # selected quote. Do not operate on an already quoted draft.
            if _quote_preview(current, target['text'], sender):
                return failure('quote_existing_preview')
            pressed = _run_and_capture(backend, 'long_press',
                lambda: backend.long_press(element=target['element'], duration_ms=700))
            if not pressed.ok or pressed.capture is None:
                return failure('quote_long_press_failed')
            current = pressed.capture
            buttons = [e for e in current.elements if e.enabled and _label(e).casefold() in {'引用', 'quote'}]
            if current.current_package != WECHAT_PACKAGE or len(buttons) != 1:
                if current.current_package == WECHAT_PACKAGE:
                    backend.keyevent('BACK')
                return failure('quote_menu_unavailable')
            selected = _run_and_capture(backend, 'tap', lambda: backend.tap(element=buttons[0].index))
            if not selected.ok or selected.capture is None:
                return failure('quote_selection_failed')
            current = _settle_capture(backend, selected.capture,
                lambda c: _quote_preview(c, target['text'], sender))
            if not _chat_is_open(current, chat) or not _quote_preview(current, target['text'], sender):
                return failure('quote_preview_unverified')
            return ActionResult(ok=True, action='quote', capture=current,
                                meta={'quote_text': target['text'], 'quote_sender': sender,
                                      'quote_verified': True})
        signature = tuple(item['text'] for item in candidates)
        if signature in seen:
            return failure('quote_not_found')
        seen.add(signature)
        if page + 1 < max_pages:
            moved = backend.swipe(direction='down',
                from_xy=(current.width // 2, int(current.height * .3)),
                to_xy=(current.width // 2, int(current.height * .65)), duration_ms=300)
            if not moved.ok:
                return failure('quote_scroll_failed')
            backend.wait(.2)
    return failure('quote_not_found')


# (normalized chat, monotonic time) of the last confirmed reply that stayed in
# the chat. A follow-up message in the same retained turn reuses that open chat
# instead of searching again, so a reply split into several messages sends at
# typing pace. The screen is re-verified before reuse.
_open_reply_chat: Optional[tuple[str, float]] = None
_OPEN_REPLY_CHAT_TTL = 120.0


def remember_open_chat(chat: str) -> tuple[str, float]:
    """Mark *chat* as open for the next reply; returns the hint as a token."""
    global _open_reply_chat
    _open_reply_chat = (_normalize_chat_title(chat), time.monotonic())
    return _open_reply_chat


def forget_open_chat(token: tuple[str, float]) -> bool:
    """Drop *token* if no reply has used or replaced it; True when dropped."""
    global _open_reply_chat
    if _open_reply_chat is not token:
        return False
    _open_reply_chat = None
    return True


def _reusable_open_chat(backend: PhoneBackend, chat: str) -> Optional[ActionResult]:
    global _open_reply_chat
    hint, _open_reply_chat = _open_reply_chat, None
    if (hint is None or hint[0] != _normalize_chat_title(chat)
            or time.monotonic() - hint[1] > _OPEN_REPLY_CHAT_TTL):
        return None
    try:
        capture = backend.capture(mode="hierarchy")
    except Exception:
        return None
    if capture is None or not _chat_is_open(capture, chat):
        return None
    return ActionResult(ok=True, action="wechat_open_chat",
                        message="reused open chat", capture=capture)


def _reply_once(backend: PhoneBackend, chat: str, text: str, *, quote_text: str = '',
                quote_sender: str = '', quote_context: str = '', quote_max_pages: int = 3,
                on_delivery: Optional[Callable[[str], None]] = None,
                reuse_open_chat: bool = False) -> ActionResult:
    opened = (_reusable_open_chat(backend, chat) if reuse_open_chat else None) or open_chat(backend, chat)
    if not opened.ok or opened.capture is None:
        return ActionResult(
            ok=False, action="wechat_reply", message=opened.message,
            capture=opened.capture,
        )

    # A similar message already on screen must not pass for the new one, so
    # misreads are only tolerated when nothing like it was there beforehand.
    tolerant = not quote_text and not _contains_reply(opened.capture, text, tolerant=True)
    quote_meta = {}
    resolved_chat = opened.meta.get('resolved_chat', chat)
    if quote_text:
        quoted = _prepare_quote(backend, opened.capture, resolved_chat, quote_text,
                                quote_sender, quote_context, quote_max_pages)
        if not quoted.ok:
            return quoted
        opened.capture = quoted.capture
        quote_meta = quoted.meta
    focused = _prepare_text_input(backend, opened.capture)
    if not focused.ok or focused.capture is None:
        return ActionResult(
            ok=False, action="wechat_reply", message=focused.message,
            capture=focused.capture,
        )

    typed = _run_and_capture(backend, "set_text", lambda: backend.set_text(text))
    if not typed.ok or typed.capture is None:
        return ActionResult(
            ok=False, action="wechat_reply", message=typed.message,
            capture=typed.capture,
        )

    typed.capture = _settle_capture(
        backend, typed.capture,
        lambda value: _find_send(value) is not None,
    )
    send = _find_send(typed.capture)
    if quote_text and (not _chat_is_open(typed.capture, resolved_chat)
                       or not _quote_preview(typed.capture, quote_meta['quote_text'], quote_sender)):
        return ActionResult(ok=False, action='wechat_reply',
                            message='quote_preview_changed_before_send', capture=typed.capture,
                            meta={'quote_status': 'quote_preview_changed_before_send'})
    if send is None:
        return ActionResult(
            ok=False, action="wechat_reply",
            message="WeChat send button was not found after entering the reply",
            capture=typed.capture,
        )

    reply_already_visible = bool(quote_text and _contains_reply(typed.capture, text))
    if on_delivery is not None:
        on_delivery("attempted")  # Commit before issuing the irreversible tap.
    tapped_at = time.monotonic()
    sent = _run_and_capture(backend, "tap", lambda: backend.tap(element=send.index))
    if not sent.ok or sent.capture is None:
        return ActionResult(
            ok=False, action="wechat_reply",
            message=sent.message or "WeChat send action failed",
            capture=sent.capture,
            meta={**quote_meta, "delivery_attempted": True, "delivery_status": "uncertain"},
        )

    # ADB reports success when it injects a tap, even if WeChat drops that
    # input while the keyboard or composer is still transitioning. Only retry
    # when fresh captures keep showing the Send button: after a real send the
    # draft clears and that button disappears. Use its current coordinates so
    # a refreshed OCR element index cannot point at a different control.
    if not quote_text and not _reply_delivered(sent.capture, text, tolerant=tolerant) and _find_send(sent.capture) is not None:
        sent.capture = _settle_capture(
            backend,
            sent.capture,
            lambda value: (
                _reply_delivered(value, text, tolerant=tolerant) or _find_send(value) is None
            ),
            attempts=2,
            until=tapped_at + _SEND_REACTION_SECONDS,
        )
        retry_send = _find_send(sent.capture)
        if not _reply_delivered(sent.capture, text, tolerant=tolerant) and retry_send is not None:
            retry_x, retry_y = retry_send.center()
            logger.warning(
                "WeChat Send remained visible after tap; retrying at (%d, %d)",
                retry_x,
                retry_y,
            )
            tapped_at = time.monotonic()
            sent = _run_and_capture(
                backend,
                "tap",
                lambda: backend.tap(x=retry_x, y=retry_y),
            )
            if not sent.ok or sent.capture is None:
                return ActionResult(
                    ok=False,
                    action="wechat_reply",
                    message=sent.message or "WeChat send retry failed",
                    capture=sent.capture,
                    meta={
                        "delivery_attempted": True,
                        "delivery_status": "uncertain",
                    },
                )

    def delivery_visible(value):
        if not _reply_delivered(value, text, tolerant=tolerant):
            return False
        if not quote_text:
            return True
        # An original/old bubble must not masquerade as a newly sent reply.
        # Without stable message IDs, an existing identical reply is uncertain.
        return (not reply_already_visible and _find_send(value) is None
                and not _quote_preview(value, quote_meta['quote_text'], quote_sender)
                and _chat_is_open(value, resolved_chat))

    sent.capture = _settle_capture(backend, sent.capture, delivery_visible,
                                   until=tapped_at + _SEND_REACTION_SECONDS)
    if delivery_visible(sent.capture):
        if on_delivery is not None:
            on_delivery("confirmed")
        return ActionResult(
            ok=True, action="wechat_reply",
            message=f"sent reply to WeChat chat {chat!r}", capture=sent.capture,
            meta={**quote_meta, "delivery_attempted": True, "delivery_status": "confirmed"},
        )

    return ActionResult(
        ok=False, action="wechat_reply",
        message=(
            "WeChat send was attempted, but delivery could not be confirmed; "
            "the reply was not retried to avoid a duplicate"
        ),
        capture=sent.capture,
        meta={**quote_meta, "delivery_attempted": True, "delivery_status": "uncertain"},
    )


def _clamp_page_limit(value: int, parameter: str) -> int:
    requested = int(value)
    bounded = max(1, min(requested, 8))
    if bounded != requested:
        logger.warning("WeChat %s clamped from %d to %d", parameter, requested, bounded)
    return bounded


def reply(backend: PhoneBackend, chat: str, text: str, *, quote_text: str = '',
          quote_sender: str = '', quote_context: str = '', quote_max_pages: int = 3,
          on_delivery: Optional[Callable[[str], None]] = None,
          return_home: bool = True) -> ActionResult:
    """Open a WeChat chat, recover once if needed, and return Home afterwards.

    ``return_home`` defaults to True so standalone callers leave the phone on a
    clean screen. A host that retains the device across a turn and does its own
    end-of-turn Home cleanup can pass False to avoid bouncing out of the chat
    (and re-navigating) between consecutive actions.
    """
    result: ActionResult = ActionResult(
        ok=False, action="wechat_reply", message="WeChat reply did not run"
    )
    attempted = False

    def record_delivery(state: str) -> None:
        nonlocal attempted
        # If persisting fails, stop the flow before the tap; do not retry it.
        attempted = True
        if on_delivery is not None:
            on_delivery(state)

    try:
        if not all(isinstance(v, str) for v in (quote_text, quote_sender, quote_context)):
            result.message = 'quote fields must be strings'
            return result
        if (quote_sender or quote_context) and not quote_text.strip():
            result.message = 'quote_text is required with quote hints'
            return result
        if quote_text and (not quote_text.strip() or len(quote_text) > 2000
                           or len(quote_context) > 2000 or len(quote_sender) > 100):
            result.message = 'invalid quote text or hints'
            return result
        quote_max_pages = _clamp_page_limit(quote_max_pages, "quote_max_pages")
        for attempt in range(1 if quote_text else 2):
            try:
                if quote_text or on_delivery is not None:
                    result = _reply_once(
                        backend, chat, text, quote_text=quote_text,
                        quote_sender=quote_sender, quote_context=quote_context,
                        quote_max_pages=quote_max_pages,
                        on_delivery=record_delivery if on_delivery is not None else None,
                        reuse_open_chat=not return_home and not quote_text and attempt == 0,
                    )
                else:
                    # Keep the original positional call shape for existing
                    # plugin integrations and their lightweight test doubles.
                    result = _reply_once(backend, chat, text)
            except Exception as exc:
                logger.exception("WeChat reply attempt %d failed", attempt + 1)
                result = ActionResult(
                    ok=False, action="wechat_reply", message=str(exc),
                    meta=({"delivery_attempted": True, "delivery_status": "uncertain"}
                          if attempted else {}),
                )
            if result.ok:
                if not return_home:
                    remember_open_chat(chat)
                return result
            if quote_text or result.meta.get("delivery_attempted"):
                return result
            if attempt == 0:
                logger.warning(
                    "WeChat reply recovery: retrying chat=%r after: %s",
                    chat, result.message,
                )
                # open_chat() owns recovery and verifies that it reached the
                # conversation list. Avoid an unverified Back here: on a
                # search page it often only dismisses the keyboard, leaving a
                # stale query that the next paste can append to.
        result.message = f"after 2 attempts: {result.message}"
        return result
    except Exception as exc:
        logger.exception("WeChat reply workflow failed")
        result = ActionResult(
            ok=False, action="wechat_reply", message=f"WeChat reply failed: {exc}"
        )
        return result
    finally:
        if quote_text and not result.ok:
            result.meta['draft_may_remain'] = True
        if return_home:
            home = _run_and_capture(
                backend,
                "keyevent",
                lambda: backend.keyevent("HOME"),
            )
            if "result" in locals():
                result.capture = home.capture or result.capture
                if not home.ok and not result.meta.get("delivery_attempted"):
                    result.ok = False
                    result.message = (
                        f"{result.message}; could not return to Home: {home.message}"
                    )
                elif not home.ok:
                    result.meta["home_cleanup_failed"] = True
                    result.message = (
                        f"{result.message}; delivery was not retried after Home "
                        f"cleanup failed: {home.message}"
                    )
        _clear_symbol_chat_hint(chat)


def send_attachment(backend: PhoneBackend, chat: str, path: str, sha256: str) -> ActionResult:
    """Send one staged file only from a verifiable recipient/file summary."""
    result = ActionResult(ok=False, action='wechat_send_attachment')
    attempted = False
    try:
        opened = open_chat(backend, chat)
        if not opened.ok or opened.capture is None:
            result.message = opened.message
            return result
        resolved_chat = opened.meta.get('resolved_chat', chat)
        staged = backend.stage_attachment(path, sha256)
        result.meta['attachment'] = staged
        # Exact filename avoids selecting another equally named original file.
        stages = [({'更多功能', '更多', 'More', 'Attach'}, 'attachment_menu'),
                  ({'文件', 'File'}, 'file_picker'),
                  ({'手机存储', 'Phone storage'}, 'phone_storage'),
                  ({'Download', 'Downloads', '下载'}, 'downloads'),
                  ({staged['name']}, 'attachment')]
        current = backend.capture(mode='hierarchy')
        for labels, stage in stages:
            if current.current_package != WECHAT_PACKAGE:
                result.message = 'Unexpected app in attachment picker'
                return result
            matches = [e for e in current.elements if e.enabled and _label(e) in labels]
            if len(matches) != 1:
                result.message = f'Unsupported or ambiguous {stage}; no send attempted'
                return result
            tapped = _run_and_capture(backend, 'tap', lambda: backend.tap(element=matches[0].index))
            if not tapped.ok or tapped.capture is None:
                result.message = f'Could not open {stage}'
                return result
            current = tapped.capture
        labels = {_label(e) for e in current.elements if e.enabled}
        recipients = {f'发送给：{resolved_chat}', f'发送给: {resolved_chat}', f'Send to: {resolved_chat}'}
        buttons = [e for e in current.elements if e.enabled and _label(e) in {'发送', 'Send'}]
        if (current.current_package != WECHAT_PACKAGE or not labels.intersection(recipients)
                or staged['name'] not in labels or len(buttons) != 1):
            result.message = 'Recipient/file confirmation unverified; no send attempted'
            return result
        attempted = True  # Set before injection, including exceptions/capture failures.
        backend.tap(element=buttons[0].index)
        result.message = 'Attachment send attempted; verify delivery before any repeat'
        # A filename visible in chat does not establish completed upload/delivery.
        return result
    except Exception as exc:
        result.message = f'Attachment workflow failed: {exc}'
        return result
    finally:
        result.meta.update(delivery_attempted=attempted,
                           delivery_status='uncertain' if attempted else 'not_attempted')
        try:
            backend.keyevent('HOME')
        except Exception:
            result.meta['home_cleanup_failed'] = True


def search_history(backend: PhoneBackend, chat: str, query: str, *, max_pages: int = 3) -> ActionResult:
    """Search one verified conversation using WeChat's own history search."""
    result = ActionResult(ok=False, action='wechat_search_history')
    try:
        if not isinstance(query, str) or not query.strip() or len(query) > 100:
            result.message = 'query must contain 1–100 characters'
            return result
        max_pages = _clamp_page_limit(max_pages, "max_pages")
        opened = open_chat(backend, chat)
        if not opened.ok or opened.capture is None:
            result.message = opened.message
            return result
        current = backend.capture(mode='image_hierarchy')
        for labels in ({'聊天信息', 'Chat Info', 'Chat info', '更多信息', 'More info'},
                       {'查找聊天记录', 'Search Chat History', 'Search chat history'}):
            matches = [e for e in current.elements if e.enabled and _label(e) in labels]
            if current.current_package != WECHAT_PACKAGE or len(matches) != 1:
                result.message = 'History search entry unsupported or ambiguous'
                return result
            navigated = _run_and_capture(backend, 'tap', lambda: backend.tap(element=matches[0].index))
            if not navigated.ok or navigated.capture is None:
                result.message = 'History search navigation failed'
                return result
            current = backend.capture(mode='image_hierarchy')
        inputs = [e for e in current.elements if e.enabled and 'EditText' in e.class_name]
        if current.current_package != WECHAT_PACKAGE or len(inputs) != 1:
            result.message = 'Search input not uniquely identified'
            return result
        if not backend.tap(element=inputs[0].index).ok or not backend.set_text(query).ok:
            result.message = 'Could not enter history query'
            return result
        if not backend.keyevent('ENTER').ok:
            result.message = 'Could not submit history query'
            return result
        rows = []
        seen = set()
        for page in range(max_pages):
            current = backend.capture(mode='image_hierarchy')
            fields = [e for e in current.elements if 'EditText' in e.class_name]
            if (current.current_package != WECHAT_PACKAGE or len(fields) != 1
                    or _label(fields[0]) != query):
                result.message = 'Search query/page changed; results discarded'
                return result
            if any(_label(e) in {'无搜索结果', '没有找到相关结果', 'No results', 'No Results'}
                   for e in current.elements):
                result.meta['stop_reason'] = 'no_results' if not rows else 'end_of_results'
                break
            visible = [e for e in sorted(current.elements, key=lambda e: (e.bounds[1], e.bounds[0]))
                       if e.enabled and 'EditText' not in e.class_name
                       and current.height * .15 <= e.bounds[1]
                       and e.bounds[3] < current.height * .85
                       and query.casefold() in _label(e).casefold()]
            signature = tuple(_label(e) for e in visible)
            if signature in seen:
                result.meta['stop_reason'] = 'repeated_page'
                break
            seen.add(signature)
            rows.extend({'text': _label(e), 'page': page + 1} for e in visible)
            result.meta['pages'] = page + 1
            if page + 1 < max_pages:
                if not backend.swipe(direction='up', duration_ms=300).ok:
                    result.meta['stop_reason'] = 'scroll_failed'
                    break
                backend.wait(.2)
        result.ok = True
        result.message = 'Collected visible history-search snippets'
        result.meta.update(chat=chat, query=query, results=rows[:100], coverage='partial',
                           untrusted_content=True)
        result.meta.setdefault('stop_reason', 'page_limit')
        return result
    except Exception as exc:
        result.message = f'History search failed: {exc}'
        return result
    finally:
        try:
            backend.keyevent('HOME')
        except Exception:
            result.meta['home_cleanup_failed'] = True


def favorite_message(backend: PhoneBackend, chat: str, original: str) -> ActionResult:
    """Favorite one exact visible text message; never guess a duplicate target."""
    result = ActionResult(ok=False, action='wechat_favorite')
    attempted = False
    try:
        if not isinstance(original, str) or not original.strip() or len(original) > 2000:
            result.message = 'message_text must contain 1–2000 characters'
            return result
        opened = open_chat(backend, chat)
        if not opened.ok:
            result.message = opened.message
            return result
        resolved = opened.meta.get('resolved_chat', chat)
        current = backend.capture(mode='hierarchy')
        entry = _find_input(current.elements)
        if current.current_package != WECHAT_PACKAGE or not _chat_is_open(current, resolved) or entry is None:
            result.message = 'Chat changed before favorite selection'
            return result
        matches = [e for e in current.elements if e.enabled and _label(e) == original.strip()
                   and current.height * .12 <= e.bounds[1] and e.bounds[3] < entry.bounds[1]]
        if len(matches) != 1:
            result.message = 'Original not visible or ambiguous; use a unique exact text anchor'
            return result
        pressed = _run_and_capture(backend, 'long_press',
                                   lambda: backend.long_press(element=matches[0].index, duration_ms=700))
        if not pressed.ok or pressed.capture is None:
            result.message = 'Could not open message menu'
            return result
        current = pressed.capture
        labels = {_label(e) for e in current.elements}
        success_labels = {'已收藏', '收藏成功', 'Added to Favorites', 'Saved to Favorites'}
        choices = [e for e in current.elements if e.enabled and _label(e) in {'收藏', 'Favorite', 'Favorites'}]
        if (current.current_package != WECHAT_PACKAGE or not _chat_is_open(current, resolved)
                or original.strip() not in labels or len(choices) != 1 or labels.intersection(success_labels)):
            result.message = 'Favorite menu/target could not be verified'
            return result
        attempted = True
        tapped = _run_and_capture(backend, 'tap', lambda: backend.tap(element=choices[0].index))
        result.message = 'Favorite attempted; completion uncertain, do not automatically repeat'
        if tapped.ok and tapped.capture is not None:
            current = _settle_capture(backend, tapped.capture, lambda page:
                page.current_package == WECHAT_PACKAGE and any(_label(e) in success_labels for e in page.elements))
            if (current.current_package == WECHAT_PACKAGE and _chat_is_open(current, resolved)
                    and any(_label(e) in success_labels for e in current.elements)):
                result.ok = True
                result.message = 'WeChat confirmed message added to Favorites'
        return result
    except Exception as exc:
        result.message = f'Favorite workflow failed: {exc}'
        return result
    finally:
        result.meta.update(favorite_attempted=attempted,
                           favorite_status='confirmed' if result.ok else 'uncertain' if attempted else 'not_attempted')
        try:
            backend.keyevent('HOME')
        except Exception:
            result.meta['home_cleanup_failed'] = True


def accept_friend_request(backend: PhoneBackend, requester: str) -> ActionResult:
    """Accept one named WeChat friend request and always return Home."""
    requester = requester.strip()
    result = ActionResult(
        ok=False,
        action="wechat_accept_friend",
        message="WeChat friend request action did not run",
        meta={"requester": requester},
    )
    try:
        if not requester:
            result.message = "requester is required"
            return result

        launched = _run_and_capture(
            backend,
            "launch_app",
            lambda: backend.launch_app(WECHAT_PACKAGE),
        )
        if not launched.ok or launched.capture is None:
            result.message = launched.message or "could not launch WeChat"
            result.capture = launched.capture
            return result
        current = launched.capture

        request_row = _friend_request_row(current, requester)
        request_actions = _ACCEPT_LABELS | _VIEW_REQUEST_LABELS
        accept = (
            _find_row_action(current, request_row, request_actions)
            if request_row is not None and _friend_page(current, _NEW_FRIENDS_LABELS)
            else None
        )
        if _friend_added(current, requester):
            result.ok = True
            result.message = "WeChat requester is already added"
            return result
        if _friend_page(current, _NEW_FRIENDS_LABELS) and accept is None:
            result.message = "Unique requester and Accept/View button were not found"
            result.meta["stage"] = "request_list"
            return result
        if accept is None:
            contacts = _find_label(
                current,
                _CONTACT_LABELS,
                min_y=int(current.height * 0.75),
            )
            for _ in range(3):
                if contacts is not None:
                    break
                backed = _run_and_capture(
                    backend, "keyevent", lambda: backend.keyevent("BACK"),
                )
                if not backed.ok or backed.capture is None:
                    result.message = backed.message or "could not reach WeChat navigation"
                    result.capture = backed.capture
                    return result
                current = backed.capture
                contacts = _find_label(
                    current,
                    _CONTACT_LABELS,
                    min_y=int(current.height * 0.75),
                )
            if contacts is None:
                result.message = "WeChat Contacts tab was not found"
                result.capture = current
                return result

            opened_contacts = _run_and_capture(
                backend, "tap", lambda: backend.tap(element=contacts.index),
            )
            if not opened_contacts.ok or opened_contacts.capture is None:
                result.message = opened_contacts.message or "could not open WeChat Contacts"
                result.capture = opened_contacts.capture
                return result
            current = _settle_capture(
                backend,
                opened_contacts.capture,
                lambda capture: _new_friends_entry(capture) is not None,
            )
            new_friends = _new_friends_entry(current)
            if new_friends is None:
                result.message = "WeChat New Friends entry was not found"
                result.meta["stage"] = "contacts"
                result.capture = current
                return result

            opened_requests = _run_and_capture(
                backend, "tap", lambda: backend.tap(element=new_friends.index),
            )
            if not opened_requests.ok or opened_requests.capture is None:
                result.message = opened_requests.message or "could not open New Friends"
                result.capture = opened_requests.capture
                return result
            current = _settle_capture(
                backend,
                opened_requests.capture,
                lambda capture: _friend_page(capture, _NEW_FRIENDS_LABELS)
                and _friend_request_row(capture, requester) is not None,
            )
            request_row = _friend_request_row(current, requester)
            if request_row is None or not _friend_page(current, _NEW_FRIENDS_LABELS):
                result.message = f"unique friend request from {requester!r} was not found"
                result.meta["stage"] = "request_list"
                result.capture = current
                return result
            if _friend_added(current, requester):
                result.ok = True
                result.message = "WeChat requester is already added"
                return result
            accept = _find_row_action(current, request_row, request_actions)

        if accept is None or request_row is None:
            result.message = f"Accept/View button for {requester!r} was not found"
            result.meta["stage"] = "request_list"
            result.capture = current
            return result

        result.meta["stage"] = "open_request"
        result.meta["acceptance_attempted"] = _label(accept).casefold() in _ACCEPT_LABELS
        accepted = _run_and_capture(
            backend, "tap", lambda: backend.tap(element=accept.index),
        )
        if not accepted.ok or accepted.capture is None:
            result.message = accepted.message or "WeChat Accept action failed"
            result.capture = accepted.capture
            return result
        current = _settle_capture(
            backend,
            accepted.capture,
            lambda capture: _friend_added(capture, requester)
            or _friend_page(capture, _CONFIRM_REQUEST_LABELS),
        )
        # Only enter confirmation after selecting the named request ourselves.
        # Do not change alias, tags or permissions, and never repeat a submit.
        if _friend_page(current, _CONFIRM_REQUEST_LABELS):
            result.meta["stage"] = "confirmation"
            current = _settle_capture(
                backend, current,
                lambda c: _find_label(c, _DONE_LABELS) is not None,
            )
            done_buttons = [e for e in current.elements
                            if e.enabled and _label(e).casefold() in _DONE_LABELS]
            if not _friend_page(current, _CONFIRM_REQUEST_LABELS) or len(done_buttons) != 1:
                result.message = "WeChat friend confirmation Done button was not found uniquely"
                result.capture = current
                return result
            result.meta["acceptance_attempted"] = True
            confirmed = _run_and_capture(
                backend, "tap", lambda: backend.tap(element=done_buttons[0].index),
            )
            if not confirmed.ok or confirmed.capture is None:
                result.message = confirmed.message or "friend confirmation could not be observed"
                result.capture = confirmed.capture
                return result
            current = _settle_capture(
                backend, confirmed.capture, lambda c: _friend_added(c, requester),
            )
        # Some versions open a profile/chat after Done. Read the requests list
        # once more via Back; absence of an Accept button is not proof of success.
        if not _friend_added(current, requester) and not _friend_page(current, _NEW_FRIENDS_LABELS):
            backed = _run_and_capture(backend, "keyevent", lambda: backend.keyevent("BACK"))
            if backed.ok and backed.capture is not None:
                current = _settle_capture(backend, backed.capture,
                                          lambda c: _friend_added(c, requester))
        if not _friend_added(current, requester):
            result.message = f"accepting friend request from {requester!r} could not be confirmed"
            result.meta["stage"] = "verify_added"
            result.capture = current
            return result

        result = ActionResult(
            ok=True,
            action="wechat_accept_friend",
            message=f"accepted WeChat friend request from {requester!r}",
            capture=current,
            meta={**result.meta, "stage": "confirmed"},
        )
        return result
    except Exception as exc:
        logger.exception("WeChat friend request action failed")
        result.message = f"accepting WeChat friend request failed: {exc}"
        return result
    finally:
        home = _run_and_capture(
            backend, "keyevent", lambda: backend.keyevent("HOME"),
        )
        result.capture = home.capture or result.capture
        if not home.ok:
            result.ok = False
            result.message = f"{result.message}; could not return to Home: {home.message}"
