"""Reading the message someone quoted. Synthetic text, real layout distances."""
import json

import pytest

from plugins.phone_events import adapter
from plugins.phone_use import tool, wechat_context
from plugins.phone_use.backend import ActionResult, CaptureResult, UIElement
from plugins.phone_use.wechat_context import collect_context

CHAT_ACTIVITY = '.ui.chatting.variants.ChattingMainUI'
FULL = [f'第{n}条安排是在{n}号楼集合' for n in range(1, 41)]
PITCH = 133


def text(index, value, left, top, right=880, height=50):
    return UIElement(index=index, class_name='host.ocr.Text', text=value,
                     bounds=(left, top, right, top + height), clickable=True)


def folded_quote():
    return [text(3, '这条呢', 202, 906, 342),
            text(4, 'Alice：第1条安排是在1号楼集合', 188, 1018, 837, 43),
            text(5, '第2条安排是在2号...', 212, 1076)]


class Phone:
    def __init__(self, messages=None, full=FULL, opens='.ui.chatting.TextPreviewUI', back_works=True):
        self.messages = folded_quote() if messages is None else messages
        self.full, self.opens, self.back_works = full, opens, back_works
        self.activity, self.offset, self.calls = CHAT_ACTIVITY, 0, []
        self.tap_opens, self.blank_frames, self.garble = True, 0, {}

    def launch_app(self, package):
        return ActionResult(ok=True, action='launch_app')

    def wait(self, seconds):
        self.calls.append(('wait', seconds))
        return ActionResult(ok=True, action='wait')

    def capture(self, mode='hierarchy'):
        if self.activity == CHAT_ACTIVITY:
            elements = [text(1, 'Example Chat', 432, 107, 638), *self.messages,
                        UIElement(index=9, class_name='host.ocr.MessageInput', bounds=(110, 2165, 720, 2325))]
        elif 'gallery' in self.activity:
            elements = []
        else:
            elements = [] if self.blank_frames > 0 else [
                        text(n + 1, self.garble.get((n, self.offset > 0), line), 80, 190 + n * PITCH - self.offset, height=75)
                        for n, line in enumerate(self.full) if line
                        and -40 < 190 + n * PITCH - self.offset < 2390]
            self.blank_frames -= 1
            elements.append(text(99, '定位到聊天位置＞', 128, 2253, 391, 43))
            # The OCR backend adds a composer region to every WeChat screen.
            elements.append(UIElement(index=98, class_name='host.ocr.MessageInput',
                                      text='[WeChat message input]', bounds=(110, 2165, 720, 2325)))
        return CaptureResult(mode=mode, width=1080, height=2400, elements=elements,
                             current_package='com.tencent.mm', current_activity=self.activity.removesuffix(' gallery'),
                             status_bar_visible=self.activity == CHAT_ACTIVITY,
                             png_b64=f'screen:{self.activity}' if mode == 'screenshot' else None)

    def tap(self, *, x=None, y=None, element=None):
        self.calls.append(('tap', x, y))
        if self.tap_opens and any(188 <= x <= m.bounds[2] and m.bounds[1] <= y <= m.bounds[3]
                                  for m in self.messages if '：' in m.text):
            self.activity = self.opens
        return ActionResult(ok=True, action='tap')

    def swipe(self, *, from_xy, to_xy, **kwargs):
        self.calls.append(('swipe',))
        if self.activity != CHAT_ACTIVITY:
            end = max(0, 190 + len(self.full) * PITCH - 2350)
            self.offset = min(end, self.offset + from_xy[1] - to_xy[1])
        return ActionResult(ok=True, action='swipe')

    def keyevent(self, key):
        self.calls.append(('key', key))
        if key == 'BACK' and self.back_works:
            self.activity = CHAT_ACTIVITY
        return ActionResult(ok=True, action='keyevent')


def taps(phone):
    return [call for call in phone.calls if call[0] == 'tap']


def read(phone, **kwargs):
    return collect_context(phone, 'Example Chat', include_images=False, max_pages=1, **kwargs)


