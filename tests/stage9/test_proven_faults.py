"""Faults that gave a traceback, an empty or wrong answer, or a next step that led nowhere."""
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from lanectl import cli, integrator, runner
from lanectl.events import EventLog, project_items
from tests.seed import test_end_to_end as seed

estate = seed.estate


def _candidate(log, item="aa", train=None, passed=True):
    log.append("release.published", {"release_id": item, "revision": 1}, item_id=item)
    log.append("item.claimed", {"attempt_id": f"{item}-a1", "model": "m", "worker": "w", "lane": "implement",
                                "branch": f"lane/{item}-a1"}, item_id=item)
    log.append("decision.recorded", {"attempt_id": f"{item}-a1", "decision": "candidate", "reasons": [],
                                     "rules_revision": "x", "by": "gate"}, item_id=item)
    if train:
        _train(log, train, [f"{item}-a1"], passed)


def _train(log, train_id, attempts, passed):
    log.append("train.built", {"train_id": train_id, "repo": "target", "attempts": attempts, "passed": passed,
                               "excluded": [], "worktree": "/nonexistent", "base_sha": "x"})


def _break(tmp_path, name, text="id = ["):
    d = tmp_path / "home" / "backlog" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "release.toml").write_text(text)
    return d / "release.toml"


@pytest.mark.parametrize("text", ("id = [", 'id = "bad"'))
@pytest.mark.parametrize("cmd", ("status", "ready", "candidates"))
def test_one_bad_release_is_named_and_the_rest_still_answer(cmd, text, estate, tmp_path, capsys):
    _, release, _ = estate
    release("good", seed.SUB_TEST)
    bad = _break(tmp_path, "bad", text)
    assert cli.main([cmd]) == 0
    out, err = capsys.readouterr()
    assert err.count(f"skipping unreadable release {bad}") == 1
    if cmd == "ready":
        assert "good" in out


def test_nothing_starts_from_a_bad_release(estate, tmp_path, capsys):
    _, _, log = estate
    _break(tmp_path, "bad", 'id = "bad"')
    seed._no_sandbox()
    assert cli.main(["run", "--item", "bad"]) == 0
    assert not [e for e in log.read() if e["type"] == "item.claimed"]


def test_a_train_with_an_unreadable_release_does_not_land(estate, tmp_path, capsys):
    _, _, log = estate
    _candidate(log, train="t1")
    _break(tmp_path, "aa")
    before = len(log.read())
    for flag in ("--dry-run", "--yes"):
        assert cli.main(["land", "t1", flag]) == 5
        out = capsys.readouterr().out
        assert "cannot read a release" in out and "would land" not in out
    assert len(log.read()) == before


@pytest.mark.parametrize("argv", (
    ["events"], ["events", "--json"], ["report"], ["view"], ["reap", "--dry-run"], ["train", "x"],
    ["learn"], ["work", "reconcile"], ["plan-landing", "t"], ["integrate"], ["deploy", "list"],
))
def test_wrong_home_is_an_error_everywhere_it_matters(argv, estate, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LANECTL_HOME", str(tmp_path / "nope"))
    assert cli.main(argv) == 3
    assert str(tmp_path / "nope") in capsys.readouterr().err


def test_dry_run_refuses_a_failed_train_like_the_real_land(estate, capsys):
    _, _, log = estate
    _candidate(log, train="t1", passed=False)
    for flag in ("--dry-run", "--yes"):
        assert cli.main(["land", "t1", flag]) == 5
        out = capsys.readouterr().out
        assert "failed train" in out and "would land" not in out


def test_dry_run_does_not_offer_to_reject_an_unknown_attempt(estate, capsys):
    assert cli.main(["reject", "nope-a1", "why", "--dry-run"]) == 3
    assert "would" not in capsys.readouterr().out


def _built(estate, *items):
    """One real passed train of these items; returns the repository, the log and the train id."""
    repo, release, log = estate
    seed._no_sandbox()
    for item in items:
        release(item, seed.SUB_TEST)

        def good(wt, item=item):
            (wt / "src" / "calc.py").write_text(
                "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n")
            (wt / "tests" / f"test_{item}_extra.py").write_text("from calc import sub\n\ndef test_more():\n    assert sub(1, 2) == -1\n")

        claim = runner.admit("implement", log, only=item)
        assert "-> candidate" in runner.execute(claim, log, adapter_fn=seed.scripted(good))
    runner.build_train(log, "target")
    train = [e["data"] for e in log.read() if e["type"] == "train.built"][-1]
    assert train["passed"] and len(train["attempts"]) == len(items)
    return repo, log, train["train_id"]


def _next(capsys, cmd):
    assert cli.main([cmd]) == 0
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("next:")]


