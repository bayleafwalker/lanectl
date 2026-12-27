"""scripts/release.py against a throwaway repository, a stand-in gh and a temporary tool directory.

Real git, ``uv build`` and ``uv tool install`` run; nothing reaches a forge or the user's tools.
"""
import json
import os
import pty
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "release.py"

GH = '''
import json, os, shutil, subprocess, sys
from pathlib import Path
box = Path(os.environ["BOX"]); remote = box / "forge" / "owner" / "lanectl.git"
db = box / "releases.json"
releases = json.loads(db.read_text()) if db.exists() else {}
args = sys.argv[1:]
area, verb = args[0], args[1]
def opt(name):
    return args[args.index(name) + 1]
with (box / "gh.log").open("a") as log:
    log.write(f"{area} {verb}\\n")
def fail(when):
    plan = os.environ.get("FAIL_AT", "")
    if plan == when:
        sys.exit(f"stand-in gh: interrupted at {when}")
def assets(tag):
    return box / "forge" / "owner" / "lanectl" / "releases" / "download" / tag
def git(*a):
    return subprocess.run(["git", "-C", remote, *a], capture_output=True, text=True).stdout.strip()
if area == "run":
    ci = os.environ.get("CI_RESULT", "success")
    status = "in_progress" if ci == "running" else "completed"
    print(json.dumps([] if ci == "none" else
                     [{"status": status, "conclusion": ci, "createdAt": "2026-01-01T00:00:00Z"}]))
elif verb == "list":
    print(json.dumps([{"tagName": t, "isDraft": r["isDraft"]} for t, r in releases.items()]))
elif verb == "view":
    r = releases[args[2]]
    names = sorted(p.name for p in assets(args[2]).glob("*"))
    print(json.dumps({"isDraft": r["isDraft"], "targetCommitish": r["target"],
                      "assets": [{"name": n} for n in names]}))
elif verb == "create":
    fail("create")
    assert args[2] not in releases, "second release for one tag"
    releases[args[2]] = {"isDraft": True, "target": opt("--target"), "notes": Path(opt("--notes-file")).read_text()}
    db.write_text(json.dumps(releases)); assets(args[2]).mkdir(parents=True)
    fail("create-after")
elif verb == "upload":
    source = Path(args[3]); name = source.name
    fail(f"upload-{name.rsplit('.', 1)[-1]}")
    assert not (assets(args[2]) / name).exists(), "asset replaced"
    shutil.copy(source, assets(args[2]) / name)
    if os.environ.get("CORRUPT") == name:
        (assets(args[2]) / name).write_bytes(b"not what was built")
    fail(f"upload-{name.rsplit('.', 1)[-1]}-after")
elif verb == "download":
    shutil.copy(assets(args[2]) / opt("--pattern"), opt("--dir"))
elif verb == "edit":
    fail("publish")
    releases[args[2]]["isDraft"] = False; db.write_text(json.dumps(releases))
    if not git("tag", "-l", args[2]):
        git("tag", args[2], releases[args[2]]["target"])
    fail("publish-after")
'''

SYSTEMCTL = '''
import os, sys
from pathlib import Path
left = Path(os.environ["BOX"]) / "tick"
if "is-active" in sys.argv:
    n = int(left.read_text()) if left.exists() else 0
    if n:
        left.write_text(str(n - 1))
    print("activating" if n else "inactive")
'''

