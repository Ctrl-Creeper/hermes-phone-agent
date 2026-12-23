"""Messages that arrive while the agent has their chat on screen."""
import asyncio
from types import SimpleNamespace

import pytest

from plugins.phone_events import adapter
from plugins.phone_events.event_filter import PhoneEvent
from plugins.phone_events.participation import ConversationBatch, ParticipationSettings
from plugins.phone_use import tool, wechat
from plugins.phone_use.backend import ActionResult, CaptureResult, UIElement
from plugins.phone_use.policy import PolicyDecision
from plugins.phone_use.wechat_missed import missed_text

_REAL_PREOPEN = tool.preopen_wechat_chat
CHAT = 'Example Chat'
TRUSTED = PolicyDecision(behavior='auto', instruction_source=True,
                         allowed_actions=frozenset({'wechat_reply', 'wechat_collect_context'}))


def row(value, top, left=202, right=700):
    return UIElement(index=top, class_name='host.ocr.Text', text=value, bounds=(left, top, right, top + 50))


def screen(*rows, keyboard=False):
    elements = [row(CHAT, 107, 432), *rows,
                UIElement(index=9, class_name='host.ocr.MessageInput', text='[WeChat message input]',
                          bounds=(110, 2165, 720, 2325))]
    if keyboard:
        elements += [UIElement(index=3000 + i, class_name='host.ocr.Text', text=key,
                               bounds=(34 + i * 108, 1698, 74 + i * 108, 1748))
                     for i, key in enumerate('QWERTYUIOP')]
    return CaptureResult(mode='hierarchy', width=1080, height=2400, elements=elements,
                         current_package='com.tencent.mm')


BEFORE = screen(row('昨天那个文件发你了', 400), row('收到', 550, 760, 860), row('会议改到几点了', 700))


def test_message_that_arrived_before_our_reply_is_found():
    after = screen(row('昨天那个文件发你了', 200), row('收到', 350, 760, 860), row('会议改到几点了', 500),
                   row('这条呢', 650), row('改到三点，地点还是老地方', 800, 198, 878), keyboard=True)
    assert missed_text(BEFORE, after, ['改到三点，地点还是老地方']) == '这条呢'


def test_message_that_arrived_after_our_reply_is_found():
    after = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('下午的', 650, 700, 860), row('那帮我看看', 800),
                   row('谢谢', 950))
    assert missed_text(BEFORE, after, ['下午的']) == '那帮我看看\n谢谢'


def test_message_is_found_when_the_keyboard_closed_in_between():
    before = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), keyboard=True)
    after = screen(row('收到', 1150, 760, 860), row('会议改到几点了', 1300), row('这条呢', 1450))
    assert missed_text(before, after, []) == '这条呢'


def test_scrolling_up_into_history_is_not_new_messages():
    after = screen(row('更早的消息', 400), row('昨天那个文件发你了', 1400), row('收到', 1550, 760, 860),
                   row('会议改到几点了', 1700))
    assert missed_text(BEFORE, after, []) == ''


@pytest.mark.parametrize('after, sent', [
    (BEFORE, []),
    # Our own reply, wrapped by WeChat and misread a little, fills the row width.
    (screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('这个周末大家先去东门集合然后', 650, 233, 878),
            row('再一起坐车，不过出发的时间还', 709, 233, 878), row('没定。', 768, 233, 307)),
     ['这个周末大家先去东门集合然后再一起坐车，不过出发的时间还没定。']),
    (screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('8:21 PM', 600, 477, 600), row('8:21 PM', 640)), []),
    # Keyboard rows and a draft are below the visible conversation.
    (screen(row('收到', 550, 760, 860), row('会议改到几点了', 700), row('草稿内容', 1420), keyboard=True), []),
])
def test_nothing_is_invented(after, sent):
    assert missed_text(BEFORE, after, sent) == ''


def test_screens_that_do_not_line_up_give_nothing():
    # The agent left the chat scrolled up in old history.
    assert missed_text(BEFORE, screen(row('完全不同的旧消息', 400), row('另外一段历史', 600)), []) == ''