def test_quote_is_labelled_and_linked_to_the_message_that_quotes_it():
    phone = Phone()
    result = read(phone)
    assert result.ok
    assert result.meta['quotes'] == [{
        'message': '这条呢', 'quoted_sender': 'Alice',
        'quoted_text': '第1条安排是在1号楼集合\n第2条安排是在2号...', 'complete': False, 'page': 1}]
    assert taps(phone) == [], 'existing callers must not get extra taps'


@pytest.mark.parametrize('messages', [
    # Two separate bubbles from one person: farther apart than a quote box.
    [text(3, '好的', 202, 906, 342), text(4, '注意：明天带伞...', 202, 1038)],
    # A group member's name label sits left of the bubble text under it.
    [text(3, 'Bob', 170, 906, 260, 36), text(4, '注意：明天带伞...', 202, 995)],
    # Wrapped lines of one bubble.
    [text(3, '提醒一下', 202, 906), text(4, '注意：明天带伞...', 202, 968)],
])
def test_ordinary_messages_with_a_colon_are_not_quotes(messages):
    phone = Phone(messages)
    result = read(phone, expand_quote=True)
    assert result.ok and result.meta['quotes'] == [] and taps(phone) == []


def test_folded_quote_is_opened_scrolled_and_closed():
    phone = Phone()
    result = read(phone, expand_quote=True)
    assert result.ok
    quote = result.meta['quotes'][0]
    assert quote['quoted_text'].split('\n') == FULL
    assert quote['complete'] is True
    assert phone.activity == CHAT_ACTIVITY
    assert phone.calls.count(('key', 'BACK')) == 1
    assert '这条呢' in result.meta['lines']
    # An open preview is closed at once, not mistaken for a chat behind a banner.
    assert ('wait', 1.0) not in phone.calls


def test_repeated_sentences_do_not_end_the_scroll_early_or_run_forever():
    full = ['重复的句子', '还是这一句', '第三句话在这'] * 10
    messages = [text(3, '这条呢', 202, 906, 342), text(4, 'Alice：重复的句子还是这一...', 188, 1018)]
    result = read(Phone(messages, full), expand_quote=True)
    lines = result.meta['quotes'][0]['quoted_text'].split('\n')
    # The last scroll stops early, where a repeat looks the same at two offsets:
    # the wording is exact, the count can be off by one repetition.
    assert lines == (full + full)[:len(lines)]
    assert abs(len(lines) - len(full)) <= 3
    assert result.meta['quotes'][0]['complete'] is True


def test_very_long_quote_stops_at_the_limit_and_says_it_is_incomplete():
    full = [f'第{n}条安排是在{n}号楼集合' for n in range(1, 300)]
    phone = Phone(full=full)
    quote = read(phone, expand_quote=True).meta['quotes'][0]
    lines = quote['quoted_text'].split('\n')
    assert quote['complete'] is False
    assert lines == full[:len(lines)] and len(lines) > 30
    assert phone.activity == CHAT_ACTIVITY


def test_short_quote_is_read_without_tapping():
    phone = Phone([text(3, '这条呢', 202, 906, 342), text(4, 'Alice：明天三点', 188, 1018)])
    result = read(phone, expand_quote=True)
    assert result.meta['quotes'][0]['quoted_text'] == '明天三点'
    assert result.meta['quotes'][0]['complete'] is True
    assert taps(phone) == []


@pytest.mark.parametrize('opens,full', [
    ('.plugin.webview.ui.tools.WebViewUI', FULL),
    ('.ui.chatting.TextPreviewUI', ['完全无关的另一段文字内容'] * 5),
])
def test_wrong_page_is_closed_and_never_reported_as_the_quote(opens, full):
    phone = Phone(opens=opens, full=full)
    result = read(phone, expand_quote=True)
    assert result.ok and phone.activity == CHAT_ACTIVITY
    assert result.meta['quotes'][0]['quoted_text'].endswith('...')
    assert result.meta['quotes'][0]['complete'] is False


def test_unverified_return_to_the_chat_is_a_failure():
    result = read(Phone(back_works=False), expand_quote=True)
    assert not result.ok
    assert result.meta['chat_restored'] is False


GALLERY = '.ui.chatting.gallery.ImageGalleryUI'
IN_CHAT_VIEWER = CHAT_ACTIVITY + ' gallery'  # same activity to Android, status bar hidden


