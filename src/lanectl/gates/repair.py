"""Repair gate: what a train may change beyond the work its gates accepted.

Governance path. A repair is whatever separates the train tip from a clean merge
of the gated attempt heads onto the train's base, however it got there: a labelled
or unlabelled commit, an amended merge, or a commit on a lane branch after its
gates. Commit titles are not trusted for that. The paths are judged by the same
rules as a worker's diff (``diffpolicy.evaluate``), without its size budget.
"""
from __future__ import annotations

import subprocess

from .. import delivery_policy
from ..config import load_lane, load_releases
from . import diffpolicy

_LINK_MODES = ("120000", "160000")   # symlink, submodule


def _git(repo, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=lanectl", "-c",
                        "user.email=lanectl@localhost", *args], capture_output=True, text=True)
    if p.returncode:
        raise ValueError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[-200:]}")
    return p.stdout


def _gated_work(repo, base: str, heads: list[str]) -> str:
    """The commit a train of exactly the gated heads would have produced."""
    commit = base
    for head in heads:
        tree = _git(repo, "merge-tree", "--write-tree", commit, head).split()[0]
        commit = _git(repo, "commit-tree", tree, "-p", commit, "-p", head, "-m", "gated work").strip()
    return commit


def _violations(repo, old: str, new: str, rules: list, acceptance: set) -> list[str]:
    """``rules`` are (release, lane) pairs; a path must satisfy at least one of them."""
    fields = _git(repo, "diff", "--no-renames", "--raw", "-z", old, new).split("\0")
    links = {path for info, path in zip(fields[::2], fields[1::2])
             if any(mode in _LINK_MODES for mode in info.lstrip(":").split()[:2])}
    numstat = _git(repo, "diff", "--no-renames", "--numstat", "-z", old, new).split("\0")
    binary = {row.split("\t", 2)[2] for row in numstat if row.startswith("-\t-\t")}
    found = []
    changes = {c.path: c for c in diffpolicy.collect(repo, old, new)}
    for path in fields[1::2]:
        if path in acceptance:
            found.append(f"acceptance-test: {path}")
        elif path in links:
            found.append(f"symlink-or-submodule: {path}")
        elif path in binary:
            found.append(f"binary: {path}")
        elif path not in changes:
            found.append(f"unreadable-path: {path!r}")
        else:
            results = [[v for v in diffpolicy.evaluate([changes[path]], rel, lane, (), protected)
                        if not v.startswith("size-budget:")] for rel, lane, protected in rules]
            if all(results):
                found.extend(v.replace("protected-review:", "protected-path:") for v in results[0])
    return found


def check(repo, events: list[dict], train: dict, tip: str) -> list[str]:
    """Why *tip* may not land, or nothing. *repo* is the train's ``RepoSpec``."""
    try:
        heads, claims = {}, {}
        for event in events:
            data = event.get("data") or {}
            if event.get("type") == "attempt.finished" and data.get("head_sha"):
                heads[data["attempt_id"]] = data["head_sha"]
            elif event.get("type") == "item.claimed":
                claims[data["attempt_id"]] = (event["item_id"], data)
        missing = [a for a in train["attempts"] if a not in heads]
        if missing:
            if tip == train["base_sha"]:     # the train adds nothing to main
                return []
            return [f"unknown-work: no gated head recorded for {', '.join(missing)}"]
        base = train["base_sha"]
        gated = _gated_work(repo.path, base, [heads[a] for a in train["attempts"]])
        plain = _git(repo.path, "rev-list", "--no-merges", f"{gated}..{tip}")
        if not plain and not _git(repo.path, "diff", "--no-renames", "--raw", gated, tip):
            return []

        releases = {r.id: r for r in load_releases()}
        rules = {}
        for attempt in train["attempts"]:
            item_id, claim = claims.get(attempt, (None, None))
            release = releases.get(item_id)
            if release is None:
                return [f"unknown-scope: no claim and release found for {attempt}"]
            lane = load_lane(claim["lane"])
            binding = delivery_policy.claim_binding(events, item_id, claim)
            if binding is not None:
                lane = delivery_policy.effective_lane(binding, lane)
            rules[attempt] = (release, lane, repo.protected_paths)
        acceptance = {f for release, _, _ in rules.values() for f in release.acceptance.files}

        found = _violations(repo.path, gated, tip, list(rules.values()), acceptance)
        # A labelled repair is also held to the scope of the attempt it names, commit by commit.
        for row in _git(repo.path, "log", "--format=%H %s", f"{gated}..{tip}").splitlines():
            commit, subject = row.split(" ", 1)
            if subject.startswith("fix(") and "): [" in subject:
                attempt = subject[4:subject.index(")")]
                if attempt not in rules:
                    found.append(f"unknown-scope: {commit[:12]} names {attempt}, not in this train")
                else:
                    found.extend(_violations(repo.path, f"{commit}^", commit, [rules[attempt]], acceptance))
        return list(dict.fromkeys(found))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return [f"uncheckable: {type(exc).__name__}: {exc}"]
