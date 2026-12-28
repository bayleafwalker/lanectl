"""Carry on by itself after a subscription usage limit (``lanectl resume``).

State is a projection of two append-only files, so it survives restarts. The event log gets
no new event types, so an earlier lanectl still reads it:

- A waiting entry is an ``attempt.finished`` with a ``limit``. The stopped item is parked,
  so no ordinary admission takes it. A start is an ``item.claimed`` with
  ``resumes_attempt_id``; that one record also uses the permission up.
- ``resume.jsonl`` beside the log holds permissions, cancellations and the few facts only
  this module needs. A line that cannot be read counts as a cancellation of everything.

A start is a new attempt of the same release, model, lane and repository settings, from the
same base commit, with the same subscription sign-in. If any of that is in doubt, nothing
starts and the entry says why. Nothing here calls a provider.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from . import allowance, limits, render, signin
from .events import EventLog, project_items

SCHEMA = "lanectl.resume/v1"
#: Never start sooner than this after a stop, whatever a message or reading says.
MIN_WAIT_S = 300
#: Margin after a stated reset.
AFTER_RESET_S = 60
#: Without a reset time, or this long after it, the work goes to a person.
GIVE_UP_S = 8 * 86400
#: Unattended starts per release: (period in seconds, most starts).
START_LIMITS = ((5 * 3600, 2), (7 * 86400, 6))
#: Unattended starts over all releases per 5 hours, unless ``resume_starts_per_5h`` in
#: ``governance/integrator.toml`` says otherwise.
ALL_STARTS, ALL_PERIOD_S = 4, 5 * 3600

WAITING, DUE, PERSON = "waiting", "due", "needs you"
CONTINUED, CANCELLED, SUPERSEDED = "continued", "cancelled", "taken over"
ALLOWED, NOT_COVERED = "allowed", "not covered"
OPEN = (WAITING, DUE, PERSON, ALLOWED, NOT_COVERED)


def clock() -> float:
    return time.time()


def work_digest(rel, lane, repo) -> str:
    """Everything that says what the work is and what an attempt at it may do."""
    release = dataclasses.asdict(rel)
    folder = Path(release.pop("release_dir") or ".") / "files"
    files = {}
    for name in rel.acceptance.files:
        try:
            files[name] = hashlib.sha256((folder / name).read_bytes()).hexdigest()
        except OSError:
            files[name] = None
    whole = [release, files, dataclasses.asdict(lane), dataclasses.asdict(repo) if repo else None]
    return hashlib.sha256(json.dumps(whole, sort_keys=True, default=str).encode()).hexdigest()


def stop_record(model: str, result, repo: Path, base_sha: str) -> dict | None:
    """The ``limit`` payload of an attempt stopped by a subscription limit, else None."""
    provider = limits.provider_of(model)
    if provider is None or result.outcome != "failed" or result.exit_code in (124, 130) \
            or not limits.is_limit(result.provider_error, result.error_type):
        return None
    now = clock()
    reset, assumed, guessed = limits.reset_of(result.provider_error or "", result.error_type,
                                              result.retry_after_ms, now)
    return {"provider": provider, "account": allowance.account_label(),
            "signin": signin.current(provider, repo, base_sha),
            "stopped_at": now, "reset_at": reset, "zone_assumed": assumed, "guessed": guessed}


# --- the side file ---------------------------------------------------------------------------

def _side(log) -> Path:
    return log.path.with_name("resume.jsonl")


def _records(log) -> list[dict]:
    try:
        text = _side(log).read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
            if record["kind"] not in ("allow", "cancel", "claimed", "launched", "rescheduled", "handed"):
                raise ValueError
            record["after"] = int(record["after"])
        except (ValueError, KeyError, TypeError):
            record = {"kind": "cancel", "release": None, "after": None}     # unreadable: fail closed
        records.append(record)
    # When it was written is unknown: take the latest it can have been.
    latest = sys.maxsize
    for record in reversed(records):
        latest = record["after"] = latest if record["after"] is None else record["after"]
    return records


def _write(log, events: list[dict], kind: str, release: str | None, **data) -> None:
    """Append one record, placed after the events seen. Call inside ``log.locked()``."""
    path = _side(log)
    line = json.dumps({"kind": kind, "release": release, "after": len(events), **data}, sort_keys=True)
    with open(path, "a+b") as fh:
        if fh.tell():
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = "\n" + line
        fh.write((line + "\n").encode())
        fh.flush()
        os.fsync(fh.fileno())


def _merged(events: list[dict], records: list[dict]):
    """``(position, event, record)`` of both files in the order things happened."""
    pending, position = list(records), 0
    for index in range(len(events) + 1):
        while pending and (pending[0]["after"] <= index or index == len(events)):
            yield position, None, pending.pop(0)
            position += 1
        if index < len(events):
            yield position, events[index], None
            position += 1


# --- projection ------------------------------------------------------------------------------

def _takes_over(event: dict, attempt_id: str) -> bool:
    """Whether a later event for the item means someone else now decides about it."""
    kind, data = event["type"], event["data"]
    if kind in ("item.claimed", "item.requeued", "item.landed", "progress.reviewed",
                "release.published", "release.publication.invalidated"):
        return True
    if kind == "decision.recorded":
        return data.get("by") != "gates" or data.get("attempt_id") != attempt_id
    return kind == "item.parked" and data.get("attempt_id") != attempt_id


@dataclasses.dataclass
class State:
    waits: list[dict]
    #: release -> permission not yet used: ``(work digest, how it was given)``
    unused: dict[str, tuple[str | None, str]]
    #: release -> position of the last cancellation; None stands for all releases
    cancelled: dict
    claimed: dict[str, int]      # attempt -> position of its claim
    starts: list[float]          # when any release was claimed by itself


def project(events: list[dict], records: list[dict]) -> State:
    found: dict[str, dict] = {}
    claims: dict[str, dict] = {}
    of_item: dict[str, str] = {}
    claimed: dict[str, int] = {}
    finished: set[str] = set()
    cancelled: dict = {}
    used: dict[str, int] = {}
    allows: dict[str, tuple[int, dict]] = {}
    launched: dict[str, list[float]] = {}
    latched: set[str] = set()
    starts: list[float] = []
    for position, event, record in _merged(events, records):
        if record is not None:
            kind, release = record["kind"], record["release"]
            wait = found.get(release)
            if kind == "cancel":
                cancelled[release] = position
            elif kind == "allow":
                allows[release] = position, record
                if record["by"] == "person":       # only a person clears the start limit
                    latched.discard(release)
                    launched.pop(release, None)
                if wait and (record["by"] == "person" or not wait.get("latch")):
                    wait.pop("closed", None)
            elif kind == "claimed":
                starts.append(record["at"])
            elif kind == "launched":
                launched.setdefault(release, []).append(record["at"])
            elif kind == "handed":
                if record.get("latch"):
                    latched.add(release)
                if wait and wait["attempt_id"] == record["attempt"]:
                    wait["closed"], wait["latch"] = record["reason"], bool(record.get("latch"))
            elif kind == "rescheduled" and wait and wait["attempt_id"] == record["attempt"]:
                wait["reset_at"], wait["zone_assumed"], wait["guessed"] = record["at"], False, False
            continue
        kind, data, item = event["type"], event["data"], event.get("item_id")
        if item is None:
            continue
        if kind == "item.claimed":
            claims[data["attempt_id"]] = data
            of_item[data["attempt_id"]] = item
            claimed[data["attempt_id"]] = position
            if data.get("resumes_attempt_id"):
                used[item] = position
        elif kind == "attempt.finished":
            finished.add(data["attempt_id"])
            if isinstance(data.get("limit"), dict) and data["attempt_id"] in claims:
                found[item] = {**data["limit"], "item_id": item, "attempt_id": data["attempt_id"],
                               "claim": claims[data["attempt_id"]], "message": data.get("provider_error", "")}
                continue
        wait = found.get(item)
        if wait and "after" not in wait and _takes_over(event, wait["attempt_id"]):
            wait["after"] = event

    def stop_of(release: str) -> int:
        return max(cancelled.get(release, -1), cancelled.get(None, -1))

    unused = {release: (record["digest"], f"allowed by a {record['by']}")
              for release, (position, record) in allows.items()
              if position > max(stop_of(release), used.get(release, -1))}
    for release, wait in found.items():
        attempt = wait["attempt_id"]
        permit = unused.get(release)
        if permit is None and wait["claim"].get("resume_permission") and claimed[attempt] > stop_of(release):
            permit = wait["claim"].get("work_digest"), "given to the run"
        wait["permit"] = permit
        wait["cancelled"] = stop_of(release) > claimed[attempt] and release not in unused
        wait["starts"] = launched.get(release, [])
        wait["latched"] = release in latched
    # A run's permission on an attempt that is still going counts as given, and is shown.
    for attempt, data in claims.items():
        release = of_item[attempt]
        if data.get("resume_permission") and attempt not in finished and release not in unused \
                and claimed[attempt] > stop_of(release):
            unused[release] = data.get("work_digest"), f"given to the run; {attempt} is open"
    waits = sorted(found.values(), key=lambda w: (w["stopped_at"], w["item_id"]))
    return State(waits, unused, cancelled, claimed, starts)


def _state(log, events: list[dict] | None = None) -> State:
    return project(log.read() if events is None else events, _records(log))


def waits(log) -> list[dict]:
    return _state(log).waits


class Context:
    """The releases and settings as they are now."""

    def __init__(self, events: list[dict]):
        from .config import load_releases, load_repos

        self.events = events
        self.releases = {rel.id: rel for rel in load_releases()}
        self.repos = load_repos()

    def current(self, release: str, lane_name: str):
        """``(release, lane as an attempt would get it, repository)``; raises when unclear."""
        from . import delivery_policy
        from .config import load_lane

        rel = self.releases[release]
        lane = load_lane(lane_name)
        bound = delivery_policy.resolve(self.events, release)
        if bound is not None:
            lane = delivery_policy.effective_lane(bound, lane)
        return rel, lane, self.repos[rel.repo]


def _changed(ctx: Context, wait: dict) -> str | None:
    """Why a new attempt would not be the same work with the same permissions."""
    from . import delivery_policy, specification
    from .ready import eligible_models

    claim, release = wait["claim"], wait["item_id"]
    if release not in ctx.releases or ctx.releases[release].draft:
        return "the release is withdrawn"
    try:
        rel, lane, repo = ctx.current(release, claim["lane"])
    except Exception as exc:
        return f"the release's settings cannot be read ({type(exc).__name__})"
    if delivery_policy.resolve(ctx.events, release) != claim.get("effective_policy") \
            or claim.get("work_digest") != work_digest(rel, lane, repo):
        return "the release, its acceptance, the lane or the repository settings changed since the stop"
    if specification.implementation_models(rel, eligible_models(rel, lane, repo)).get(claim["model"], 0) <= 0:
        return f"{claim['model']} is no longer eligible for it"
    if lane.sandbox.get("mode") == "appservice":
        return "appservice attempts are not continued automatically"
    if wait["permit"] and wait["permit"][0] != claim["work_digest"]:
        return "what was allowed differs from what was stopped; `lanectl resume allow` again"
    return None


def _sign_in(ctx: Context, wait: dict) -> str | None:
    """Why this process must not start it: it might pay, or sign in as someone else."""
    repo = ctx.repos[ctx.releases[wait["item_id"]].repo]
    now = signin.current(wait["provider"], repo.path, wait["claim"]["base_sha"])
    if "refused" in now:
        return f"not starting: {now['refused']}"
    if now != wait["signin"] or allowance.account_label() != wait["account"]:
        return "not starting: a different account is signed in, or a model or limit setting changed"
    return None


def _readings(wait: dict) -> list[dict]:
    return [r for doc in allowance.load_all()
            if doc["provider"] == wait["provider"] and doc["account"] == wait["account"]
            for r in doc["records"]]


def assess(ctx: Context, wait: dict, others: list[dict], now: float,
           *, shown: bool = False) -> tuple[str, str, float | None]:
    """``(state, why, until)`` of one entry. ``until`` is None when it is not known."""
    after = wait.get("after")
    if after is not None:
        if after["type"] == "item.claimed" and after["data"].get("resumes_attempt_id") == wait["attempt_id"]:
            return CONTINUED, f"continued as {after['data']['attempt_id']}", None
        return SUPERSEDED, f"{after['type']} was recorded for it", None
    if wait["cancelled"]:
        return CANCELLED, "cancelled; it stays parked", None
    if "closed" in wait:
        return PERSON, wait["closed"], None
    if wait["latched"]:
        return PERSON, "too many automatic starts; `lanectl resume allow` on a terminal clears it", None
    if wait["permit"] is None:
        return PERSON, "no permission to continue by itself (lanectl resume allow)", None
    if "account" not in wait["signin"]:
        return PERSON, f"the sign-in at the stop was not clear: {wait['signin']['refused']}", None
    if wait["guessed"] and wait["claim"].get("resumes_attempt_id"):
        return PERSON, "stopped again and the provider gave no reset time", None
    if changed := _changed(ctx, wait):
        return PERSON, changed, None
    stopped, provider = wait["stopped_at"], wait["provider"]
    if now < stopped - allowance.SKEW_S:
        return WAITING, "the clock is behind the time of the stop", wait["reset_at"]
    records = _readings(wait)
    answer, full_until = allowance.can_start(records, now)
    if answer == "person":
        return PERSON, "a spending limit is reached; waiting does not clear it", None
    known = [wait["reset_at"], full_until if answer == "after" else None]
    # A later stop on the same subscription says more about its reset than this one does.
    known += [o["reset_at"] for o in others if o["provider"] == provider and o["account"] == wait["account"]
              and o["stopped_at"] > stopped and o["reset_at"] is not None and o["reset_at"] > now]
    reset = max((t for t in known if t is not None), default=None)
    if now - (stopped if reset is None else max(reset, stopped)) > GIVE_UP_S:
        why = "no reset time became known" if reset is None else "long past its reset"
        return PERSON, why, reset
    own = [r for r in records if r["limit"] == allowance.MAIN and r["kind"] == allowance.TIME]
    # Room earlier than announced counts only if it was read after the stop.
    early = answer == "now" and own and all(r["read_at"] > stopped for r in own)
    if not early:
        if answer == "after" and reset is not None and reset > now:
            return WAITING, f"{provider} allowance is full", reset
        if reset is None:
            return WAITING, f"{provider} usage limit; reset time unknown", None
        if now < reset + AFTER_RESET_S:
            note = ", time zone assumed UTC" if wait["zone_assumed"] else ""
            note = ", reset guessed from the window's length" if wait["guessed"] else note
            return WAITING, f"{provider} usage limit{note}", reset
    if now < stopped + MIN_WAIT_S:
        return WAITING, f"{provider} usage limit; too soon after the stop", stopped + MIN_WAIT_S
    refused = _sign_in(ctx, wait)
    if refused and not (shown and signin.NOT_ASKED in refused):
        return WAITING, refused, reset
    return DUE, "allowance has room" if early else f"{provider} reset has passed", reset


def _not_covered(events: list[dict]) -> list[dict]:
    """Parked Codex failures: they may be limits, which lanectl cannot tell."""
    rows = []
    for release, view in sorted(project_items(events).items()):
        last = view.attempts[-1] if view.attempts else {}
        if view.state == "parked" and str(last.get("model")).startswith("gpt-") \
                and (last.get("finished") or {}).get("outcome") == "failed":
            rows.append(_row(release, last["attempt_id"], NOT_COVERED,
                             "Codex usage limits are not recognised; treated as an ordinary failure"))
    return rows


def _row(release, attempt, state, why, **more) -> dict:
    return {"release": release, "attempt": attempt, "state": state, "why": why, "since": None,
            "until": None, "zone_assumed": False, "permitted": False, **more}


def entries(log, events: list[dict], now: float) -> list[dict]:
    with signin.no_asking():     # showing what waits never starts OpenCode
        return _entries(log, events, now)


def _entries(log, events: list[dict], now: float) -> list[dict]:
    state = _state(log, events)
    rows = []
    ctx = Context(events) if state.waits else None
    for wait in state.waits:
        status, why, until = assess(ctx, wait, state.waits, now, shown=True)
        rows.append(_row(wait["item_id"], wait["attempt_id"], status, why, since=wait["stopped_at"],
                         until=until, zone_assumed=wait["zone_assumed"],
                         permitted=wait["permit"] is not None and not wait["cancelled"],
                         provider=wait["provider"], message=wait["message"]))
    listed = {r["release"] for r in rows if r["state"] in OPEN}
    items = project_items(events) if state.unused else {}
    for release, (_, how) in sorted(state.unused.items()):
        if release not in listed and (release not in items or items[release].state != "landed"):
            rows.append(_row(release, None, ALLOWED, f"may continue once after a usage limit ({how})",
                             permitted=True))
    return rows + _not_covered(events)


# --- starting --------------------------------------------------------------------------------

class CannotRun(Exception):
    """The acceptance tests gave no answer."""


def _acceptance_passes(rel, lane, repo, tip: str) -> bool:
    """Run the release's acceptance on ``tip``, in the lane's sandbox and time limit."""
    from . import runner
    from . import sandbox as sandboxing
    from .config import home
    from .events import state_dir

    if not rel.acceptance.exec or repo.train_isolation == "appservice":
        raise CannotRun("no acceptance command can be run here")
    env = {k: v for k, v in os.environ.items() if k != "CREDENTIALS_DIRECTORY"}
    deadline = time.monotonic() + lane.timeout_s
    repo.worktree_root.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="done-check-", dir=repo.worktree_root))
    try:
        checkout = folder / "checkout"
        runner.git(repo.path, "clone", "-q", "--shared", "--no-checkout", str(repo.path), str(checkout))
        runner.git(checkout, "checkout", "-q", "--detach", tip)
        runner.git(checkout, "remote", "remove", "origin")
        runner._copy_acceptance(rel, checkout)
        roots = [*lane.sandbox.get("readonly", ()), str(state_dir().resolve()), str(home().resolve()),
                 str(Path(repo.path).resolve())]
        box = sandboxing.from_lane(dict(lane.sandbox, readonly=list(dict.fromkeys(roots))),
                                   (str(checkout.resolve()),), lane.timeout_s + 60,
                                   attempt_id=folder.name)     # names the unit, so it can be stopped

        def code(command: str) -> int:
            child = subprocess.Popen(box.wrap_shell(command, checkout), shell=True, cwd=checkout, env=env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                return child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)      # our own child's group
                child.wait()
                box.cancel()
                raise CannotRun("the acceptance tests ran past the lane's time limit") from None

        if code("true"):
            raise CannotRun("the sandbox does not start")
        if repo.setup_cmd and code(repo.setup_cmd):
            raise CannotRun("the setup command fails on main")
        for command in rel.acceptance.exec:
            status = code(command)
            if status in (1, 2):       # a test failure; 2 is also pytest's missing import
                return False
            if status:
                raise CannotRun(f"an acceptance command ended with status {status}")
        return True
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _main_tips(repo) -> tuple[list[str], str, str]:
    """``(local and remote heads of main, verdict, why)``; no verdict when all were seen."""
    def git(*args):
        return subprocess.run(["git", "-C", str(repo.path), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

    head = git("rev-parse", "--verify", f"refs/heads/{repo.main}")
    if head.returncode:
        return [], "ask", f"cannot find {repo.main} to see whether the work landed"
    tips = [head.stdout.strip()]
    for remote in git("remote").stdout.split():
        fetched = git("fetch", "-q", "--no-tags", remote, repo.main)
        head = git("rev-parse", "--verify", "FETCH_HEAD")
        if fetched.returncode or head.returncode:
            return tips, "later", f"cannot fetch {repo.main} from {remote} to see whether the work landed"
        tips.append(head.stdout.strip())
    return tips, "", ""


def _done_check(rel, lane, repo) -> tuple[str, str, str]:
    """Whether the work may have landed by hand: ``(verdict, why, local main)``.

    The verdict is ``start``, ``ask`` a person, or ``later`` when main cannot be seen.
    """
    def git(*args):
        return subprocess.run(["git", "-C", str(repo.path), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

    local = ""
    try:
        tips, verdict, why = _main_tips(repo)
        local = tips[0] if tips else ""
        if verdict:
            return verdict, why, local
        tips = list(dict.fromkeys(tips))
        named = re.compile(rf"(?<![\w-]){re.escape(rel.id)}(?:-a\d+)?(?![\w-])")
        for tip in tips:
            messages = git("log", "--format=%B", f"{rel.base_sha}..{tip}")
            if messages.returncode:
                return "ask", f"cannot read what {repo.main} holds since the release's base", local
            if named.search(messages.stdout):
                return "ask", f"may already be done: a commit on {repo.main} names the release", local
        for tip in tips:
            if _acceptance_passes(rel, lane, repo, tip):
                return "ask", f"may already be done: its acceptance tests pass on {repo.main}", local
    except CannotRun as why:
        return "ask", f"cannot tell whether it is already done: {why}", local
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return "ask", f"cannot tell whether it is already done ({type(exc).__name__})", local
    return "start", "", local


def _main_seen(repo) -> tuple[str, str]:
    """``(local main, how old what is known of it is)``; nothing is fetched."""
    def git(*args):
        done = subprocess.run(["git", "-C", str(repo.path), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)
        return done.returncode, done.stdout.strip()

    code, head = git("rev-parse", "--verify", f"refs/heads/{repo.main}")
    if code:
        return "", f"cannot find {repo.main}"
    remotes = git("remote")[1].split()
    if not remotes:
        return head, "local; no remote"
    missing = [r for r in remotes if git("rev-parse", "--verify", f"refs/remotes/{r}/{repo.main}")[0]]
    fetched = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")[1]) / "FETCH_HEAD"
    age = (f"last fetch {max(0, int((time.time() - fetched.stat().st_mtime) // 60))} min ago"
           if fetched.is_file() else "never fetched since the clone")
    return head, f"not fetched now, {age}" + (f"; nothing known from {', '.join(missing)}" if missing else "")


def check(lane_name: str, *, asking: bool = False) -> list[tuple[bool | None, str]]:
    """Whether a resume could start from this environment now, needing no limit to have happened.

    Nothing is fetched or written. Only ``asking`` starts OpenCode to question the console.
    ``None`` marks what cannot be known without that.
    """
    from . import sandbox as sandboxing
    from .config import load_lane, load_repos

    lane, found = load_lane(lane_name), []
    cap, why = _starts_allowed()
    if not cap:
        found.append((False, f"no automatic starts: {why}"))
    with tempfile.TemporaryDirectory(prefix="lanectl-check-") as folder:
        box = sandboxing.from_lane(lane.sandbox, (folder,), 60, attempt_id=Path(folder).name)
        try:
            started = subprocess.run(box.wrap_shell("true", Path(folder)), shell=True, cwd=folder,
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=60).returncode == 0
        except subprocess.TimeoutExpired:
            box.cancel()
            started = False
    found.append((started, f"lane {lane_name} sandbox: " + ("starts" if started else "does not start, so "
                                                         "the done check cannot run")))
    signin.forget()
    for name, repo in sorted(load_repos().items()):
        if repo.train_isolation == "appservice":
            found.append((False, f"{name}: no resume, its acceptance cannot be run here"))
            continue
        try:
            head, seen = _main_seen(repo)
        except (OSError, subprocess.SubprocessError) as exc:
            head, seen = "", f"cannot read the repository ({type(exc).__name__})"
        found.append((bool(head), f"{name} main: {seen}"))
        if not head:
            continue
        for tool, provider in (("claude", "anthropic"), ("opencode-go", "opencode")):
            sign_in = signin.current(provider, repo.path, head, may_ask=asking)
            refused = sign_in.get("refused", "")
            if refused == signin.NOT_ASKED:
                found.append((None, f"{name} {tool}: depends on the OpenCode Console's answer at the start "
                                    "(--ask gets it now)"))
            else:
                found.append((not refused, f"{name} {tool}: {refused or 'sign-in can be told'}"))
    found.append((True, "codex: not covered, a Codex limit is an ordinary failure"))
    return found


def _starts_allowed() -> tuple[int, str]:
    """The cap over all releases, and where it comes from; an unclear file allows none."""
    from .config import home
    from .landing import DEFAULT_AUTHORITY

    try:
        value = tomllib.loads((home() / DEFAULT_AUTHORITY).read_text()).get("resume_starts_per_5h", ALL_STARTS)
    except FileNotFoundError:
        value = ALL_STARTS
    except (OSError, ValueError):
        return 0, f"cannot read {DEFAULT_AUTHORITY}"
    if type(value) is not int or value < 0:
        return 0, f"resume_starts_per_5h in {DEFAULT_AUTHORITY} is not a count"
    return value, f"the cap of {value} automatic starts in 5 hours over all releases is reached"


def _open_resume_claims(events: list[dict], records: list[dict]) -> list[tuple[str, dict]]:
    """``(release, claim)`` of resume claims whose runner died before the provider was asked."""
    from . import reap

    items = project_items(events)
    asked = {r.get("claim") for r in records if r["kind"] == "launched"}
    finished = {e["data"]["attempt_id"] for e in events if e["type"] == "attempt.finished"}
    found = []
    for event in events:
        data = event["data"]
        if event["type"] != "item.claimed" or not data.get("resumes_attempt_id"):
            continue
        view, aid = items[event["item_id"]], data["attempt_id"]
        if view.open_attempt is None or view.open_attempt["attempt_id"] != aid or aid in asked | finished:
            continue
        unit = data.get("worker_unit")
        if reap.runner_dead(data.get("runner_process")) and (unit is None or reap.unit_inactive(unit)):
            found.append((event["item_id"], data))
    return found


def _stopped(events: list[dict], release: str, claim: dict) -> dict:
    """The entry a resume claim answers, rebuilt for a start that was cut off."""
    stopped = claim["resumes_attempt_id"]
    by_type = {(e["type"], e["data"].get("attempt_id")): e["data"] for e in events}
    return {**by_type["attempt.finished", stopped]["limit"], "item_id": release, "attempt_id": stopped,
            "claim": by_type["item.claimed", stopped], "permit": None}


def _candidates(ctx: Context, state: State, records: list[dict], lane_name: str, now: float,
                hold: dict) -> list[tuple[dict, str | None]]:
    """``(stop, cut-off claim or None)`` of what could start now."""
    found = []
    for release, claim in _open_resume_claims(ctx.events, records):
        cancel = max(state.cancelled.get(release, -1), state.cancelled.get(None, -1))
        if claim["lane"] != lane_name or cancel > state.claimed[claim["attempt_id"]] \
                or any(r["kind"] == "handed" and r.get("claim") == claim["attempt_id"] for r in records):
            continue
        wait = _stopped(ctx.events, release, claim)
        if refused := _changed(ctx, wait) or _sign_in(ctx, wait):
            hold.setdefault(release, refused)
        else:
            found.append((wait, claim["attempt_id"]))
    for wait in state.waits:
        if wait["claim"]["lane"] == lane_name and assess(ctx, wait, state.waits, now)[0] == DUE:
            found.append((wait, None))
    return found


def claim_next(log, lane_name: str, *, now: float | None = None, hold: dict | None = None):
    """Record the claim for one due entry; ``(claim, stop)`` or None. ``hold`` collects refusals.

    The claim is the single record that both starts the work and uses the permission up.
    Acceptance tests run outside the log lock; everything else is read again under it.
    """
    from . import adapters, delivery_policy, reap, runner
    from . import sandbox as sandboxing
    from .ready import readiness

    hold = {} if hold is None else hold
    if not isinstance(log, EventLog) or not _state(log).waits:
        return None          # nothing was ever stopped here: leave the log as it is
    now = clock() if now is None else now
    _ask_ahead(log)          # OpenCode is asked here, never while the log is locked
    with signin.no_asking(), log.locked():
        ctx = Context(log.read())
        runner.sync_releases(log, list(ctx.releases.values()))
        ctx.events = log.read()
        records = _records(log)
        state = project(ctx.events, records)
        for wait in state.waits:
            answer, until = allowance.can_start(_readings(wait), now)
            if answer == "after" and (wait["reset_at"] is None or until > wait["reset_at"]) \
                    and assess(ctx, wait, state.waits, now)[0] == WAITING:
                # Keep the later reset, in case the reading is gone next time.
                _write(log, ctx.events, "rescheduled", wait["item_id"], attempt=wait["attempt_id"], at=until)
    records = _records(log)
    for wait, predecessor in _candidates(ctx, project(ctx.events, records), records, lane_name, now, hold):
        item = wait["item_id"]
        if item in hold:
            continue
        cap, cap_reached = _starts_allowed()
        if sum(1 for at in project(ctx.events, records).starts if now - at < ALL_PERIOD_S) >= cap:
            hold[item] = cap_reached
            continue
        rel, lane, repo = ctx.current(item, lane_name)
        verdict, why, main = _done_check(rel, lane, repo)
        _ask_ahead(log)          # the tests may have run long: the answer must be a fresh one
        with signin.no_asking(), log.locked():
            ctx = Context(log.read())
            records = _records(log)
            state = project(ctx.events, records)
            # Cancelled, taken over or changed while the tests ran: then it is not there now.
            still = [c for c in _candidates(ctx, state, records, lane_name, now, hold) if c[0]["item_id"] == item]
            if not still:
                continue
            wait, predecessor = still[0]
            events, claim = ctx.events, wait["claim"]

            def hand(reason: str, **more) -> None:
                _write(log, events, "handed", item, attempt=wait["attempt_id"], reason=reason,
                       claim=predecessor, **more)

            if verdict != "start":
                hold[item] = why
                if verdict == "ask":
                    hand(why)
                continue
            rel, lane, repo = ctx.current(item, lane_name)
            if runner.git(repo.path, "rev-parse", f"refs/heads/{repo.main}", check=False) != main:
                hold[item] = f"{repo.main} moved while it was being checked"
                continue
            starts = next((w["starts"] for w in state.waits if w["item_id"] == item), [])
            if any(sum(1 for at in starts if now - at < period) >= most for period, most in START_LIMITS):
                hand("start limit reached", latch=True)
                continue
            cap, cap_reached = _starts_allowed()
            if sum(1 for at in state.starts if now - at < ALL_PERIOD_S) >= cap:
                hold[item] = cap_reached
                continue
            items = project_items(events)
            running, today, unlanded = runner.cap_usage(events, items, lane.lane)
            daily = lane.caps.get("items_per_day")
            reasons = readiness(rel, lane, ctx.repos)
            if runner._coordinated(rel.repo):
                reasons.extend(runner._coordination_isolation(rel, lane, repo))
            if running - (predecessor is not None) >= lane.caps["concurrency"] \
                    or (daily is not None and today >= daily) or unlanded >= lane.caps["accepted_unlanded_max"]:
                reasons.append("lane caps are full")
            admission = runner._provider_admission(events, rel, claim["model"])
            if admission["decision"] == "block":
                reasons.extend(admission["reasons"])
            if reasons:
                hold[item] = "; ".join(reasons)
                continue
            attempt_id = f"{item}-a{len(items[item].attempts) + 1}"
            worker = adapters.worker_for(claim["model"])
            unit = sandboxing.from_lane(lane.sandbox, (), lane.timeout_s + 120, attempt_id=attempt_id).unit
            extra = {}
            if predecessor:
                runner.reconcile_capacity(log, events, predecessor, actual=None, outcome="recovered", item_id=item)
                extra["replaces_attempt_id"] = predecessor
            _write(log, events, "claimed", item, claim=attempt_id, at=now)
            log.append("item.claimed", {
                "attempt_id": attempt_id, "resumes_attempt_id": wait["attempt_id"], **extra,
                "lane": lane.lane, "lane_revision": lane.revision, "lane_digest": lane.digest,
                "effective_policy": delivery_policy.resolve(events, item), "model": claim["model"],
                "worker": worker, "work_digest": claim["work_digest"],
                "release_revision": rel.revision, "base_sha": rel.base_sha, "prompt_feedback_version": 1,
                "branch": f"lane/{attempt_id}", "runner_process": reap.process_identity(),
                "worker_unit": unit if lane.sandbox.get("mode") == "systemd-run" else None}, item_id=item)
            runner.reserve_capacity(log, log.read(), rel, runner.provider_for(claim["model"]), attempt_id)
            return runner.Claim(rel, repo, lane, attempt_id, claim["model"], worker), wait
    return None


def _ask_ahead(log) -> None:
    if any(w["provider"] == "opencode" for w in _state(log).waits):
        signin.ask()


def launch(log, release: str, attempt_id: str, claim: dict) -> str | None:
    """Last look before the provider is asked: record the start, or say why not."""
    _ask_ahead(log)
    with signin.no_asking(), log.locked():
        events = log.read()
        state = project(events, _records(log))
        if max(state.cancelled.get(release, -1), state.cancelled.get(None, -1)) > state.claimed[attempt_id]:
            return "cancelled before the start"
        wait = _stopped(events, release, claim)
        if refused := _sign_in(Context(events), wait):
            return refused
        _write(log, events, "launched", release, attempt=wait["attempt_id"], claim=attempt_id, at=clock())
    return None


def run(log, lane_name: str = "implement", *, adapter_fn=None) -> list[str]:
    """Start and execute what is due, one after another; the lines ``resume run`` prints."""
    from . import runner

    lines, hold = [], {}
    signin.forget()          # one tick, one answer from OpenCode
    signin.sweep()
    while claimed := claim_next(log, lane_name, hold=hold):
        claim, wait = claimed
        lines.append(f"continuing {wait['attempt_id']} as {claim.attempt_id} -> {claim.model}")
        out = runner.execute(claim, log, adapter_fn)    # a failure there parks the item
        lines.append(out)
        if "-> rejected: infra" in out:
            break
    lines += [f"held {item}: {why}" for item, why in sorted(hold.items())]
    return lines


# --- command ---------------------------------------------------------------------------------

def _when(value: float | None) -> str:
    return "unknown" if value is None else datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def format_rows(rows: list[dict]) -> list[str]:
    if not rows:
        return ["Nothing is waiting for a usage limit, and no permission is given."]
    out = []
    for r in rows:
        line = f"{r['state']:11} {r['release']}"
        if r["since"] is not None:
            line += (f"  since {_when(r['since'])}  until {_when(r['until'])}"
                     + (" (zone assumed)" if r["until"] and r["zone_assumed"] else "")
                     + ("  permission given" if r["permitted"] else ""))
        out += [line, f"            {r['why']}"]
    return out


def register(sub) -> dict:
    p = sub.add_parser("resume", help="work stopped by a usage limit: show, allow, cancel, start")
    p.add_argument("action", nargs="?", default="list", choices=("list", "allow", "cancel", "run", "check"),
                   help="default: list what waits, since when, until when and why, and what is allowed; "
                        "check: whether a resume could start from here now, and if not, why")
    p.add_argument("releases", nargs="*", metavar="RELEASE", help="release ids for allow and cancel")
    p.add_argument("--lane", default="implement", help="lane for allow and run (default implement)")
    p.add_argument("--all", action="store_true",
                   help="cancel: withdraw everything; list: also continued, cancelled and taken-over work")
    p.add_argument("--ask", action="store_true",
                   help="check: also start OpenCode to ask what a Console account configures")
    p.add_argument("--json", action="store_true", help=f'one object (schema "{SCHEMA}")')
    return {"resume": _cmd}


def _known(args, ctx: Context) -> None:
    unknown = [r for r in args.releases if r not in ctx.releases
               and not any(e.get("item_id") == r for e in ctx.events)]
    if unknown:
        raise render.CliError(f"unknown release {unknown[0]}", fix="lanectl ready",
                              code=3, slug="release_not_found")


def _allow(args, log) -> int:
    from . import runner

    with log.locked():
        ctx = Context(log.read())
        runner.sync_releases(log, list(ctx.releases.values()))
        ctx.events = log.read()
        _known(args, ctx)
        # A terminal is how a person is told from a program that retries in their name.
        by = "person" if sys.stdin.isatty() else "program"
        for release in args.releases:
            try:
                digest = work_digest(*ctx.current(release, args.lane))
            except Exception as exc:
                raise render.CliError(f"cannot read the settings of {release} ({type(exc).__name__})",
                                      fix="lanectl ready", code=5, slug="release_unclear")
            _write(log, ctx.events, "allow", release, by=by, digest=digest)
            print(f"{release}: may continue once by itself after a usage limit")
    return 0


def _cancel(args, log) -> int:
    from . import runner

    with log.locked():
        ctx = Context(log.read())
        _known(args, ctx)
        for release in (None,) if args.all else args.releases:
            _write(log, ctx.events, "cancel", release)
        records = _records(log)
        # A start cut off before the provider was asked is closed, so that nothing reruns it.
        for release, claim in _open_resume_claims(ctx.events, records):
            if not args.all and release not in args.releases:
                continue
            aid = claim["attempt_id"]
            log.append("attempt.finished", {"attempt_id": aid, "outcome": "failed", "exit_code": -1,
                       "head_sha": "", "elapsed_s": 0.0, "escalation_reason": "cancelled"}, item_id=release)
            runner.reconcile_capacity(log, log.read(), aid, actual=None, outcome="recovered", item_id=release)
            rel = ctx.releases.get(release)
            runner.record_decision(log, item_id=release, attempt_id=aid, model=claim["model"],
                                   worker=claim["worker"], task_class=rel.task_class if rel else "unknown",
                                   size=rel.size if rel else "S", dec="parked",
                                   reasons=["cancelled by `lanectl resume cancel`"], follow="park", gates={})
        items = project_items(log.read())
    for release in ["everything"] if args.all else args.releases:
        running = release in items and items[release].open_attempt
        print(f"{release}: cancelled; permission withdrawn"
              + ("; the attempt now open is not stopped, but will not be continued" if running else ""))
    return 0


def _cmd(args, log) -> int:
    wants = args.action == "allow" or args.action == "cancel" and not args.all
    if wants != bool(args.releases):
        raise render.CliError("allow takes release ids; cancel takes release ids or --all; list, run and check take none",
                              fix="lanectl resume --help", code=2, slug="usage")
    if args.action != "list" and not isinstance(log, EventLog):
        raise render.CliError("resume works only with the local event log", code=5, slug="resume_backend")
    if args.action == "check":
        found = check(args.lane, asking=getattr(args, "ask", False))
        for ok, line in found:
            print(f"{ {True: 'ok', False: 'NO', None: '?'}[ok]:3} {line}")
        print("This is the environment of this shell; a timer may have another.")
        return 0 if all(ok for ok, _ in found) else 1
    if args.action == "run":
        for line in run(log, args.lane) or ["nothing to continue"]:
            print(line)
        return 0
    if args.action == "allow":
        return _allow(args, log)
    if args.action == "cancel":
        return _cancel(args, log)
    events = log.read()
    rows = entries(log, events, clock()) if isinstance(log, EventLog) else _not_covered(events)
    rows = [r for r in rows if args.all or r["state"] in OPEN]
    print(json.dumps({"schema": SCHEMA, "entries": rows}) if args.json else "\n".join(format_rows(rows)))
    return 0