CLI = '''
import os, sys
from importlib.metadata import version
def main():
    if sys.argv[1:] == ["--version"]:
        print("lanectl", version("lanectl"))
    elif sys.argv[1:] == ["doctor"]:
        print("OK    home: fine")
        if os.environ.get("BOX") and os.path.exists(os.path.join(os.environ["BOX"], "broken-" + version("lanectl"))):
            print("ERROR events: broken")
'''


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Box:
    def __init__(self, root: Path):
        self.root = root
        self.remote = root / "forge" / "owner" / "lanectl.git"
        self.work = root / "work"
        uv = shutil.which("uv")
        stubs = root / "stubs"
        stubs.mkdir()
        for name, body in (("gh", GH), ("systemctl", SYSTEMCTL)):
            (stubs / name).write_text(f"#!{sys.executable}\n{body}")
        (stubs / "uv").write_text(
            f'#!/bin/sh\nif [ "$FAIL_AT" = install ] && [ "$1 $2" = "tool install" ]; then exit 1; fi\n'
            f'exec {uv} "$@"\n')
        for stub in stubs.iterdir():
            stub.chmod(0o755)
        self.env = dict(os.environ, BOX=str(root), HOME=str(root / "home"), LANECTL_HOME=str(root),
                        PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}",
                        UV_CACHE_DIR=sh(root, uv, "cache", "dir"), UV_TOOL_DIR=str(root / "tools"),
                        UV_TOOL_BIN_DIR=str(root / "bin"), UV_PYTHON=sys._base_executable,
                        UV_PYTHON_DOWNLOADS="never", GIT_CONFIG_GLOBAL=os.devnull)
        self.work.mkdir()
        sh(self.work, "git", "init", "-q", "-b", "main")
        (self.work / "src" / "lanectl").mkdir(parents=True)
        (self.work / "src" / "lanectl" / "__init__.py").write_text("")
        (self.work / "src" / "lanectl" / "cli.py").write_text(textwrap.dedent(CLI))
        self.remote.parent.mkdir(parents=True)
        sh(root, "git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.commit("0.1.0", "first")

    def commit(self, version: str, subject: str) -> str:
        (self.work / "pyproject.toml").write_text(textwrap.dedent(f"""
            [project]
            name = "lanectl"
            version = "{version}"
            requires-python = ">=3.13"
            [project.scripts]
            lanectl = "lanectl.cli:main"
            [build-system]
            requires = ["hatchling"]
            build-backend = "hatchling.build"
            """))
        sh(self.work, "git", "add", "-A")
        sh(self.work, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", subject,
           "--allow-empty")
        sh(self.work, "git", "push", "-q", str(self.remote), "main")
        return sh(self.work, "git", "rev-parse", "HEAD")

    def releases(self) -> dict:
        path = self.root / "releases.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def assets(self, tag="v0.1.0") -> Path:
        return self.root / "forge" / "owner" / "lanectl" / "releases" / "download" / tag

    def tags(self) -> dict:
        out = sh(self.remote, "git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/tags")
        return dict(line.split() for line in out.splitlines())

    def installed(self) -> str | None:
        program = self.root / "bin" / "lanectl"
        return sh(self.root, str(program), "--version").split()[1] if program.exists() else None

    def run(self, command="go", answer="yes", at_prompt=None, **env) -> tuple[int, str]:
        cmd = [sys.executable, str(SCRIPT), command, "--remote", str(self.remote), "--poll", "0.05"]
        master, slave = pty.openpty()
        process = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=dict(self.env, **env),
                                   cwd=self.root)
        os.close(slave)
        out, answered = b"", False
        while True:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            if not answered and b"Type yes:" in out:
                answered = True
                if at_prompt:
                    at_prompt()
                os.write(master, (answer + "\n").encode())
        os.close(master)
        return process.wait(timeout=120), out.decode(errors="replace").replace("\r", "")


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def released(box, commit):
    assert box.tags() == {"v0.1.0": commit}
    assert list(box.releases()) == ["v0.1.0"]
    assert not box.releases()["v0.1.0"]["isDraft"]
    assert box.installed() == "0.1.0"