def _main(repo):
    return subprocess.run(["git", "-C", repo, "rev-parse", "main"], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.mark.parametrize("cmd", ("status", "candidates"))
def test_a_passed_train_is_followed_by_land(cmd, estate, capsys):
    _, _, train = _built(estate, "aa")
    capsys.readouterr()
    assert f"next: lanectl land {train}" in _next(capsys, cmd)


@pytest.mark.parametrize("cmd", ("status", "candidates"))
def test_after_main_moved_the_next_step_is_a_new_train(cmd, estate, capsys):
    repo, _, train = _built(estate, "aa")
    seed.sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "moved", "--allow-empty")
    capsys.readouterr()
    steps = _next(capsys, cmd)
    assert "next: lanectl train target" in steps and not any(train in s for s in steps)


@pytest.mark.parametrize("park", (False, True))
def test_a_train_with_a_rejected_member_does_not_land(park, estate, capsys):
    repo, log, train = _built(estate, "aa", "bb")
    runner.integrator_reject(log, "bb-a1", "no", park)
    before = _main(repo)
    for flag in ("--dry-run", "--yes"):
        assert cli.main(["land", train, flag]) == 5
        out = capsys.readouterr().out
        assert "bb-a1" in out and "rebuild the train without it" in out
    assert _main(repo) == before and not [e for e in log.read() if e["type"] == "item.landed"]
    for cmd in ("status", "candidates"):
        steps = _next(capsys, cmd)
        assert "next: lanectl train target" in steps and not any(train in s for s in steps)


def test_a_new_revision_after_a_rejection_does_not_revive_the_train(estate, capsys):
    repo, log, train = _built(estate, "aa")
    runner.integrator_reject(log, "aa-a1", "no")
    log.append("release.published", {"release_id": "aa", "revision": 2}, item_id="aa")
    assert cli.main(["land", train, "--yes"]) == 5
    assert "rebuild the train without it" in capsys.readouterr().out


def test_a_train_of_a_withdrawn_release_does_not_land(estate, tmp_path, capsys):
    repo, _, train = _built(estate, "aa")
    toml = tmp_path / "home" / "backlog" / "aa" / "release.toml"
    toml.write_text("draft = true\n" + toml.read_text())
    assert cli.main(["land", train, "--yes"]) == 5
    assert "withdrawn since" in capsys.readouterr().out


def test_an_unattended_cycle_does_not_land_a_rejected_attempt(estate, tmp_path):
    repo, log, _ = _built(estate, "aa", "bb")
    governance = tmp_path / "home" / "governance"
    shutil.copy(Path(__file__).parents[2] / "governance" / "evaluator.toml", governance)
    (governance / "integrator.toml").write_text(
        'autonomous_classes = ["glue"]\nfix_budget_lines = 0\nallowed_fix_classes = []\n')
    runner.integrator_reject(log, "bb-a1", "no")
    time.sleep(1.1)   # a train id is its build time to the second
    integrator.cycle(log)
    landed = [e["data"]["attempt_id"] for e in log.read() if e["type"] == "item.landed"]
    assert "bb-a1" not in landed and project_items(log.read())["bb"].state == "requeued"
    assert "aa-a1" in landed     # the rest is rebuilt without it and lands


