"""Which sign-in an agent CLI would use here, for ``resume``: read only, never changed.

The answer is either an account digest, or the reason it cannot be trusted. Anything that
could select an API key, a token, another address or another provider is a reason. For
Claude this is a list of what is allowed, not of what is forbidden. Only
names are ever reported, never values, and no token is stored: a key that identifies an
OpenCode sign-in is kept only as part of a digest.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from .opencode_binary import host_opencode

#: Administrator settings; module values so that tests can point elsewhere.
CLAUDE_MANAGED = "/etc/claude-code/managed-settings.json"
OPENCODE_MANAGED = "/etc/opencode"
#: How long OpenCode is given to say what a console account configures.
ASK_S = 30

#: The only ``ANTHROPIC_*`` and ``CLAUDE_*`` variables that do not stop a start. Each is
#: described in https://code.claude.com/docs/en/env-vars (read 2026-12-28) and selects
#: neither credentials, address, provider nor billed model. lanectl itself sets none.
CLAUDE_HARMLESS = frozenset({
    "CLAUDE_CONFIG_DIR",                    # where settings are; the account is still compared
    "CLAUDE_CODE_CHILD_SESSION",            # set by Claude Code in its subprocesses
    "CLAUDE_CODE_SESSION_ID",               # set by Claude Code in its subprocesses
    "CLAUDE_EFFORT",                        # set by Claude Code in its subprocesses
    "CLAUDE_CODE_EFFORT_LEVEL",             # reasoning effort
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",        # output size
    "CLAUDE_CODE_TMPDIR",                   # temporary files
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
})
_VARIABLES = {
    "anthropic": re.compile(r"(?:ANTHROPIC_|CLAUDE_).*|AWS_BEARER_TOKEN_BEDROCK"),
    "opencode": re.compile(r"OPENCODE_(?:CONFIG\w*|AUTH\w*|\w*(?:KEY|TOKEN|URL))"),
}
_CLAUDE_KEYS = ("apiKeyHelper", "primaryApiKey", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")


class Unclear(Exception):
    """Why the sign-in cannot be trusted; the text names a setting and never holds its value."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(("lanectl.resume", *parts)).encode()).hexdigest()[:24]


def _variables(provider: str, names, where: str, harmless=CLAUDE_HARMLESS) -> None:
    for name in sorted(names):
        if name not in harmless and _VARIABLES[provider].fullmatch(str(name)):
            raise Unclear(f"{name} is set in {where}")


def _jsonc(text: str):
    """JSON with comments and trailing commas, which OpenCode allows."""
    string = r'"(?:\\.|[^"\\])*"'
    text = re.sub(rf"({string})|//[^\n]*|/\*.*?\*/", lambda m: m.group(1) or "", text, flags=re.DOTALL)
    text = re.sub(rf"({string})|,(?=\s*[\]}}])", lambda m: m.group(1) or "", text)
    return json.loads(text)


def _parse(text: str, label: str) -> dict:
    try:
        value = _jsonc(text)
    except (ValueError, RecursionError):
        raise Unclear(f"cannot read {label}") from None
    if not isinstance(value, dict):
        raise Unclear(f"cannot read {label}")
    return value


def _file(path: Path, label: str) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise Unclear(f"cannot read {label}") from None
    return _parse(text, label)


def _committed(repo: Path, sha: str, names) -> list[tuple[dict, str]]:
    """Project settings as the attempt's clone will have them."""
    found = []
    for name in names:
        label = f"the repository's {name}"
        tree = subprocess.run(["git", "-C", str(repo), "ls-tree", sha, "--", name], capture_output=True, text=True)
        if tree.returncode:
            raise Unclear(f"cannot read {label}")
        if not tree.stdout.strip():
            continue
        shown = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{name}"], capture_output=True, text=True)
        if shown.returncode:
            raise Unclear(f"cannot read {label}")
        found.append((_parse(shown.stdout, label), label))
    return found


