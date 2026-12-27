"""Carrying on after a usage limit: real event log and runner, scripted adapter, fake clock."""
import time

import pytest

from lanectl import adapters, allowance, resume, runner, status, tick
from lanectl.events import project_items
from tests.seed.test_end_to_end import SUB_TEST, _no_sandbox, estate, scripted  # noqa: F401

HOUR = 3600
MODEL = "claude-test-model"


class Clock:
    def __init__(self):
        self.now = float(int(time.time()))

    def __call__(self):
        return self.now


@pytest.fixture
def world(estate, monkeypatch):
    import os
    import re
    from pathlib import Path

    _, release, log = estate
    _no_sandbox()
    lane = Path(os.environ["LANECTL_HOME"]) / "governance/lanes/implement.toml"
    text = lane.read_text()
    text = re.sub(r"(?m)^weights = \{.*\}$", f'weights = {{ "{MODEL}" = 1.0 }}', text)
    text = re.sub(r"(?m)^external_models = .*$", "external_models = []", text)
    lane.write_text(text.replace('delivery_policy = "legacy"', 'delivery_policy = "review-progress"'))
    for name in (*resume.PAID["anthropic"], "LANECTL_ALLOWANCE_ACCOUNT", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    clock = Clock()
    monkeypatch.setattr(resume, "clock", clock)
    release("item-a", SUB_TEST)
    release("item-b", SUB_TEST)
    return log, clock, release


def limited(message):
    def adapter(**kw):
        return adapters.AdapterResult("failed", 1, message, None, None, message)
    return adapter


def says(seconds):
    return limited(f"You've hit your session limit, try again in {seconds // 60} minutes")


def done(wt):
    (wt / "src/calc.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n")


def stop(log, item="item-a", adapter=None, allowed=True):
    claim = runner.admit("implement", log, only=item, resume_permission=allowed)
    assert not isinstance(claim, str), claim
    return runner.execute(claim, log, adapter_fn=adapter or says(HOUR))


def run(log, adapter=None):
    return resume.run(log, adapter_fn=adapter or scripted(done))


def claims(log, item="item-a"):
    return [e["data"] for e in log.read() if e["type"] == "item.claimed" and e["item_id"] == item]


def row(log, clock, item="item-a"):
    return next(r for r in resume.entries(log.read(), clock.now) if r["release"] == item)


def read_allowance(clock, used, resets_in, at=None):
    allowance.save({"provider": "anthropic", "account": "default", "source": "test",
                    "at": clock.now if at is None else at, "gone": [],
                    "windows": [{"limit": "main", "window": "five_hour", "kind": "time", "length_s": 18000,
                                 "used_percent": used, "resets_at": clock.now + resets_in}]})


def test_waits_for_the_reset_then_continues_the_same_work(world):
    log, clock, _ = world
    out = stop(log)
    assert "infra: anthropic usage limit reached" in out
    assert project_items(log.read())["item-a"].state == "parked"
    assert not [e for e in log.read() if e["type"] == "gate.result"]
    entry = row(log, clock)
    assert (entry["state"], entry["since"], entry["until"]) == ("waiting", clock.now, clock.now + HOUR)
    assert run(log) == []
    # Not the person's turn, and no ordinary admission takes it.
    doc = status.build(log)
    assert [r["release"] for r in doc["waiting"]] == ["item-a"]
    assert not [n for n in doc["needs_you"] if n["id"] == "item-a"]
    assert isinstance(runner.admit("implement", log, only="item-a"), str)

    clock.now += HOUR + resume.AFTER_RESET_S
    out = run(log)
    assert "-> candidate" in out[-1], out
    first, second = claims(log)
    assert second["resumes_attempt_id"] == first["attempt_id"]
    for key in ("model", "worker", "lane_digest", "effective_policy", "release_revision", "base_sha"):
        assert second[key] == first[key]
    assert "resume_permission" not in second
    assert row(log, clock)["state"] == "continued"
    assert run(log) == [] and len(claims(log)) == 2


def test_a_lane_that_retries_with_another_model_still_continues_with_the_same_one(world):
    import os
    from pathlib import Path

    log, clock, _ = world
    lane = Path(os.environ["LANECTL_HOME"]) / "governance/lanes/implement.toml"
    lane.write_text(lane.read_text().replace(f'"{MODEL}" = 1.0', f'"{MODEL}" = 0.5, "claude-other-model" = 0.5'))
    stop(log)
    clock.now += 2 * HOUR
    assert "-> candidate" in run(log)[-1]
    first, second = claims(log)
    assert second["model"] == first["model"]


def test_without_permission_a_person_is_asked_and_allow_starts_it_once(world):
    log, clock, _ = world
    stop(log, allowed=False)
    clock.now += 2 * HOUR
    assert run(log) == []
    assert row(log, clock)["state"] == "needs you"
    log.append("resume.allowed", {"release_id": "item-a", "by": "program"})
    assert "-> candidate" in run(log)[-1]


def test_an_ordinary_failure_is_never_a_limit(world):
    log, clock, _ = world
    out = stop(log, adapter=limited("API Error: 429 rate_limit_error"))
    assert "not recognised as a usage limit; treated as a failure" in out
    assert resume.entries(log.read(), clock.now) == []


def test_second_limit_right_after_resuming_needs_a_person(world):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    run(log, says(HOUR))
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 2
    assert row(log, clock)["state"] == "needs you"


def test_unknown_reset_waits_without_looping_and_gives_up(world):
    log, clock, _ = world
    stop(log, adapter=limited("You've hit your usage limit"))
    assert row(log, clock)["until"] is None
    for _ in range(3):
        clock.now += HOUR
        assert run(log) == []
    assert row(log, clock)["why"].endswith("reset time unknown")
    clock.now += resume.GIVE_UP_S
    assert run(log) == [] and len(claims(log)) == 1
    assert row(log, clock)["state"] == "needs you"


def test_room_read_after_the_stop_starts_early_but_not_at_once(world):
    log, clock, _ = world
    read_allowance(clock, 50, 4 * HOUR, at=clock.now - 60)      # from before the stop
    stop(log)
    clock.now += resume.MIN_WAIT_S
    assert run(log) == []
    read_allowance(clock, 10, 4 * HOUR, at=clock.now - resume.MIN_WAIT_S + 1)
    clock.now -= 1
    assert run(log) == []                                       # too soon after the stop
    clock.now += 1
    assert "-> candidate" in run(log)[-1]


def test_a_later_reset_is_kept_when_the_reading_then_goes_away(world):
    import shutil

    log, clock, _ = world
    stop(log)
    read_allowance(clock, 100, 3 * HOUR)
    later = clock.now + 3 * HOUR
    assert run(log) == []
    shutil.rmtree(allowance.store_dir())
    clock.now += 2 * HOUR
    assert run(log) == []
    assert row(log, clock)["until"] == later
    clock.now = later + resume.AFTER_RESET_S
    assert run(log)


def test_a_reached_spending_limit_goes_to_a_person(world):
    log, clock, _ = world
    stop(log)
    allowance.save({"provider": "anthropic", "account": "default", "source": "test", "at": clock.now, "gone": [],
                    "windows": [{"limit": "main", "window": "spend_limit", "kind": "spend", "reached": True}]})
    clock.now += 2 * HOUR
    assert run(log) == [] and row(log, clock)["state"] == "needs you"


@pytest.mark.parametrize("action", ["cancel", "review", "release changed"])
def test_cancelled_or_taken_over_work_is_left_alone(world, action):
    import os
    from pathlib import Path

    log, clock, _ = world
    stop(log)
    attempt = claims(log)[0]["attempt_id"]
    if action == "cancel":
        assert resume._cmd(_args("cancel", ["item-a"]), log) == 0
    elif action == "review":
        assert "continue" in runner.review_progress(log, attempt, "continue", "none", "all", "I take it")
    else:
        toml = Path(os.environ["LANECTL_HOME"]) / "backlog/item-a/release.toml"
        toml.write_text("revision = 2\n" + toml.read_text())
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 1
    expected = {"cancel": "cancelled", "review": "taken over", "release changed": "taken over"}
    assert row(log, clock)["state"] == expected[action]


def _args(action, releases, **kw):
    import argparse

    return argparse.Namespace(action=action, releases=releases, lane="implement", all=False, json=False, **kw)


def test_a_manual_start_beats_the_automatic_one(world):
    log, clock, _ = world
    stop(log)
    runner.review_progress(log, claims(log)[0]["attempt_id"], "continue", "none", "all", "mine")
    manual = runner.admit("implement", log, only="item-a")
    assert not isinstance(manual, str)
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 2


@pytest.mark.parametrize("name, value", [("ANTHROPIC_API_KEY", "placeholder"),
                                         ("CLAUDE_CONFIG_DIR", "/elsewhere"),
                                         ("LANECTL_ALLOWANCE_ACCOUNT", "other")])
def test_never_on_paid_credit_or_another_sign_in(world, monkeypatch, name, value):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    monkeypatch.setenv(name, value)
    assert run(log) == [] and row(log, clock)["state"] == "waiting"
    monkeypatch.delenv(name)
    assert run(log), "the permission was not used up by the refusal"


def test_clock_behind_the_stop_waits(world):
    log, clock, _ = world
    stop(log)
    clock.now -= 2 * HOUR
    assert run(log) == []
    assert "clock is behind" in row(log, clock)["why"]


def test_two_runs_with_one_reset_and_the_second_defers_to_a_new_limit(world):
    log, clock, _ = world
    stop(log, "item-a")
    stop(log, "item-b")
    clock.now += 2 * HOUR
    out = run(log, says(3 * HOUR))                  # the first start hits the limit again
    assert len([line for line in out if line.startswith("continuing")]) == 1
    assert run(log) == []
    other = "item-b" if len(claims(log, "item-a")) == 2 else "item-a"
    assert row(log, clock, other)["until"] == clock.now + 3 * HOUR
    clock.now += 4 * HOUR
    assert "-> candidate" in run(log)[-1]
    assert sorted(len(claims(log, i)) for i in ("item-a", "item-b")) == [2, 2]


def test_both_runs_continue_after_one_reset(world):
    log, clock, _ = world
    stop(log, "item-a")
    stop(log, "item-b")
    clock.now += 2 * HOUR
    out = run(log)
    assert len([line for line in out if "-> candidate" in line]) == 2, out


class Died(BaseException):
    """The process is gone: nothing after this point runs."""


def test_restart_between_the_claim_and_the_start_gives_one_new_start(world, monkeypatch):
    from lanectl import reap

    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    assert resume.claim_next(log, "implement") is not None      # claimed, then the machine stops
    assert run(log) == []                                       # its runner is still alive
    monkeypatch.setattr(reap, "runner_dead", lambda identity: True)
    started = []
    out = run(log, lambda **kw: (started.append(1), scripted(done)(**kw))[1])
    assert "-> candidate" in out[-1], out
    assert len(started) == 1 and run(log) == []
    assert claims(log)[-1]["replaces_attempt_id"] == claims(log)[-2]["attempt_id"]


def test_restart_after_the_provider_was_asked_is_not_repeated(world, monkeypatch):
    from lanectl import reap

    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR

    def die(**kw):
        raise Died

    with pytest.raises(Died):
        run(log, die)
    monkeypatch.setattr(reap, "runner_dead", lambda identity: True)
    assert run(log) == [] and len(claims(log)) == 2


def test_a_start_that_fails_before_the_provider_parks_and_is_not_repeated(world, monkeypatch):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR

    def broken(*a, **kw):
        raise RuntimeError("setup failed")

    monkeypatch.setattr(runner, "_copy_acceptance", broken)
    assert ": parked" in run(log)[-1]
    assert run(log) == [] and len(claims(log)) == 2


def test_the_start_limit_stays_until_a_person_clears_it(world):
    log, clock, _ = world
    stop(log)
    for _ in range(2):
        clock.now += 1200
        read_allowance(clock, 1, HOUR)
        assert run(log, says(HOUR))
        log.append("resume.allowed", {"release_id": "item-a", "by": "program"})
    clock.now += 1200
    read_allowance(clock, 1, HOUR)
    assert run(log) == []
    assert row(log, clock)["why"] == "start limit reached"
    clock.now += 6 * HOUR                                        # the period has passed
    assert run(log) == []
    log.append("resume.allowed", {"release_id": "item-a", "by": "program"})
    assert run(log) == []
    log.append("resume.allowed", {"release_id": "item-a", "by": "person"})
    assert "-> candidate" in run(log)[-1]


def test_attempts_that_never_reached_the_provider_are_not_counted(world):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    run(log, says(HOUR))
    assert [len(w["starts"]) for w in resume.waits(log.read())] == [1]
    assert not [e for e in log.read() if e["type"] == "resume.recorded" and e["data"]["outcome"] != "launched"]


def test_tick_continues_what_is_due_and_passes_the_permission_on(world):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    seen = {}

    def claim_nothing(log, max_items, lane, **kw):
        seen.update(kw)
        return []

    out = tick.tick(log, doctor_fn=lambda log: [], reap_fn=lambda log: [], run_fn=claim_nothing,
                    resume_fn=lambda log, lane: run(log), resume_permission=True)
    assert seen == {"resume_permission": True}
    assert any("-> candidate" in line for line in out["ran"])


def test_nothing_waiting_leaves_the_log_alone(world):
    log, _, _ = world
    assert run(log) == [] and log.read() == []


def test_the_command_lists_what_waits(world, capsys):
    from lanectl import cli

    log, clock, _ = world
    assert cli.main(["resume"]) == 0
    assert "Nothing is waiting" in capsys.readouterr().out
    stop(log)
    assert cli.main(["resume"]) == 0
    text = capsys.readouterr().out
    assert "waiting" in text and "item-a" in text and "since" in text and "until" in text
    assert cli.main(["resume", "allow", "no-such"]) == 3
    assert cli.main(["resume", "allow"]) == 2
    assert cli.main(["resume", "cancel", "item-a"]) == 0
    assert cli.main(["resume", "cancel", "item-b"]) == 3
