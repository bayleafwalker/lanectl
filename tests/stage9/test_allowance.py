"""Reported subscription allowance: records, store, status-line helper, Codex read, display.

All data is invented. The scenarios follow the acceptance list of the functional description.
"""
import json
import os
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from lanectl import allowance as al
from lanectl import allowance_cli as ac
from lanectl import cli, runner
from tests.seed.test_end_to_end import SUB_TEST, estate

NOW = 1_800_000_000.0
HOUR, WEEK = 3600, 604800
TOKEN = "sk-ant-invented-0000"
MAIL = "someone@example.invalid"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("LANECTL_STATE", str(tmp_path / "state"))
    monkeypatch.delenv("LANECTL_ALLOWANCE_ACCOUNT", raising=False)
    return tmp_path / "state" / "allowance"


def claude(at=NOW, **limits):
    return al.from_statusline({"rate_limits": limits}, at)


def codex(at=NOW, **limit):
    return al.from_codex({"rateLimits": {"limitId": "codex", **limit}}, at)


def one(*readings, now=NOW + 60):
    """Merge readings and return the only record."""
    records = []
    for reading in readings:
        records = al.merge(records, reading, now)
    assert len(records) == 1
    return records[0]


# --- one shape, absent / null / numbers

def test_both_sources_give_the_same_shape():
    a = one(claude(seven_day={"used_percentage": 41.5, "resets_at": NOW + HOUR}))
    b = one(codex(primary={"usedPercent": 41.5, "resetsAt": NOW + HOUR, "windowDurationMins": 10080}, secondary=None))
    assert set(a) == set(b) == set(al.KEYS)
    same = ("kind", "length_s", "used_percent", "reached", "resets_at", "read_at", "complete", "limit")
    assert {k: a[k] for k in same} == {k: b[k] for k in same}
    assert a["length_s"] == WEEK and a["complete"] is True
    assert (a["source"], b["source"]) == ("claude-code-statusline", "codex-app-server")


def test_weekly_only_account_replaces_a_window_that_no_longer_exists():
    both = codex(primary={"usedPercent": 1, "windowDurationMins": 300, "resetsAt": NOW + HOUR},
                 secondary={"usedPercent": 2, "windowDurationMins": 10080, "resetsAt": NOW + WEEK})
    weekly = codex(NOW + 1, primary={"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": NOW + WEEK},
                   secondary=None)
    rec = one(both, weekly)
    assert (rec["length_s"], rec["used_percent"]) == (WEEK, 3)
    assert al.can_start([rec], NOW + 2) == ("now", None)


@pytest.mark.parametrize("sent,used,state", [
    ({}, None, al.UNKNOWN), ({"used_percentage": None}, None, al.UNKNOWN),
    ({"used_percentage": 0}, 0, al.FRESH), ({"used_percentage": 100}, 100, al.FRESH),
    ({"used_percentage": 130}, 130, al.FRESH)])
def test_absent_null_and_numbers_are_told_apart(sent, used, state):
    rec = one(claude(five_hour={**sent, "resets_at": NOW + HOUR}))
    assert rec["used_percent"] == used and type(rec["used_percent"]) is type(used)
    assert al.state(rec, NOW) == state
    assert rec["complete"] is (used is not None)
    # On top of an earlier reading, "not said" keeps the number and "null" clears it.
    # (Codex, because a status line may not lower a percentage within a window.)
    before = codex(NOW - 5, primary={"usedPercent": 7, "resetsAt": NOW + HOUR})
    after = one(before, codex(primary={"resetsAt": NOW + HOUR, **({"usedPercent": used} if sent else {})}))
    assert after["used_percent"] == (used if sent else 7)


@pytest.mark.parametrize("bad", ["12", True, -1, float("nan"), float("inf"), 10**400, [], {}])
def test_a_percentage_that_is_not_a_number_is_malformed(bad):
    with pytest.raises(al.Malformed):
        claude(five_hour={"used_percentage": bad})


def test_milliseconds_are_not_taken_for_seconds():
    with pytest.raises(al.Malformed):
        claude(five_hour={"used_percentage": 1, "resets_at": NOW * 1000})


# --- partial updates and resets

