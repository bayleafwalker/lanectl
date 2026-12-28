"""Which sign-in an agent CLI would use here, for ``resume``: read only, never changed.

The answer is either an account digest, or the reason it cannot be trusted. Anything that
could select an API key, a token, another address or another provider is a reason. For
Claude this is a list of what is allowed, not of what is forbidden. Only
names are ever reported, never values, and no token is stored: a key that identifies an
OpenCode sign-in is kept only as part of a digest.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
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
#: How old OpenCode's answer may be at a start: this tick's look, not an earlier one's.
ANSWER_S = 60
NOT_ASKED = "OpenCode has not been asked in this tick what the console account configures"
_ASK_FOLDER = "lanectl-ask-"

#: The only ``ANTHROPIC_*`` and ``CLAUDE_*`` variables that do not stop a start. Each is
#: described in https://code.claude.com/docs/en/env-vars (read 2026-12-28) and chooses only a
#: model, a limit, a timeout or what is shown: never credentials, address, provider or
#: headers. lanectl itself sets none. Those in ``_PASSING`` say nothing about the work; the
#: values of all others must be the same at the start as at the stop.
_PASSING = frozenset({
    "CLAUDE_CONFIG_DIR",                    # where settings are; the account is compared itself
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_EFFORT",    # set by Claude Code
    "CLAUDE_CODE_TMPDIR",
})
_MODELS = frozenset({
    "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    *(f"ANTHROPIC_DEFAULT_{m}_MODEL{part}" for m in ("FABLE", "OPUS", "SONNET", "HAIKU")
      for part in ("", "_NAME", "_DESCRIPTION")),
    "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "CLAUDE_CODE_AUTO_MODE_MODEL",
    "CLAUDE_CODE_WEB_SEARCH_MODEL", "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_SUBAGENT_EFFORT",
    "CLAUDE_CODE_DISABLE_THINKING", "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING",
    "CLAUDE_CODE_DISABLE_1M_CONTEXT", "CLAUDE_CODE_DISABLE_FAST_MODE",
})
_LIMITS = frozenset({
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS", "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "CLAUDE_CODE_MAX_TURNS", "CLAUDE_CODE_MAX_RETRIES", "CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY",
    "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS", "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH",
    "CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH",
})
_TIMEOUTS = frozenset({
    "CLAUDE_STREAM_IDLE_TIMEOUT_MS", "CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS",
    "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS", "CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS",
    "CLAUDE_CODE_AUTO_BACKGROUND_TIMEOUT_MS", "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT",
    "CLAUDE_CODE_GLOB_TIMEOUT_SECONDS",
})
_DISPLAY = frozenset({
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE", "CLAUDE_CODE_SYNTAX_HIGHLIGHT", "CLAUDE_CODE_TMUX_TRUECOLOR",
    "CLAUDE_CODE_HIDE_CWD", "CLAUDE_CODE_SCROLL_SPEED", "CLAUDE_CODE_NO_FLICKER", "CLAUDE_CODE_DISABLE_MOUSE",
    "CLAUDE_CODE_DISABLE_MOUSE_CLICKS", "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN",
    "CLAUDE_CODE_DISABLE_VIRTUAL_SCROLL", "CLAUDE_CODE_ALT_SCREEN_FULL_REPAINT", "CLAUDE_CODE_FORCE_SYNC_OUTPUT",
    "CLAUDE_CODE_SHOW_HIDDEN_CHARACTERS", "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
    # no traffic or memory beyond the work itself
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
})
CLAUDE_HARMLESS = _PASSING | _MODELS | _LIMITS | _TIMEOUTS | _DISPLAY
_VARIABLES = {
    "anthropic": re.compile(r"(?:ANTHROPIC_|CLAUDE_).*|AWS_BEARER_TOKEN_BEDROCK"),
    "opencode": re.compile(r"OPENCODE_(?:CONFIG\w*|AUTH\w*|\w*(?:KEY|TOKEN|URL))"),
}
_CLAUDE_KEYS = ("apiKeyHelper", "primaryApiKey", "awsAuthRefresh", "awsCredentialExport", "gcpAuthRefresh")


class Unclear(Exception):
    """Why the sign-in cannot be trusted; the text names a setting and never holds its value."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(("lanectl.resume", *parts)).encode()).hexdigest()[:24]


def _variables(provider: str, names, where: str, harmless=CLAUDE_HARMLESS) -> list[str]:
    return [f"{name} is set in {where}" for name in sorted(names)
            if name not in harmless and _VARIABLES[provider].fullmatch(str(name))]


