"""``lanectl allowance``: show reported subscription allowance; read Codex's when asked.

The Claude Code reading arrives through the status line helper (:mod:`lanectl.allowance`). Codex
is asked only by ``--read-codex``: one ``account/rateLimits/read`` request to a private
``codex app-server`` child under one deadline. Nothing here polls.
"""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from datetime import datetime, timezone

from . import allowance as al
from . import render

TIMEOUT_S = 20.0
_MAX_REPLY = 4 << 20
#: Providers that are listed as unknown until their first reading.
PROVIDERS = ("anthropic", "codex")
_HINT = {"anthropic": "arrives with the Claude Code status line",
         "codex": "read it with: lanectl allowance --read-codex"}


class ReadFailed(Exception):
    """A Codex read that gave no reading; ``args[0]`` is one of ``allowance.REASONS``."""


def _reason(error: object) -> str:
    """Classify an app-server error. Its text is inspected here and never kept or shown."""
    if not isinstance(error, dict):
        return "unexpected_format"
    data = error.get("data")
    if isinstance(data, dict) and data.get("reason") == "usageUnavailable":
        return "usage_unavailable"
    text = str(error.get("message", "")).lower()
    if any(word in text for word in ("authentication", "unauthorized", "log in", "login",
                                     "logged", "sign in", "signed")):
        return "signed_out"
    return "unreachable"


