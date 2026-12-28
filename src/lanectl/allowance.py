"""Subscription allowance as the provider reports it: record, store and status-line helper.

One record per provider, account, limit and window, whatever the source. A reading is
evidence, not authority: nothing in admission, capacity or burn imports this module (only
``resume`` reads it, to time the restart of work a limit stopped), and a reported percentage is never added to the ledger estimate (``lanectl allowance`` shows both).

``tee_main`` runs on every status line update, so module-level imports stay minimal and the
event log is never opened. Its contract: stdin reaches stdout unchanged first, then the reading
is stored if possible; no message, exit 0 whatever happens.

Times are Unix epoch seconds, the unit both providers use.
"""
from __future__ import annotations

import json
import os
import re
import time

SCHEMA = "lanectl.allowance/v1"
#: A percentage older than this is shown as old (same as ``freshness_s`` in allocation.toml).
FRESH_S = 3600
#: Tolerated clock difference before a reading counts as coming from the future.
SKEW_S = 60
#: Latest time accepted, in seconds (year 5138). Displayable, and catches milliseconds.
TIME_MAX = 1e11
MAIN = "main"          # the account's own limit, as opposed to a separately metered one
TIME, SPEND = "time", "spend"
STATUSLINE = "claude-code-statusline"
FRESH, OLD, RESET_PASSED, UNKNOWN = "fresh", "old", "reset passed", "unknown"
#: Why a read failed. A fixed vocabulary, so provider text can never reach the store.
REASONS = ("not_installed", "unreachable", "timed_out", "signed_out", "usage_unavailable",
           "unexpected_format", "refused")

KEYS = ("provider", "account", "limit", "window", "kind", "length_s", "used_percent", "reached",
        "resets_at", "read_at", "updated_at", "source", "complete")
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}")
_SECRET = re.compile(r"(?:^|[^A-Za-z0-9])(?:sk|pk|rk|sess|gh[pousr]|github_pat|glpat|xox[a-z]|bearer)[-_]"
                     r"|eyJ|AKIA|[A-Za-z0-9]{28,}", re.IGNORECASE)
_SEEN_MAX = 64
_LOCK_WAIT_S = 0.2
_HELPER_LIMIT_S = 1
_KEEP_MAX = 1 << 20


class Malformed(ValueError):
    """The provider's answer does not have the documented form."""


class Refused(ValueError):
    """A record that is not plain numbers and labels; it may carry private text."""


# --- readings -------------------------------------------------------------------------------
# A reading is {"provider", "account", "source", "at", "windows", "gone"}. Each window holds only
# the fields the provider sent: a missing key means "not said", None means "said to be unknown".

def _num(raw: dict, key: str, top: float):
    value = raw[key]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= top:
        raise Malformed(key)
    return value


def _fields(raw: object, names: dict) -> dict:
    """Pick the documented numeric fields that are present; ``names`` maps theirs to ours."""
    if not isinstance(raw, dict):
        raise Malformed("window is not an object")
    return {ours: _num(raw, theirs, 1e6 if ours == "used_percent" else TIME_MAX)
            for theirs, ours in names.items() if theirs in raw}


_CLAUDE_WINDOWS = {"five_hour": 18000, "seven_day": 604800}


def from_statusline(payload: object, at: float, account: str = "default") -> dict | None:
    """Reading from the status line JSON, or None before the session's first answer."""
    if not isinstance(payload, dict):
        raise Malformed("payload is not an object")
    limits = payload.get("rate_limits")
    if limits is None:
        return None
    if not isinstance(limits, dict):
        raise Malformed("rate_limits is not an object")
    names = {"used_percentage": "used_percent", "resets_at": "resets_at"}
    windows = []
    for window, length in (*_CLAUDE_WINDOWS.items(), ("spend_limit", None)):
        if window not in limits:       # also dropped by Claude Code once its reset has passed
            continue
        raw = limits[window]
        found = {"used_percent": None, "resets_at": None} if raw is None else _fields(raw, names)
        windows.append({"limit": MAIN, "window": window, "kind": TIME if length else SPEND,
                        **({"length_s": length} if length else {}), **found})
    return {"provider": "anthropic", "account": account, "source": STATUSLINE,
            "at": at, "windows": windows, "gone": []}