@contextlib.contextmanager
def _noting(reasons: list[str]):
    """Keep why one check failed and go on, so that all reasons are told at once."""
    try:
        yield
    except Unclear as why:
        reasons.append(str(why))


def _refuse(reasons: list[str]) -> None:
    if reasons:
        raise Unclear("; ".join(dict.fromkeys(reasons)))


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


def _managed(folder: Path, reasons: list[str]) -> None:
    """Settings an administrator or an organisation pushes override the person's own."""
    main = Path(CLAUDE_MANAGED)
    parts = main.with_name("managed-settings.d")
    paths = [(main, "managed settings"), (folder / "remote-settings.json", "remote-settings.json")]
    with _noting(reasons):
        try:
            if parts.exists():
                paths += [(parts / name, f"managed-settings.d/{name}")
                          for name in sorted(os.listdir(parts)) if name.endswith(".json")]
        except OSError:
            raise Unclear("cannot read managed-settings.d") from None
    for path, label in paths:
        with _noting(reasons):
            reasons.extend(f"{label} sets {key}" for key in _file(path, label) or {}
                           if key == "env" or key in _CLAUDE_KEYS or key.startswith("forceLogin"))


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


def _claude(env, home: Path, repo: Path, sha: str, may_ask: bool) -> str:
    reasons = _variables("anthropic", env, "the environment")
    chosen = [f"the environment\0{name}\0{env[name]}" for name in env if name in CLAUDE_HARMLESS - _PASSING]
    for base in {home / ".config", Path(env.get("XDG_CONFIG_HOME") or home / ".config")}:
        with _noting(reasons):
            _profiles(base / "anthropic")
    folder = Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    _managed(folder, reasons)
    state = (folder if env.get("CLAUDE_CONFIG_DIR") else home) / ".claude.json"
    documents = []
    for path, label in ((state, ".claude.json"), (folder / "settings.json", "settings.json"),
                        (folder / "settings.local.json", "settings.local.json")):
        with _noting(reasons):
            documents.append((_file(path, label), label))
    with _noting(reasons):
        documents += _committed(repo, sha, (".claude/settings.json", ".claude/settings.local.json"))
    account = None
    for document, label in documents:
        if document is None:
            continue
        if label == ".claude.json":
            account = document.get("oauthAccount")
        reasons += [f"{key} is set in {label}" for key in _CLAUDE_KEYS if document.get(key)]
        block = document.get("env") or {}
        if not isinstance(block, dict):
            reasons.append(f"cannot read {label}")
            continue
        # A settings block may not move the settings themselves: they would go unread.
        reasons += _variables("anthropic", block, label, CLAUDE_HARMLESS - {"CLAUDE_CONFIG_DIR"})
        chosen += [f"{label}\0{name}\0{block[name]}" for name in block if name in CLAUDE_HARMLESS - _PASSING]
    if not isinstance(account, dict) or not isinstance(account.get("accountUuid"), str):
        reasons.append("no subscription sign-in is recorded in .claude.json")
    _refuse(reasons)
    return _digest("anthropic", account["accountUuid"], str(account.get("organizationUuid")), *sorted(chosen))


def _opencode(env, home: Path, repo: Path, sha: str, may_ask: bool) -> str:
    reasons = _variables("opencode", [name for name, value in env.items() if value], "the environment")
    with _noting(reasons):
        _opencode_settings(env, home, repo, sha)
    parts, console = [], False
    with _noting(reasons):
        parts, console = _opencode_rows(env, home)
    if console:
        with _noting(reasons):
            _console_leaves_go_alone(env, parts, may_ask)
    _refuse(reasons)
    return _digest("opencode", *parts)


def _opencode_settings(env, home: Path, repo: Path, sha: str) -> None:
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


def _opencode_rows(env, home: Path) -> tuple[list[str], bool]:
    """``(what identifies the sign-ins, whether a console account is active)``."""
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
    return parts, console


_answers: dict[str, tuple[float, str]] = {}      # sign-ins -> (when asked, why not or "")
_asking = True


def forget() -> None:
    """A new tick: what OpenCode said before no longer counts."""
    _answers.clear()


@contextlib.contextmanager
def no_asking():
    """While the event log is locked, only an answer already got is used."""
    global _asking
    before, _asking = _asking, False
    try:
        yield
    finally:
        _asking = before


def ask(env=None) -> None:
    """Get OpenCode's answer now, if a console account is active and there is no fresh one.

    Never raises an ordinary error: no answer leaves the launch with no answer, and no start.
    """
    env = os.environ if env is None else env
    try:
        parts, console = _opencode_rows(env, Path(env.get("HOME") or Path.home()))
        if console:
            _console_leaves_go_alone(env, parts, True)
    except Exception:                 # nor may it end the tick; ``current`` says why
        pass