def ask_codex(command=("codex", "app-server"), timeout_s: float = TIMEOUT_S) -> dict:
    """Return the result of one ``account/rateLimits/read``, or raise :class:`ReadFailed`."""
    deadline = time.monotonic() + timeout_s
    try:
        # From "/" no project configuration applies; the own session lets cleanup reach helpers.
        proc = subprocess.Popen(list(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd="/", start_new_session=True)
    except OSError as exc:
        raise ReadFailed("not_installed") from exc
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            buffer = bytearray()

            def send(message: dict) -> None:
                try:
                    proc.stdin.write(json.dumps(message).encode() + b"\n")
                    proc.stdin.flush()
                except OSError as exc:
                    raise ReadFailed("unreachable") from exc

            def reply(ident: int) -> dict:
                while True:
                    while (end := buffer.find(b"\n")) >= 0:
                        line = bytes(buffer[:end])
                        del buffer[:end + 1]
                        if not line.strip():
                            continue
                        try:
                            message = json.loads(line)
                        except ValueError as exc:
                            raise ReadFailed("unexpected_format") from exc
                        # Notifications and server requests share the stream; they are not ours.
                        if not isinstance(message, dict) or message.get("id") != ident or "method" in message:
                            continue
                        if "error" in message:
                            raise ReadFailed(_reason(message["error"]))
                        return message.get("result")
                    left = deadline - time.monotonic()
                    if left <= 0 or not ready.select(left):
                        raise ReadFailed("timed_out")
                    chunk = os.read(proc.stdout.fileno(), 1 << 16)
                    if not chunk:
                        raise ReadFailed("unreachable")
                    buffer.extend(chunk)
                    if len(buffer) > _MAX_REPLY:
                        raise ReadFailed("unexpected_format")

            send({"id": 0, "method": "initialize", "params": {"clientInfo": {
                "name": "lanectl", "title": "lanectl", "version": "0"}}})
            reply(0)
            send({"method": "initialized"})
            send({"id": 1, "method": "account/rateLimits/read"})
            return reply(1)
    finally:
        _stop(proc)


def _stop(proc) -> None:
    """End the child and its process group, which is ours alone.

    A helper that moved itself to another session is not reached.
    """
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.wait(2)
        except subprocess.TimeoutExpired:
            continue
    proc.wait()
    for stream in (proc.stdin, proc.stdout):
        try:
            stream.close()
        except OSError:
            pass


def read_codex(account: str, command=("codex", "app-server"), timeout_s: float = TIMEOUT_S) -> str | None:
    """Read and store; return why it failed, or None. The last good reading survives a failure."""
    try:
        result = ask_codex(command, timeout_s)
        al.save(al.from_codex(result, time.time(), account))
        return None
    except ReadFailed as exc:
        reason = exc.args[0]
    except al.Refused:
        reason = "refused"
    except al.Malformed:
        reason = "unexpected_format"
    al.save_error("codex", account, reason, time.time())
    return reason


# --- display ---------------------------------------------------------------------------------

def estimates(events: list[dict], now: datetime) -> dict:
    """Today's ledger estimate per ``(provider, window length)``; shown beside, never combined."""
    from .capacity import AllocationPolicy, PolicyError, project
    try:
        policy = AllocationPolicy.load()
    except PolicyError:
        policy = None
    if policy is None:
        return {}
    views = project(events, policy, now)
    return {(name, w.length_s): {"used_percent": round(100 * views[name][w.name]["used"] / w.budget, 1),
                                 "budget_basis": w.budget_basis}
            for name, spec in policy.providers.items() for w in spec.windows
            if not w.models and w.budget}


def build(events: list[dict], now: datetime | None = None) -> list[dict]:
    """Everything known per account, plus an empty entry for a provider never read."""
    now = now or datetime.now(timezone.utc)
    ts, guess = now.timestamp(), estimates(events, now)
    stored = al.load_all()
    stored += [{"provider": p, "account": "default", "records": [], "last_error": None}
               for p in PROVIDERS if p not in {s["provider"] for s in stored}]
    out = []
    for doc in sorted(stored, key=lambda d: (d["provider"], d["account"])):
        answer, when = al.can_start(doc["records"], ts)
        rows = [{**r, "state": al.state(r, ts), "estimate": guess.get((doc["provider"], r["length_s"]))}
                for r in doc["records"]]
        out.append({**doc, "records": rows, "can_start": {"answer": answer, "at": when}})
    return out


def _name(rec: dict) -> str:
    """Window label from its length, so both providers read alike: ``5h``, ``week``."""
    length = rec["length_s"]
    if rec["kind"] == al.SPEND:
        label = "spend limit"
    elif not length:
        label = rec["window"]
    elif length == 604800:
        label = "week"
    else:
        size, unit = next(((s, u) for s, u in ((86400, "d"), (3600, "h")) if length % s == 0), (60, "m"))
        label = f"{length / size:g}{unit}"
    return label if rec["limit"] == al.MAIN else f"{label} ({rec['limit']})"


def _pct(value: float) -> str:
    return f"{round(value, 1):g}%"


def _used(rec: dict) -> str:
    if rec["state"] == al.UNKNOWN:
        return "unknown"
    if rec["state"] == al.RESET_PASSED:
        return f"unknown (was {_pct(rec['used_percent'])})"
    return _pct(rec["used_percent"])


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _ago(ts: float | None, now: datetime) -> str:
    return "unknown" if ts is None else render.ago(datetime.fromtimestamp(ts, timezone.utc).isoformat(), now)


def _reset(rec: dict) -> str:
    return "unknown" if rec["resets_at"] is None else _iso(rec["resets_at"])


def _notes(doc: dict, now: datetime) -> list[str]:
    """What a person should know beyond the numbers."""
    answer = doc["can_start"]
    out = []
    if answer["answer"] == "after":
        out.append(f"full; work can start after {_iso(answer['at'])}")
    elif answer["answer"] == "person":
        out.append("spending limit reached; waiting does not clear it, a person has to")
    elif any(r["kind"] == al.TIME and r["limit"] == al.MAIN and r["state"] in (al.FRESH, al.OLD)
             and r["used_percent"] >= 100 for r in doc["records"]):
        out.append("full; reset time unknown")
    if doc["last_error"]:
        kept = "; showing the last good reading" if doc["records"] else ""
        out.append(f"last read failed ({doc['last_error']['reason']}, "
                   f"{_ago(doc['last_error']['at'], now)}){kept}")
    return out


def format_text(docs: list[dict], now: datetime) -> str:
    rows, notes = [], []
    for doc in docs:
        who = [doc["provider"], doc["account"]]
        for r in doc["records"]:
            guess = r["estimate"]
            rows.append([*who, _name(r), _used(r), _reset(r), _ago(r["read_at"], now), r["state"],
                         f"{_pct(guess['used_percent'])} of {guess['budget_basis']} budget" if guess else "-"])
        if not doc["records"]:
            rows.append([*who, "unknown", "unknown", "unknown", "never", "unknown", "-"])
        who = "/".join(who)
        notes += [f"{who}: {note}" for note in _notes(doc, now)]
        if not doc["records"]:
            notes.append(f"{who}: no reading yet; {_HINT.get(doc['provider'], 'no source')}")
    head = ["PROVIDER", "ACCOUNT", "WINDOW", "USED", "RESETS", "READ", "STATE", "OUR ESTIMATE"]
    return "\n".join([*render.table(rows, head), *([""] if notes else []), *notes])


def status_lines(docs: list[dict], now: datetime, limit: int | None) -> list[str]:
    """One line per account for ``lanectl status``; a pointer when there is no room."""
    if not docs:
        return []
    if limit is not None and len(docs) > limit:
        return [f"allowance: {len(docs)} accounts (lanectl allowance)"]
    out = []
    for doc in docs:
        name = doc["provider"] + ("" if doc["account"] == "default" else f"/{doc['account']}")
        parts = [f"{_name(r)} {_used(r)}" + (" (old)" if r["state"] == al.OLD else "")
                 + ("" if r["state"] == al.RESET_PASSED else f" resets {_reset(r)}")
                 + f" read {_ago(r['read_at'], now)}" for r in doc["records"]]
        out.append(f"allowance: {name} " + (" · ".join([*(parts or ["unknown (never read)"]), *_notes(doc, now)])))
    return out


def register(sub) -> dict:
    p = sub.add_parser("allowance", help="subscription allowance as the providers report it")
    p.add_argument("--read-codex", action="store_true", help="ask the local Codex once, then show")
    p.add_argument("--account", default=None,
                   help="label to store the Codex reading under (default $LANECTL_ALLOWANCE_ACCOUNT or 'default')")
    p.add_argument("--json", action="store_true", help='one object (schema "lanectl.allowance/v1")')
    return {"allowance": _cmd}


def _cmd(args, log) -> int:
    failed = None
    if args.read_codex:
        try:
            failed = read_codex(args.account or al.account_label())
        except (OSError, al.Refused) as exc:
            raise render.CliError("cannot store the Codex reading", why=type(exc).__name__,
                                  fix="use a plain account label and a writable state directory") from exc
    now = datetime.now(timezone.utc)
    docs = build(log.read(), now)
    print(json.dumps({"schema": al.SCHEMA, "as_of": now.timestamp(), "accounts": docs}, sort_keys=True)
          if args.json else format_text(docs, now))
    return 1 if failed else 0