def _managed(folder: Path) -> None:
    """Settings an administrator or an organisation pushes override the person's own."""
    main = Path(CLAUDE_MANAGED)
    parts = main.with_name("managed-settings.d")
    paths = [(main, "managed settings"), (folder / "remote-settings.json", "remote-settings.json")]
    if parts.exists():
        paths += [(parts / name, f"managed-settings.d/{name}")
                  for name in sorted(os.listdir(parts)) if name.endswith(".json")]
    for path, label in paths:
        for key in _file(path, label) or {}:
            if key == "env" or key in _CLAUDE_KEYS or key.startswith("forceLogin"):
                raise Unclear(f"{label} sets {key}")


def _profiles(folder: Path) -> None:
    """An API profile folder may be empty, directories and all; anything in it stops."""
    def unreadable(exc):
        raise Unclear("cannot read .config/anthropic") from None

    if not os.path.lexists(folder):
        return
    if folder.is_symlink() or not folder.is_dir():
        raise Unclear(".config/anthropic is not a plain folder")
    for at, folders, files in os.walk(folder, onerror=unreadable):
        for name in sorted(files) + sorted(n for n in folders if (Path(at) / n).is_symlink()):
            raise Unclear(f".config/anthropic holds {(Path(at) / name).relative_to(folder)}")


def _claude(env, home: Path, repo: Path, sha: str) -> str:
    _variables("anthropic", env, "the environment")
    for base in {home / ".config", Path(env.get("XDG_CONFIG_HOME") or home / ".config")}:
        _profiles(base / "anthropic")
    folder = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    _managed(folder)
    state = (folder if env.get("CLAUDE_CONFIG_DIR") else home) / ".claude.json"
    documents = [(_file(path, label), label) for path, label in (
        (state, ".claude.json"), (folder / "settings.json", "settings.json"),
        (folder / "settings.local.json", "settings.local.json"))]
    documents += _committed(repo, sha, (".claude/settings.json", ".claude/settings.local.json"))
    for document, label in documents:
        if document is None:
            continue
        for key in _CLAUDE_KEYS:
            if document.get(key):
                raise Unclear(f"{key} is set in {label}")
        block = document.get("env") or {}
        if not isinstance(block, dict):
            raise Unclear(f"cannot read {label}")
        # A settings block may not move the settings themselves: they would go unread.
        _variables("anthropic", block, label, CLAUDE_HARMLESS - {"CLAUDE_CONFIG_DIR"})
    account = (documents[0][0] or {}).get("oauthAccount")
    if not isinstance(account, dict) or not isinstance(account.get("accountUuid"), str):
        raise Unclear("no subscription sign-in is recorded in .claude.json")
    return _digest("anthropic", account["accountUuid"], str(account.get("organizationUuid")))


def _opencode(env, home: Path, repo: Path, sha: str) -> str:
    _variables("opencode", [name for name, value in env.items() if value], "the environment")
    managed = Path(OPENCODE_MANAGED)
    if managed.is_dir() and any(managed.iterdir()):
        raise Unclear("managed OpenCode settings exist")
    config = Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "opencode"
    documents = [(_file(config / name, name), name) for name in ("opencode.json", "opencode.jsonc", "config.json")]
    documents += _committed(repo, sha, ("opencode.json", "opencode.jsonc",
                                        ".opencode/opencode.json", ".opencode/opencode.jsonc"))
    for document, label in documents:
        for key in ("provider", "providers"):
            providers = (document or {}).get(key) or {}
            if not isinstance(providers, dict):
                raise Unclear(f"cannot read {label}")
            for name in ("opencode-go", "opencode"):
                entry = providers.get(name) or {}
                if not isinstance(entry, dict) or set(entry) - {"name", "models", "whitelist", "blacklist"}:
                    raise Unclear(f"{label} has its own settings for provider {name}")
    database = Path(env.get("XDG_DATA_HOME") or home / ".local/share") / "opencode" / "opencode.db"
    if not database.is_file():
        raise Unclear("no OpenCode sign-in database")
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            rows = connection.execute(
                "SELECT integration_id, id, value FROM credential WHERE integration_id IN ('opencode-go', 'opencode')"
                " AND (active = 1 OR active IS NULL) ORDER BY integration_id, id").fetchall()
        finally:
            connection.close()
        parts, console, go = [], False, False
        for name, row, text in rows:
            value = json.loads(text)
            if value["type"] in ("key", "api") and isinstance(value["key"], str):
                parts += [name, "key", value["key"]]
            elif name == "opencode" and value["type"] == "oauth":
                # Tokens are renewed all the time; which sign-in it is does not change.
                known = value.get("metadata") or {}
                parts += [name, "oauth", row, str(known.get("server")), str(known.get("orgID"))]
            else:
                raise Unclear("the kind of OpenCode sign-in cannot be told")
            go = go or name == "opencode-go"
            console = console or name == "opencode"
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        raise Unclear("cannot read the OpenCode sign-in") from None
    if not go:
        raise Unclear("there is no active opencode-go sign-in")
    if console:
        _console_leaves_go_alone(env)
    return _digest("opencode", *parts)