def from_codex(result: object, at: float, account: str = "default") -> dict:
    """Reading from the result of the app-server request ``account/rateLimits/read``."""
    main = result.get("rateLimits") if isinstance(result, dict) else None
    if not isinstance(main, dict):
        raise Malformed("no rateLimits object")
    by_id = result.get("rateLimitsByLimitId") or {}
    if not isinstance(by_id, dict):
        raise Malformed("rateLimitsByLimitId is not an object")
    windows, gone = [], []
    extra = [(name, raw) for name, raw in by_id.items()
             if name != main.get("limitId") and raw is not None and raw != main]
    for limit, raw in ((MAIN, main), *extra):
        if not isinstance(raw, dict):
            raise Malformed("limit is not an object")
        for window in ("primary", "secondary"):
            if window not in raw:
                continue
            if raw[window] is None:    # the account has no such window, e.g. weekly only
                gone.append((limit, window))
                continue
            found = _fields(raw[window], {"usedPercent": "used_percent", "resetsAt": "resets_at",
                                          "windowDurationMins": "length_s"})
            if found.get("length_s") is not None:
                found["length_s"] *= 60
            windows.append({"limit": limit, "window": window, "kind": TIME, **found})
        spend = _codex_spend(raw)
        if spend is not None:
            windows.append({"limit": limit, **spend})
        elif "individualLimit" in raw:
            gone.append((limit, "spend_limit"))
    return {"provider": "codex", "account": account, "source": "codex-app-server",
            "at": at, "windows": windows, "gone": gone}


def _codex_spend(raw: dict) -> dict | None:
    cap, reached = raw.get("individualLimit"), raw.get("spendControlReached")
    if reached is not None and not isinstance(reached, bool):
        raise Malformed("spendControlReached")
    if cap is None or (isinstance(cap, dict) and cap.get("limit") == "unlimited"):
        if not reached:
            return None
        cap = {}
    found = _fields(cap, {"remainingPercent": "used_percent", "resetsAt": "resets_at"})
    if found.get("used_percent") is not None:
        found["used_percent"] = max(0, 100 - found["used_percent"])
    return {"window": "spend_limit", "kind": SPEND, "reached": reached, **found}


# --- records --------------------------------------------------------------------------------

def check_record(rec: object) -> dict:
    """Return ``rec`` if it is exactly the public shape; refuse anything that could be private."""
    if not isinstance(rec, dict) or set(rec) != set(KEYS):
        raise Refused("unexpected fields")
    for key in ("provider", "account", "limit", "window", "source"):
        value = rec[key]
        if not isinstance(value, str) or not _SLUG.fullmatch(value) or _SECRET.search(value):
            raise Refused(f"{key} is not a plain label")
    if rec["kind"] not in (TIME, SPEND) or not isinstance(rec["complete"], bool) \
            or not (rec["reached"] is None or isinstance(rec["reached"], bool)):
        raise Refused("unexpected value")
    for key in ("length_s", "used_percent", "resets_at", "read_at", "updated_at"):
        value = rec[key]
        if value is None and key != "updated_at":
            continue
        top = TIME_MAX if key.endswith("_at") else 1e13
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= top:
            raise Refused(f"{key} is not a number")
    return rec


def _stale_redraw(old: dict, new: dict, at: float) -> bool:
    """Whether a status line window is an earlier answer than the stored one.

    The status line does not say when its numbers were received, so an idle session can send old
    ones. Use only rises within a window: a lower percentage before the known reset is old.
    A spending limit is exempt, because raising the limit lowers its percentage.
    """
    if old["kind"] != TIME or old["resets_at"] is None or new.get("length_s") != old["length_s"]:
        return False
    reset = new.get("resets_at")
    if reset is not None and abs(reset - old["resets_at"]) > SKEW_S:
        return reset <= at and reset < old["resets_at"]      # a window that is already over
    if reset is None and old["resets_at"] <= at:
        return False
    used = new.get("used_percent")
    return used is not None and old["used_percent"] is not None and used < old["used_percent"]