def test_first_release_and_second_run(box):
    commit = box.commit("0.1.0", "a change worth listing")
    code, out = box.run()
    assert code == 0, out
    released(box, commit)
    assert "a change worth listing" in out and "way back: uv tool uninstall lanectl" in out
    assert out.count("Type yes:") == 1
    names = sorted(p.name for p in box.assets().iterdir())
    assert names == ["SHA256SUMS", "lanectl-0.1.0-artifact.json", "lanectl-0.1.0-py3-none-any.whl"]
    record = json.loads((box.assets() / "lanectl-0.1.0-artifact.json").read_text())
    assert record["source_commit"] == commit and record["runtime_files_equal"] == 2
    before = (box.root / "gh.log").read_text().count("release create")
    code, out = box.run()
    assert code == 0 and "nothing to do" in out and "Type yes" not in out, out
    assert (box.root / "gh.log").read_text().count("release create") == before
    assert box.run("check")[0] == 0


@pytest.mark.parametrize("point", ["create", "create-after", "upload-whl", "upload-json-after",
                                   "upload-SHA256SUMS", "publish", "publish-after", "install"])
def test_interrupted_run_continues_with_the_same_commit(box, point):
    commit = box.commit("0.1.0", "release me")
    code, out = box.run(FAIL_AT=point)
    assert code == 1, out
    assert box.installed() is None
    assert box.run("check")[0] == 10
    # Main moves on before the next run; what is on the forge already keeps its commit.
    pinned = bool(box.releases())
    later = box.commit("0.1.0", "later work")
    code, out = box.run()
    assert code == 0, out
    released(box, commit if pinned else later)
    assert ("main has moved on" in out) == pinned


def test_main_moving_during_the_run_changes_nothing(box):
    commit = box.commit("0.1.0", "release me")
    code, out = box.run(at_prompt=lambda: box.commit("0.2.0", "too late"))
    assert code == 0, out
    released(box, commit)


@pytest.mark.parametrize("ci,why", [("failure", "CI ended with failure"), ("running", "still running"),
                                    ("none", "no CI run yet")])
def test_ci_not_green(box, ci, why):
    code, out = box.run(CI_RESULT=ci)
    assert code == 1 and why in out and "Type yes" not in out, out
    assert not box.releases() and not box.tags() and box.installed() is None


def test_wrong_hash_before_publishing(box):
    code, out = box.run(CORRUPT="lanectl-0.1.0-py3-none-any.whl")
    assert code == 1 and "differs from this build" in out, out
    assert box.releases()["v0.1.0"]["isDraft"] and not box.tags() and box.installed() is None
    # A second run does not replace the bad file.
    code, out = box.run()
    assert code == 1 and box.releases()["v0.1.0"]["isDraft"], out


def test_wrong_hash_on_a_published_release_is_not_installed(box):
    assert box.run(FAIL_AT="install")[0] == 1
    (box.assets() / "SHA256SUMS").write_text("0" * 64 + "  lanectl-0.1.0-py3-none-any.whl\n")
    code, out = box.run()
    assert code == 1 and "does not match its recorded hash" in out and box.installed() is None, out


def test_waits_for_a_running_tick(box):
    (box.root / "tick").write_text("3")
    code, out = box.run()
    assert code == 0 and "waiting for the running lanectl-tick.service" in out, out
    assert (box.root / "tick").read_text() == "0"


def test_refuses_without_a_terminal_and_without_yes(box):
    cmd = [sys.executable, str(SCRIPT), "go", "--remote", str(box.remote)]
    done = subprocess.run(cmd, env=box.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert done.returncode == 1 and "needs a terminal" in done.stderr
    code, out = box.run(answer="no")
    assert code == 1 and "not confirmed" in out, out
    assert not box.releases() and not box.tags()


def test_upgrade_prints_the_way_back_and_reports_new_doctor_errors(box):
    first = box.commit("0.1.0", "one")
    assert box.run()[0] == 0
    box.commit("0.2.0", "two")
    (box.root / "broken-0.2.0").write_text("")
    code, out = box.run()
    assert code == 1 and "new errors: events" in out, out
    assert f"way back: uv tool install --force {box.root}/forge/owner/lanectl/releases/download/v0.1.0/" in out
    assert box.tags()["v0.1.0"] == first
