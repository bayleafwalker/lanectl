"""Carrying on after a usage limit: real event log and runner, scripted adapter, fake clock."""
import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from lanectl import adapters, allowance, resume, runner, signin, status, tick
from lanectl.events import project_items
from tests.seed.test_end_to_end import SUB_TEST, _no_sandbox, estate, scripted  # noqa: F401

HOUR = 3600
MODEL = "claude-test-model"
ACCOUNT = {"oauthAccount": {"accountUuid": "invented-account", "organizationUuid": "invented-org"}}


def invented_home(tmp_path, monkeypatch):
    """A home with a Claude subscription sign-in and nothing else, made up for the test."""
    home = tmp_path / "home-of-nobody"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude.json").write_text(json.dumps(ACCOUNT))
    (home / ".gitconfig").write_text("[user]\n name = t\n email = t@example.invalid\n")
    for name in list(os.environ):
        if name.startswith(("ANTHROPIC_", "CLAUDE_", "OPENCODE_", "XDG_", "GIT_CONFIG", "AWS_")) \
                and name != "XDG_RUNTIME_DIR" or name == "LANECTL_ALLOWANCE_ACCOUNT":
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(signin, "CLAUDE_MANAGED", str(tmp_path / "no-managed-settings.json"))
    monkeypatch.setattr(signin, "OPENCODE_MANAGED", str(tmp_path / "no-managed-opencode"))
    return home


class Clock:
    def __init__(self):
        self.now = float(int(time.time()))

    def __call__(self):
        return self.now


def lane_file() -> Path:
    return Path(os.environ["LANECTL_HOME"]) / "governance/lanes/implement.toml"


@pytest.fixture
def world(estate, tmp_path, monkeypatch):
    import re

    _, release, log = estate
    _no_sandbox()
    lane = lane_file()
    text = lane.read_text()
    text = re.sub(r"(?m)^weights = \{.*\}$", f'weights = {{ "{MODEL}" = 1.0 }}', text)
    text = re.sub(r"(?m)^external_models = .*$", "external_models = []", text)
    lane.write_text(text.replace('delivery_policy = "legacy"', 'delivery_policy = "review-progress"'))
    invented_home(tmp_path, monkeypatch)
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
    return next(r for r in resume.entries(log, log.read(), clock.now) if r["release"] == item)


def command(log, action, *releases, everything=False):
    return resume._cmd(argparse.Namespace(action=action, releases=list(releases), lane="implement",
                                          all=everything, json=False), log)


def allow(log, monkeypatch, item="item-a", person=False):
    monkeypatch.setattr("sys.stdin.isatty", lambda: person, raising=False)
    assert command(log, "allow", item) == 0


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


def test_without_permission_a_person_is_asked_and_allow_starts_it_once(world, monkeypatch):
    log, clock, _ = world
    stop(log, allowed=False)
    clock.now += 2 * HOUR
    assert run(log) == []
    assert row(log, clock)["state"] == "needs you"
    allow(log, monkeypatch)
    assert "-> candidate" in run(log)[-1]


def test_an_ordinary_failure_is_never_a_limit(world):
    log, clock, _ = world
    out = stop(log, adapter=limited("API Error: 429 rate_limit_error"))
    assert "not recognised as a usage limit; treated as a failure" in out
    assert resume.entries(log, log.read(), clock.now) == []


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


@pytest.mark.parametrize("action", ["review", "release changed"])
def test_taken_over_work_is_left_alone(world, action):
    log, clock, _ = world
    stop(log)
    if action == "review":
        attempt = claims(log)[0]["attempt_id"]
        assert "continue" in runner.review_progress(log, attempt, "continue", "none", "all", "I take it")
    else:
        toml = Path(os.environ["LANECTL_HOME"]) / "backlog/item-a/release.toml"
        toml.write_text("revision = 2\n" + toml.read_text())
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 1
    assert row(log, clock)["state"] == "taken over"


