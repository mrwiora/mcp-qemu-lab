"""Per-project tenants for the stdio proxy: tenant = sanitized project name + short hash of its path."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path


def project_root(start: Path | None = None, env: dict | None = None) -> Path:
    """The project the client runs in: $CLAUDE_PROJECT_DIR if set, else the git toplevel of the working
    directory, else the working directory itself."""
    env = os.environ if env is None else env
    if env.get("CLAUDE_PROJECT_DIR"):
        start = Path(env["CLAUDE_PROJECT_DIR"])
    start = (start or Path.cwd()).resolve()
    try:
        out = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip()).resolve()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return start


def sanitize(name: str, limit: int = 24) -> str:
    s = re.sub(r"[^a-z0-9_.-]+", "-", name.lower())
    s = re.sub(r"-{2,}", "-", s).lstrip("-_.")[:limit].rstrip("-_.")
    return s or "project"


def tenant_for(root: Path) -> str:
    """'<basename>-<6 hex of the full path>' — equal basenames in different places don't collide."""
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:6]
    return f"{sanitize(root.name)}-{digest}"
