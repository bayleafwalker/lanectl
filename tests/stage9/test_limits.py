"""Usage-limit messages and reset times, on made-up provider output and a fixed clock."""
import json
from datetime import datetime, timezone

import pytest

from lanectl import limits
from lanectl.adapters_claude import parse_result
from lanectl.adapters_opencode import stream_error


def at(*parts) -> float:
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


NOW = at(2026, 12, 30, 12, 0)


@pytest.mark.parametrize("message", [
    "Claude AI usage limit reached|1798800000",
    "You've hit your session limit · resets 4:50pm (Europe/Helsinki)",
    "You’ve hit your weekly limit · resets Jan 2, 3pm",
    "You've hit your usage limit. Upgrade to Pro, purchase more credits or try again in 3 days 4 hours.",
    "5-hour usage limit reached. Resets in 2hr 3min.",
    "Weekly usage limit reached.",
])
def test_subscription_limits_are_recognised(message):
    assert limits.is_limit(message)


@pytest.mark.parametrize("message", [
    None, "", "AssertionError: expected 2 got 3",
    "I added handling for the 'usage limit reached' message.",     # prose that quotes one
    "API Error: 429 rate_limit_error",
    "Please sign in: your session expired",
    "You've hit your monthly spend limit",
    "Credit balance is too low",
    "You're out of extra usage · resets 5pm",
    "Usage limit reached. Check your billing settings.",
])
def test_everything_else_is_an_ordinary_failure(message):
    assert not limits.is_limit(message)


def test_a_message_that_only_looks_related_is_told_apart():
    assert limits.looks_related("API Error: 429 rate_limit_error")
    assert not limits.looks_related("segmentation fault")


@pytest.mark.parametrize("message, expected, assumed", [
    ("limit reached|1798800000", 1798800000.0, False),
    ("resets 2026-12-30T15:00:00Z", at(2026, 12, 30, 15, 0), False),
    ("resets at 2026-12-30 15:00", at(2026, 12, 30, 15, 0), True),
    ("resets 2026-12-30T17:00:00+02:00", at(2026, 12, 30, 15, 0), False),
    ("resets 3pm", at(2026, 12, 30, 15, 0), True),
    ("resets 11:00", at(2026, 12, 31, 11, 0), True),             # already past today
    ("resets 4:50pm (Europe/Helsinki)", at(2026, 12, 30, 14, 50), False),
    ("resets 15:00 UTC", at(2026, 12, 30, 15, 0), False),
    ("resets Jan 2, 3pm", at(2027, 1, 2, 15, 0), True),          # read on 30 December
    ("try again at Jan 2nd, 2027 2:34 PM.", at(2027, 1, 2, 14, 34), True),
    ("try again in 3 days 4 hours 5 minutes.", NOW + 3 * 86400 + 4 * 3600 + 300, False),
    ("Resets in 2hr 3min.", NOW + 7380, False),
    ("resets Dec 1 at 3pm", at(2026, 12, 1, 15, 0), True),       # an old message stays old
])
def test_reset_times(message, expected, assumed):
    assert limits.reset_time(message, NOW) == (expected, assumed)


@pytest.mark.parametrize("message", [
    "You've hit your limit", "resets soon", "resets 5", "resets Nov 31, 3pm", "resets 25:00",
    "resets 3pm (Mars/Olympus)", "resets 3pm XYZT", "resets 2027-06-01T00:00:00Z",
    "resets Jun 1, 3pm", "resets 2026-13-40 10:00",
])
def test_unclear_reset_times_are_unknown(message):
    assert limits.reset_time(message, NOW)[0] is None


def test_daylight_saving_uses_the_zone_and_never_the_earlier_of_two():
    summer = at(2027, 7, 1, 6, 0)
    assert limits.reset_time("resets 3pm (Europe/Helsinki)", summer)[0] == at(2027, 7, 1, 12, 0)
    # 25 October 2026: 03:30 happens twice in Helsinki; the second is 01:30 UTC.
    assert limits.reset_time("resets 3:30am (Europe/Helsinki)", at(2026, 10, 24, 23, 0))[0] \
        == at(2026, 10, 25, 1, 30)


def test_claude_error_text_is_taken_only_from_an_error_result():
    error = {"type": "result", "is_error": True, "result": "You've hit your session limit"}
    assert parse_result(json.dumps(error)).provider_error == error["result"]
    answer = {"type": "result", "is_error": False, "result": "You've hit your session limit"}
    assert parse_result(json.dumps(answer)).provider_error is None


def test_opencode_error_text_is_the_error_event_not_the_model_text():
    lines = [{"type": "text", "part": {"type": "text", "text": "5-hour usage limit reached"}},
             {"type": "error", "error": {"name": "APIError", "data": {"message": "boom"}}}]
    assert stream_error("\n".join(map(json.dumps, lines))) == "boom"
    assert stream_error(json.dumps(lines[0])) is None
    assert stream_error('{"type": "error", "error": "plain"}\nnot json') == "plain"
