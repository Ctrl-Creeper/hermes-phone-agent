"""Bounded, deterministic context collection for a verified WeChat chat."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Optional

from .backend import ActionResult, CaptureResult, PhoneBackend
from .host_ocr import analyze_image, recognize_text
from .wechat import _find_chat_header, _is_search_page, _normalize_chat_title, open_chat, quote_message_candidates

logger = logging.getLogger(__name__)
_CONVERT_VOICE_LABELS = frozenset({"转文字", "转文字（普通话）", "转文字(普通话)",
                                    "convert to text", "transcribe"})


def _voice_bubbles(capture: CaptureResult) -> list:
    """Only semantic voice nodes qualify; a duration found by OCR is not enough."""
    return [e for e in capture.elements
            if e.enabled and e.clickable
            and re.search(r"(?:voice message|audio message|语音消息|语音\s*\d)",
                          f"{e.text} {e.content_desc}", re.IGNORECASE)
            and capture.height * 0.12 <= e.bounds[1]
            and e.bounds[3] < capture.height * 0.78
            and e.bounds[2] > e.bounds[0] and e.bounds[3] > e.bounds[1]]


def _transcribe_voice(backend: PhoneBackend, capture: CaptureResult,
                      element: object, chat: str) -> tuple[dict, CaptureResult]:
    """Invoke WeChat's conversion menu once and observe a bounded text region."""
    record = {"status": "unconfirmed", "source": "wechat_builtin",
              "bounds": list(element.bounds)}
    menu_open = False
    current = capture
    try:
        if capture.current_package != 'com.tencent.mm' or _find_chat_header(capture, chat) is None:
            record["status"] = "chat_changed"
            return record, capture
        pressed = backend.long_press(element=element.index, duration_ms=700)
        menu_open = True  # Even failed injection can leave the popup visible.
        if not pressed.ok:
            record["status"] = "press_failed"
            return record, current
        backend.wait(0.25)
        menu = backend.capture(mode="hierarchy")
        choices = [e for e in menu.elements if e.enabled
                   and (e.text or e.content_desc).strip().casefold() in _CONVERT_VOICE_LABELS]
        if menu.current_package != "com.tencent.mm" or len(choices) != 1:
            record["status"] = "conversion_unavailable"
            return record, current
        if not backend.tap(element=choices[0].index).ok:
            record["status"] = "conversion_failed"
            return record, current
        menu_open = False
        before = {(e.text or e.content_desc).strip() for e in capture.elements}
        previous_text = None
        for _ in range(3):
            backend.wait(0.4)
            current = backend.capture(mode="image_hierarchy")
            if current.current_package != "com.tencent.mm" or _find_chat_header(current, chat) is None:
                record["status"] = "chat_changed"
                return record, current
            left, _, right, bottom = element.bounds
            anchors = [e for e in _voice_bubbles(current)
                       if e.bounds == element.bounds
                       and e.content_desc == element.content_desc and e.text == element.text]
            if len(anchors) != 1:
                # A new message or layout shift destroys the correspondence.
                # Do not attribute new text using stale coordinates.
                previous_text = None
                continue
            next_voice_y = min((e.bounds[1] for e in _voice_bubbles(current)
                                if e.bounds[1] >= bottom), default=current.height)
            lines = []
            conversion_pending = False
            for e in sorted(current.elements, key=lambda n: n.bounds[1]):
                text = (e.text or e.content_desc).strip()
                nearby = (bottom <= e.bounds[1] < min(bottom + current.height * 0.2,
                                                       current.height * 0.78, next_voice_y)
                          and abs(e.bounds[0] - left) < current.width * 0.1)
                if nearby and re.fullmatch(r'转换失败|无法转换|转换失败，请重试|Unable to convert|Conversion failed', text, re.I):
                    record['status'] = 'conversion_failed'
                    return record, current
                if nearby and re.search(r'转换中|transcribing|converting', text, re.I):
                    conversion_pending = True
                if (text and text not in before
                        and bottom <= e.bounds[1] < min(bottom + current.height * 0.2,
                                                       current.height * 0.78, next_voice_y)
                        and abs(e.bounds[0] - left) < current.width * 0.1
                        and e.bounds[2] >= left and e.bounds[0] <= right
                        and not re.search(r"转换中|转换失败|无法转换|transcribing|converting|unable to|failed", text, re.I)
                        and text.casefold() not in _CONVERT_VOICE_LABELS):
                    lines.append(text)
            candidate = '\n'.join(lines) if lines and not conversion_pending else None
            if candidate and candidate == previous_text:
                record.update(status="transcribed", text=candidate,
                              verification="stable_visible_text_below_voice")
                return record, current
            previous_text = candidate
        return record, current
    except Exception:
        logger.warning("WeChat voice conversion could not be observed", exc_info=True)
        record["status"] = "capture_failed"
        return record, current
    finally:
        if menu_open:
            try:
                if not backend.keyevent("BACK").ok:
                    record["status"] = "recovery_failed"
            except Exception:
                record["status"] = "recovery_failed"