def test_integrate_says_that_a_train_branch_is_gone(estate, tmp_path, capsys):
    repo, log, train = _built(estate, "aa")
    governance = tmp_path / "home" / "governance"
    shutil.copy(Path(__file__).parents[2] / "governance" / "evaluator.toml", governance)
    (governance / "integrator.toml").write_text(
        'autonomous_classes = ["glue"]\nfix_budget_lines = 0\nallowed_fix_classes = []\n')
    worktree = [e["data"] for e in log.read() if e["type"] == "train.built"][-1]["worktree"]
    seed.sh(repo, "git", "worktree", "remove", "--force", worktree)
    seed.sh(repo, "git", "branch", "-qD", f"train/{train}")
    time.sleep(1.1)   # or the rebuilt train gets the same id and branch
    capsys.readouterr()
    assert cli.main(["integrate"]) == 0
    assert f"{train}: train branch is missing" in capsys.readouterr().out


@pytest.mark.parametrize("old,new", (('repo = "target"', 'repo = ["target"]'), ('title = "aa"', "title = 3"),
                                     ('paths = ["src/**", "tests/**"]', 'paths = "src/**"')))
def test_a_field_of_the_wrong_type_is_an_unreadable_release(old, new, estate, tmp_path, capsys):
    _, release, _ = estate
    release("aa", seed.SUB_TEST)
    toml = tmp_path / "home" / "backlog" / "aa" / "release.toml"
    assert old in toml.read_text()
    toml.write_text(toml.read_text().replace(old, new))
    for cmd in ("status", "ready"):
        assert cli.main([cmd]) == 0
        assert f"skipping unreadable release {toml}" in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_release_folder_that_cannot_be_read_is_named(estate, tmp_path, capsys):
    _, release, _ = estate
    release("aa", seed.SUB_TEST)
    folder = tmp_path / "home" / "backlog" / "aa"
    folder.chmod(0)
    try:
        for cmd in ("status", "ready"):
            assert cli.main([cmd]) == 0
            assert f"skipping unreadable release {folder}" in capsys.readouterr().err
    finally:
        folder.chmod(0o755)


def test_stale_trains_cost_no_git_checks_and_each_train_is_checked_once(estate, monkeypatch, capsys):
    repo, log, train = _built(estate, "aa", "bb")
    built = [e["data"] for e in log.read() if e["type"] == "train.built"][-1]
    for n in range(3):   # passed trains from a main that is gone
        log.append("train.built", dict(built, train_id=f"old{n}", base_sha="0" * 40, checked_sha="1" * 40))
    checked = []
    real = runner.landing_refusal
    monkeypatch.setattr(runner, "landing_refusal",
                        lambda events, t, **kw: checked.append(t["train_id"]) or real(events, t, **kw))
    capsys.readouterr()
    for cmd in ("status", "candidates"):
        checked.clear()
        assert f"next: lanectl land {train}" in _next(capsys, cmd)
        assert checked == [train]
    (repo / "src" / "calc.py").write_text("edited\n")   # on main: no train can land
    for cmd in ("status", "candidates"):
        checked.clear()
        assert "next: lanectl train target" in _next(capsys, cmd)
        assert not checked


def test_an_overview_does_not_let_git_take_optional_locks(estate, monkeypatch, capsys):
    _built(estate, "aa")
    calls = []
    real = runner.git
    monkeypatch.setattr(runner, "git", lambda path, *args, **kw: calls.append(args) or real(path, *args, **kw))
    for cmd in ("status", "candidates"):
        calls.clear()
        _next(capsys, cmd)
        status = [a for a in calls if "status" in a]
        assert status and all(a[0] == "--no-optional-locks" for a in status)


def test_a_rejection_waits_for_a_landing_under_way(estate, monkeypatch):
    repo, log, train = _built(estate, "aa")
    real, said, threads = runner.git, [], []

    def git(path, *args, **kw):
        if args[:1] == ("merge",) or args[:1] == ("update-ref",):   # checked, not yet moved
            thread = threading.Thread(target=lambda: said.append(
                runner.integrator_reject(EventLog(log.path), "aa-a1", "too late")))
            thread.start()
            threads.append(thread)
            thread.join(0.5)
            assert thread.is_alive(), "the rejection went in between the check and the merge"
        return real(path, *args, **kw)

    monkeypatch.setattr(runner, "git", git)
    assert runner.land(log, train).startswith("landed")
    threads[0].join(10)
    assert said == ["aa-a1: landed while this waited; nothing rejected"]
    assert project_items(log.read())["aa"].state == "landed"