FULL_CODEX = {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": NOW + HOUR}


def test_partial_update_changes_only_what_it_carries():
    rec = one(codex(primary=FULL_CODEX), codex(NOW + 9, primary={"resetsAt": NOW + 2 * HOUR}))
    assert (rec["used_percent"], rec["length_s"], rec["resets_at"]) == (20, 18000, NOW + 2 * HOUR)
    assert rec["read_at"] == NOW and rec["updated_at"] == NOW + 9    # the percentage did not get younger
    assert rec["complete"] is False


def test_changed_length_without_a_reset_forgets_the_reset():
    rec = one(codex(primary=FULL_CODEX), codex(NOW + 9, primary={"windowDurationMins": 10080}))
    assert (rec["used_percent"], rec["length_s"], rec["resets_at"]) == (20, WEEK, None)
    rec = one(codex(primary=FULL_CODEX), codex(NOW + 9, primary={"windowDurationMins": 300}))
    assert rec["resets_at"] == NOW + HOUR
    rec = one(codex(primary=FULL_CODEX), codex(NOW + 9, primary={"windowDurationMins": 10080, "resetsAt": NOW + WEEK}))
    assert rec["resets_at"] == NOW + WEEK


def test_reading_from_before_a_reset_is_not_used_after_it():
    rec = one(codex(primary={**FULL_CODEX, "usedPercent": 100}))
    assert al.state(rec, NOW + HOUR - 1) == al.FRESH
    assert al.state(rec, NOW + HOUR) == al.RESET_PASSED
    assert al.can_start([rec], NOW + HOUR) == ("now", None)
    # Nor does a later reset without a percentage bring the old percentage back.
    late = NOW + HOUR + 5
    rec = one(codex(primary=FULL_CODEX), codex(late, primary={"resetsAt": NOW + 6 * HOUR}), now=late)
    assert rec["used_percent"] is None and al.state(rec, late) == al.UNKNOWN
    # A percentage alone after the reset is current, but its reset is not known.
    rec = one(codex(primary=FULL_CODEX), codex(late, primary={"usedPercent": 4}), now=late)
    assert (rec["used_percent"], rec["resets_at"]) == (4, None) and al.state(rec, late) == al.FRESH


def test_old_and_future_readings_are_not_fresh():
    rec = one(claude(seven_day={"used_percentage": 5, "resets_at": NOW + WEEK}))
    assert al.state(rec, NOW + al.FRESH_S) == al.FRESH
    assert al.state(rec, NOW + al.FRESH_S + 1) == al.OLD
    assert al.can_start([rec], NOW + al.FRESH_S + 1) == ("unknown", None)
    assert al.state(rec, NOW - 2 * al.SKEW_S) == al.OLD


def test_an_older_reading_changes_nothing_but_a_clock_fault_does_not_stick():
    new = claude(five_hour={"used_percentage": 50, "resets_at": NOW + HOUR})
    old = claude(NOW - 1000, five_hour={"used_percentage": 10, "resets_at": NOW + HOUR})
    assert one(new, old)["used_percent"] == 50
    future = claude(NOW + 10 * HOUR, five_hour={"used_percentage": 99, "resets_at": NOW + WEEK})
    assert one(future, new)["used_percent"] == 50


# --- when can work start

def windows(first, second):
    return al.merge([], claude(five_hour=first, seven_day=second), NOW)


def test_two_full_windows_wait_for_the_later_reset():
    records = windows({"used_percentage": 100, "resets_at": NOW + HOUR}, {"used_percentage": 130, "resets_at": NOW + WEEK})
    assert al.can_start(records, NOW) == ("after", NOW + WEEK)
    assert al.can_start(windows({"used_percentage": 100, "resets_at": NOW + HOUR},
                                {"used_percentage": 99, "resets_at": NOW + WEEK}), NOW) == ("after", NOW + HOUR)


def test_a_full_window_without_a_reset_makes_the_answer_unknown():
    records = windows({"used_percentage": 100, "resets_at": NOW + HOUR}, {"used_percentage": 100})
    assert al.can_start(records, NOW) == ("unknown", None)


def test_unknown_never_means_there_is_room():
    assert al.can_start([], NOW) == ("unknown", None)
    assert al.can_start(windows({"used_percentage": 1, "resets_at": NOW + HOUR}, {}), NOW) == ("unknown", None)


def test_spending_limit_needs_a_person_even_after_its_reset():
    spend = {"used_percentage": 101, "resets_at": NOW + HOUR, "used_usd": 5, "limit_usd": 4, "period": "daily"}
    rec = one(claude(spend_limit=spend))
    assert rec["kind"] == al.SPEND and rec["length_s"] is None and rec["complete"]
    assert al.can_start([rec], NOW) == al.can_start([rec], NOW + WEEK) == ("person", None)


@pytest.mark.parametrize("reached,cap,used,answer", [
    (True, {"limit": "20", "used": "20", "remainingPercent": 0, "resetsAt": NOW + HOUR}, 100, "person"),
    (False, {"limit": "20", "used": "19.99", "remainingPercent": 0, "resetsAt": NOW + HOUR}, 100, "unknown"),
    (True, None, None, "person")])
def test_codex_spending_limit_trusts_the_reached_flag(reached, cap, used, answer):
    rec = one(codex(primary=None, secondary=None, individualLimit=cap, spendControlReached=reached))
    assert (rec["window"], rec["used_percent"]) == ("spend_limit", used)
    assert al.can_start([rec], NOW)[0] == answer


def test_uncapped_codex_user_has_no_spending_limit():
    reading = codex(individualLimit={"limit": "unlimited", "used": "3", "remainingPercent": 100})
    assert al.merge([], reading, NOW) == []


def test_separately_metered_limits_are_shown_but_do_not_block_the_account():
    main = {"limitId": "codex", "primary": FULL_CODEX, "secondary": None}
    other = {"limitId": "codex_other", "primary": {**FULL_CODEX, "usedPercent": 100}, "secondary": None}
    reading = al.from_codex({"rateLimits": main, "rateLimitsByLimitId": {"codex": main, "codex_other": other}}, NOW)
    records = al.merge([], reading, NOW)
    assert [r["limit"] for r in records] == ["codex_other", "main"]
    assert al.can_start(records, NOW) == ("now", None)


# --- nothing private is stored

@pytest.mark.parametrize("key", ["provider", "account", "limit", "window", "source"])
@pytest.mark.parametrize("planted", [TOKEN, MAIL, "two words", "eyJhbGciOi.x.y", "a" * 32, "ghp_invented", 7])
def test_a_record_with_a_planted_secret_is_refused(key, planted):
    rec = one(claude(five_hour={"used_percentage": 5, "resets_at": NOW + HOUR}))
    assert al.check_record(rec) is rec
    with pytest.raises(al.Refused):
        al.check_record({**rec, key: planted})
    with pytest.raises(al.Refused):
        al.check_record({**rec, "note": planted})
    with pytest.raises(al.Refused):
        al.check_record({**rec, "used_percent": str(planted)})


def test_only_numbers_and_labels_reach_the_disk(state):
    payload = statusline(5, session_id=MAIL, prompt=TOKEN, cwd="/secret/place")
    payload["rate_limits"]["five_hour"]["note"] = TOKEN
    assert tee(json.dumps(payload).encode()).returncode == 0
    stored = b"".join(p.read_bytes() for p in state.iterdir())
    assert b'"used_percent":5' in stored
    for private in (TOKEN, MAIL, "/secret/place"):
        assert private.encode() not in stored


def test_an_account_label_that_is_an_address_is_not_used(state):
    assert tee(json.dumps(statusline(5)).encode(), LANECTL_ALLOWANCE_ACCOUNT=MAIL).returncode == 0
    assert not state.exists() or not list(state.iterdir())


# --- status line helper

def statusline(used, session_id="invented", answered=1, **extra):
    soon = int(time.time()) + HOUR
    soon -= soon % HOUR - HOUR
    return {"session_id": session_id, "cost": {"total_api_duration_ms": answered},
            "rate_limits": {"five_hour": {"used_percentage": used, "resets_at": soon}}, **extra}


HELPER = [sys.executable, "-c", "import sys; from lanectl.allowance import tee_main; sys.exit(tee_main())"]


def tee(raw, **env):
    return subprocess.run(HELPER, input=raw, capture_output=True, timeout=20, env={**os.environ, **env})


def stored_percent():
    (doc,) = al.load_all()
    return [r["used_percent"] for r in doc["records"]]


@pytest.mark.parametrize("raw", [
    json.dumps(statusline(5), indent=1).encode() + b"\n\n", b"", b"not json", b"\xff\x00", b"[1]", b"[" * 100_000,
    b'{"rate_limits": 3}', b'{"rate_limits": {"five_hour": 3}}', b"x" * 300_000])
def test_helper_copies_stdin_unchanged_and_says_nothing(raw):
    done = tee(raw)
    assert (done.returncode, done.stdout, done.stderr) == (0, raw, b"")


def test_helper_works_when_nothing_can_be_written(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    raw = json.dumps(statusline(5)).encode()
    done = tee(raw, LANECTL_STATE=str(blocker))
    assert (done.returncode, done.stdout, done.stderr) == (0, raw, b"")


def test_helper_does_not_wait_for_a_stuck_writer(state):
    import fcntl
    tee(json.dumps(statusline(5)).encode())
    raw = json.dumps(statusline(6, answered=2)).encode()
    with open(state / "anthropic@default.json.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = tee(raw)
    assert (done.returncode, done.stdout, done.stderr) == (0, raw, b"")
    assert stored_percent() == [5]


def test_helper_stores_even_if_nobody_reads_the_copy():
    read, write = os.pipe()
    os.close(read)
    proc = subprocess.Popen(HELPER, stdin=subprocess.PIPE, stdout=write, stderr=subprocess.PIPE)
    os.close(write)
    _, err = proc.communicate(json.dumps(statusline(5)).encode(), timeout=20)
    assert (proc.returncode, err) == (0, b"") and stored_percent() == [5]


def test_before_the_first_answer_nothing_is_recorded(state):
    tee(json.dumps({"session_id": "invented"}).encode())
    assert al.load_all() == []


def test_unexpected_format_keeps_the_last_good_reading():
    tee(json.dumps(statusline(5)).encode())
    tee(json.dumps({"rate_limits": {"five_hour": {"used_percentage": "many " + TOKEN}}}).encode())
    (doc,) = al.load_all()
    assert doc["last_error"]["reason"] == "unexpected_format" and stored_percent() == [5]
    tee(json.dumps(statusline(6, answered=2)).encode())
    assert al.load_all()[0]["last_error"] is None


def test_an_idle_session_redrawing_does_not_override_a_newer_reading():
    tee(json.dumps(statusline(20, session_id="idle")).encode())
    tee(json.dumps(statusline(60, session_id="busy")).encode())
    tee(json.dumps(statusline(20, session_id="idle")).encode())
    assert stored_percent() == [60]
    tee(json.dumps(statusline(61, session_id="idle", answered=2)).encode())
    assert stored_percent() == [61]


def test_two_sessions_writing_at_once_leave_whole_records(state):
    """Readers racing the writers always see a whole file, and the newest reading is what stays."""
    writer = textwrap.dedent("""
        import sys, time
        from lanectl import allowance as al
        al._LOCK_WAIT_S = 30
        base = float(sys.argv[2])
        for n in range(int(sys.argv[1]), 200, 2):
            at = base + n / 1000
            al.save(al.from_statusline({"rate_limits": {"five_hour": {
                "used_percentage": n, "resets_at": base + 3600}}}, at), sys.argv[1], str(n))
        """)
    base = time.time() - 10
    procs = [subprocess.Popen([sys.executable, "-c", writer, str(n), str(base)]) for n in (0, 1)]
    path = state / "anthropic@default.json"
    seen = 0
    while any(p.poll() is None for p in procs):
        if path.exists():
            (rec,) = json.loads(path.read_text())["records"]
            assert rec["read_at"] == base + rec["used_percent"] / 1000
            seen += 1
    assert [p.returncode for p in procs] == [0, 0] and seen
    assert stored_percent() == [199]


def test_damaged_store_counts_as_never_read(state):
    state.mkdir(parents=True)
    path = state / "anthropic@default.json"
    for text in ("", "{", "[]", '{"schema": "other"}', '{"schema": "lanectl.allowance/v1", "records": [{"note": "x"}]}'):
        path.write_text(text)
        assert al.load_all()[0]["records"] == []
    tee(json.dumps(statusline(5)).encode())
    assert stored_percent() == [5]


def damaged_store(state, **change):
    """A store holding one good record and error, with one value replaced by raw JSON text."""
    good = claude(time.time() - 5, five_hour={"used_percentage": 5, "resets_at": int(time.time()) + HOUR})
    rec, err = al.merge([], good, time.time())[0], {"reason": "timed_out", "at": 5}
    for key, raw in change.items():
        (err if key == "at" else rec)[key] = "@@"
    text = json.dumps({"schema": al.SCHEMA, "records": [rec], "last_error": err, "seen": {}})
    state.mkdir(parents=True, exist_ok=True)
    (state / "anthropic@default.json").write_text(text.replace('"@@"', raw))


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "1e300", "1e12", "-1", "[" * 100_000])
@pytest.mark.parametrize("key", ["at", "resets_at", "read_at", "updated_at"])
def test_damaged_times_neither_break_the_displays_nor_stay(estate, state, capsys, key, raw):
    damaged_store(state, **{key: raw})
    for command in ("allowance", "status"):
        code, out = show(capsys, command)
        assert code == 0 and "anthropic" in out
    assert tee(json.dumps(statusline(7)).encode()).returncode == 0
    (doc,) = al.load_all()
    assert doc["last_error"] is None and [r["used_percent"] for r in doc["records"]] == [7]


def test_a_repeated_reading_heals_a_damaged_record(state):
    raw = json.dumps(statusline(7)).encode()
    tee(raw)
    path = state / "anthropic@default.json"
    doc = json.loads(path.read_text())
    doc["records"][0]["resets_at"] = 1e12
    path.write_text(json.dumps(doc))
    tee(raw)
    assert stored_percent() == [7]


def test_an_error_from_the_future_does_not_stay(state):
    al.save_error("anthropic", "default", "refused", time.time() + WEEK)
    tee(json.dumps(statusline(7)).encode())
    assert al.load_all()[0]["last_error"] is None


def test_an_unseen_idle_session_cannot_lower_or_refresh_the_window():
    tee(json.dumps(statusline(60, session_id="busy")).encode())
    (before,) = al.load_all()[0]["records"]
    tee(json.dumps(statusline(20, session_id="never seen")).encode())
    assert al.load_all()[0]["records"] == [before]


@pytest.mark.parametrize("sent", [
    {"used_percentage": 20, "resets_at": NOW + HOUR}, {"used_percentage": 20, "resets_at": NOW + HOUR + 1},
    {"used_percentage": 20}, {"used_percentage": 20, "resets_at": None},
    {"used_percentage": 80, "resets_at": NOW - HOUR}])
def test_a_stale_status_line_window_is_ignored(sent):
    busy = claude(five_hour={"used_percentage": 60, "resets_at": NOW + HOUR})
    assert one(busy, claude(NOW + 9, five_hour=sent)) == one(busy)


def test_what_may_still_lower_a_reading():
    busy = claude(five_hour={"used_percentage": 60, "resets_at": NOW + HOUR})
    fresh = one(busy, claude(NOW + 9, five_hour={"used_percentage": 2, "resets_at": NOW + 6 * HOUR}))
    assert (fresh["used_percent"], fresh["read_at"]) == (2, NOW + 9)
    direct = one(codex(primary=FULL_CODEX), codex(NOW + 9, primary={**FULL_CODEX, "usedPercent": 3}))
    assert (direct["used_percent"], direct["read_at"]) == (3, NOW + 9)
    spend = [claude(NOW + n, spend_limit={"used_percentage": p, "resets_at": NOW + HOUR}) for n, p in ((0, 100), (9, 50))]
    assert one(*spend)["used_percent"] == 50       # a person raised the limit
    future = claude(NOW + 10 * HOUR, five_hour={"used_percentage": 99, "resets_at": NOW + HOUR})
    assert one(future, busy)["used_percent"] == 60


def test_helper_passes_input_on_before_it_ends():
    import select
    with subprocess.Popen(HELPER, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(b"first")
            proc.stdin.flush()
            assert select.select([proc.stdout], [], [], 10)[0], "nothing arrived while stdin was open"
            assert os.read(proc.stdout.fileno(), 99) == b"first"
            assert proc.communicate(b" rest", timeout=20)[0] == b" rest"
        finally:
            proc.kill()


def test_helper_copies_but_does_not_store_oversized_input():
    raw = json.dumps(statusline(5, padding="x" * (3 << 19))).encode()
    done = tee(raw)
    assert (done.returncode, done.stdout, done.stderr) == (0, raw, b"") and al.load_all() == []


# --- Codex read against an invented app server

FAKE = """
import json, sys, time
mode = sys.argv[1]
if mode == "exits": sys.exit(1)
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "initialize":
        assert msg["params"]["clientInfo"]["name"]
        print(json.dumps({"method": "some/notification", "params": {}}), flush=True)
        print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
    elif msg["method"] == "account/rateLimits/read":
        if mode == "hangs": time.sleep(60)
        if mode == "garbage": print("<html>", flush=True)
        print(json.dumps({"id": msg["id"], **json.loads(mode)}), flush=True)
"""


def ask(mode, timeout_s=15.0):
    mode = mode if isinstance(mode, str) else json.dumps(mode)
    return ac.read_codex("default", (sys.executable, "-c", FAKE, mode), timeout_s)


GOOD = {"result": {"rateLimits": {"limitId": "codex", "planType": TOKEN, "primary": {
    "usedPercent": 12, "windowDurationMins": 10080, "resetsAt": int(time.time()) + WEEK}, "secondary": None}}}


def test_codex_reading_is_stored():
    assert ask(GOOD) is None
    (doc,) = al.load_all()
    assert (doc["provider"], stored_percent(), doc["last_error"]) == ("codex", [12], None)


@pytest.mark.parametrize("mode,reason", [
    ("exits", "unreachable"), ("hangs", "timed_out"), ("garbage", "unexpected_format"),
    ({"result": {}}, "unexpected_format"), ({"result": None}, "unexpected_format"),
    ({"error": {"code": -1, "message": f"authentication required for {MAIL}"}}, "signed_out"),
    ({"error": {"code": -1, "message": "backend failed"}}, "unreachable"),
    ({"error": {"code": -32600, "message": "x", "data": {"reason": "usageUnavailable"}}}, "usage_unavailable"),
    ({"result": {"rateLimits": {"limitId": "codex"}, "rateLimitsByLimitId": {
        MAIL: {"primary": FULL_CODEX}}}}, "refused")])
def test_codex_failure_says_why_and_keeps_the_last_reading(state, mode, reason):
    assert ask(GOOD) is None
    started = time.monotonic()
    assert ask(mode, 1.0 if mode == "hangs" else 15.0) == reason
    assert time.monotonic() - started < 14
    (doc,) = al.load_all()
    assert doc["last_error"]["reason"] == reason and stored_percent() == [12]
    assert MAIL.encode() not in b"".join(p.read_bytes() for p in state.iterdir())


def test_codex_not_installed():
    assert ac.read_codex("default", ("/nonexistent/codex",)) == "not_installed"


def test_codex_helpers_end_with_the_call(tmp_path):
    """Also a helper in the same group that ignores SIGTERM and outlives its parent."""
    note = tmp_path / "pid"
    helper = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(60)"
    parent = textwrap.dedent(f"""
        import subprocess, sys
        child = subprocess.Popen([sys.executable, "-c", {helper!r}], stdout=subprocess.PIPE)
        child.stdout.readline()
        open({str(note)!r}, "w").write(str(child.pid))
        """) + FAKE
    assert ac.read_codex("default", (sys.executable, "-c", parent, json.dumps(GOOD)), 15.0) is None
    stat = Path(f"/proc/{note.read_text()}/stat")
    deadline = time.monotonic() + 5
    while (alive := stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] != "Z") \
            and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not alive


# --- display, and nothing else changes

def show(capsys, *argv):
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def test_display_names_every_state(estate, monkeypatch):
    now = datetime.fromtimestamp(NOW, timezone.utc)
    al.save(claude(NOW - 180, five_hour={"used_percentage": 23.5, "resets_at": NOW + HOUR},
                   seven_day={"used_percentage": 100, "resets_at": NOW + WEEK}))
    al.save(codex(NOW - 2 * HOUR, primary={**FULL_CODEX, "resetsAt": NOW - HOUR},
                  secondary={"usedPercent": 41, "windowDurationMins": 10080}))
    al.save_error("codex", "default", "timed_out", NOW - 60)
    monkeypatch.setattr(ac, "estimates", lambda *a: {("anthropic", WEEK): {
        "used_percent": 12.0, "budget_basis": "placeholder"}})
    docs = ac.build([], now)
    lines = [" ".join(line.split()) for line in ac.format_text(docs, now).splitlines()]
    assert lines == [
        "PROVIDER ACCOUNT WINDOW USED RESETS READ STATE OUR ESTIMATE",
        "anthropic default 5h 23.5% 2027-01-15T09:00Z 3m ago fresh -",
        "anthropic default week 100% 2027-01-22T08:00Z 3m ago fresh 12% of placeholder budget",
        "codex default 5h unknown (was 20%) 2027-01-15T07:00Z 2h ago reset passed -",
        "codex default week 41% unknown 2h ago old -",
        "",
        "anthropic/default: full; work can start after 2027-01-22T08:00Z",
        "codex/default: last read failed (timed_out, 1m ago); showing the last good reading"]
    assert ac.status_lines(docs, now, 1) == ["allowance: 2 accounts (lanectl allowance)"]
    first, second = ac.status_lines(docs, now, 3)
    assert first == ("allowance: anthropic 5h 23.5% resets 2027-01-15T09:00Z read 3m ago · "
                     "week 100% resets 2027-01-22T08:00Z read 3m ago · "
                     "full; work can start after 2027-01-22T08:00Z")
    assert "week 41% (old) resets unknown" in second and "timed_out" in second


def test_never_read_is_unknown_in_both_views(estate, capsys):
    code, out = show(capsys, "allowance")
    assert code == 0 and "codex" in out and "unknown" in out and "0%" not in out
    code, out = show(capsys, "status")
    assert code == 0 and "allowance: anthropic unknown (never read)" in out
    code, out = show(capsys, "status", "--json")
    assert [d["records"] for d in json.loads(out)["allowance"]] == [[], []]


def test_reported_reading_and_estimate_stay_separate(estate):
    policy = Path(__file__).parents[2] / "governance" / "allocation.toml"
    (Path(os.environ["LANECTL_HOME"]) / "governance" / "allocation.toml").write_text(policy.read_text())
    now = datetime.now(timezone.utc)
    al.save(claude(now.timestamp(), seven_day={"used_percentage": 40, "resets_at": now.timestamp() + WEEK}))
    rec = ac.build([], now)[0]["records"][0]
    assert rec["used_percent"] == 40
    assert rec["estimate"] == {"used_percent": 0.0, "budget_basis": "placeholder"}


@pytest.mark.parametrize("used", [None, 0, 100])
def test_lane_decisions_do_not_depend_on_readings(estate, used):
    _, release, log = estate
    if used is not None:
        now = time.time()
        for provider in (claude(now, five_hour={"used_percentage": used, "resets_at": now + HOUR}),
                         codex(now, primary={"usedPercent": used, "windowDurationMins": 300, "resetsAt": now + HOUR})):
            al.save(provider)
    for item in ("one", "two", "three", "four"):
        release(item, SUB_TEST)
    outcomes = [runner.admit("implement", log) for _ in range(4)]
    assert [isinstance(o, str) for o in outcomes] == [False, False, False, True]
    assert outcomes[3].startswith("cap: concurrency")
    shadow = [e["data"] for e in log.read() if e["type"] == "admission.shadow"]
    assert [d["static"] for d in shadow] == ["admit", "admit", "admit", "block"]
    assert "allowance" not in json.dumps(shadow)


def test_only_the_displays_import_the_readings():
    source = Path(al.__file__).parent
    users = {p.name for p in source.rglob("*.py") if "allowance_cli" in p.read_text()
             or "import allowance" in p.read_text()}
    # resume.py reads them only to time the restart of work a provider's limit already stopped.
    assert users - {"allowance.py"} == {"allowance_cli.py", "status.py", "resume.py"}
