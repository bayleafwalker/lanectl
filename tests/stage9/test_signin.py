"""The OpenCode sign-in check, on an invented home: what is trusted and what stops a start."""
import json
import sqlite3
import subprocess

import pytest

from lanectl import signin


@pytest.fixture
def home(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base",
                                  "--allow-empty"]):
        subprocess.run(["git", "-C", repo, *args], check=True)
    monkeypatch.setattr(signin, "OPENCODE_MANAGED", str(tmp_path / "none"))
    folder = tmp_path / "home"
    (folder / ".local/share/opencode").mkdir(parents=True)
    write_key(folder, "invented-key-1")
    return folder, repo


def write_key(folder, key, kind="key"):
    database = sqlite3.connect(folder / ".local/share/opencode/opencode.db")
    database.execute("CREATE TABLE IF NOT EXISTS credential (integration_id text, value text, active integer)")
    database.execute("DELETE FROM credential")
    database.execute("INSERT INTO credential VALUES ('opencode-go', ?, 1)",
                     (json.dumps({"type": kind, "key": key}),))
    database.commit()
    database.close()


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
