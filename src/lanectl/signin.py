"""Which sign-in an agent CLI would use here, for ``resume``: read only, never changed.

The answer is either an account digest, or the reason it cannot be trusted. Anything that
could select an API key, a token, another address or another provider is a reason. Only
names are ever reported, never values, and no token is stored: a key that identifies an
OpenCode sign-in is kept only as part of a digest.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

#: Administrator settings; module values so that tests can point elsewhere.
CLAUDE_MANAGED = "/etc/claude-code/managed-settings.json"
OPENCODE_MANAGED = "/etc/opencode"

_VARIABLES = {
    "anthropic": re.compile(r"ANTHROPIC_\w*(?:KEY|TOKEN|URL|HEADERS|RESOURCE|PROJECT_ID|SOCKET)\w*"
                            r"|CLAUDE_CODE_(?:USE|OAUTH|API_KEY)\w*|AWS_BEARER_TOKEN_BEDROCK"),
    "opencode": re.compile(r"OPENCODE_(?:CONFIG\w*|AUTH\w*|\w*(?:KEY|TOKEN|URL))"),
}
_CLAUDE_KEYS = ("apiKeyHelper", "primaryApiKey", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")


class Unclear(Exception):
    """Why the sign-in cannot be trusted; the text names a setting and never holds its value."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(("lanectl.resume", *parts)).encode()).hexdigest()[:24]


def _variables(provider: str, names, where: str) -> None:
    for name in sorted(names):
        if _VARIABLES[provider].fullmatch(str(name)):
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


def _claude(env, home: Path, repo: Path, sha: str) -> str:
    _variables("anthropic", [name for name, value in env.items() if value], "the environment")
    folder = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    state = (folder if env.get("CLAUDE_CONFIG_DIR") else home) / ".claude.json"
    documents = [(_file(path, label), label) for path, label in (
        (state, ".claude.json"), (folder / "settings.json", "settings.json"),
        (folder / "settings.local.json", "settings.local.json"), (Path(CLAUDE_MANAGED), "managed settings"))]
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
        _variables("anthropic", block, label)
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
                "SELECT integration_id, value FROM credential WHERE integration_id IN ('opencode-go', 'opencode')"
                " AND (active = 1 OR active IS NULL) ORDER BY integration_id, value").fetchall()
        finally:
            connection.close()
        values = [(name, json.loads(value)) for name, value in rows]
        keys = [(name, value["key"]) for name, value in values
                if value["type"] in ("key", "api") and isinstance(value["key"], str)]
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        raise Unclear("cannot read the OpenCode sign-in") from None
    if not keys or len(keys) != len(values):
        raise Unclear("the kind of OpenCode sign-in cannot be told")
    return _digest("opencode", *(part for pair in keys for part in pair))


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