def merge(records: list[dict], reading: dict, now: float) -> list[dict]:
    """Apply one reading: only the fields it carries change, and an older reading changes nothing."""
    at = reading["at"]
    kept = {(r["limit"], r["window"]): r for r in records}

    def newer(rec) -> bool:            # a record from the future is a clock fault: replace it
        return rec is not None and at < rec["updated_at"] <= now + SKEW_S

    for key in reading["gone"]:
        if not newer(kept.get(key)):
            kept.pop(key, None)
    for new in reading["windows"]:
        key = (new["limit"], new["window"])
        old = kept.get(key)
        if newer(old):
            continue
        if old and reading["source"] == STATUSLINE and old["updated_at"] <= now + SKEW_S \
                and _stale_redraw(old, new, at):
            continue
        rec = dict(old) if old else {**dict.fromkeys(KEYS), "limit": key[0], "window": key[1]}
        reset_before = rec["resets_at"]
        if "resets_at" not in new:
            changed = "length_s" in new and new["length_s"] != rec["length_s"]
            if changed or ("used_percent" in new and reset_before is not None and reset_before <= at):
                rec["resets_at"] = None        # the known reset belongs to another window
        elif "used_percent" not in new and reset_before is not None \
                and reset_before <= at and new["resets_at"] != reset_before:
            rec["used_percent"] = None         # the known percentage is from before that reset
        rec.update(new)
        if "used_percent" in new:
            rec["read_at"] = at
        rec.update(provider=reading["provider"], account=reading["account"],
                   source=reading["source"], updated_at=at,
                   complete=all(new.get(f) is not None for f in
                                ("used_percent", "resets_at", *(("length_s",) if new["kind"] == TIME else ()))))
        kept[key] = check_record(rec)
    return [kept[key] for key in sorted(kept)]


def state(rec: dict, now: float, max_age: float = FRESH_S) -> str:
    if rec["used_percent"] is None or rec["read_at"] is None:
        return UNKNOWN
    if rec["resets_at"] is not None and rec["resets_at"] <= now:
        return RESET_PASSED
    return FRESH if -SKEW_S <= now - rec["read_at"] <= max_age else OLD


def can_start(records: list[dict], now: float) -> tuple[str, float | None]:
    """When one account's own limits allow work: ``(answer, time)``. Advice, never admission.

    ``now``; ``after`` the latest reset of the full windows; ``person`` for a reached spending
    limit, which waiting does not clear; ``unknown`` otherwise.
    """
    own = [r for r in records if r["limit"] == MAIN]
    for r in own:
        if r["kind"] == SPEND and (r["reached"] or (r["reached"] is None and (r["used_percent"] or 0) >= 100)):
            return "person", None
    states = [(r, state(r, now)) for r in own if r["kind"] == TIME]
    full = [r["resets_at"] for r, s in states if s in (FRESH, OLD) and r["used_percent"] >= 100]
    if full:
        return ("unknown", None) if None in full else ("after", max(full))
    # After a reset the old percentage is void and the window has room again.
    if not states or any(s in (UNKNOWN, OLD) for _, s in states):
        return "unknown", None
    return "now", None


# --- store: one small file per provider and account ------------------------------------------

def store_dir() -> str:
    # Not events.state_dir(): it creates the directory and pulls in the contracts module.
    root = os.environ.get("LANECTL_STATE") or os.path.join(os.path.expanduser("~"), ".local/state/lanectl")
    return os.path.join(os.path.abspath(root), "allowance")


def account_label() -> str:
    return os.environ.get("LANECTL_ALLOWANCE_ACCOUNT") or "default"


def _load(path: str) -> dict:
    """The stored document; damaged parts count as never read, so the next reading replaces them."""
    doc = {"schema": SCHEMA, "records": [], "last_error": None, "seen": {}}
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return doc
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return doc
    intact = isinstance(raw.get("records"), list)
    for rec in raw["records"] if intact else []:
        try:
            doc["records"].append(check_record(rec))
        except Refused:
            intact = False
    err = raw.get("last_error")
    if isinstance(err, dict) and err.get("reason") in REASONS and isinstance(err.get("at"), (int, float)) \
            and 0 <= err["at"] <= TIME_MAX:
        doc["last_error"] = {"reason": err["reason"], "at": err["at"]}
    if intact and isinstance(raw.get("seen"), dict):   # else a repeated reading could not heal it
        doc["seen"] = raw["seen"]
    return doc