def edit_release(old, new):
    toml = Path(os.environ["LANECTL_HOME"]) / "backlog/item-a/release.toml"
    assert old in toml.read_text()
    toml.write_text(toml.read_text().replace(old, new, 1))


def acceptance_file():
    return next((Path(os.environ["LANECTL_HOME"]) / "backlog/item-a/files").rglob("test_acc_*.py"))


@pytest.mark.parametrize("change", [
    lambda: edit_release('paths = ["src/**", "tests/**"]', 'paths = ["**"]'),
    lambda: edit_release('outcome = "implement it"', 'outcome = "do something else"'),
    lambda: edit_release('size = "S"', 'size = "S"\nallow_deps = true'),
    lambda: edit_release('size = "S"', 'size = "S"\nallow_test_edits = true'),
    lambda: acceptance_file().write_text("def test_new():\n    pass\n"),
    lambda: (Path(os.environ["LANECTL_HOME"]) / "governance/repos.toml").open("a").write('\nsetup_cmd = "true"\n'),
], ids=["scope", "outcome", "deps", "test edits", "acceptance", "repo"])
def test_changed_work_under_the_same_revision_is_not_started(world, monkeypatch, change):
    log, clock, _ = world
    stop(log)
    change()
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 1
    entry = row(log, clock)
    assert entry["state"] == "needs you" and "changed since the stop" in entry["why"]
    allow(log, monkeypatch, person=True)          # a new permission does not make it the same work
    assert run(log) == []


def commit_on(repo, path, text, message="by hand"):
    with (Path(repo) / path).open("a") as fh:
        fh.write(text)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(["git", "-C", repo, "commit", "-qm", message], check=True)


SUB = "\ndef sub(a, b):\n    return a - b\n"


def test_other_changes_in_scope_on_main_do_not_stop_it(world, estate):
    log, clock, _ = world
    stop(log)
    commit_on(estate[0], "src/calc.py", "# unrelated, in scope\n")
    clock.now += 2 * HOUR
    assert "-> candidate" in run(log)[-1]
    assert claims(log)[-1]["base_sha"] == claims(log)[0]["base_sha"]


@pytest.mark.parametrize("path, text, message, why", [
    ("src/calc.py", SUB, "by hand", "acceptance tests pass"),
    ("elsewhere.txt", "x\n", "finish item-a by hand", "names the release"),
    ("elsewhere.txt", "x\n", "lane(attempt): item-a-a1 [m]", "names the release"),
])
def test_work_that_may_be_done_is_not_redone(world, estate, path, text, message, why):
    log, clock, _ = world
    stop(log)
    commit_on(estate[0], path, text, message)
    clock.now += 2 * HOUR
    assert why in run(log)[-1]
    entry = row(log, clock)
    assert entry["state"] == "needs you" and "may already be done" in entry["why"]
    assert run(log) == [] and len(claims(log)) == 1
    assert not list((Path(estate[0]).parent / "wt").glob("done-check-*"))


@pytest.mark.parametrize("command, why", [
    ("no-such-command-here", "status 127"),
    ("exit 3", "status 3"),
    ("sleep 30", "time limit"),
])
def test_acceptance_that_gives_no_answer_starts_nothing(world, command, why):
    import re

    log, clock, _ = world
    toml = Path(os.environ["LANECTL_HOME"]) / "backlog/item-a/release.toml"
    toml.write_text(re.sub(r"(?m)^exec = .*$", f'exec = ["{command}"]', toml.read_text()))
    if command.startswith("sleep"):
        lane_file().write_text(lane_file().read_text().replace("timeout_s = 2700", "timeout_s = 1"))
    stop(log)
    clock.now += 2 * HOUR
    assert why in run(log)[-1]
    assert len(claims(log)) == 1 and row(log, clock)["state"] == "needs you"


