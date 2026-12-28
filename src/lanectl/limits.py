"""Recognise a subscription usage limit in a provider's own error, and read its reset time.

Only the provider's error message is read, never the model's answer: work that merely
mentions a limit must not look like one. A message that is not recognised is an ordinary
failure. Pure functions; times are Unix epoch seconds.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

#: A reset further off than the longest subscription window (a month) is not believed.
FAR_S = 32 * 86400
#: Model prefixes that draw on a subscription. Everything else is paid per use or local.
#: Codex is not covered: its error message does not reach lanectl.
SUBSCRIPTIONS = (("claude-", "anthropic"), ("opencode-go/", "opencode"))

# Anchored at the start of the message, so that text quoting a limit does not match.
_LIMIT = re.compile(
    r"(?:claude(?: ai)? usage limit reached"
    r"|opencode go (?:(?:5-hour|weekly|monthly) )?usage limit reached"
    r"|you['’]ve (?:hit|reached) your (?:(?:session|weekly|monthly|usage|5-hour|opus|sonnet|fable) )?"
    r"(?:usage )?limit\b"
    r"|(?:(?:5-hour|session|weekly|monthly) )?(?:usage )?limit (?:has been )?reached)",
    re.IGNORECASE)
# Money, not time: waiting does not clear these.
# A full context window is an ordinary failure, whatever it calls itself.
_SPEND = re.compile(r"spend(?:ing)? limit|credit balance|out of (?:extra usage|credits)|billing|context length",
                    re.IGNORECASE)
_HINT = re.compile(r"429|rate.?limit|usage.?limit|quota|limit reached", re.IGNORECASE)

_EPOCH = re.compile(r"\|(\d{9,11})\s*$")
_KEY = re.compile(r"(?:resets?|try again|retry)(?:\s+(?:at|on|in|after))?[\s:]+", re.IGNORECASE)
_SPAN = re.compile(r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b[\s,]*(?:and\s+)?",
                   re.IGNORECASE)
_ISO = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)(Z|[+-]\d{2}:?\d{2})?")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DATE = re.compile(r"(%s)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?(?:,|\s+at)?\s+"
                   % "|".join(_MONTHS), re.IGNORECASE)
_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?(?:\s*([ap])\.?m\.?)?(?![\w:])", re.IGNORECASE)
_ZONE = re.compile(r"\s*\(([^)]*)\)|\s+(UTC|GMT|Z|[A-Z]{2,5}\b|[A-Z][A-Za-z_]+/[A-Za-z_/+-]+)")


def provider_of(model: object) -> str | None:
    """The subscription a model draws on, or None."""
    return next((provider for prefix, provider in SUBSCRIPTIONS
                 if isinstance(model, str) and model.startswith(prefix)), None)


#: OpenCode's structured error type for a used-up Go subscription window.
GO_LIMIT = "provider.go-limit"
_WINDOWS = {"5-hour": 5 * 3600, "weekly": 7 * 86400, "monthly": 31 * 86400}
_WINDOW = re.compile(r"\b(5-hour|weekly|monthly)\b", re.IGNORECASE)
_MARGIN_S = 600


def is_limit(message: object, error_type: str | None = None) -> bool:
    """A structured error type decides when there is one; the text is the second sign."""
    if error_type:
        return error_type == GO_LIMIT
    if not isinstance(message, str):
        return False
    text = message.strip()
    return bool(_LIMIT.match(text)) and not _SPEND.search(text)


def looks_related(message: object, error_type: str | None = None) -> bool:
    """Mentions a limit without being one we recognise; said so to the person."""
    return isinstance(message, str) and bool(_HINT.search(message)) and not is_limit(message, error_type)


def reset_of(message: str, error_type: str | None, retry_after_ms: object, now: float):
    """``(reset, zone_assumed, guessed)``. A guess is the length of the window named."""
    if isinstance(retry_after_ms, (int, float)) and not isinstance(retry_after_ms, bool) \
            and 0 < retry_after_ms <= FAR_S * 1000:
        return now + retry_after_ms / 1000, False, False
    reset, assumed = reset_time(message, now)
    if reset is None and error_type == GO_LIMIT or reset is None and message.startswith("OpenCode Go"):
        if window := _WINDOW.search(message):
            return now + _WINDOWS[window.group(1).lower()] + _MARGIN_S, False, True
    return reset, assumed, False


def _zone(rest: str):
    """``(tzinfo, assumed)`` for the text after a time; ``(None, False)`` if unrecognised."""
    found = _ZONE.match(rest)
    if not found:
        return timezone.utc, True
    name = (found.group(1) or found.group(2) or "").strip()
    if name in ("UTC", "GMT", "Z"):
        return timezone.utc, False
    try:
        return ZoneInfo(name), False
    except Exception:       # unknown name, or a form zoneinfo refuses
        return None, False


def _clock(match: re.Match) -> tuple[int, int] | None:
    hour, minute, half = int(match.group(1)), int(match.group(2) or 0), match.group(3)
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half.lower() == "p" else 0)
    elif match.group(2) is None:     # a bare number is not a time
        return None
    return (hour, minute) if hour < 24 and minute < 60 else None


def _stamp(day: datetime, clock: tuple[int, int], zone) -> float:
    # A time that happens twice (autumn) takes the later one: never start early.
    local = day.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0, tzinfo=zone)
    return max(local.replace(fold=0).timestamp(), local.replace(fold=1).timestamp())


def _parse(text: str, now: float) -> tuple[float | None, bool]:
    spans, end = [], 0
    while found := _SPAN.match(text, end):
        unit = found.group(2)[0].lower()
        spans.append(int(found.group(1)) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit])
        end = found.end()
    if spans:
        return now + sum(spans), False
    if found := _ISO.match(text):
        value = datetime.fromisoformat(found.group(1) + (found.group(2) or "").replace("Z", "+00:00"))
        if value.tzinfo:
            return value.timestamp(), False
        zone, assumed = _zone(text[found.end():])
        return (None, False) if zone is None else (value.replace(tzinfo=zone).timestamp(), assumed)
    date = _DATE.match(text)
    found = _CLOCK.match(text, date.end() if date else 0)
    clock = found and _clock(found)
    if not clock:
        return None, False
    zone, assumed = _zone(text[found.end():])
    if zone is None:
        return None, False
    today = datetime.fromtimestamp(now, zone).replace(tzinfo=None)
    if date:
        month, day = _MONTHS.index(date.group(1).lower()) + 1, int(date.group(2))
        years = [int(date.group(3))] if date.group(3) else [today.year - 1, today.year, today.year + 1]
        options = []
        for year in years:
            try:
                options.append(_stamp(datetime(year, month, day), clock, zone))
            except ValueError:       # 31 November, 29 February
                pass
        return (min(options, key=lambda t: abs(t - now)), assumed) if options else (None, False)
    # A clock time alone: the next one, allowing for a message a few minutes old.
    value = _stamp(today, clock, zone)
    if value < now - 300:
        value = _stamp(today + timedelta(days=1), clock, zone)
    return value, assumed


def reset_time(message: str, now: float) -> tuple[float | None, bool]:
    """``(reset, zone_assumed)``; the reset is None when the message does not say it clearly."""
    try:
        if found := _EPOCH.search(message):
            value, assumed = float(found.group(1)), False
        else:
            value, assumed = None, False
            for key in _KEY.finditer(message):
                value, assumed = _parse(message[key.end():], now)
                if value is not None:
                    break
    except (ValueError, OverflowError, OSError):
        return None, False
    if value is None or value - now > FAR_S:
        return None, False
    return value, assumed