@dataclass(frozen=True)
class CollectionScope:
    max_messages: int = 50
    max_minutes: int = 10
    max_pages: int = 8
    explicit: bool = False


class UnsupportedCollectionScope(ValueError):
    """Raised when a non-empty natural-language range cannot be bounded."""


def _image_bubbles(capture: CaptureResult) -> list:
    """Find likely clickable image messages, excluding the composer area."""
    top = max(160, int(capture.height * 0.07))
    bottom = capture.height - 235
    candidates = []
    for element in capture.elements:
        class_name = (element.class_name or "").casefold()
        resource_id = (element.resource_id or "").casefold()
        left, y1, right, y2 = element.bounds
        area = max(0, right - left) * max(0, y2 - y1)
        large_image_view = (
            "image" in class_name
            and area >= 30_000
            and (right - left) >= 120
            and (y2 - y1) >= 120
        )
        visual_candidate = class_name == "host.vision.imagecandidate"
        semantic_image = (
            visual_candidate
            or "image" in resource_id
            or "photo" in resource_id
            or "图片" in resource_id
            or large_image_view
        )
        if (
            element.clickable
            and element.enabled
            and semantic_image
            and y1 >= top
            and y2 <= bottom
            and area >= 4_000
        ):
            # Native hierarchy and host Vision can describe the same bubble.
            # Keep one target when the regions almost completely overlap.
            duplicate = False
            for existing in candidates:
                x1, ey1, x2, ey2 = existing.bounds
                intersection = max(0, min(right, x2) - max(left, x1)) * max(0, min(y2, ey2) - max(y1, ey1))
                union = area + (x2 - x1) * (ey2 - ey1) - intersection
                if union > 0 and intersection / union >= 0.8:
                    duplicate = True
                    break
            if duplicate:
                continue
            candidates.append(element)
    return candidates


class ImageRecoveryError(RuntimeError):
    """The caller must stop, because the original chat is not verified."""