def _console_leaves_go_alone(env) -> None:
    """Ask OpenCode whether an ``opencode`` account's configuration takes over ``opencode-go``.

    That configuration is held by the OpenCode Console, not on disk. When it names the
    provider, ``opencode-go/`` models are sent with the account's token and address.
    A private server is started in an empty folder, asked, and stopped.
    """
    password = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="lanectl-ask-") as folder, tempfile.TemporaryFile("w+") as said:
        try:
            child = subprocess.Popen(
                [host_opencode(env.get("PATH")), "serve", "--hostname", "127.0.0.1", "--port", "0"],
                cwd=folder, env={**env, "OPENCODE_PASSWORD": password}, stdin=subprocess.DEVNULL,
                stdout=said, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError:
            raise Unclear("cannot run OpenCode to see what the console account configures") from None
        try:
            documents = _console_documents(child, said, folder, password, time.monotonic() + ASK_S)
        finally:
            try:
                os.killpg(child.pid, signal.SIGKILL)          # our own child's group
            except ProcessLookupError:
                pass
            child.wait()
    if not documents:
        raise Unclear("OpenCode did not say what the console account configures")
    for info in documents:
        for key in ("provider", "providers"):
            if "opencode-go" in (info.get(key) or {}):
                raise Unclear("the OpenCode Console configures opencode-go, so its account would be used")


def _console_documents(child, said, folder: str, password: str, deadline: float) -> list[dict]:
    """The configuration documents that come from no file: what the console sent."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    token = base64.b64encode(f"opencode:{password}".encode()).decode()
    query = urllib.parse.urlencode({"location[directory]": os.path.realpath(folder)})
    while time.monotonic() < deadline and child.poll() is None:
        said.seek(0)
        address = re.search(r"listening on (http://127\.0\.0\.1:\d+)", said.read())
        if address:
            request = urllib.request.Request(f"{address[1]}/api/config?{query}",
                                             headers={"authorization": f"Basic {token}"})
            try:
                with opener.open(request, timeout=5) as answer:
                    found = [d["info"] for d in json.load(answer)
                             if d.get("type") == "document" and "path" not in d]
                if found:
                    return found
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
        time.sleep(0.3)
    return []


def current(provider: str, repo: Path, sha: str, env=None) -> dict:
    """``{"account": digest}``, or ``{"refused": reason}`` when it cannot be trusted."""
    env = os.environ if env is None else env
    read = {"anthropic": _claude, "opencode": _opencode}.get(provider)
    if read is None:
        return {"refused": f"{provider} sign-ins are not covered"}
    try:
        return {"account": read(env, Path(env.get("HOME") or Path.home()), Path(repo), sha)}
    except Unclear as why:
        return {"refused": str(why)}
    except Exception:          # an unforeseen shape must not pass, nor crash an attempt
        return {"refused": "cannot read the sign-in settings"}
