"""The OpenCode sign-in check, on an invented home: what is trusted and what stops a start."""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from lanectl import reap, signin


@pytest.fixture
def home(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base",
                                  "--allow-empty"]):
        subprocess.run(["git", "-C", repo, *args], check=True)
    monkeypatch.setattr(signin, "OPENCODE_MANAGED", str(tmp_path / "none"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))      # the private server's folders
    signin.forget()
    folder = tmp_path / "home"
    (folder / ".local/share/opencode").mkdir(parents=True)
    write_key(folder, "invented-key-1")
    return folder, repo


def write_rows(folder, *rows):
    """``(integration, id, value, active)`` in the columns OpenCode 2 uses."""
    database = sqlite3.connect(folder / ".local/share/opencode/opencode.db")
    database.execute("CREATE TABLE IF NOT EXISTS credential (id text, integration_id text, value text, active integer)")
    database.execute("DELETE FROM credential")
    for integration, row, value, active in rows:
        database.execute("INSERT INTO credential VALUES (?, ?, ?, ?)", (row, integration, json.dumps(value), active))
    database.commit()
    database.close()


def go_row(key="invented-key-1", kind="key"):
    return ("opencode-go", "cred_go", {"type": kind, "key": key}, 1)


def write_key(folder, key, kind="key"):
    write_rows(folder, go_row(key, kind))


def console_row(access="invented-access", org="org_invented", active=1):
    return ("opencode", "cred_console", {"type": "oauth", "methodID": "device", "access": access, "refresh": access,
                                         "expires": 1, "metadata": {"server": "https://console.invalid", "orgID": org}},
            active)


#: Stands in for ``opencode serve``: answers /api/config with what the test wrote beside it.
STUB = f"""#!{sys.executable}
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        with open(os.path.join(os.path.dirname(sys.argv[0]), "asked"), "a") as fh:
            fh.write("asked\\n")
        with open(os.path.join(os.path.dirname(sys.argv[0]), "console.json"), "rb") as fh:
            body = fh.read()
        self.send_response(200); self.send_header("content-length", str(len(body))); self.end_headers()
        self.wfile.write(body)
server = HTTPServer(("127.0.0.1", 0), H)
print(f"server listening on http://127.0.0.1:{{server.server_port}}", flush=True)
server.serve_forever()
"""


def console(folder, info):
    """OpenCode as it answers when the console sent ``info``, or nothing (``None``)."""
    binary = folder / "bin"
    binary.mkdir(exist_ok=True)
    (binary / "opencode").write_text(STUB)
    (binary / "opencode").chmod(0o755)
    documents = [{"type": "document", "path": "/home/opencode.json", "info": {"providers": {"local": {}}}}]
    if info is not None:
        documents.insert(0, {"type": "document", "info": info})
    (binary / "console.json").write_text(json.dumps(documents))
    return {"PATH": f"{binary}{os.pathsep}{os.environ['PATH']}"}


def check(home, **env):
    folder, repo = home
    return signin.current("opencode", repo, "HEAD", {"HOME": str(folder), **env})


def test_the_account_follows_the_key_and_the_key_is_not_kept(home):
    first = check(home)
    assert set(first) == {"account"} and "invented" not in first["account"]
    write_key(home[0], "invented-key-2")
    assert check(home) != first


@pytest.mark.parametrize("name", ["OPENCODE_API_KEY", "OPENCODE_AUTH_CONTENT", "OPENCODE_CONFIG_CONTENT",
                                  "OPENCODE_CONFIG"])
def test_a_variable_that_could_change_the_sign_in_stops_it(home, name):
    assert check(home, **{name: "invented"}) == {"refused": f"{name} is set in the environment"}


def test_own_settings_for_the_provider_stop_it_and_other_providers_do_not(home):
    config = home[0] / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.jsonc").write_text(
        '{\n // a local model, unrelated\n "providers": {"local": {"settings": {"baseURL": "x"}},},\n}')
    assert "account" in check(home)
    (config / "opencode.jsonc").write_text('{"provider": {"opencode-go": {"options": {"baseURL": "x"}}}}')
    assert "opencode-go" in check(home)["refused"]
    (config / "opencode.jsonc").write_text("{torn")
    assert "cannot read" in check(home)["refused"]


def test_an_unknown_kind_or_no_sign_in_stops_it(home):
    write_key(home[0], "invented", kind="oauth")
    assert "cannot be told" in check(home)["refused"]
    (home[0] / ".local/share/opencode/opencode.db").unlink()
    assert "no OpenCode sign-in" in check(home)["refused"]
    assert signin.current("codex", home[1], "HEAD", {}) == {"refused": "codex sign-ins are not covered"}