def _update(provider: str, account: str, change) -> None:
    """Read, change and replace one document under a lock; readers only ever see a whole file."""
    import fcntl
    for label in (provider, account):
        if not _SLUG.fullmatch(label) or _SECRET.search(label):
            raise Refused("not a plain label")
    folder = store_dir()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, f"{provider}@{account}.json")
    with open(path + ".lock", "a") as lock:
        deadline = time.monotonic() + _LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.005)
        doc = _load(path)
        if change(doc) is False:
            return
        temp = path + ".tmp"           # only the lock holder writes it
        with open(temp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, separators=(",", ":"))
        os.replace(temp, path)


def save(reading: dict, session: str | None = None, mark: str | None = None) -> None:
    """Merge a reading. ``mark`` identifies its content: a session repeating it adds nothing."""
    def change(doc):
        if session is not None:
            if doc["seen"].get(session) == mark:
                return False
            doc["seen"].pop(session, None)
            doc["seen"][session] = mark
            for name in list(doc["seen"])[:-_SEEN_MAX]:
                del doc["seen"][name]
        doc["records"] = merge(doc["records"], reading, time.time())
        failed = doc["last_error"]
        if failed and not reading["at"] < failed["at"] <= time.time() + SKEW_S:
            doc["last_error"] = None
    _update(reading["provider"], reading["account"], change)


def save_error(provider: str, account: str, reason: str, at: float) -> None:
    """Note why a read failed; the last good records stay as they are."""
    def change(doc):
        last = doc["last_error"]
        if last and last["reason"] == reason and 0 <= at - last["at"] < 60:
            return False
        doc["last_error"] = {"reason": reason, "at": at}
    _update(provider, account, change)


def load_all() -> list[dict]:
    """``{provider, account, records, last_error}`` for everything stored, sorted by name."""
    folder = store_dir()
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return []
    out = []
    for name in names:
        provider, _, account = name[:-5].partition("@")
        doc = _load(os.path.join(folder, name))
        out.append({"provider": provider, "account": account, "records": doc["records"],
                    "last_error": doc["last_error"]})
    return out


# --- status line helper ----------------------------------------------------------------------

def record_statusline(raw: bytes, at: float) -> None:
    account = account_label()
    try:
        payload = json.loads(raw)
        reading = from_statusline(payload, at, account)
        if reading is None:
            return
        session = mark = None
        if isinstance(payload.get("session_id"), str):
            # An idle session redraws its line with the numbers of its last answer. They are
            # not a new reading, so they must not replace what a busier session stored since.
            import hashlib
            digest = lambda text: hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
            cost = payload.get("cost")
            answered = cost.get("total_api_duration_ms") if isinstance(cost, dict) else None
            session = digest(payload["session_id"])
            mark = digest(json.dumps([payload["rate_limits"], answered], sort_keys=True))
        save(reading, session, mark)
    except Refused:
        save_error("anthropic", account, "refused", at)
    except (ValueError, RecursionError):
        save_error("anthropic", account, "unexpected_format", at)


def tee_main() -> int:
    """``statusline-headroom-tee``: copy stdin to stdout and store the reading in it."""
    try:
        kept, copying = bytearray(), True
        while chunk := os.read(0, 1 << 16):
            if kept is not None:
                kept += chunk
                if len(kept) > _KEEP_MAX:      # no status line is this big: only copy it
                    kept = None
            view = memoryview(chunk)
            try:
                while copying and view:
                    view = view[os.write(1, view):]
            except OSError:            # nobody reads the copy; the reading still counts
                copying = False
        if kept is None:
            return 0
        import signal
        signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
        signal.setitimer(signal.ITIMER_REAL, _HELPER_LIMIT_S)
        record_statusline(bytes(kept), time.time())
    except Exception:                  # a status line must never break on bookkeeping
        pass
    return 0
