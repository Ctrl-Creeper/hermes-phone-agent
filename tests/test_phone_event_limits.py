import pytest

from plugins.phone_events.event_filter import EventFilter, PhoneEvent
from plugins.phone_events.redact import redact_sensitive, truncate_notification_body
from plugins.phone_use.policy import _parse_config
from plugins.phone_use.sanitize import sanitize_shell_arg, validate_shell_command, validate_text_input


@pytest.mark.parametrize("field", ["title_regex", "body_regex"])
def test_invalid_event_regex_skips_the_whole_rule(field, caplog):
    policy = _parse_config({"event_rules": [
        {"match": {"package": "example.app", field: "["}, "behavior": "auto", "priority": 10},
        {"match": {"package": "example.app", "title_regex": "^Alice$"}, "behavior": "auto"},
    ]})
    assert policy.evaluate_event(package="example.app", title="Bob").behavior == "report"
    assert policy.evaluate_event(package="example.app", title="Alice").behavior == "auto"
    assert f"rule 0 {field}" in caplog.text


def test_typing_accepts_long_literal_text_and_shell_vocabulary():
    text = "Talk about reboot, shutdown and rm -r. " * 30
    assert validate_text_input(text) == text
    with pytest.raises(ValueError, match="null byte"):
        validate_text_input("\x00")
    with pytest.raises(ValueError, match="blocked pattern"):
        validate_shell_command("reboot")
    with pytest.raises(ValueError, match="metacharacter"):
        sanitize_shell_arg("a;b")


def test_otp_redaction_preserves_ordinary_numbers_and_honors_switch():
    ordinary = "The year is 2026, port: 8080, 价格: 1999"
    assert redact_sensitive(ordinary) == ordinary
    assert redact_sensitive("OTP123456") == "[OTP_REDACTED]"
    text = "Your code is 123456. Email alice@example.com."
    assert redact_sensitive(text) == "Your [OTP_REDACTED]. Email [EMAIL_REDACTED]."
    assert redact_sensitive(text, enable_otp=False) == "Your code is 123456. Email [EMAIL_REDACTED]."


def test_notification_body_accepts_more_than_200_characters():
    text = "群消息" * 100
    assert truncate_notification_body(text) == text
    assert truncate_notification_body(text, max_length=20) == text[:20] + "… [truncated]"


@pytest.mark.parametrize("factory", [EventFilter, EventFilter.from_env])
def test_event_filter_allows_bursts_and_logs_rate_limit(factory, monkeypatch, caplog):
    monkeypatch.delenv("PHONE_EVENTS_RATE_LIMIT", raising=False)
    monkeypatch.setattr("plugins.phone_events.event_filter.time.monotonic", lambda: 100.0)
    event_filter = factory()
    for index in range(10):
        assert event_filter.should_forward(PhoneEvent("notification", body=str(index)))
    assert not event_filter.should_forward(PhoneEvent("notification", body="overflow"))
    assert "rate limit" in caplog.text
    assert "overflow" not in caplog.text