def test_a_cancel_while_the_tests_run_wins(world, monkeypatch):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR

    def slow_and_cancelled(*args):
        assert command(log, "cancel", "item-a") == 0      # takes the lock: the check holds none
        return False

    monkeypatch.setattr(resume, "_acceptance_passes", slow_and_cancelled)
    assert run(log) == [] and len(claims(log)) == 1


@pytest.mark.parametrize("setting, most", [(None, 4), (1, 1), (0, 0), ('"many"', 0)])
def test_a_cap_over_all_releases(world, setting, most):
    log, clock, release = world
    if setting is not None:
        (Path(os.environ["LANECTL_HOME"]) / "governance/integrator.toml").write_text(
            f"resume_starts_per_5h = {setting}\n")
    items = ["item-a", "item-b", "item-c", "item-d", "item-e"]
    for item in items[2:]:
        release(item, SUB_TEST)
    lane_file().write_text(lane_file().read_text().replace("accepted_unlanded_max = 8",
                                                           "accepted_unlanded_max = 20"))
    for item in items:
        stop(log, item)
    clock.now += 2 * HOUR
    out = run(log)
    assert sum(line.startswith("continuing") for line in out) == most, out
    assert sum("over all releases" in line or "integrator.toml" in line for line in out) == len(items) - most
    clock.now += resume.ALL_PERIOD_S
    assert sum(line.startswith("continuing") for line in run(log)) == min(most, len(items) - most)


def test_work_landed_only_on_the_remote_is_seen_and_an_unreachable_one_waits(world, estate, tmp_path):
    repo = estate[0]
    log, clock, _ = world
    stop(log)

    def git(at, *args):
        subprocess.run(["git", "-C", at, *args], check=True, capture_output=True)

    bare, other = tmp_path / "forge.git", tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "--bare", repo, bare], check=True)
    git(repo, "remote", "add", "origin", str(tmp_path / "not-there"))
    clock.now += 2 * HOUR
    assert "cannot fetch" in run(log)[-1] and row(log, clock)["state"] == "due"
    git(repo, "remote", "set-url", "origin", str(bare))
    subprocess.run(["git", "clone", "-q", bare, other], check=True)
    commit_on(other, "src/calc.py", SUB)
    git(other, "push", "-q", "origin", "main")
    assert "may already be done" in run(log)[-1] and len(claims(log)) == 1


@pytest.mark.parametrize("everything", [False, True])
def test_after_a_cancel_nothing_starts(world, monkeypatch, everything, capsys):
    log, clock, _ = world

    def cancel():
        assert command(log, "cancel", *([] if everything else ["item-a"]), everything=everything) == 0

    # while the first attempt is still running
    def cancelled_midway(**kw):
        cancel()
        return says(HOUR)(**kw)

    stop(log, adapter=cancelled_midway)
    clock.now += 2 * HOUR
    assert run(log) == [] and row(log, clock)["state"] == "cancelled"
    # a permission given and not yet used, shown until it is withdrawn
    allow(log, monkeypatch, "item-b")
    assert row(log, clock, "item-b")["state"] == "allowed"
    assert command(log, "cancel", "item-b") == 0
    assert not [r for r in resume.entries(log, log.read(), clock.now) if r["release"] == "item-b"]
    stop(log, "item-b", allowed=False)
    clock.now += 2 * HOUR
    assert run(log) == []


@pytest.mark.parametrize("when", ["waiting", "claimed, runner gone", "claimed, not yet asked"])
def test_cancel_in_every_state_of_a_resumption(world, monkeypatch, when):
    from lanectl import reap

    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    claimed = None if when == "waiting" else resume.claim_next(log, "implement")
    if when == "claimed, runner gone":
        monkeypatch.setattr(reap, "runner_dead", lambda identity: True)
    assert command(log, "cancel", "item-a") == 0
    asked = []
    if when == "claimed, not yet asked":
        out = runner.execute(claimed[0], log, adapter_fn=lambda **kw: asked.append(1))
        assert "cancelled before the start" in out
    assert run(log, lambda **kw: asked.append(1)) == [] and asked == []
    monkeypatch.setattr(reap, "runner_dead", lambda identity: True)
    assert run(log, lambda **kw: asked.append(1)) == [] and asked == []
    assert project_items(log.read())["item-a"].state == "parked" or when == "claimed, runner gone"