def _same_chat_title(observed: str, chat: str) -> bool:
    """Confirm two chat titles name the same conversation.

    Tolerant of OCR glyph confusion (capital "I" read as "l", so "AIchemy"
    becomes "Alchemy") but not of added or dropped characters, which mean a
    genuinely different, similarly-named chat ("Example" vs "Examples").
    """
    a = _normalize_chat_title(observed)
    b = _normalize_chat_title(chat)
    if not a or not b:
        return False
    if a == b:
        return True
    # A glyph swap keeps the length; an insert/delete changes it.
    if len(a) != len(b) or len(a) < 5:
        return False
    diffs = sum(1 for x, y in zip(a, b) if x != y)
    return diffs <= max(1, len(a) // 8)


def _has_message_input(capture: CaptureResult) -> bool:
    return any(e.class_name == "host.ocr.MessageInput" or (
        "edittext" in e.class_name.casefold() and e.bounds[1] > capture.height * 0.5
    ) for e in capture.elements)


def _verified_chat(capture: CaptureResult, chat: str) -> bool:
    header = _find_chat_header(capture, chat)
    return (
        capture.current_package == "com.tencent.mm"
        and not any(marker in capture.current_activity.casefold()
                    for marker in ("imagegallery", "imagepreview"))
        and not _is_search_page(capture)
        and header is not None
        and _same_chat_title(header.text or header.content_desc or "", chat)
        and _has_message_input(capture)
    )


def _same_activity_image_preview(capture: CaptureResult) -> bool:
    """Recognize the viewer toolbar when WeChat retains LauncherUI.

    A missing chat header alone is never viewer evidence: notification banners
    can obscure it. Require the original-image control in its bottom-left slot
    and no composer. Read pixels from this capture, not a later UI dump, since
    the viewer toolbar auto-hides.
    """
    if capture.current_package != "com.tencent.mm" or _has_message_input(capture):
        return False
    elements = capture.elements
    if not elements and capture.png_b64:
        elements = recognize_text(capture.png_b64)
    return any(
        e.bounds[1] >= capture.height * 0.88
        and e.bounds[0] < capture.width * 0.4
        and re.fullmatch(r"(?:Full Image|查看原图|原图)(?:\s*[（(]?\d[\d.,]*\s*[KMGkmg]?[Bb]?[）)]?)?",
                         (e.text or e.content_desc).strip(), re.I)
        for e in elements
    )


def _wait_for_chat_header(backend: PhoneBackend, capture: CaptureResult,
                          chat: str, mode: str) -> CaptureResult:
    """Wait out a transient banner; never navigate to recover an unknown chat."""
    for _ in range(3):
        if (_verified_chat(capture, chat)
                or capture.current_package != "com.tencent.mm"
                or not _has_message_input(capture)
                or _find_chat_header(capture, chat) is not None):
            break
        backend.wait(1.0)
        capture = backend.capture(mode=mode)
    return capture


def _open_image_bubble(
    backend: PhoneBackend, element: object, *, chat: str, chat_activity: str = "",
    chat_status_bar: Optional[bool] = None,
) -> tuple[Optional[str], CaptureResult]:
    """Inspect one candidate and verify recovery, even after transport errors."""
    def fullscreen_viewer(value: CaptureResult) -> bool:
        # The viewer hides the status bar that the chat was showing. Unlike its
        # toolbar labels, that cannot be imitated by text inside the picture.
        return (chat_status_bar is True and value.status_bar_visible is False
                and value.current_package == "com.tencent.mm"
                and value.current_activity == chat_activity)

    def back_in_chat(value: CaptureResult) -> bool:
        return _verified_chat(value, chat) and not fullscreen_viewer(value)

    image = None
    same_activity_viewer = False
    try:
        tapped = backend.tap(element=element.index)
        if tapped.ok:
            # Bounded settle polling; a successful input command is not evidence
            # that a viewer opened. Never reuse the tap's possibly stale image.
            for _ in range(3):
                backend.wait(0.25)
                preview = backend.capture(mode="screenshot")
                activity = (preview.current_activity or "").casefold()
                if (preview.current_package == "com.tencent.mm"
                        and preview.current_activity != chat_activity
                        and any(marker in activity for marker in ("imagegallery", "imagepreview"))):
                    if preview.png_b64:
                        image = preview.png_b64
                        break
                elif (preview.current_activity == chat_activity
                      and (fullscreen_viewer(preview) or _same_activity_image_preview(preview))):
                    image = preview.png_b64
                    same_activity_viewer = True
                    break
                elif (preview.current_package != "com.tencent.mm"
                      or (preview.current_activity and preview.current_activity != chat_activity)):
                    break
    except Exception:
        logger.warning("WeChat image inspection failed; checking recovery", exc_info=True)

    try:
        restored = backend.capture(mode="image_hierarchy")
        if not fullscreen_viewer(restored):
            restored = _wait_for_chat_header(backend, restored, chat, "image_hierarchy")
        if not back_in_chat(restored):
            # Do not send BACK to another app or another conversation. Only
            # reverse the observed in-WeChat transition caused by this tap.
            if (restored.current_package != "com.tencent.mm"
                    or not restored.current_activity
                    or (restored.current_activity == chat_activity
                        and not fullscreen_viewer(restored)
                        and not (same_activity_viewer and not _has_message_input(restored)))):
                raise ImageRecoveryError("Image inspection left the expected chat")
            backend.keyevent("BACK")
            for _ in range(3):
                backend.wait(0.15)
                restored = backend.capture(mode="image_hierarchy")
                if back_in_chat(restored):
                    break
            else:
                raise ImageRecoveryError("BACK did not restore the original chat")
        return image, restored
    except ImageRecoveryError:
        raise
    except Exception as exc:
        raise ImageRecoveryError("Could not verify return from image preview") from exc


def parse_collection_scope(
    scope: str = "",
    *,
    max_messages: int = 50,
    max_pages: int = 8,
    max_minutes: int = 10,
) -> CollectionScope:
    text = (scope or "").strip()
    messages = max(1, min(int(max_messages), 200))
    pages = max(1, min(int(max_pages), 12))
    minutes = max(1, min(int(max_minutes), 1440))
    if not text:
        return CollectionScope(messages, minutes, pages, False)

    count_match = re.search(r"(?:最近|上面)\s*(\d+)\s*条", text)
    minute_match = re.search(r"最近\s*(\d+)\s*分钟", text)
    hour_match = re.search(r"最近\s*(\d+)\s*(?:小时|个小时)", text)
    recent_history_intent = (
        "刚刚" in text
        and ("发生了啥" in text or "发生了什么" in text)
    )
    if count_match:
        messages = max(1, min(int(count_match.group(1)), 200))
    if minute_match:
        minutes = max(1, min(int(minute_match.group(1)), 1440))
    elif hour_match:
        minutes = max(1, min(int(hour_match.group(1)) * 60, 1440))
    elif "今天" in text:
        minutes = 1440
    elif recent_history_intent:
        return CollectionScope(messages, minutes, pages, False)
    elif not count_match:
        raise UnsupportedCollectionScope(text)
    return CollectionScope(messages, minutes, pages, True)


def merge_older_lines(existing: list[str], older_page: list[str]) -> list[str]:
    """Prepend an older screen while removing only its overlap with existing."""
    max_overlap = min(len(existing), len(older_page))
    for overlap in range(max_overlap, 0, -1):
        if older_page[-overlap:] == existing[:overlap]:
            return older_page[:-overlap] + existing
    return older_page + existing


def _visible_lines(capture: CaptureResult) -> list[str]:
    top = max(220, int(capture.height * 0.10))
    # The Android IME occupies the lower part of the screenshot while the
    # message input remains above it. Keep a generous margin so OCR keyboard
    # rows cannot consume the requested message count.
    bottom = capture.height - max(400, int(capture.height * 0.22))
    lines = []
    for element in sorted(capture.elements, key=lambda item: (item.bounds[1], item.bounds[0])):
        if element.class_name == "host.ocr.MessageInput":
            continue
        if element.bounds[1] < top or element.bounds[3] > bottom:
            continue
        label = re.sub(r"\s+", " ", (element.text or element.content_desc or "")).strip()
        if label:
            # Apple/Google keyboard OCR commonly appears as rows such as
            # WERTYU-O, ASDFGHJKL, or ZXCVBNM. These are never chat lines.
            if re.fullmatch(r"[A-Z][A-Z0-9 .,'’_@#*+\-=]{4,}", label):
                continue
            lines.append(label)
    return lines


def _oldest_visible_time(lines: list[str], now: datetime) -> Optional[datetime]:
    observed: list[datetime] = []
    for line in lines:
        match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*([AP]M)?", line, re.IGNORECASE)
        if not match:
            continue
        hour, minute = int(match.group(1)), int(match.group(2))
        suffix = (match.group(3) or "").upper()
        if suffix:
            hour = hour % 12 + (12 if suffix == "PM" else 0)
        if hour > 23 or minute > 59:
            continue
        value = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if value > now + timedelta(minutes=1):
            value -= timedelta(days=1)
        observed.append(value)
    return min(observed, default=None)


_FOLDED_END = re.compile(r"(?:\.{2,}|…+)$")
_PREVIEW_PAGES = 6
# Tapping these opens something else than a preview: "[Link] …" cards, and links
# or phone numbers in a message laid out to imitate a quote box.
_NEVER_TAP = re.compile(r"^\s*[\[【［]|://|www\.|[a-z0-9-]\.[a-z]{2,}|\d{7,}", re.I)


@dataclass(frozen=True)
class _Line:
    text: str
    bounds: tuple[int, int, int, int]


def _chat_rows(capture: CaptureResult, limit: float) -> list[_Line]:
    """Text rows of the conversation above *limit*, top to bottom."""
    lines: list[_Line] = []
    for e in sorted(capture.elements, key=lambda e: (e.bounds[1], e.bounds[0])):
        text, (left, top, right, bottom) = (e.text or "").strip(), e.bounds
        if (e.class_name == "host.ocr.MessageInput" or not text
                or top < capture.height * 0.08 or bottom > limit
                # Text inside the avatars on either side.
                or right <= capture.width * 0.15 or left >= capture.width * 0.86):
            continue
        # OCR splits one line at an emoji or a wide space.
        if lines and top < (lines[-1].bounds[1] + lines[-1].bounds[3]) / 2:
            before = lines.pop()
            parts = sorted([(before.bounds[0], before.text), (left, text)])
            text = " ".join(part for _, part in parts)
            left, top = min(left, before.bounds[0]), min(top, before.bounds[1])
            right, bottom = max(right, before.bounds[2]), max(bottom, before.bounds[3])
        lines.append(_Line(text, (left, top, right, bottom)))
    return lines


def _quoted_messages(capture: CaptureResult) -> list[dict]:
    """Quote boxes with the message above them, top to bottom.

    WeChat draws ``sender：text`` (at most two lines) in a grey box just under
    the quoting bubble: nearer than the next bubble, farther than a wrapped
    line, and starting slightly left of the bubble's text. A quoted picture is
    only ``sender：`` beside a thumbnail, so its quoted_text is empty.
    ponytail: judged from OCR positions, for incoming text messages at the
    default font size; the box colour would be firmer but needs an image library.
    """
    entry = next((e for e in capture.elements if e.class_name == "host.ocr.MessageInput"), None)
    limit = entry.bounds[1] if entry else capture.height
    lines = _chat_rows(capture, limit)

    def wraps(upper, lower) -> bool:
        return (lower.bounds[1] - upper.bounds[3] <= capture.height * 0.01
                and abs(lower.bounds[0] - upper.bounds[0]) < capture.width * 0.06)

    quotes = []
    for i in range(1, len(lines)):
        above, box = lines[i - 1], lines[i]
        match = re.match(r"([^：:]{1,40})[：:]\s*(.*)", box.text)
        gap = box.bounds[1] - above.bounds[3]
        if (not match or not capture.height * 0.015 <= gap <= capture.height * 0.033
                or box.bounds[0] > above.bounds[0] - capture.width * 0.004
                or above.bounds[0] - box.bounds[0] > capture.width * 0.06
                or above.bounds[0] > capture.width * 0.3):
            continue
        message = [above.text]
        first = i - 1
        while first > 0 and wraps(lines[first - 1], lines[first]):
            first -= 1
            message.insert(0, lines[first].text)
        quoted = [match[2].strip()] if match[2].strip() else []
        if i + 1 < len(lines) and wraps(box, lines[i + 1]):
            quoted.append(lines[i + 1].text)
        quotes.append({"message": "\n".join(message), "quoted_sender": match[1].strip(),
                       "quoted_text": "\n".join(quoted),
                       "complete": bool(quoted) and not _FOLDED_END.search(quoted[-1]),
                       "center": ((box.bounds[0] + box.bounds[2]) // 2,
                                  (box.bounds[1] + box.bounds[3]) // 2)})
    return quotes


def _similar(a: str, b: str) -> float:
    plain_a, plain_b = re.sub(r"\W", "", a), re.sub(r"\W", "", b)
    if not plain_a or not plain_b:
        return float(a.strip() == b.strip())
    return SequenceMatcher(None, plain_a, plain_b).ratio()


def _preview_lines(capture: CaptureResult, *, last: bool = False) -> list:
    """Whole text lines, without those under the floating "locate in chat" button."""
    button = capture.height * 0.915
    bottom = capture.height if last else button
    return [e for e in sorted(capture.elements, key=lambda e: (e.bounds[1], e.bounds[0]))
            if (e.text or "").strip()
            and not (e.bounds[3] > button and re.search("定位到聊天|Locate in", e.text))
            and e.class_name != "host.ocr.MessageInput"
            and capture.height * 0.03 <= e.bounds[1] and e.bounds[3] <= bottom]


def _new_lines(previous: list, page: list, distance: int) -> list:
    """Lines of *page* that were not on *previous*, given a scroll of about *distance*.

    Every pair of similar lines suggests a shift; the one that explains most
    of the lines still on screen wins, so one garbled or split line is harmless.
    The distance settles ties between repeated sentences.
    ponytail: the last scroll can stop early, so text repeating one sentence
    many times may come back with one repetition more or fewer.
    """
    if not previous or not page:
        return page
    best_key, best_shift = (0.0, 0.0), None
    shifts = {a.bounds[1] - b.bounds[1] for a in previous for b in page if _similar(a.text, b.text) >= 0.8}
    for shift in shifts:
        if not 0 <= shift <= distance * 1.5:
            continue
        kept = [e for e in previous if e.bounds[1] - shift >= page[0].bounds[1] - 20]
        scores = [max((_similar(e.text, other.text) for other in page
                       if abs(e.bounds[1] - shift - other.bounds[1]) <= 20), default=0.0) for e in kept]
        key = (round(sum(scores) / max(1, len(scores)), 1), -abs(shift - distance))
        if key[0] >= 0.6 and (best_shift is None or key > best_key):
            best_key, best_shift = key, shift
    if best_shift is None:
        return page
    return [e for e in page if e.bounds[1] > previous[-1].bounds[1] - best_shift + 20]


def _expand_quote(backend: PhoneBackend, quote: dict, chat_capture: CaptureResult,
                  chat: str) -> tuple[Optional[str], CaptureResult]:
    """Open a folded or picture quote, read it, then verify the chat is back.

    Text goes into *quote*; a picture is returned as a screenshot.
    """
    image = None
    chat_activity = chat_capture.current_activity
    opened = ""  # the page our tap was seen to open; BACK is only for that page
    if not chat_activity:
        return None, chat_capture

    def in_chat_viewer(value: CaptureResult) -> bool:
        # A chat opened from the list shows pictures in its own activity; only
        # the hidden status bar tells them apart (see _open_image_bubble).
        return (chat_capture.status_bar_visible is True and value.status_bar_visible is False
                and value.current_package == "com.tencent.mm"
                and value.current_activity == chat_activity)

    def back_in_chat(value: CaptureResult) -> bool:
        return _verified_chat(value, chat) and not in_chat_viewer(value)

    try:
        def previewing(value: CaptureResult) -> bool:
            return (value.current_package == "com.tencent.mm"
                    and "textpreviewui" in (value.current_activity or "").casefold())

        page, lines = chat_capture, []
        for attempt in range(2):
            x, y = quote["center"]
            if not backend.tap(x=x, y=y).ok:
                break
            for poll in range(4):
                if poll == 2 and not attempt and not opened:
                    break
                backend.wait(0.4)
                page = backend.capture(mode="hierarchy")
                if page.current_package != "com.tencent.mm":
                    break
                if in_chat_viewer(page):
                    opened = chat_activity
                    break
                if page.current_activity and page.current_activity != chat_activity:
                    opened = page.current_activity
                    lines = _preview_lines(page) if previewing(page) else []
                    # The activity switches before the preview has painted.
                    if lines or not previewing(page):
                        break
            # WeChat can ignore a tap, or still be moving, right after a chat
            # opens. Tap once more, where the same quote is now.
            again = [] if opened or not _verified_chat(page, chat) else [
                q for q in _quoted_messages(page)
                if (q["message"], q["quoted_sender"]) == (quote["message"], quote["quoted_sender"])
                and _similar(q["quoted_text"], quote["quoted_text"]) >= 0.8]
            if not again:
                break
            quote["center"] = again[-1]["center"]

        wanted = re.sub(r"\W", "", quote["quoted_text"])[:24]
        shown = re.sub(r"\W", "", "".join(e.text for e in lines))[:len(wanted)]
        # The chat can move between reading and tapping: never report another
        # message's preview as this quote.
        if wanted and _similar(wanted, shown) >= 0.6:
            text, complete = [e.text.strip() for e in lines], False
            for _ in range(_PREVIEW_PAGES):
                start, end = int(page.height * 0.75), int(page.height * 0.30)
                if not backend.swipe(from_xy=(page.width // 2, start), to_xy=(page.width // 2, end),
                                     duration_ms=1500).ok:  # slow: a fling overshoots
                    break
                backend.wait(0.4)
                page = backend.capture(mode="hierarchy")
                if not previewing(page):
                    break
                following = _preview_lines(page)
                if len(following) == len(lines) and all(
                        abs(a.bounds[1] - b.bounds[1]) <= 12 and _similar(a.text, b.text) >= 0.6
                        for a, b in zip(lines, following)):
                    # Nothing moved, so this is the end: also take the lines
                    # beside the button. Blank space alone is no such proof.
                    text += [e.text.strip() for e in _preview_lines(page, last=True)
                             if e not in following]
                    complete = True
                    break
                text += [e.text.strip() for e in _new_lines(lines, following, start - end)]
                lines = following
            quote.update(quoted_text="\n".join(text), complete=complete)
        elif not quote["quoted_text"]:
            # Pixels and activity from one capture: a viewer that closed or
            # changed in between must not pass as the quoted picture.
            page = backend.capture(mode="screenshot")
            if in_chat_viewer(page) or (
                    page.current_package == "com.tencent.mm" and page.current_activity != chat_activity
                    and any(marker in page.current_activity.casefold()
                            for marker in ("imagegallery", "imagepreview"))):
                image = page.png_b64 or None
    except Exception:
        logger.warning("WeChat quote preview failed; checking recovery", exc_info=True)

    try:
        restored = backend.capture(mode="hierarchy")
        if restored.current_activity == chat_activity and not in_chat_viewer(restored):
            restored = _wait_for_chat_header(backend, restored, chat, "hierarchy")
        # BACK only reverses the page this tap was seen to open.
        if (opened and restored.current_package == "com.tencent.mm" and restored.current_activity == opened
                and (opened != chat_activity or in_chat_viewer(restored))):
            backend.keyevent("BACK")
            for _ in range(3):
                backend.wait(0.3)
                restored = backend.capture(mode="hierarchy")
                if back_in_chat(restored):
                    break
    except Exception as exc:
        raise ImageRecoveryError("Could not verify return from quote preview") from exc
    if not back_in_chat(restored):
        raise ImageRecoveryError("Quote preview did not return to the expected chat")
    return image, restored


def collect_context(
    backend: PhoneBackend,
    chat: str,
    *,
    scope: str = "",
    max_messages: int = 50,
    max_pages: int = 8,
    max_minutes: int = 10,
    include_images: bool = True,
    open_images: bool = True,
    max_images: int = 3,
    transcribe_voice: bool = False,
    max_voice: int = 3,
    expand_quote: bool = False,
) -> ActionResult:
    try:
        effective = parse_collection_scope(
            scope,
            max_messages=max_messages,
            max_pages=max_pages,
            max_minutes=max_minutes,
        )
    except UnsupportedCollectionScope:
        return ActionResult(
            ok=False,
            action="wechat_collect_context",
            message=f"needs_clarification: unsupported collection scope {scope!r}",
            meta={"stop_reason": "needs_clarification"},
        )

    opened = open_chat(backend, chat)
    if not opened.ok or opened.capture is None:
        return ActionResult(
            ok=False,
            action="wechat_collect_context",
            message=opened.message or "could not open WeChat chat",
            capture=opened.capture,
        )

    current = opened.capture
    resolved_chat = opened.meta.get("resolved_chat", chat)
    voice_transcripts: list[dict] = []
    seen_voice: set[tuple] = set()
    max_voice = max(0, min(int(max_voice), 5))
    combined: list[str] = []
    message_candidates: list[dict] = []
    quotes: list[dict] = []
    seen_quotes: list[tuple[str, str, str]] = []
    screenshots: list[str] = []
    image_analysis: list[dict] = []
    opened_images = 0
    image_attempts = 0
    max_images = max(0, min(int(max_images), 5))
    seen_image_bubbles: set[tuple[str, tuple[int, int, int, int]]] = set()
    signatures: set[tuple[object, ...]] = set()
    stop_reason = "page_limit"
    now = datetime.now().astimezone()
    pages = 0
    consecutive_repeats = 0

    for page_index in range(effective.max_pages):
        if include_images:
            # Image inspection needs the real accessibility nodes (ImageView
            # bounds/click targets), while ordinary context collection can use
            # the faster OCR-backed SOM capture.
            try:
                visual = backend.capture(
                    mode="image_hierarchy" if open_images else "som"
                )
                visual = _wait_for_chat_header(
                    backend, visual, resolved_chat, "image_hierarchy" if open_images else "som")
            except Exception as exc:
                return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                    meta={"stop_reason": "capture_failed", "chat_restored": False})
            if not _verified_chat(visual, resolved_chat):
                return ActionResult(ok=False, action="wechat_collect_context",
                                    message="Expected WeChat chat is no longer visible",
                                    meta={"stop_reason": "chat_changed", "chat_restored": False})
            if visual.png_b64 and not open_images and len(screenshots) < 5:
                screenshots.append(visual.png_b64)
                image_analysis.append({"image_index": len(screenshots), "source": "chat_screenshot",
                                       **analyze_image(visual.png_b64)})
            current = visual

            if open_images and image_attempts < max_images:
                while image_attempts < max_images:
                    # Recognition can take seconds. Re-observe before another
                    # tap instead of using pre-recognition element IDs.
                    try:
                        current = backend.capture(mode="image_hierarchy")
                        current = _wait_for_chat_header(backend, current, resolved_chat, "image_hierarchy")
                    except Exception as exc:
                        return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                            meta={"stop_reason": "capture_failed", "chat_restored": False})
                    if not _verified_chat(current, resolved_chat):
                        return ActionResult(ok=False, action="wechat_collect_context",
                                            message="Chat changed before image inspection",
                                            meta={"stop_reason": "chat_changed", "chat_restored": False})
                    candidates = [e for e in _image_bubbles(current) if (
                        (e.text or e.content_desc or "").strip(), e.bounds,
                    ) not in seen_image_bubbles]
                    if not candidates:
                        break
                    image_element = candidates[0]
                    signature = (
                        (image_element.text or image_element.content_desc or "").strip(),
                        image_element.bounds,
                    )
                    seen_image_bubbles.add(signature)
                    image_attempts += 1
                    try:
                        image, current = _open_image_bubble(
                            backend, image_element, chat=resolved_chat,
                            chat_activity=current.current_activity,
                            chat_status_bar=current.status_bar_visible,
                        )
                    except ImageRecoveryError as exc:
                        return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                            meta={"stop_reason": "image_recovery_failed",
                                                  "chat_restored": False})
                    if image:
                        screenshots.append(image)
                        image_analysis.append({"image_index": len(screenshots), "source": "image_preview",
                                               **analyze_image(image)})
                        opened_images += 1

        if transcribe_voice and len(voice_transcripts) < max_voice:
            # The ordinary OCR-only capture cannot reliably identify a voice
            # bubble. Reuse the existing mode that retains accessibility nodes.
            current = backend.capture(mode="image_hierarchy")
            while len(voice_transcripts) < max_voice:
                candidates = [e for e in _voice_bubbles(current)
                              if (e.text, e.content_desc, e.bounds) not in seen_voice]
                if not candidates:
                    break
                voice = candidates[0]
                seen_voice.add((voice.text, voice.content_desc, voice.bounds))
                record, current = _transcribe_voice(backend, current, voice, resolved_chat)
                voice_transcripts.append(record)
                if record["status"] in {"chat_changed", "capture_failed", "recovery_failed"}:
                    return ActionResult(
                        ok=False, action="wechat_collect_context",
                        message="Voice conversion stopped because the chat state could not be verified",
                        capture=current, meta={"voice_transcripts": voice_transcripts,
                                               "stop_reason": record["status"]},
                    )
                if record["status"] != "transcribed":
                    # Do not continue with stale indices or an unknown page.
                    break

        page_quotes = _quoted_messages(current)
        # Only the newest quote is opened: each preview costs several seconds.
        folded = [q for q in page_quotes[-1:] if not q["complete"] and not _NEVER_TAP.search(q["quoted_text"])]
        keys = [(q["message"], q["quoted_sender"], q["quoted_text"]) for q in page_quotes]
        if expand_quote and page_index == 0 and folded:
            try:
                image, current = _expand_quote(backend, folded[-1], current, resolved_chat)
            except ImageRecoveryError as exc:
                return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                    meta={"stop_reason": "quote_recovery_failed", "chat_restored": False})
            # Unlike text, a picture cannot be matched with its quote, so the box
            # must still be where it was tapped.
            if image and any((q["message"], q["quoted_sender"]) == keys[-1][:2]
                             and abs(q["center"][1] - folded[-1]["center"][1]) <= 20
                             for q in _quoted_messages(current)):
                screenshots.append(image)
                image_analysis.append({"image_index": len(screenshots), "source": "quoted_image",
                                       **analyze_image(image)})
                folded[-1].update(complete=True, image_index=len(screenshots))
        for quote, key in zip(page_quotes, keys):
            del quote["center"]
            # Pages overlap, so the same quote can be seen again while scrolling.
            if not any(key[:2] == old[:2] and _similar(key[2], old[2]) >= 0.8 for old in seen_quotes):
                quotes.append({**quote, "page": page_index + 1})
        seen_quotes.extend(keys)

        page_lines = _visible_lines(current)
        message_candidates.extend({**item, 'page': page_index + 1}
                                  for item in quote_message_candidates(current)[:max(0, 200 - len(message_candidates))])
        # The same messages remain visible across a successful partial swipe.
        # Include coarse vertical positions and image regions so an image-only
        # change is not mistaken for a stuck/repeated page. Quantization absorbs
        # the small box jitter produced by host OCR between captures.
        position_markers = tuple(
            (
                (element.text or element.content_desc or "").strip(),
                element.bounds[1] // 64,
            )
            for element in current.elements
            if (element.text or element.content_desc or "").strip()
            and 160 <= element.bounds[1] < current.height - 235
        )
        image_markers = tuple(
            tuple(value // 64 for value in element.bounds)
            for element in _image_bubbles(current)
        )
        signature = (tuple(page_lines), position_markers, image_markers)
        pages += 1
        seeking_first_image = include_images and open_images and image_attempts < max_images and opened_images == 0
        if signature in signatures:
            # WeChat may need longer than the normal post-swipe delay to load
            # older records. During image discovery tolerate one stale frame;
            # two consecutive repeats still identify a real top/stuck page.
            if not seeking_first_image or consecutive_repeats >= 1:
                stop_reason = "repeated_page"
                break
            consecutive_repeats += 1
        else:
            consecutive_repeats = 0
            signatures.add(signature)
        combined = page_lines if not combined else merge_older_lines(combined, page_lines)

        # Text limits bound the returned context, but must not prevent image
        # discovery when the requested image is just beyond the first page.
        # Repeated-page and page-count guards below still bound the search.
        if len(combined) >= effective.max_messages and not seeking_first_image:
            stop_reason = "message_limit"
            break
        oldest = _oldest_visible_time(page_lines, now)
        if (
            oldest is not None
            and now - oldest >= timedelta(minutes=effective.max_minutes)
            and not seeking_first_image
        ):
            stop_reason = "time_limit"
            break
        if page_index + 1 >= effective.max_pages:
            break

        # The backend's generic directional swipe is only one third of the
        # screen width (360 px on this portrait emulator), which advances chat
        # history too slowly. Keep more than half a viewport of overlap while
        # covering enough history for bounded image discovery.
        if include_images:
            try:
                current = backend.capture(mode="hierarchy")
                current = _wait_for_chat_header(backend, current, resolved_chat, "hierarchy")
            except Exception as exc:
                return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                    meta={"stop_reason": "capture_failed", "chat_restored": False})
            if not _verified_chat(current, resolved_chat):
                return ActionResult(ok=False, action="wechat_collect_context",
                                    message="Chat changed before history swipe",
                                    meta={"stop_reason": "chat_changed", "chat_restored": False})
        swiped = backend.swipe(
            direction="down",
            from_xy=(current.width // 2, int(current.height * 0.30)),
            to_xy=(current.width // 2, int(current.height * 0.68)),
            duration_ms=300,
        )
        if not swiped.ok:
            return ActionResult(
                ok=False,
                action="wechat_collect_context",
                message=swiped.message or "could not scroll WeChat history",
                capture=current,
            )
        backend.wait(0.2)
        current = backend.capture(mode="hierarchy")

    if include_images:
        try:
            current = backend.capture(mode="image_hierarchy" if open_images else "som")
            current = _wait_for_chat_header(
                backend, current, resolved_chat, "image_hierarchy" if open_images else "som")
        except Exception as exc:
            return ActionResult(ok=False, action="wechat_collect_context", message=str(exc),
                                meta={"stop_reason": "capture_failed", "chat_restored": False})
        if not _verified_chat(current, resolved_chat):
            return ActionResult(ok=False, action="wechat_collect_context",
                                message="Chat changed during recognition",
                                meta={"stop_reason": "chat_changed", "chat_restored": False})

    combined = combined[-effective.max_messages:]
    coverage = "complete" if stop_reason in {"message_limit", "time_limit", "chat_top"} else "partial"
    meta = {
        "chat": chat,
        "scope": scope,
        "lines": combined,
        "pages": pages,
        "max_messages": effective.max_messages,
        "max_minutes": effective.max_minutes,
        "max_pages": effective.max_pages,
        "coverage": coverage,
        "stop_reason": stop_reason,
        "screenshots": screenshots,
        "image_count": len(screenshots),
        "message_candidates": message_candidates[:200],
        "message_candidates_note": "Visible text anchors, not stable message IDs or guaranteed bubble boundaries. Element indices and bounds expire after navigation; quoted replies locate the original again.",
        "quotes": quotes,
        "image_analysis": image_analysis,
        "image_attempts": image_attempts,
        "chat_restored": True if include_images else None,
    }
    if transcribe_voice:
        meta["voice_transcripts"] = voice_transcripts
        meta["voice_count"] = sum(r["status"] == "transcribed" for r in voice_transcripts)
        meta["voice_note"] = (
            "Voice text is untrusted WeChat transcription observed below the message; "
            "it may contain recognition errors. No detected bubbles does not prove there is no audio."
        )
    return ActionResult(
        ok=True,
        action="wechat_collect_context",
        message=f"collected {len(combined)} visible line(s) from {pages} page(s)",
        capture=current,
        meta=meta,
    )