def quoted_picture():
    """WeChat draws only ``sender：`` with a thumbnail beside it."""
    return [text(3, '这张怎么样', 202, 861, 433), text(4, 'Alice：', 187, 985, 374, 42)]


@pytest.fixture
def analyzed(monkeypatch):
    monkeypatch.setattr(wechat_context, 'analyze_image', lambda png: {'status': 'complete', 'text': []})


@pytest.mark.parametrize('viewer', [GALLERY, IN_CHAT_VIEWER])
def test_quoted_picture_is_opened_and_returned_with_its_message(analyzed, viewer):
    phone = Phone(quoted_picture(), opens=viewer)
    result = read(phone, expand_quote=True)
    assert result.ok and phone.activity == CHAT_ACTIVITY
    assert result.meta['quotes'] == [{
        'message': '这张怎么样', 'quoted_sender': 'Alice', 'quoted_text': '',
        'complete': True, 'image_index': 1, 'page': 1}]
    assert result.meta['screenshots'] == [f'screen:{viewer}']
    assert result.meta['image_analysis'][0]['source'] == 'quoted_image'


def test_quoted_picture_reaches_the_agent_when_images_are_disabled(analyzed):
    response = tool._dispatch(Phone(quoted_picture(), opens=GALLERY), 'wechat_collect_context',
                              {'chat': 'Example Chat', 'max_pages': 1, 'include_images': False})
    images = [part for part in response['content'] if part['type'] == 'image_url']
    assert len(images) == 1 and response['meta']['image_count'] == 1


@pytest.mark.parametrize('opens', [CHAT_ACTIVITY, '.plugin.webview.ui.tools.WebViewUI'])
def test_quoted_picture_that_does_not_open_is_not_claimed(opens):
    phone = Phone(quoted_picture(), opens=opens)
    result = read(phone, expand_quote=True)
    assert result.ok and phone.activity == CHAT_ACTIVITY
    assert result.meta['quotes'][0]['complete'] is False
    assert 'image_index' not in result.meta['quotes'][0]
    assert result.meta['screenshots'] == []


def test_picture_is_not_attached_when_the_chat_moved_before_the_tap(analyzed):
    phone = Phone(quoted_picture(), opens=GALLERY)
    tap = phone.tap

    def moved(**kwargs):
        # A new message pushed everything up, so another picture was under the tap.
        result = tap(**kwargs)
        phone.messages = [text(3, '这张怎么样', 202, 661, 433), text(4, 'Alice：', 187, 785, 374, 42),
                          text(5, '另一张', 202, 1200, 400)]
        return result

    phone.tap = moved
    result = read(phone, expand_quote=True)
    assert result.ok and result.meta['screenshots'] == []
    assert result.meta['quotes'][0]['complete'] is False


def test_a_bubble_that_only_ends_in_a_colon_is_not_a_quote():
    messages = [text(3, '好的', 202, 861, 433), text(4, '注意：', 202, 985, 374, 42)]
    assert read(Phone(messages), expand_quote=True).meta['quotes'] == []


def test_only_the_newest_folded_quote_is_opened():
    older = [text(6, '那这个', 202, 400, 342), text(7, 'Bob：别的内容很长很长...', 188, 512)]
    phone = Phone(older + folded_quote())
    quotes = read(phone, expand_quote=True).meta['quotes']
    assert [q['complete'] for q in quotes] == [False, True]
    assert sum(c[0] == 'tap' for c in phone.calls) == 1


def test_agent_tool_expands_the_folded_quote():
    payload = json.loads(tool._dispatch(Phone(), 'wechat_collect_context', {'chat': 'Example Chat'}))
    assert payload['quotes'][0]['complete'] is True


@pytest.mark.parametrize('prompt', [
    adapter._PHONE_DATA_CHANNEL_PROMPT, adapter._GROUP_PARTICIPATION_PROMPT,
    adapter._PRIVATE_PARTICIPATION_PROMPT])
def test_agent_is_told_notifications_omit_the_quote(prompt):
    assert 'never include the message someone quoted' in prompt
    assert 'quoted_text' in prompt and 'image_index' in prompt
    assert 'never mention text recognition' in prompt
    assert 'can be imitated' in prompt


