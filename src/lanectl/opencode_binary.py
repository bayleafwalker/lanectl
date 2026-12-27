"""Which command starts the installed OpenCode on this host."""
from __future__ import annotations

import os
import shutil


def host_opencode(path: str | None = None) -> str:
    """The original beside the first ``opencode`` on *path* (default: PATH), else ``opencode``.

    A wrapper may be installed as ``opencode``, with the original beside it as
    ``opencode-unsandboxed``. Lanes and the stats probe start the
    original because they expect changes directly in the given worktree and pass
    their own settings, which a wrapper may not support; they do not get a
    wrapper's restrictions.
    Only the same directory counts, so a shim that comes first on PATH wins.
    """
    usual = shutil.which("opencode", path=path)
    if usual:
        original = os.path.join(os.path.dirname(usual) or os.curdir, "opencode-unsandboxed")
        if os.path.isfile(original) and os.access(original, os.X_OK):
            return original
    return "opencode"