def test_an_unreadable_side_line_cancels_instead_of_guessing(world, monkeypatch):
    log, clock, _ = world
    stop(log)
    (log.path.parent / "resume.jsonl").write_text('{"kind": "allow", "torn')
    clock.now += 2 * HOUR
    assert run(log) == [] and row(log, clock)["state"] == "cancelled"
    allow(log, monkeypatch)                       # asking again works
    assert "-> candidate" in run(log)[-1]


def test_the_event_log_keeps_to_the_types_earlier_versions_know(world, monkeypatch):
    log, clock, _ = world
    stop(log)
    allow(log, monkeypatch)
    command(log, "cancel", "item-b")
    allow(log, monkeypatch)
    clock.now += 2 * HOUR
    assert run(log)
    assert not [e for e in log.read() if e["type"].startswith("resume.")]


def test_codex_work_is_listed_as_not_covered(world, capsys):
    log, clock, _ = world
    lane_file().write_text(lane_file().read_text().replace(MODEL, "gpt-test"))
    stop(log, adapter=limited("You've hit your usage limit"))
    assert command(log, "list") == 0
    assert "Codex usage limits are not recognised" in capsys.readouterr().out


def test_a_manual_start_beats_the_automatic_one(world):
    log, clock, _ = world
    stop(log)
    runner.review_progress(log, claims(log)[0]["attempt_id"], "continue", "none", "all", "mine")
    manual = runner.admit("implement", log, only="item-a")
    assert not isinstance(manual, str)
    clock.now += 2 * HOUR
    assert run(log) == [] and len(claims(log)) == 2


