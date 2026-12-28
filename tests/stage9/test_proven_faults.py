"""Faults that gave a traceback, an empty or wrong answer, or a next step that led nowhere."""
import pytest

from lanectl import cli, runner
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


@pytest.mark.parametrize("cmd", ("status", "candidates"))
def test_a_passed_train_is_followed_by_land(cmd, estate, capsys):
    _, release, log = estate
    release("aa", seed.SUB_TEST)
    _candidate(log, train="t1")
    assert cli.main([cmd]) == 0
    assert "next: lanectl land t1" in capsys.readouterr().out


def test_a_train_that_failed_its_recheck_is_not_offered(estate):
    _, _, log = estate
    _candidate(log, train="t1")
    _train(log, "t1", ["aa-a1"], passed=False)
    assert runner.passed_train(log.read(), "aa-a1") is None
