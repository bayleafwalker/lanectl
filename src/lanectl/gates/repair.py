"""Repair gate: what a train may change beyond the work its gates accepted.

Governance path. A repair is whatever separates the train tip from a clean merge
of the gated attempt heads onto the train's base, however it got there: a labelled
or unlabelled commit, an amended merge, or a commit on a lane branch after its
gates. Commit titles are not trusted for that. The paths are judged by the same
rules as a worker's diff (``diffpolicy.evaluate``), without its size budget.
"""
from __future__ import annotations

import os
import re
import subprocess

from .. import delivery_policy
from ..config import load_lane, load_releases, match
from . import diffpolicy

_LINK_MODES = ("120000", "160000")   # symlink, submodule
_TEST_NAME = re.compile(r"(?m)^[ \t\f]*(?:(?:async[ \t]+)?def|class)[ \t]+([Tt]est\w*)|^[ \t\f]*(test\w*)[ \t]*=")


def _git(repo, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "-c", "user.name=lanectl", "-c",
                        "user.email=lanectl@localhost", *args], capture_output=True, text=True,
                       env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1"))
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


def _redefines_a_test(repo, old: str, new: str, path: str) -> bool:
    before, after = ([a or b for a, b in _TEST_NAME.findall(
        diffpolicy.git_raw(repo, "cat-file", "blob", f"{ref}:{path}").replace("\r", "\n"))] for ref in (old, new))
    return any(after.count(name) > max(1, before.count(name)) for name in set(after))


def _violations(repo, old: str, new: str, rules: list, acceptance: set, gated: str) -> list[str]:
    """``rules`` are (release, lane) pairs; a path must satisfy at least one of them.

    *gated* is the accepted work: a test file that is in it may not be changed.
    """
    fields = _git(repo, *diffpolicy.DIFF, "--raw", "-z", old, new).split("\0")
    links = {path for info, path in zip(fields[::2], fields[1::2])
             if any(mode in _LINK_MODES for mode in info.lstrip(":").split()[:2])}
    numstat = _git(repo, *diffpolicy.DIFF, "--numstat", "-z", old, new).split("\0")
    binary = {row.split("\t", 2)[2] for row in numstat if row.startswith("-\t-\t")}
    existing = set(_git(repo, "ls-tree", "-r", "-z", "--name-only", gated).split("\0"))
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
            results = []
            for rel, lane, protected in rules:
                broken = [v for v in diffpolicy.evaluate([changes[path]], rel, lane, (), protected)
                          if not v.startswith("size-budget:")]
                if path in existing and match(path, lane.test_globs):
                    if not rel.allow_test_edits:
                        broken.append(f"existing-test-modified: {path}")
                    if changes[path].status == "M" and _redefines_a_test(repo, old, new, path):
                        broken.append(f"test-redefined: {path}")
                results.append(list(dict.fromkeys(broken)))
            if all(results):
                found.extend(v.replace("protected-review:", "protected-path:") for v in results[0])
    return found


def _gated_heads(events: list[dict]) -> dict[str, str]:
    return {e["data"]["attempt_id"]: e["data"]["head_sha"] for e in events
            if e.get("type") == "attempt.finished" and (e.get("data") or {}).get("head_sha")}


def repairs_since(repo, events: list[dict], train: dict) -> str:
    """Where the train's repairs start: commits reachable from here are the gated work.

    Falls back to the train's base when the gated heads are unknown (``check`` refuses that).
    """
    heads = _gated_heads(events)
    attempts = train.get("attempts") or []
    if not attempts or any(a not in heads for a in attempts):
        return train["base_sha"]
    return _gated_work(repo.path, train["base_sha"], [heads[a] for a in attempts])


def unlabelled(repo, events: list[dict], train: dict, tip: str) -> list[str]:
    """Repairs on the train that carry no class: plain commits and hand-changed merges.

    A train whose gated work is unknown is left to ``check``, which refuses it.
    """
    heads = _gated_heads(events)
    attempts = train.get("attempts") or []
    if not attempts or any(a not in heads for a in attempts):
        return []
    path = repo.path
    gated = _gated_work(path, train["base_sha"], [heads[a] for a in attempts])
    found = []
    for row in _git(path, "rev-list", "--parents", f"{gated}..{tip}").splitlines():
        commit, *parents = row.split()
        if len(parents) == 1:
            subject = _git(path, "cat-file", "commit", commit).partition("\n\n")[2].split("\n", 1)[0]
            if not (subject.startswith("fix(") and "): [" in subject):
                found.append(f"unlabelled repair commit {commit[:12]}")
            continue
        # A merge is the train's own only if it is exactly what merging its parents gives.
        try:
            automatic = _git(path, "merge-tree", "--write-tree", *parents).split()[0] if len(parents) == 2 else None
        except ValueError:
            automatic = None
        if automatic != _git(path, "rev-parse", f"{commit}^{{tree}}").strip():
            found.append(f"unlabelled repair in merge commit {commit[:12]}")
    return found


def check(repo, events: list[dict], train: dict, tip: str) -> list[str]:
    """Why *tip* may not land, or nothing. *repo* is the train's ``RepoSpec``."""
    try:
        heads = _gated_heads(events)
        claims = {e["data"]["attempt_id"]: (e["item_id"], e["data"]) for e in events
                  if e.get("type") == "item.claimed"}
        missing = [a for a in train["attempts"] if a not in heads]
        if missing:
            if tip == train["base_sha"]:     # the train adds nothing to main
                return []
            return [f"unknown-work: no gated head recorded for {', '.join(missing)}"]
        base = train["base_sha"]
        gated = _gated_work(repo.path, base, [heads[a] for a in train["attempts"]])
        plain = _git(repo.path, "rev-list", "--no-merges", f"{gated}..{tip}")
        if not plain and not _git(repo.path, *diffpolicy.DIFF, "--raw", gated, tip):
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

        found = _violations(repo.path, gated, tip, list(rules.values()), acceptance, gated)
        # A labelled repair is also held to the scope of the attempt it names, commit by commit.
        for row in _git(repo.path, "log", "--no-show-signature", "--format=%H %s", f"{gated}..{tip}").splitlines():
            commit, subject = row.split(" ", 1)
            if subject.startswith("fix(") and "): [" in subject:
                attempt = subject[4:subject.index(")")]
                if attempt not in rules:
                    found.append(f"unknown-scope: {commit[:12]} names {attempt}, not in this train")
                else:
                    found.extend(_violations(repo.path, f"{commit}^", commit, [rules[attempt]], acceptance, gated))
        return list(dict.fromkeys(found))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return [f"uncheckable: {type(exc).__name__}: {exc}"]