def _console_leaves_go_alone(env, parts: list[str], may_ask: bool) -> None:
    """Raise unless OpenCode says a console account does not take over ``opencode-go``.

    That configuration is held by the OpenCode Console, not on disk. When it names the
    provider, ``opencode-go/`` models are sent with the account's token and address.
    """
    key = _digest("answer", *parts, *(str(env.get(k)) for k in ("HOME", "PATH", "XDG_DATA_HOME", "XDG_CONFIG_HOME")))
    at, why = _answers.get(key, (None, ""))
    if at is None or time.monotonic() - at > ANSWER_S:
        if not (may_ask and _asking):
            raise Unclear(NOT_ASKED)
        why = _ask_opencode(env)
        _answers[key] = (time.monotonic(), why)
    if why:
        raise Unclear(why)


class _Terminated(BaseException):
    pass


@contextlib.contextmanager
def _ending_cleanly():
    """SIGTERM unwinds through the cleanup below, and then does what it would have done."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(*_):
        raise _Terminated

    before = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    except _Terminated:
        signal.signal(signal.SIGTERM, before if before is not None else signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)
        raise SystemExit(128 + signal.SIGTERM) from None
    finally:
        signal.signal(signal.SIGTERM, before if before is not None else signal.SIG_DFL)


def sweep() -> None:
    """Remove folders, and their servers, that a killed lanectl left behind.

    Only our user's folders that record who made them, and whose maker is provably gone.
    """
    from . import reap

    for folder in Path(tempfile.gettempdir()).glob(f"{_ASK_FOLDER}*"):
        try:
            if folder.is_symlink() or folder.stat().st_uid != os.getuid():
                continue
            record = json.loads((folder / "owner.json").read_text())
            if record.get("lanectl") != "ask" or not reap.runner_dead(record.get("owner")):
                continue
            server = record.get("server")
            if isinstance(server, dict) and reap.process_identity(server.get("pid")) == server:
                os.killpg(server["pid"], signal.SIGKILL)       # the same process we started
        except (OSError, ValueError, AttributeError, TypeError, KeyError):
            continue
        shutil.rmtree(folder, ignore_errors=True)


def _ask_opencode(env) -> str:
    """Start a private server in an empty folder, ask it, stop it. ``""`` when go is left alone."""
    from . import reap

    sweep()
    password = secrets.token_hex(16)
    with _ending_cleanly(), tempfile.TemporaryDirectory(prefix=_ASK_FOLDER) as folder, \
            tempfile.TemporaryFile("w+") as said:
        record = {"lanectl": "ask", "owner": reap.process_identity(), "server": None}
        owner = Path(folder) / "owner.json"
        owner.write_text(json.dumps(record))
        child = None
        try:
            try:
                child = subprocess.Popen(
                    [host_opencode(env.get("PATH")), "serve", "--hostname", "127.0.0.1", "--port", "0"],
                    cwd=folder, env={**env, "OPENCODE_PASSWORD": password}, stdin=subprocess.DEVNULL,
                    stdout=said, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError:
                return "cannot run OpenCode to see what the console account configures"
            owner.write_text(json.dumps({**record, "server": reap.process_identity(child.pid)}))
            documents = _console_documents(child, said, folder, password, time.monotonic() + ASK_S)
        finally:
            if child is not None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)          # our own child's group
                except ProcessLookupError:
                    pass
                child.wait()
    if not documents:
        return "OpenCode did not say what the console account configures"
    for info in documents:
        for key in ("provider", "providers"):
            if not isinstance(info.get(key) or {}, dict):
                return "OpenCode's answer about the console account cannot be read"
            if "opencode-go" in (info.get(key) or {}):
                return ("the OpenCode Console configures opencode-go, so its account would be used; to have "
                        "such work resumed, the Console would have to stop configuring opencode-go, or the "
                        "`opencode` account be signed out here (`opencode auth logout`)")
    return ""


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


def current(provider: str, repo: Path, sha: str, env=None, *, may_ask: bool = True) -> dict:
    """``{"account": digest}``, or ``{"refused": reason}`` when it cannot be trusted."""
    env = os.environ if env is None else env
    read = {"anthropic": _claude, "opencode": _opencode}.get(provider)
    if read is None:
        return {"refused": f"{provider} sign-ins are not covered"}
    try:
        return {"account": read(env, Path(env.get("HOME") or Path.home()), Path(repo), sha, may_ask)}
    except Unclear as why:
        return {"refused": str(why)}
    except Exception:          # an unforeseen shape must not pass, nor crash an attempt
        return {"refused": "cannot read the sign-in settings"}