def test_same_words_from_both_sides_keep_the_incoming_copy():
    after = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('好的', 650, 202, 300),
                   row('好的', 800, 780, 860))
    assert missed_text(BEFORE, after, ['好的']) == '好的'


def test_a_lone_question_mark_is_a_message():
    after = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('？', 650, 202, 240))
    assert missed_text(BEFORE, after, []) == '？'


# ── the second look ──────────────────────────────────────────────────────

@pytest.fixture
def phone(monkeypatch):
    state = SimpleNamespace(screen=BEFORE, calls=[])

    class Backend:
        def keyevent(self, key):
            state.calls.append(key)
            return ActionResult(ok=True, action='keyevent')

        def capture(self, mode='hierarchy'):
            state.calls.append('look')
            return state.screen

    monkeypatch.setattr(tool, '_get_backend', lambda: Backend())
    monkeypatch.setattr(tool, 'open_visible_wechat_chat', lambda b, chat: ActionResult(
        ok=True, action='wechat_open_chat', capture=BEFORE))
    monkeypatch.setattr(wechat, '_open_reply_chat', None)
    monkeypatch.setattr(tool, '_watched_chats', [])
    return state


def opened():
    preopen = _REAL_PREOPEN(CHAT, TRUSTED)
    preopen._thread.join(5)
    return preopen


AFTER = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500), row('这条呢', 650), row('下午的', 800, 700, 860))


def test_chat_is_checked_before_home_when_the_agent_replied(phone):
    preopen = opened()
    wechat._reusable_open_chat(tool._get_backend(), CHAT)  # the reply used the chat
    phone.calls.clear()
    phone.screen = AFTER
    tool.return_phone_home()
    assert phone.calls[:2] == ['look', 'HOME']
    assert preopen.finish() == '这条呢'


def test_chat_is_checked_before_home_when_the_agent_stayed_silent(phone):
    preopen = opened()
    phone.screen = AFTER
    phone.calls.clear()
    assert preopen.finish() == '这条呢'
    assert phone.calls == ['look', 'HOME']


def test_own_long_reply_sent_by_the_live_path_is_not_a_new_message(phone, monkeypatch, tmp_path):
    from plugins.phone_use import delivery
    reply = '这个周末大家先去东门集合然后再一起坐车，不过出发的时间还没定。'

    def send(backend, chat, text, *, on_delivery, **kwargs):
        on_delivery('attempted')
        on_delivery('confirmed')
        return ActionResult(ok=True, action='wechat_reply', meta={'delivery_attempted': True})

    monkeypatch.setattr(delivery, 'state_directory', lambda: tmp_path)
    monkeypatch.setattr(tool, 'reply_to_wechat', send)
    monkeypatch.setattr(tool, '_resolve_android_serial', lambda *a: 'offline')
    preopen = opened()
    tool._durable_wechat_reply(tool._get_backend(), {'chat': CHAT, 'text': reply}, 'identity')
    phone.screen = screen(row('收到', 350, 760, 860), row('会议改到几点了', 500),
                          row('这个周末大家先去东门集合然后', 650, 233, 878),
                          row('再一起坐车，不过出发的时间还', 709, 233, 878), row('没定。', 768, 233, 307))
    assert preopen.finish() == ''


def test_overlapping_chats_are_each_compared_with_their_own_start(phone, monkeypatch):
    def page(title, *rows):
        capture = screen(*rows)
        capture.elements[0] = row(title, 107, 432)
        return capture

    starts = {'Alice Smith': page('Alice Smith', row('明天几点开会', 500)), '周末小队': page('周末小队', row('这个报错怎么修', 500))}
    monkeypatch.setattr(tool, 'open_visible_wechat_chat', lambda b, chat: ActionResult(
        ok=True, action='wechat_open_chat', capture=starts[chat]))
    first, second = _REAL_PREOPEN('Alice Smith', TRUSTED), None
    first._thread.join(5)
    second = _REAL_PREOPEN('周末小队', TRUSTED)
    second._thread.join(5)
    # A's turn ends while B is on screen, then B's own turn ends.
    phone.screen = page('周末小队', row('这个报错怎么修', 500), row('日志我贴一下', 650))
    tool.return_phone_home()
    assert first.finish() == ''
    phone.screen = page('周末小队', row('这个报错怎么修', 500), row('日志我贴一下', 650), row('还有第二句话', 800))
    tool.return_phone_home()
    assert second.finish() == '日志我贴一下\n还有第二句话'
    assert tool._watched_chats == []


