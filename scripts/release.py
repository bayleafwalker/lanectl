#!/usr/bin/env python3
"""Release the version on main and install it: ``status``, ``check`` or ``go``.

``go`` needs a terminal and asks once. It keeps no state of its own: a draft release or
a tag on the forge pins the commit, so running it again continues where it stopped and
never makes a second or different release for a version. It never moves or deletes a tag.
It runs from any copy of this file (it clones into a temporary directory).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path

REMOTE = "https://github.com/bayleafwalker/lanectl"
WORKFLOW = "ci.yml"
TICK = "lanectl-tick.service"
NOT_DONE = 10


class Stop(Exception):
    """Why the script cannot go on, in words for the person who ran it."""


def run(*cmd, env=None, cwd=None, check=True) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run([str(part) for part in cmd], env=env, cwd=cwd, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise Stop(f"cannot run {cmd[0]}: {exc.strerror}") from None
    if check and done.returncode:
        raise Stop(f"`{' '.join(str(part) for part in cmd[:3])}` failed:\n{(done.stderr or done.stdout)[-800:]}")
    return done


def version_key(tag: str) -> tuple[int, ...]:
    return tuple(int(part) for part in tag.removeprefix("v").split("."))


class Release:
    """What is on the forge and on this host for the version on main."""

    def __init__(self, remote: str, work: Path) -> None:
        self.url = remote.rstrip("/").removesuffix(".git")
        self.slug = "/".join(self.url.split("/")[-2:])
        self.work = work
        self.repo = work / "repo.git"
        run("git", "clone", "-q", "--bare", remote, self.repo)
        self.main = self.git("rev-parse", "refs/heads/main^{commit}")
        self.version = self.version_at(self.main)
        self.tag = f"v{self.version}"
        self.wheel = f"lanectl-{self.version}-py3-none-any.whl"
        self.manifest = f"lanectl-{self.version}-artifact.json"
        self.asset_url = f"{self.url}/releases/download/{self.tag}/{self.wheel}"
        listed = json.loads(self.gh("release", "list", "--limit", "200", "--json", "tagName,isDraft").stdout)
        mine = [item for item in listed if item["tagName"] == self.tag]
        if len(mine) > 1:
            raise Stop(f"there are {len(mine)} releases for {self.tag}; keep one and delete the other drafts")
        self.unfinished = [item["tagName"] for item in listed if item["isDraft"] and item["tagName"] != self.tag]
        self.found = self.view() if mine else None
        self.published = bool(self.found) and not self.found["isDraft"]
        tagged = self.tag_commit()
        if self.published and not tagged:
            raise Stop(f"release {self.tag} is published but has no tag")
        if self.found and self.found["isDraft"] and tagged and self.found["targetCommitish"] != tagged:
            raise Stop(f"the draft of {self.tag} is for {self.found['targetCommitish']}, the tag is on {tagged}")
        # What already exists on the forge decides the commit; main decides only for a new release.
        self.commit = tagged or (self.found["targetCommitish"] if self.found else self.main)
        if not re.fullmatch(r"[0-9a-f]{40}", self.commit):
            raise Stop(f"the draft of {self.tag} names {self.commit!r}, not one commit; delete that draft")
        if run("git", "-C", self.repo, "merge-base", "--is-ancestor", self.commit, self.main,
               check=False).returncode:
            raise Stop(f"{self.commit} is not on main")
        if self.version_at(self.commit) != self.version:
            raise Stop(f"{self.commit} does not carry version {self.version}")

    def git(self, *args: str) -> str:
        return run("git", "-C", self.repo, *args).stdout.strip()

    def gh(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return run("gh", *args, "--repo", self.slug, check=check)

    def version_at(self, commit: str) -> str:
        version = tomllib.loads(self.git("show", f"{commit}:pyproject.toml"))["project"]["version"]
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise Stop(f"version {version!r} is not MAJOR.MINOR.PATCH")
        return version

    def view(self) -> dict:
        return json.loads(self.gh("release", "view", self.tag, "--json", "isDraft,targetCommitish,assets").stdout)

    def tag_commit(self) -> str | None:
        lines = run("git", "ls-remote", "--tags", self.repo_url(), f"refs/tags/{self.tag}*").stdout.split("\n")
        refs = dict(reversed(line.split("\t")) for line in lines if line)
        return refs.get(f"refs/tags/{self.tag}^{{}}") or refs.get(f"refs/tags/{self.tag}")

    def repo_url(self) -> str:
        return self.git("config", "remote.origin.url")

    def previous(self) -> str | None:
        older = [tag for tag in self.git("tag", "-l", "v*").split()
                 if re.fullmatch(r"v\d+\.\d+\.\d+", tag) and version_key(tag) < version_key(self.tag)]
        return max(older, key=version_key, default=None)

    def changes(self, limit: int = 12) -> list[str]:
        since = self.previous()
        span = f"{since}..{self.commit}" if since else self.commit
        subjects = self.git("log", "--no-merges", "--format=%s", span).splitlines()
        more = [f"... and {len(subjects) - limit} more"] if len(subjects) > limit else []
        return [*subjects[:limit], *more]

    def ci(self) -> str:
        """'green', or why the commit is not."""
        runs = json.loads(self.gh("run", "list", "--workflow", WORKFLOW, "--commit", self.commit,
                                  "--json", "status,conclusion,createdAt").stdout)
        if not runs:
            return "no CI run yet"
        if any(item["status"] != "completed" for item in runs):
            return "CI is still running"
        newest = max(runs, key=lambda item: item["createdAt"])
        return "green" if newest["conclusion"] == "success" else f"CI ended with {newest['conclusion']}"

    # --- the wheel ----------------------------------------------------------

    def sources(self) -> dict[str, str]:
        names = self.git("ls-tree", "-r", "--name-only", self.commit, "src/lanectl").splitlines()
        return {name.removeprefix("src/"): hashlib.sha256(
            subprocess.run(["git", "-C", str(self.repo), "show", f"{self.commit}:{name}"],
                           capture_output=True, check=True).stdout).hexdigest() for name in names}

    def check_wheel(self, wheel: Path) -> None:
        with zipfile.ZipFile(wheel) as zipped:
            inside = {name: hashlib.sha256(zipped.read(name)).hexdigest() for name in zipped.namelist()
                      if name.startswith("lanectl/") and not name.endswith("/")}
        if inside != self.sources():
            raise Stop(f"{wheel.name} does not hold the source of {self.commit}")

    def build(self) -> dict[str, Path]:
        """The three release files, from two clean builds that must give the same bytes."""
        epoch = self.git("show", "-s", "--format=%ct", self.commit)
        archive = self.work / "source.tar"
        self.git("archive", "--format=tar", f"--output={archive}", self.commit)
        built, offline = [], True
        for number in (1, 2):
            source, out = self.work / f"source{number}", self.work / f"build{number}"
            source.mkdir()
            run("tar", "-xf", archive, "-C", source)
            cmd = ("uv", "build", "--wheel", "--out-dir", out, source)
            env = dict(os.environ, SOURCE_DATE_EPOCH=epoch)
            if run(*cmd, "--offline", env=env, check=False).returncode:
                offline = False
                run(*cmd, env=env)
            built.append(out / self.wheel)
        if built[0].read_bytes() != built[1].read_bytes():
            raise Stop("two builds of the same commit gave different wheels")
        wheel = built[0]
        self.check_wheel(wheel)
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        sources = self.sources()
        record = {"distribution": "lanectl", "runtime_files_equal": len(sources),
                  "runtime_source_sha256": sources,
                  "scope": "LANECTL release artifact and canonical source comparison",
                  "size_bytes": wheel.stat().st_size, "source_commit": self.commit,
                  "source_date_epoch": int(epoch), "tag": self.tag,
                  "two_clean_offline_builds_byte_identical": offline, "version": self.version,
                  "wheel": self.wheel, "wheel_sha256": digest}
        manifest = self.work / self.manifest
        manifest.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        sums = self.work / "SHA256SUMS"
        sums.write_text(f"{digest}  {self.wheel}\n")
        return {self.wheel: wheel, self.manifest: manifest, "SHA256SUMS": sums}

    def download(self, name: str) -> Path:
        into = Path(tempfile.mkdtemp(dir=self.work))
        self.gh("release", "download", self.tag, "--pattern", name, "--dir", str(into))
        return into / name

    def publish(self) -> None:
        """Draft, upload what is missing, compare every file, then publish (which makes the tag)."""
        files = self.build()
        if not self.found:
            notes = self.work / "notes.md"
            written = run("git", "-C", self.repo, "show", f"{self.commit}:docs/releases/{self.version}.md",
                          check=False)
            notes.write_text(written.stdout if not written.returncode
                             else "".join(f"- {line}\n" for line in self.changes(50)))
            self.gh("release", "create", self.tag, "--draft", "--target", self.commit,
                    "--title", f"LANECTL {self.version}", "--notes-file", str(notes))
        have = {asset["name"] for asset in self.view()["assets"]}
        for name, path in files.items():
            if name not in have:
                self.gh("release", "upload", self.tag, str(path))
                print(f"uploaded {name}")
            if self.download(name).read_bytes() != path.read_bytes():
                raise Stop(f"{name} on the draft differs from this build; nothing was published. "
                           f"Delete the draft of {self.tag} by hand and run this again.")
        if self.tag_commit() not in (None, self.commit):
            raise Stop(f"tag {self.tag} appeared on another commit; nothing was published")
        self.gh("release", "edit", self.tag, "--draft=false")

    def check_published(self) -> None:
        """The published wheel matches its recorded hash and holds the source of the tagged commit."""
        if self.tag_commit() != self.commit:
            raise Stop(f"tag {self.tag} is not on {self.commit}")
        wheel = self.download(self.wheel)
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        sums = self.download("SHA256SUMS").read_text().split()
        record = json.loads(self.download(self.manifest).read_text())
        if sums[:2] != [digest, self.wheel] or record.get("wheel_sha256") != digest:
            raise Stop(f"the published {self.wheel} does not match its recorded hash {digest}; not installing")
        self.check_wheel(wheel)


# --- this host ---------------------------------------------------------------

def tool_paths() -> tuple[Path, Path]:
    home = Path(run("uv", "tool", "dir").stdout.strip()) / "lanectl"
    program = Path(run("uv", "tool", "dir", "--bin").stdout.strip()) / "lanectl"
    return home, program


def installed() -> tuple[str | None, str | None]:
    """The installed version and where it was installed from."""
    home, program = tool_paths()
    if not program.exists():
        return None, None
    version = run(program, "--version").stdout.split()[-1]
    try:
        requirement = tomllib.loads((home / "uv-receipt.toml").read_text())["tool"]["requirements"][0]
    except (OSError, KeyError, IndexError, ValueError):
        return version, None
    return version, requirement.get("url") or requirement.get("path")


def is_installed(release: Release) -> bool:
    version, origin = installed()
    return version == release.version and origin == release.asset_url


def lanectl_env() -> dict[str, str]:
    """lanectl's home as the unattended tick has it, when the caller did not name one."""
    env = dict(os.environ)
    if "LANECTL_HOME" not in env:
        unit = run("systemctl", "--user", "show", TICK, "--property=Environment", check=False).stdout
        found = re.search(r"LANECTL_HOME=(\S+)", unit)
        if found:
            env["LANECTL_HOME"] = found.group(1)
    return env


