"""Which OpenCode is started when a wrapper may be installed under the usual name."""
import json
import os
import subprocess

import pytest

from lanectl import probe
from lanectl import sandbox
from lanectl.adapters_opencode import run_opencode

STATS = {"range": {"from": 0, "to": 1}}

# PATH layout, as the names in each directory in order, and the one that must start.
LAYOUTS = {
    "shim-first": ([("opencode",), ("opencode", "opencode-unsandboxed")], (0, "opencode")),
    "both": ([("opencode", "opencode-unsandboxed")], (0, "opencode-unsandboxed")),
    "usual-only": ([("opencode",)], (0, "opencode")),
    "second-earlier-alone": ([("opencode-unsandboxed",), ("opencode",)], (1, "opencode")),
}


def _fake(bin_dir, name, log):
    exe = bin_dir / name
    exe.write_text(f"#!/bin/sh\necho {bin_dir.name}/{name} >> {log}\necho '{json.dumps(STATS)}'\n")
    exe.chmod(0o755)


def _install(tmp_path, monkeypatch, layout):
    dirs = []
    for index, names in enumerate(layout):
        bin_dir = tmp_path / f"bin{index}"
        bin_dir.mkdir()
        dirs.append(bin_dir)
        for name in names:
            _fake(bin_dir, name, tmp_path / "started")
    path = os.pathsep.join(map(str, dirs))
    monkeypatch.setenv("PATH", path)
    return path


@pytest.fixture(params=list(LAYOUTS))
def installed(request, tmp_path, monkeypatch):
    layout, (index, name) = LAYOUTS[request.param]
    return _install(tmp_path, monkeypatch, layout), f"bin{index}/{name}", tmp_path / "started"


def _run_native(tmp_path, path):
    return run_opencode(model="opencode-go/m", worktree=tmp_path, prompt="p",
                        status_file=tmp_path / "status.json", timeout_s=10, external=True,
                        env={"PATH": path})


def test_native_run(installed, tmp_path):
    path, expected, log = installed
    _run_native(tmp_path, path)
    assert log.read_text().split() == [expected]


def test_probe(installed):
    _, expected, log = installed
    probe._real_run(["opencode", "stats"])
    assert log.read_text().split() == [expected]


def test_shim_runs_the_same_one(installed, tmp_path, monkeypatch):
    _, expected, log = installed
    sb = sandbox.from_lane({"mode": "systemd-run"}, (), 10)
    # Replace the systemd-run prefix: only the choice of binary is under test.
    monkeypatch.setattr(sandbox.Sandbox, "prefix", lambda self, cwd, env_path=None: ["/bin/sh", "-c", 'exec "$0" "$@"'])
    shims = sb.shim_dir(tmp_path / "shims", ("opencode",))
    subprocess.run([str(shims / "opencode"), "stats"], check=True, capture_output=True)
    assert log.read_text().split() == [expected]


@pytest.mark.parametrize("layout", [[()], [("opencode-unsandboxed",)]], ids=["neither", "second-only"])
def test_without_the_usual_name_it_fails_as_before(tmp_path, monkeypatch, layout):
    path = _install(tmp_path, monkeypatch, layout)
    result = _run_native(tmp_path, path)
    assert result.exit_code == 127
    assert "opencode launch error" in (tmp_path / "status.json").read_text()
    assert not (tmp_path / "started").exists()
