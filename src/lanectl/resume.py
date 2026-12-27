"""Carry on by itself after a subscription usage limit (``lanectl resume``).

State is a projection of the event log, so it survives restarts:

- A waiting entry is an ``attempt.finished`` with a ``limit``. The stopped item is parked,
  so no ordinary admission takes it.
- Permission is given beforehand, either on the claim (``--resume-after-limit``) or by
  ``lanectl resume allow``. One automatic start uses it up, by recording the new claim.
- Anything another actor records for the item afterwards ends the wait.

A start is a new attempt of the same release revision, model and lane revision, from the
same base commit. Nothing here calls a provider to ask about allowance.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone

from . import allowance, limits, render
from .events import project_items

SCHEMA = "lanectl.resume/v1"
#: Never start sooner than this after a stop, whatever a message or reading says.
MIN_WAIT_S = 300
#: Margin after a stated reset.
AFTER_RESET_S = 60
#: Without a reset time, or this long after it, the work goes to a person.
GIVE_UP_S = 8 * 86400
#: Unattended starts per release: (period in seconds, most starts).
START_LIMITS = ((5 * 3600, 2), (7 * 86400, 6))
#: Variables that make a provider's CLI bill per use instead of using the subscription.
PAID = {"anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                      "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"),
        "codex": ("OPENAI_API_KEY", "CODEX_API_KEY")}
_SIGN_IN = {"anthropic": ("CLAUDE_CONFIG_DIR", "~/.claude"), "codex": ("CODEX_HOME", "~/.codex"),
            "opencode": ("XDG_DATA_HOME", "~/.local/share")}

WAITING, DUE, PERSON = "waiting", "due", "needs you"
CONTINUED, CANCELLED, SUPERSEDED = "continued", "cancelled", "taken over"
OPEN = (WAITING, DUE, PERSON)


def clock() -> float:
    return time.time()


def binding(provider: str) -> str:
    """Which sign-in this process would use; a digest, so no path is stored."""
    name, default = _SIGN_IN[provider]
    where = os.path.expanduser(os.environ.get(name) or default)
    return hashlib.sha256(f"{allowance.account_label()}\0{where}".encode()).hexdigest()[:16]


def stop_record(model: str, outcome: str, exit_code: int, provider_error: str | None) -> dict | None:
    """The ``limit`` payload of an attempt stopped by a subscription limit, else None."""
    provider = limits.provider_of(model)
    if provider is None or outcome != "failed" or exit_code in (124, 130) \
            or not limits.is_limit(provider_error):
        return None
    now = clock()
    reset, assumed = limits.reset_time(provider_error, now)
    return {"provider": provider, "account": allowance.account_label(), "binding": binding(provider),
            "stopped_at": now, "reset_at": reset, "zone_assumed": assumed}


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


def waits(events: list[dict]) -> list[dict]:
    """The latest limit stop of every item, with what has happened to it since."""
    found: dict[str, dict] = {}
    claims: dict[str, dict] = {}
    allowed: dict[str, int] = {}
    used: dict[str, int] = {}
    launched: dict[str, list[float]] = {}
    latched: set[str] = set()
    for position, event in enumerate(events):
        kind, data, item = event["type"], event["data"], event.get("item_id")
        if kind == "resume.allowed":
            release = data["release_id"]
            allowed[release] = position
            if data["by"] == "person":       # only a person clears the start limit
                latched.discard(release)
                launched.pop(release, None)
                if found.get(release, {}).get("closed_by_limit"):
                    del found[release]["closed"], found[release]["closed_by_limit"]
            continue
        if item is None:
            continue
        wait = found.get(item)
        if kind == "item.claimed":
            claims[data["attempt_id"]] = data
            if data.get("resumes_attempt_id"):
                used[item] = position
        if kind == "resume.recorded":
            outcome = data["outcome"]
            if outcome == "launched":
                launched.setdefault(item, []).append(data["at"])
            if data.get("latch"):
                latched.add(item)
            if wait and wait["attempt_id"] == data["attempt_id"]:
                if outcome == "rescheduled":
                    wait["reset_at"], wait["zone_assumed"] = data["at"], False
                elif outcome in ("cancelled", "handed"):
                    wait["closed"] = outcome, data["reason"]
                    wait["closed_by_limit"] = bool(data.get("latch"))
            continue
        if kind == "attempt.finished" and isinstance(data.get("limit"), dict):
            claim = claims.get(data["attempt_id"])
            if claim is not None:
                found[item] = {**data["limit"], "item_id": item, "attempt_id": data["attempt_id"],
                               "claim": claim, "message": data.get("provider_error", "")}
            continue
        if wait and "after" not in wait and _takes_over(event, wait["attempt_id"]):
            wait["after"] = event
    for item, wait in found.items():
        wait["permitted"] = bool(wait["claim"].get("resume_permission")) \
            or allowed.get(item, -1) > used.get(item, -1)
        wait["starts"] = launched.get(item, [])
        wait["latched"] = item in latched
    return sorted(found.values(), key=lambda w: (w["stopped_at"], w["item_id"]))


def _readings(wait: dict) -> list[dict]:
    return [r for doc in allowance.load_all()
            if doc["provider"] == wait["provider"] and doc["account"] == wait["account"]
            for r in doc["records"]]


def _environment(wait: dict) -> str | None:
    """Why this process must not start it: it would pay, or sign in as someone else."""
    provider = wait["provider"]
    paid = [name for name in PAID.get(provider, ()) if os.environ.get(name)]
    if paid:
        return f"{paid[0]} is set here; not starting on paid API credit"
    if binding(provider) != wait["binding"]:
        return "this process would use a different account or sign-in"
    return None


def assess(wait: dict, others: list[dict], now: float) -> tuple[str, str, float | None]:
    """``(state, why, until)`` of one entry. ``until`` is None when it is not known."""
    after = wait.get("after")
    if after is not None:
        if after["type"] == "item.claimed" and after["data"].get("resumes_attempt_id") == wait["attempt_id"]:
            return CONTINUED, f"continued as {after['data']['attempt_id']}", None
        return SUPERSEDED, f"{after['type']} was recorded for it", None
    if "closed" in wait:
        outcome, reason = wait["closed"]
        return (CANCELLED if outcome == "cancelled" else PERSON), reason, None
    if wait["latched"]:
        return PERSON, "too many automatic starts; `lanectl resume allow` on a terminal clears it", None
    if not wait["permitted"]:
        return PERSON, "no permission to continue by itself (lanectl resume allow)", None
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
            zone = ", time zone assumed UTC" if wait["zone_assumed"] else ""
            return WAITING, f"{provider} usage limit{zone}", reset
    if now < stopped + MIN_WAIT_S:
        return WAITING, f"{provider} usage limit; too soon after the stop", stopped + MIN_WAIT_S
    refused = _environment(wait)
    if refused:
        return WAITING, refused, reset
    return DUE, "allowance has room" if early else f"{provider} reset has passed", reset


def entries(events: list[dict], now: float) -> list[dict]:
    found = waits(events)
    rows = []
    for wait in found:
        state, why, until = assess(wait, found, now)
        rows.append({"release": wait["item_id"], "attempt": wait["attempt_id"], "state": state,
                     "why": why, "since": wait["stopped_at"], "until": until,
                     "zone_assumed": wait["zone_assumed"], "permitted": wait["permitted"],
                     "provider": wait["provider"], "message": wait["message"]})
    return rows


# --- starting --------------------------------------------------------------------------------

def _note(log, wait: dict, outcome: str, reason: str, **extra) -> None:
    log.append("resume.recorded", {"attempt_id": wait["attempt_id"], "outcome": outcome,
                                   "reason": reason, **extra}, item_id=wait["item_id"])


def _orphan(events: list[dict], lane: str) -> tuple[str, dict] | None:
    """``(claim, stop)`` of a resume claim whose runner died before the provider was asked."""
    from . import reap

    items = project_items(events)
    by_attempt = {e["data"].get("attempt_id"): e["data"] for e in events if e["type"] == "item.claimed"}
    for event in events:
        data = event["data"]
        if event["type"] != "item.claimed" or not data.get("resumes_attempt_id") or data["lane"] != lane:
            continue
        item, aid = event["item_id"], data["attempt_id"]
        view = items[item]
        if view.open_attempt is None or view.open_attempt["attempt_id"] != aid:
            continue
        # Launched, finished or already given to a person: not ours to repeat.
        if any(e["type"] in ("attempt.finished", "resume.recorded")
               and aid in (e["data"].get("attempt_id"), e["data"].get("claim")) for e in events):
            continue
        unit = data.get("worker_unit")
        if not reap.runner_dead(data.get("runner_process")) or not (unit is None or reap.unit_inactive(unit)):
            continue
        stopped = data["resumes_attempt_id"]
        limit = next(e["data"]["limit"] for e in events if e["type"] == "attempt.finished"
                     and e["data"]["attempt_id"] == stopped)
        return aid, {**limit, "item_id": item, "attempt_id": stopped, "claim": by_attempt[stopped]}
    return None


def _changed(events, wait: dict, rel, lane, repo) -> str | None:
    """Why the new attempt would not be the same work with the same permissions."""
    from . import delivery_policy, specification
    from .ready import eligible_models

    claim = wait["claim"]
    if rel is None or rel.draft:
        return "the release is withdrawn"
    if (rel.revision, rel.base_sha) != (claim["release_revision"], claim["base_sha"]):
        return "the release changed since the stop"
    bound = delivery_policy.resolve(events, rel.id)
    if bound is None or bound != claim.get("effective_policy") or lane.digest != claim["lane_digest"]:
        return "the lane or delivery policy changed since the stop"
    # Eligibility, not the retry rule: the same model is the point, whatever a retry would pick.
    allowed = specification.implementation_models(rel, eligible_models(rel, lane, repo))
    if allowed.get(claim["model"], 0) <= 0:
        return f"{claim['model']} is no longer eligible for it"
    if lane.sandbox.get("mode") == "appservice":
        return "appservice attempts are not continued automatically"
    return None


def claim_next(log, lane_name: str, *, now: float | None = None, hold: dict | None = None):
    """Record the claim for one due entry; ``(claim, stop)`` or None. ``hold`` collects refusals.

    The claim is the single record that both starts the work and uses the permission up.
    """
    from . import adapters, delivery_policy, reap, runner
    from . import sandbox as sandboxing
    from .config import load_lane, load_releases, load_repos
    from .ready import readiness

    if not waits(log.read()):
        return None          # nothing was ever stopped: leave the log as it is
    repos, releases = load_repos(), load_releases()
    by_id = {rel.id: rel for rel in releases}
    hold = {} if hold is None else hold
    now = clock() if now is None else now
    with log.locked():
        runner.sync_releases(log, releases)
        events = log.read()
        lane_now = load_lane(lane_name)
        candidates = []
        orphan = _orphan(events, lane_name)
        if orphan:
            if refused := _environment(orphan[1]):
                hold[orphan[1]["item_id"]] = refused
            else:
                candidates.append((orphan[1], orphan[0]))
        found = waits(events)
        for wait in found:
            state = assess(wait, found, now)[0]
            answer, until = allowance.can_start(_readings(wait), now)
            if state == WAITING and answer == "after" \
                    and (wait["reset_at"] is None or until > wait["reset_at"]):
                # Keep the later reset, in case the reading is gone next time.
                _note(log, wait, "rescheduled", "allowance is full until later", at=until)
            if state == DUE and wait["claim"]["lane"] == lane_name:
                candidates.append((wait, None))
        events = log.read()
        items = project_items(events)
        for wait, predecessor in candidates:
            item, claim = wait["item_id"], wait["claim"]
            rel = by_id.get(item)
            binding_ = delivery_policy.resolve(events, item)
            try:
                lane = delivery_policy.effective_lane(binding_, lane_now)
            except (ValueError, KeyError, TypeError):
                lane = lane_now
            repo = repos.get(rel.repo) if rel else None
            changed = _changed(events, wait, rel, lane, repo)
            if changed:
                _note(log, wait, "handed", changed, **({"claim": predecessor} if predecessor else {}))
                continue
            starts = next((w["starts"] for w in found if w["item_id"] == item), [])
            if any(sum(1 for at in starts if now - at < period) >= most for period, most in START_LIMITS):
                _note(log, wait, "handed", "start limit reached", latch=True)
                continue
            running, today, unlanded = runner.cap_usage(events, items, lane.lane)
            daily = lane.caps.get("items_per_day")
            reasons = readiness(rel, lane, repos)
            if runner._coordinated(rel.repo):
                reasons.extend(runner._coordination_isolation(rel, lane, repo))
            if running - (predecessor is not None) >= lane.caps["concurrency"] \
                    or (daily is not None and today >= daily) or unlanded >= lane.caps["accepted_unlanded_max"]:
                reasons.append("lane caps are full")
            verdict = runner._provider_admission(events, rel, claim["model"])
            if verdict["decision"] == "block":
                reasons.extend(verdict["reasons"])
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
            log.append("item.claimed", {
                "attempt_id": attempt_id, "resumes_attempt_id": wait["attempt_id"], **extra,
                "lane": lane.lane, "lane_revision": lane.revision, "lane_digest": lane.digest,
                "effective_policy": binding_, "model": claim["model"], "worker": worker,
                "release_revision": rel.revision, "base_sha": rel.base_sha, "prompt_feedback_version": 1,
                "branch": f"lane/{attempt_id}", "runner_process": reap.process_identity(),
                "worker_unit": unit if lane.sandbox.get("mode") == "systemd-run" else None}, item_id=item)
            runner.reserve_capacity(log, log.read(), rel, runner.provider_for(claim["model"]), attempt_id)
            return runner.Claim(rel, repo, lane, attempt_id, claim["model"], worker), wait
    return None


def run(log, lane_name: str = "implement", *, adapter_fn=None) -> list[str]:
    """Start and execute what is due, one after another; the lines ``resume run`` prints."""
    from . import runner

    lines, hold = [], {}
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
        return ["Nothing is waiting for a usage limit."]
    out = []
    for r in rows:
        out.append(f"{r['state']:10} {r['release']}  since {_when(r['since'])}  until {_when(r['until'])}"
                   + (" (zone assumed)" if r["until"] and r["zone_assumed"] else ""))
        out.append(f"           {r['why']}")
    return out


def register(sub) -> dict:
    p = sub.add_parser("resume", help="work stopped by a usage limit: show, allow, cancel, start")
    p.add_argument("action", nargs="?", default="list", choices=("list", "allow", "cancel", "run"),
                   help="default: list what waits, since when, until when and why")
    p.add_argument("releases", nargs="*", metavar="RELEASE", help="release ids for allow and cancel")
    p.add_argument("--lane", default="implement", help="lane for run (default implement)")
    p.add_argument("--all", action="store_true", help="list also continued, cancelled and taken-over work")
    p.add_argument("--json", action="store_true", help=f'one object (schema "{SCHEMA}")')
    return {"resume": _cmd}


def _cmd(args, log) -> int:
    if (args.action in ("allow", "cancel")) != bool(args.releases):
        raise render.CliError("allow and cancel take release ids; list and run take none",
                              fix="lanectl resume --help", code=2, slug="usage")
    if args.action == "run":
        for line in run(log, args.lane) or ["nothing to continue"]:
            print(line)
        return 0
    if args.action == "allow":
        from .config import load_releases
        known = {rel.id for rel in load_releases()}
        unknown = [r for r in args.releases if r not in known]
        if unknown:
            raise render.CliError(f"unknown release {unknown[0]}", fix="lanectl ready",
                                  code=3, slug="release_not_found")
        # A terminal is how a person is told from a program that retries in their name.
        by = "person" if sys.stdin.isatty() else "program"
        for release in args.releases:
            log.append("resume.allowed", {"release_id": release, "by": by})
            print(f"{release}: may continue once by itself after a usage limit")
        return 0
    if args.action == "cancel":
        with log.locked():
            found = {w["item_id"]: w for w in waits(log.read()) if "after" not in w}
            missing = [r for r in args.releases if r not in found]
            for release in args.releases:
                if release in found:
                    _note(log, found[release], "cancelled", "cancelled by `lanectl resume cancel`")
                    print(f"{release}: cancelled; it stays parked")
        for release in missing:
            print(f"{release}: nothing is waiting", file=sys.stderr)
        return 3 if missing else 0
    rows = [r for r in entries(log.read(), clock()) if args.all or r["state"] in OPEN]
    print(json.dumps({"schema": SCHEMA, "entries": rows}) if args.json else "\n".join(format_rows(rows)))
    return 0
