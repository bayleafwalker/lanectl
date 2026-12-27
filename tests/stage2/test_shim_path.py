"""A sandboxed run starts the sandbox shim or nothing."""
import importlib.util
import os
from pathlib import Path

import pytest

from lanectl import adapters, runner, sandbox
from lanectl.adapters_opencode import run_opencode
from lanectl.events import state_dir

_spec = importlib.util.spec_from_file_location(
    "seed_end_to_end", Path(__file__).parents[1] / "seed" / "test_end_to_end.py")
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)
estate = seed.estate


def _exe(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A fake OpenCode and a sandbox prefix that records that it ran."""
    log = tmp_path / "started"
    _exe(tmp_path / "bin" / "opencode", f"echo opencode >> {log}\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setattr(sandbox.Sandbox, "prefix", lambda self, cwd, env_path=None: [
        "/bin/sh", "-c", f'echo sandbox >> {log}; exec "$0" "$@"'])
    return log


def test_relative_state_path_stays_sandboxed_from_another_directory(host, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LANECTL_STATE", "state")
    elsewhere = tmp_path / "checkout"
    elsewhere.mkdir()
    sb = sandbox.from_lane({"mode": "systemd-run"}, (), 10)
    shims = sb.shim_dir(state_dir() / "shims" / "a1", ("opencode",))
    env = {"PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"}
    run_opencode(model="opencode-go/m", worktree=elsewhere, prompt="p", status_file=tmp_path / "status.json",
                 timeout_s=10, external=True, env=env)
    assert host.read_text().split() == ["sandbox", "opencode"]


def test_absolute_state_paths_are_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LANECTL_STATE", raising=False)
    assert state_dir() == tmp_path / ".local/state/lanectl"
    monkeypatch.setenv("LANECTL_STATE", str(tmp_path / "chosen"))
    assert state_dir() == tmp_path / "chosen"


def test_require_shim(host, tmp_path):
    shims = tmp_path / "shims"
    _exe(shims / "opencode", "exit 0\n")
    env = {"PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"}
    sandbox.require_shim(shims, "opencode", env, tmp_path)
    with pytest.raises(ValueError, match="not an absolute path"):
        sandbox.require_shim(Path("shims"), "opencode", env, tmp_path)
    ahead = {"PATH": f"{tmp_path / 'bin'}{os.pathsep}{env['PATH']}"}
    with pytest.raises(ValueError, match="outside the sandbox"):
        sandbox.require_shim(shims, "opencode", ahead, tmp_path)
    (shims / "opencode").unlink()
    with pytest.raises(ValueError, match="outside the sandbox"):
        sandbox.require_shim(shims, "opencode", env, tmp_path)
    sandbox.require_shim(shims, "opencode", {"PATH": str(shims)}, tmp_path)  # nothing would start


def test_runner_does_not_start_a_worker_without_its_shim(estate, tmp_path, monkeypatch):
    _, release, log = estate
    lane = Path(os.environ["LANECTL_HOME"]) / "governance" / "lanes" / "implement.toml"
    lane.write_text(lane.read_text().replace('"scripted/model" = 1.0', '"opencode-go/deepseek-v4.1-flash" = 1.0'))
    release("add-sub", seed.SUB_TEST)
    _exe(tmp_path / "bin" / "opencode", "exit 0\n")  # installed, but no shim gets written
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    empty = tmp_path / "no-shims"
    empty.mkdir()
    monkeypatch.setattr(sandbox.Sandbox, "shim_dir", lambda self, dest, tools: empty)
    started = []
    monkeypatch.setitem(adapters.ADAPTERS, "opencode", lambda **kw: started.append(kw))
    runner.execute(runner.admit("implement", log), log)
    [finished] = [e["data"] for e in log.read() if e["type"] == "attempt.finished"]
    assert not started
    assert finished["outcome"] == "failed"
    assert "outside the sandbox" in finished["final_tail"]