def test_pause_between_check_and_capture_reads_nothing(phone, monkeypatch):
    from plugins.phone_use.pause import pause_gate
    preopen = opened()
    backend, real = tool._get_backend(), tool.pause_gate.ensure_active
    calls = []

    def pausing(generation=None):
        calls.append(generation)
        if len(calls) == 2:
            pause_gate.pause()
        return real(generation) if generation is not None else real()

    monkeypatch.setattr(pause_gate, 'ensure_active', pausing)
    phone.calls.clear()
    try:
        preopen.look_for_missed(backend)
    finally:
        pause_gate.resume()
    assert phone.calls == []


def test_another_chat_on_screen_is_not_read(phone):
    preopen = opened()
    phone.screen = CaptureResult(mode='hierarchy', width=1080, height=2400, current_package='com.tencent.mm',
                                 elements=[row('Other Person', 107, 432), *AFTER.elements[1:]])
    assert preopen.finish() == ''


def test_failed_look_still_returns_home(phone):
    preopen = opened()
    phone.screen = None
    assert preopen.finish() == ''
    assert phone.calls[-1] == 'HOME'


# ── handing it back to the agent ─────────────────────────────────────────

def recover(missed, kind='private', recovered=0, waiting=''):
    event = PhoneEvent('notification', 'com.tencent.mm', title=CHAT, body='会议改到几点了', timestamp=1.0,
                       meta={'conversation_title': CHAT, 'conversation_type': kind, 'notification_key': 'k',
                             '_transport': 'helper_socket', '_recovered': recovered})
    batch = ConversationBatch(lane='lane', events=(event,), decisions=(), invited=True, metrics={},
                              conversation_type=kind, missed=missed,
                              policy_inputs=({'title': CHAT, 'body': event.body},))
    received = []
    settings = ParticipationSettings.from_config(
        {'enabled': True, 'mention_names': ['Owner'], 'titles': [CHAT]}) if kind == 'group' else ParticipationSettings()
    owner = SimpleNamespace(_group_settings=settings, _on_raw_event=received.append,
                            **{f'_{kind}_participation': SimpleNamespace(waiting_text=lambda lane: waiting)})
    adapter.PhoneEventAdapter._recover_missed(owner, batch)
    return received


def test_missed_private_message_is_handled_like_a_notification():
    (event,) = recover('这条呢')
    assert (event.body, event.title, event.package) == ('这条呢', CHAT, 'com.tencent.mm')
    assert event.timestamp > 1.0 and event.meta['_recovered'] == 1
    assert event.meta['conversation_type'] == 'private'


def test_missed_group_chatter_is_left_alone_but_a_mention_is_not():
    assert recover('今天天气不错', 'group') == []
    assert len(recover('@Owner 帮我看看', 'group')) == 1


def test_message_a_notification_already_delivered_is_not_repeated():
    assert recover('这条呢', waiting='这条呢') == []
    assert recover('这条呢\n还有这个', waiting='这条呢')[0].body == '还有这个'


def test_redacted_notification_still_counts_as_delivered():
    from plugins.phone_events.participation import ConversationParticipation

    async def scenario():
        scheduler = ConversationParticipation(ParticipationSettings(enabled=True, conversation_type='private'), None)
        event = PhoneEvent('notification', 'com.tencent.mm', title=CHAT, body='验证码 123456', timestamp=2.0,
                           meta={'conversation_title': CHAT, 'notification_key': 'k'})
        scheduler.observe('lane', event, None)
        waiting = scheduler.waiting_text('lane')
        scheduler.close()
        return waiting

    assert recover('验证码 123456', waiting=asyncio.run(scenario())) == []


def test_recoveries_in_a_row_are_bounded():
    assert recover('这条呢', recovered=5) == []


def test_no_missed_message_means_no_event():
    assert recover('') == []
