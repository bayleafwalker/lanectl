"""One unattended step for a timer: doctor, reap expired deploys, then run lanes.

Ladder rung 4: a timer should be able to advance the estate without a planner
session in the loop.  ``tick`` runs the read-only health check first; an ERROR
finding stops the step before anything is reaped or dispatched.  Otherwise it
tears down due dev deploys and then runs the same admit/execute loop as
``lanectl run``, stopping at the first admit message that says nothing could be
claimed or after a worker infrastructure rejection.
"""
from __future__ import annotations

from . import deploy, doctor, runner, integrator, reap, resume

#: Substrings of an ``execute`` line that mean the worker itself failed.
INFRA_MARKERS = ("-> rejected: infra:", "-> rejected: infra")

BREAKER_LINE = "breaker: worker infrastructure failure; stopping this run loop"


def _run(log, max_items, lane, *, resume_permission=False) -> list[str]:
    """The ``lanectl run`` loop, returning the lines it would print."""
    lines: list[str] = []
    allow = {"resume_permission": True} if resume_permission else {}
    for _ in range(max_items):
        claim = runner.recover_appservice(lane, log) or runner.admit(lane, log, **allow)
        if isinstance(claim, str):
            lines.append(claim)
            return lines
        lines.append(f"claimed {claim.attempt_id} -> {claim.model}")
        out = runner.execute(claim, log)
        lines.append(out)
        if any(marker in out for marker in INFRA_MARKERS):
            lines.append(BREAKER_LINE)
            return lines
    return lines


def tick(log, *, max_items: int = 3, lane: str = "implement",
         doctor_fn=None, reap_fn=None, run_fn=None, resume_fn=None,
         resume_permission: bool = False) -> dict:
    """Doctor first, then reap due deploys, then run up to *max_items* attempts."""
    findings = (doctor_fn or doctor.run)(log)
    levels = {finding.level for finding in findings}
    if doctor.ERROR in levels:
        return {"doctor": "error", "reaped": [], "ran": [], "stopped": "doctor"}
    status = "warn" if doctor.WARN in levels else "ok"
    # Explicit autonomous_classes are the opt-in; ordinary ticks preserve the
    # existing worker-only shape when authority is empty.
    # Before the reaper, so that a start cut off by a restart is picked up, not written off.
    resumed = (resume_fn or resume.run)(log, lane)
    recovered = reap.periodic(log, lane_name=lane)
    integrated = integrator.cycle(log)
    reaped = (reap_fn or deploy.reap)(log)
    reaped.extend(f"attempt {aid}: abandoned runner recovered" for aid in recovered)
    allow = {"resume_permission": True} if resume_permission else {}
    if any(marker in line for line in resumed for marker in INFRA_MARKERS):
        ran = [*resumed, BREAKER_LINE]        # the same breaker as the run loop
    else:
        ran = resumed + (run_fn or _run)(log, max_items, lane, **allow)
    integrated.extend(integrator.cycle(log))
    result = {"doctor": status, "reaped": reaped, "ran": ran, "stopped": None}
    if integrated:
        result["integrated"] = integrated
    return result


def register(sub) -> dict:
    p = sub.add_parser("tick", help="one unattended step: doctor, reap expired "
                                   "deploys, then run lanes")
    p.add_argument("--max", type=int, default=3,
                   help="attempts to run after the health check (default 3)")
    p.add_argument("--lane", default="implement")
    p.add_argument("--resume-after-limit", action="store_true",
                   help="work claimed now may continue once by itself after a usage limit")
    return {"tick": _cmd}


def _cmd(args, log) -> int:
    out = tick(log, max_items=args.max, lane=args.lane, resume_permission=args.resume_after_limit)
    print(f"tick: doctor={out['doctor']} reaped={len(out['reaped'])} "
          f"ran={len(out['ran'])}")
    for line in (*out["reaped"], *out["ran"], *out.get("integrated", ())):
        print(line)
    return 1 if out["doctor"] == "error" else 0