def test_blank_lines_inside_a_quote_do_not_end_it():
    full = FULL[:8] + [''] * 10 + FULL[8:20]
    quote = read(Phone(full=full), expand_quote=True).meta['quotes'][0]
    assert quote['quoted_text'].split('\n') == FULL[:20]
    assert quote['complete'] is True


def test_one_garbled_line_does_not_repeat_the_page():
    phone = Phone()
    phone.garble = {(11, True): 'l|I'}
    lines = read(phone, expand_quote=True).meta['quotes'][0]['quoted_text'].split('\n')
    assert lines == FULL


def test_preview_that_paints_late_is_still_read():
    phone = Phone()
    phone.blank_frames = 2
    assert read(phone, expand_quote=True).meta['quotes'][0]['complete'] is True


def test_tap_ignored_while_the_chat_is_still_moving_is_repeated_where_the_quote_is_now():
    phone = Phone()
    tap, first = phone.tap, []

    def settling(*, x, y):
        if not first:
            first.append(y)
            phone.messages = [text(m.index, m.text, m.bounds[0], m.bounds[1] - 300, m.bounds[2],
                                   m.bounds[3] - m.bounds[1]) for m in phone.messages]
            return ActionResult(ok=True, action='tap')
        phone.activity = phone.opens if 700 < y < 830 else phone.activity
        return tap(x=x, y=y)

    phone.tap = settling
    assert read(phone, expand_quote=True).meta['quotes'][0]['complete'] is True


def test_same_question_twice_keeps_both_quotes():
    older = [text(6, '这条呢', 202, 400, 342), text(7, 'Alice：另外一条旧的消息...', 188, 512)]
    quotes = read(Phone(older + folded_quote()), expand_quote=True).meta['quotes']
    assert [q['complete'] for q in quotes] == [False, True]


def test_back_is_not_pressed_when_the_tap_opened_nothing():
    phone = Phone()
    phone.tap_opens = False
    result = read(phone, expand_quote=True)
    assert result.ok and result.meta['quotes'][0]['complete'] is False
    assert ('key', 'BACK') not in phone.calls


@pytest.mark.parametrize('quoted', [
    '[链接] 一篇很长的文章标题...', '【小程序】 某个服务名称很长...', '［文件］ 很长的文件名...',
    # A message can imitate a quote box with an indent and a blank line.
    '点这里 https://example.com/a/b...', '看看 example.com/login 这个...', '打这个电话 13800000000 ...'])
def test_quoted_links_and_programs_are_labelled_but_never_opened(quoted):
    phone = Phone([text(3, '这个呢', 202, 906, 342), text(4, f'Alice：{quoted}', 188, 1018)])
    result = read(phone, expand_quote=True)
    assert result.meta['quotes'][0]['quoted_text'] == quoted
    assert taps(phone) == []


def test_emoji_gaps_and_avatar_text_do_not_hide_a_quote():
    messages = [text(3, '这条', 202, 906, 300), text(4, '呢', 380, 908, 430),
                text(5, '16', 45, 960, 80, 30), text(6, 'Alice：明天三点', 188, 1018)]
    quotes = read(Phone(messages)).meta['quotes']
    assert [(q['message'], q['quoted_text']) for q in quotes] == [('这条 呢', '明天三点')]


def test_agent_opens_the_quote_even_when_it_names_a_scope():
    # Seen live: the model asks for the last 10 messages just to read one question.
    payload = json.loads(tool._dispatch(Phone(), 'wechat_collect_context', {
        'chat': 'Example Chat', 'scope': '最近10条', 'max_pages': 1}))
    assert payload['quotes'][0]['complete'] is True


def test_older_folded_quote_is_not_opened_when_the_newest_quote_is_readable():
    older = [text(6, '那这个', 202, 400, 342), text(7, 'Bob：别的内容很长很长...', 188, 512)]
    phone = Phone(older + [text(3, '这条呢', 202, 906, 342), text(4, 'Alice：明天三点', 188, 1018)])
    assert read(phone, expand_quote=True).ok
    assert taps(phone) == []
