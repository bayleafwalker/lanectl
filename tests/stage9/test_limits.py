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
    "Limit reached: maximum context length",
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


# As OpenCode 2.5.1 words it (its bundled error mapping for a used-up Go window).
GO_MESSAGE = ("OpenCode Go 5-hour usage limit reached. Switch to a free model, or turn on Extra Usage "
              "on the Go page in OpenCode Console to keep going.")
# As Claude Code worded it: docs/evidence/2026-11-13-product-contact/hla-api-specification-planner-hold.json
CLAUDE_MESSAGE = "You've hit your 5-hour limit \u00b7 resets 6:40pm (Europe/Helsinki)"


def test_the_messages_the_clis_really_print():
    assert limits.is_limit(CLAUDE_MESSAGE) and limits.is_limit(GO_MESSAGE)
    assert limits.reset_time(CLAUDE_MESSAGE, NOW)[0] == at(2026, 12, 30, 16, 40)


def test_opencode_go_is_recognised_from_its_structured_error():
    event = {"type": "error", "error": {"type": "provider.go-limit", "message": GO_MESSAGE,
                                        "status": 429, "retryAfterMs": 7_200_000}}
    result = _record_opencode(json.dumps(event))
    assert (result.outcome, result.error_type, result.retry_after_ms) == ("failed", "provider.go-limit", 7_200_000)
    assert limits.is_limit(result.provider_error, result.error_type)
    assert limits.reset_of(GO_MESSAGE, "provider.go-limit", 7_200_000, NOW) == (NOW + 7200, False, False)


@pytest.mark.parametrize("retry_after", [None, 0, -5, 10 ** 12, True])
def test_without_a_believable_wait_the_window_named_is_the_guess(retry_after):
    assert limits.reset_of(GO_MESSAGE, "provider.go-limit", retry_after, NOW) == (NOW + 5 * 3600 + 600, False, True)


def test_another_structured_type_is_not_a_limit_whatever_the_text_says():
    assert not limits.is_limit(GO_MESSAGE, "provider.budget-limit")
    assert not limits.is_limit("Usage limit reached", "provider.model-budget-limit")


def _record_opencode(output):
    import tempfile
    from pathlib import Path

    from lanectl.adapters_opencode import _record_result

    with tempfile.TemporaryDirectory() as folder:
        return _record_result(output, 1, "start", "opencode-go/x", Path(folder) / "status.json")


def test_opencode_error_text_is_the_error_event_not_the_model_text():
    lines = [{"type": "text", "part": {"type": "text", "text": "5-hour usage limit reached"}},
             {"type": "error", "error": {"name": "APIError", "data": {"message": "boom"}}}]
    assert stream_error("\n".join(map(json.dumps, lines)))["provider_error"] == "boom"
    assert stream_error(json.dumps(lines[0])) == {}
    assert stream_error('{"type": "error", "error": "plain"}\nnot json')["provider_error"] == "plain"