def doctor_errors(program: Path) -> set[str]:
    if not program.exists():
        return set()
    out = run(program, "doctor", env=lanectl_env(), check=False).stdout
    return {line.split(":")[0].split()[-1] for line in out.splitlines()
            if line.startswith("ERROR ") and not line.startswith("ERROR summary")}


def wait_for_tick(poll: float) -> None:
    said = False
    while run("systemctl", "--user", "is-active", TICK, check=False).stdout.strip() in (
            "active", "activating", "reloading", "deactivating"):
        if not said:
            print(f"waiting for the running {TICK} to finish (Ctrl-C is safe)", flush=True)
            said = True
        time.sleep(poll)


def way_back(release: Release, before: str | None) -> str:
    if before and before != release.asset_url:
        return f"uv tool install --force {before}"
    since = release.previous()
    if since:
        return (f"uv tool install --force {release.url}/releases/download/{since}/"
                f"lanectl-{since[1:]}-py3-none-any.whl")
    return "uv tool uninstall lanectl"


def verify(release: Release) -> None:
    home, program = tool_paths()
    version, _ = installed()
    if version != release.version:
        raise Stop(f"installed version is {version}, expected {release.version}")
    files = {f"lanectl/{path.relative_to(package).as_posix()}": hashlib.sha256(path.read_bytes()).hexdigest()
             for package in home.glob("lib/python*/site-packages/lanectl")
             for path in package.rglob("*") if path.is_file() and "__pycache__" not in path.parts}
    if files != release.sources():
        raise Stop(f"the installed files are not the source of {release.commit}")
    status = run(program, "status", env=lanectl_env(), check=False)
    if status.returncode:
        raise Stop(f"`lanectl status` failed:\n{(status.stderr or status.stdout)[-800:]}")