def settings(name: str, document: dict):
    path = Path(os.environ["HOME"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


SECRET = "invented-secret-value"


def managed(name: str, document: dict):
    path = Path(signin.CLAUDE_MANAGED).parent / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


@pytest.mark.parametrize("named, change", [
    ("ANTHROPIC_API_KEY", lambda m: m.setenv("ANTHROPIC_API_KEY", SECRET)),
    ("ANTHROPIC_PROFILE", lambda m: m.setenv("ANTHROPIC_PROFILE", SECRET)),
    ("ANTHROPIC_FEDERATION_RULE_ID", lambda m: m.setenv("ANTHROPIC_FEDERATION_RULE_ID", SECRET)),
    ("ANTHROPIC_ORGANIZATION_ID", lambda m: m.setenv("ANTHROPIC_ORGANIZATION_ID", SECRET)),
    ("CLAUDE_SOMETHING_NOBODY_LISTED", lambda m: m.setenv("CLAUDE_SOMETHING_NOBODY_LISTED", "")),
    ("CLAUDE_CODE_NEW_THING", lambda m: settings(".claude/settings.json", {"env": {"CLAUDE_CODE_NEW_THING": "1"}})),
    ("holds configs/default.json", lambda m: settings(".config/anthropic/configs/default.json", {})),
    ("managed-settings.d/10-x.json sets env", lambda m: managed("managed-settings.d/10-x.json", {"env": {}})),
    ("sets apiKeyHelper", lambda m: managed("no-managed-settings.json", {"apiKeyHelper": SECRET})),
    ("sets forceLoginMethod", lambda m: managed("managed-settings.d/a.json", {"forceLoginMethod": "console"})),
    ("CLAUDE_CONFIG_DIR is set in settings.json",
     lambda m: settings(".claude/settings.json", {"env": {"CLAUDE_CONFIG_DIR": "/elsewhere"}})),
    ("ANTHROPIC_BASE_URL is set in settings.json; apiKeyHelper is set in settings.local.json",
     lambda m: (settings(".claude/settings.json", {"env": {"ANTHROPIC_BASE_URL": SECRET}}),
                settings(".claude/settings.local.json", {"apiKeyHelper": SECRET}))),
    ("model or limit setting changed",
     lambda m: settings(".claude/settings.json", {"env": {"CLAUDE_CODE_SUBAGENT_MODEL": "claude-other"}})),
    ("holds active_config", lambda m: settings(".config/anthropic/active_config", {})),
    ("remote-settings.json sets env", lambda m: settings(".claude/remote-settings.json", {"env": {"A": "1"}})),
    ("ANTHROPIC_BASE_URL", lambda m: m.setenv("ANTHROPIC_BASE_URL", SECRET)),
    ("CLAUDE_CODE_OAUTH_TOKEN", lambda m: m.setenv("CLAUDE_CODE_OAUTH_TOKEN", SECRET)),
    ("CLAUDE_CODE_USE_VERTEX", lambda m: m.setenv("CLAUDE_CODE_USE_VERTEX", "1")),
    ("primaryApiKey", lambda m: settings(".claude.json", {**ACCOUNT, "primaryApiKey": SECRET})),
    ("ANTHROPIC_AUTH_TOKEN", lambda m: settings(".claude/settings.json", {"env": {"ANTHROPIC_AUTH_TOKEN": SECRET}})),
    ("apiKeyHelper", lambda m: settings(".claude/settings.local.json", {"apiKeyHelper": SECRET})),
    ("ANTHROPIC_BEDROCK_BASE_URL", lambda m: settings(".claude.json",
                                                     {**ACCOUNT, "env": {"ANTHROPIC_BEDROCK_BASE_URL": SECRET}})),
    ("different account", lambda m: settings(".claude.json", {"oauthAccount": {"accountUuid": "someone-else"}})),
    ("different account", lambda m: m.setenv("LANECTL_ALLOWANCE_ACCOUNT", "other")),
    ("no subscription sign-in", lambda m: settings(".claude.json", {})),
    ("cannot read", lambda m: (Path(os.environ["HOME"]) / ".claude.json").write_text("{torn")),
    ("no subscription sign-in", lambda m: m.setenv("CLAUDE_CONFIG_DIR", "/nonexistent")),
])
def test_never_on_paid_access_or_another_sign_in(world, monkeypatch, named, change):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    saved = (Path(os.environ["HOME"]) / ".claude.json").read_text()
    with monkeypatch.context() as changed:
        change(changed)
        assert run(log) == [] and len(claims(log)) == 1
        entry = row(log, clock)
        assert entry["state"] == "waiting" and named in entry["why"] and SECRET not in entry["why"]
    for added in (".claude", ".config"):
        shutil.rmtree(Path(os.environ["HOME"]) / added, ignore_errors=True)
    shutil.rmtree(Path(signin.CLAUDE_MANAGED).with_name("managed-settings.d"), ignore_errors=True)
    Path(signin.CLAUDE_MANAGED).unlink(missing_ok=True)
    (Path(os.environ["HOME"]) / ".claude.json").write_text(saved)
    assert run(log), "the permission was not used up by the refusal"
    assert SECRET not in log.path.read_text()


def test_documented_harmless_variables_do_not_stop_it(world, monkeypatch):
    log, clock, _ = world
    for name in signin.CLAUDE_HARMLESS - {"CLAUDE_CONFIG_DIR"}:
        monkeypatch.setenv(name, "1")
    stop(log)
    clock.now += 2 * HOUR
    assert "-> candidate" in run(log)[-1]


def test_an_unclear_sign_in_at_the_stop_goes_to_a_person(world, monkeypatch):
    log, clock, _ = world
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    stop(log)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    clock.now += 2 * HOUR
    assert run(log) == [] and row(log, clock)["state"] == "needs you"
    assert "ANTHROPIC_API_KEY" in row(log, clock)["why"] and SECRET not in log.path.read_text()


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

    monkeypatch.setattr(runner, "_main_fingerprint", broken)
    assert ": parked" in run(log)[-1]
    assert run(log) == [] and len(claims(log)) == 2


def test_the_start_limit_stays_until_a_person_clears_it(world, monkeypatch):
    log, clock, _ = world
    stop(log)
    for _ in range(2):
        clock.now += 1200
        read_allowance(clock, 1, HOUR)
        assert run(log, says(HOUR))
        allow(log, monkeypatch)
    clock.now += 1200
    read_allowance(clock, 1, HOUR)
    assert run(log) == []
    assert row(log, clock)["why"] == "start limit reached"
    clock.now += 6 * HOUR                                        # the period has passed
    assert run(log) == []
    allow(log, monkeypatch)
    assert run(log) == []
    allow(log, monkeypatch, person=True)
    assert "-> candidate" in run(log)[-1]


def test_attempts_that_never_reached_the_provider_are_not_counted(world):
    log, clock, _ = world
    stop(log)
    clock.now += 2 * HOUR
    run(log, says(HOUR))
    assert [len(w["starts"]) for w in resume.waits(log)] == [1]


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
    assert cli.main(["resume", "cancel", "no-such"]) == 3
    assert cli.main(["resume", "cancel"]) == 2
    assert cli.main(["resume", "cancel", "--all"]) == 0


def test_an_empty_profile_folder_does_not_stop_it(world):
    log, clock, _ = world
    for name in ("configs", "credentials"):
        (Path(os.environ["HOME"]) / ".config/anthropic" / name).mkdir(parents=True)
    stop(log)
    clock.now += 2 * HOUR
    assert "-> candidate" in run(log)[-1]


def test_a_link_on_main_is_not_written_through(world, estate, tmp_path):
    repo = Path(estate[0])
    log, clock, _ = world
    stop(log)
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched")
    target = "tests/test_acc_item_a.py"
    (repo / target).parent.mkdir(parents=True, exist_ok=True)
    (repo / target).symlink_to(outside)
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(["git", "-C", repo, "commit", "-qm", "a link"], check=True)
    clock.now += 2 * HOUR
    assert "cannot tell" in run(log)[-1]
    assert outside.read_text() == "untouched" and len(claims(log)) == 1


def test_check_says_whether_a_resume_could_start(world, monkeypatch, capsys):
    log, _, _ = world
    before = log.read()
    assert command(log, "check") == 1                        # no OpenCode sign-in in this home
    out = capsys.readouterr().out
    assert "claude: sign-in can be told" in out and "opencode-go: no OpenCode sign-in database" in out
    assert "sandbox: starts" in out and "main: local; no remote" in out
    monkeypatch.setenv("ANTHROPIC_API_KEY", SECRET)
    assert command(log, "check") == 1
    out = capsys.readouterr().out
    assert "claude: ANTHROPIC_API_KEY is set in the environment" in out and SECRET not in out
    assert log.read() == before


def test_model_settings_that_stay_as_they_were_do_not_stop_it(world):
    log, clock, _ = world
    settings(".claude/settings.json", {"env": {
        "CLAUDE_CODE_SUBAGENT_MODEL": "claude-a", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "9000",
        "CLAUDE_STREAM_IDLE_TIMEOUT_MS": "9000", "CLAUDE_CODE_NO_FLICKER": "1"}})
    stop(log)
    clock.now += 2 * HOUR
    assert "-> candidate" in run(log)[-1]


def test_check_neither_fetches_nor_writes(world, estate, tmp_path, capsys):
    repo = estate[0]
    log, _, _ = world
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", str(tmp_path / "not-there")], check=True)

    def everything():
        return {str(p): p.stat().st_mtime_ns for p in Path(repo, ".git").rglob("*")}

    before = everything()
    command(log, "check")
    out = capsys.readouterr().out
    assert "main: not fetched now, never fetched since the clone; nothing known from origin" in out
    assert everything() == before