@pytest.mark.parametrize("info", [{}, {"providers": {"other": {"name": "x"}}}])
def test_a_console_account_beside_the_go_key_does_not_stop_it(home, info):
    env = console(home[0], info)
    write_rows(home[0], go_row(), console_row(), ("opencode-go", "old", {"type": "key", "key": "old"}, 0),
               ("openrouter", "cred_other", {"type": "oauth"}, 1))
    first = check(home, **env)
    assert "account" in first
    write_rows(home[0], go_row(), console_row(access="renewed"))
    assert check(home, **env) == first                      # a renewed token is the same sign-in
    write_rows(home[0], go_row(), console_row(org="org_other"))
    assert check(home, **env) != first
    write_rows(home[0], go_row("invented-key-2"), console_row())
    assert check(home, **env) != first
    write_rows(home[0], go_row())
    assert check(home, **env) != first


@pytest.mark.parametrize("info, why", [
    ({"providers": {"opencode-go": {"settings": {"baseURL": "x"}}}}, "Console configures opencode-go"),
    ({"providers": {"opencode-go": {}}}, "Console configures opencode-go"),
    (None, "did not say"),
])
def test_a_console_that_takes_over_go_or_says_nothing_stops_it(home, monkeypatch, info, why):
    monkeypatch.setattr(signin, "ASK_S", 3)
    write_rows(home[0], go_row(), console_row())
    assert why in check(home, **console(home[0], info))["refused"]
    assert not list(Path(tempfile.gettempdir()).glob("lanectl-ask-*"))


@pytest.mark.parametrize("info", [{"providers": 5}, {"providers": "other"}, {"providers": ["x"]}, "not an object"])
def test_a_malformed_answer_is_no_answer_and_never_ends_the_tick(home, info):
    env = {"HOME": str(home[0]), **console(home[0], info)}
    write_rows(home[0], go_row(), console_row())
    signin.ask(env)                                     # returns, whatever came back
    with signin.no_asking():
        assert "refused" in check(home, **env)


def test_a_console_account_without_a_go_key_stops_it(home):
    write_rows(home[0], console_row())
    assert "no active opencode-go" in check(home)["refused"]


def asked(folder) -> int:
    log = folder / "bin/asked"
    return len(log.read_text().splitlines()) if log.exists() else 0


def test_it_is_asked_once_per_tick_and_never_while_the_log_is_locked(home, monkeypatch):
    env = console(home[0], {})
    write_rows(home[0], go_row(), console_row())
    with signin.no_asking():
        assert check(home, **env)["refused"] == signin.NOT_ASKED and asked(home[0]) == 0
    signin.ask({"HOME": str(home[0]), **env})
    with signin.no_asking():
        assert "account" in check(home, **env)
    assert "account" in check(home, **env) and asked(home[0]) == 1
    monkeypatch.setattr(signin, "ANSWER_S", 0)                  # an answer of an earlier look
    time.sleep(0.01)
    with signin.no_asking():
        assert check(home, **env)["refused"] == signin.NOT_ASKED
    signin.forget()
    monkeypatch.setattr(signin, "ANSWER_S", 60)
    with signin.no_asking():
        assert check(home, **env)["refused"] == signin.NOT_ASKED


#: A process that asks an OpenCode which never answers.
ASKER = """
import sys, tempfile
from lanectl import signin
tempfile.tempdir = sys.argv[1]
signin.ask({"HOME": sys.argv[2], "PATH": sys.argv[3]})
print("came back")
"""


def waiting_asker(home, tmp_path):
    env = console(home[0], None)
    write_rows(home[0], go_row(), console_row())
    child = subprocess.Popen([sys.executable, "-c", ASKER, str(tmp_path), str(home[0]), env["PATH"]],
                             stdout=subprocess.PIPE, text=True)
    for _ in range(200):
        folders = list(tmp_path.glob("lanectl-ask-*"))
        if asked(home[0]) and folders:
            owner = json.loads((folders[0] / "owner.json").read_text())
            return child, folders[0], owner["server"]
        time.sleep(0.05)
    child.kill()
    raise AssertionError("never asked")


def gone(server) -> bool:
    for _ in range(100):
        stat = Path(f"/proc/{server['pid']}/stat")
        if not stat.exists() or stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return True
        time.sleep(0.05)
    return False


def test_sigterm_ends_the_server_and_removes_its_folder(home, tmp_path):
    child, folder, server = waiting_asker(home, tmp_path)
    child.terminate()
    out, _ = child.communicate(timeout=10)
    assert child.returncode == -signal.SIGTERM and "came back" not in out
    assert gone(server) and not folder.exists()


def test_what_a_killed_lanectl_left_is_cleared_at_the_next_start_and_nothing_else(home, tmp_path):
    child, folder, server = waiting_asker(home, tmp_path)
    child.kill()
    child.wait(timeout=10)
    assert folder.exists() and reap.process_identity(server["pid"]) == server
    other = tmp_path / "lanectl-ask-unmarked"
    other.mkdir()
    living = tmp_path / "lanectl-ask-living"
    living.mkdir()
    (living / "owner.json").write_text(json.dumps({"lanectl": "ask", "owner": reap.process_identity()}))
    signin.sweep()
    assert not folder.exists() and gone(server)
    assert other.exists() and living.exists()