# --- commands ----------------------------------------------------------------

def show(release: Release) -> None:
    state = "published" if release.published else "draft" if release.found else "not released"
    print(f"lanectl {release.version} from {release.commit}\n"
          f"release {release.tag}: {state}\ninstalled: {installed()[0] or 'nothing'}")
    if release.commit != release.main:
        print(f"main has moved on to {release.main[:12]}; those commits are not in {release.tag}")
    for tag in release.unfinished:
        print(f"note: there is also an unfinished draft of {tag}")


def go(release: Release, poll: float) -> None:
    show(release)
    if release.published and is_installed(release):
        release.check_published()
        verify(release)
        print("released and installed already; nothing to do")
        return
    if not release.published:
        ci = release.ci()
        if ci != "green":
            raise Stop(f"{release.commit}: {ci}; nothing was changed")
    print("changes:", *(f"  {line}" for line in release.changes()), sep="\n")
    what = "Install" if release.published else "Publish and install"
    if input(f"{what} {release.tag}? Type yes: ").strip() != "yes":
        raise Stop("not confirmed; nothing was changed")
    if not release.published:
        release.publish()
        release.published = True
        print(f"published {release.tag}")
    release.check_published()
    _, program = tool_paths()
    _, before = installed()
    back = way_back(release, before)
    errors = doctor_errors(program)
    if not is_installed(release):
        wait_for_tick(poll)
        print(f"installing {release.version}\nway back: {back}", flush=True)
        run("uv", "tool", "install", "--force", release.asset_url)
    try:
        verify(release)
        new = doctor_errors(program) - errors
        if new:
            raise Stop(f"`lanectl doctor` has new errors: {', '.join(sorted(new))}")
    except Stop as exc:
        raise Stop(f"{exc}\nway back: {back}") from None
    print(f"lanectl {release.version} is released and installed; version, doctor and status checked\n"
          f"way back: {back}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("status", "check", "go"))
    parser.add_argument("--remote", default=REMOTE, help="repository to release from")
    parser.add_argument("--poll", type=float, default=10, help="seconds between looks at a running tick")
    args = parser.parse_args(argv)
    try:
        if args.command == "go" and not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise Stop("go needs a terminal")
        with tempfile.TemporaryDirectory(prefix="lanectl-release-") as work:
            lock = Path.home() / ".cache" / "lanectl-release.lock"
            if args.command == "go":
                lock.parent.mkdir(parents=True, exist_ok=True)
                held = lock.open("w")
                try:
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Stop("another release run is in progress") from None
            release = Release(args.remote, Path(work))
            if args.command == "go":
                go(release, args.poll)
            elif args.command == "status":
                show(release)
                if not release.published:
                    print(f"CI: {release.ci()}")
                    print("would release:", *(f"  {line}" for line in release.changes()), sep="\n")
            else:
                done = release.published and is_installed(release)
                print(f"{release.tag}: published {release.published}, installed {installed()[0]}")
                return 0 if done else NOT_DONE
        return 0
    except Stop as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nrelease: interrupted; run it again to continue", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
