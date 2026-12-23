"""Find messages that arrived while a WeChat chat was already on screen.

WeChat posts no notification for the chat being viewed, so the only trace of
such a message is the screen itself. Compare the chat as it was opened with
the chat just before leaving it.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from .backend import CaptureResult
from .wechat_context import _chat_rows, _similar

_TIME_ROW = re.compile(r"(?:\S+ )?\d{1,2}:\d{2}(?:\s*[AP]M)?", re.I)


def _plain(text: str) -> str:
    return re.sub(r"\W", "", text)


def _message_rows(capture: CaptureResult) -> list:
    """Rows of the conversation itself, above the composer or keyboard."""
    rows = _chat_rows(capture, capture.height * 0.9)
    keys = [e.bounds[0] for e in capture.elements
            if len((e.text or "").strip()) == 1
            and capture.height * 0.68 <= e.bounds[1] <= capture.height * 0.87]
    if len(keys) >= 5 and max(keys) - min(keys) > capture.width / 2:
        rows = [r for r in rows if r.bounds[3] <= capture.height * 0.565]
    return [r for r in rows if not _TIME_ROW.fullmatch(r.text)]


def without_text(rows: list[str], text: str) -> list[int]:
    """Indices of *rows* left after removing one copy of *text*, wrapped over them."""
    rest, started, left = _plain(text), False, []
    for index, value in enumerate(rows):
        plain = _plain(value)
        window = rest[:len(plain) + 8]
        blocks = SequenceMatcher(None, window, plain, autojunk=False).get_matching_blocks() if plain else []
        if plain and window and sum(b.size for b in blocks) >= 0.7 * len(plain):
            rest = rest[max(b.a + b.size for b in blocks if b.size):]
            started = True
        elif plain or not started:
            left.append(index)
    return left


def missed_text(before: CaptureResult, after: CaptureResult, sent: list[str]) -> str:
    """Text other people added between two captures of one chat; '' when unsure."""
    old, new = _message_rows(before), _message_rows(after)
    if not old or not new:
        return ""
    top, bottom = after.height * 0.1, max(r.bounds[3] for r in new)
    best_key, best_shift = (0.0, 0), None
    # Messages only append, so everything already there moved by one shift:
    # up as the chat grows, down when the keyboard closes.
    for shift in {a.bounds[1] - b.bounds[1] for a in old for b in new
                  if abs(a.bounds[0] - b.bounds[0]) <= after.width * 0.05
                  and _similar(a.text, b.text) >= 0.8}:
        kept = [r for r in old if r.bounds[1] - shift >= top and r.bounds[3] - shift <= bottom + 20]
        scores = [max((_similar(r.text, other.text) for other in new
                       if abs(r.bounds[1] - shift - other.bounds[1]) <= 20), default=0.0) for r in kept]
        key = (round(sum(scores) / max(1, len(scores)), 1), -abs(shift))
        if key[0] >= 0.6 and (best_shift is None or key > best_key):
            best_key, best_shift = key, shift
    if best_shift is None:
        return ""
    added = [r for r in new if r.bounds[1] > old[-1].bounds[1] - best_shift + 20]
    # Incoming text starts at a fixed left edge. Our short bubbles do not, but
    # our long ones fill the width and have to be recognised as sent text.
    # ponytail: text only. A picture or sticker alone leaves no text to find.
    incoming = [r.text for r in added if after.width * 0.14 <= r.bounds[0] <= after.width * 0.24]
    ours = [r.text for r in added if r.bounds[0] > after.width * 0.24]
    for text in sent:
        left = without_text(ours, text)
        if len(left) < len(ours):
            ours = [ours[i] for i in left]
        else:
            incoming = [incoming[i] for i in without_text(incoming, text)]
    return "\n".join(incoming)
