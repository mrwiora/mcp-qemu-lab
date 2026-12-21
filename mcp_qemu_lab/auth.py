"""Per-tenant bearer tokens. Only SHA-256 hashes are stored (tokens.json, 0600)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
DEFAULT_TENANT = "default"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


class TokenStore:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text()).get("tenants", {})

    def _save(self, tenants: dict[str, dict]) -> None:
        _write_private(self.path, json.dumps({"tenants": tenants}, indent=2))

    def tenants(self) -> list[str]:
        return sorted(self._load())

    def create(self, tenant: str) -> str:
        """Create (or rotate) the token of a tenant and return the plaintext once."""
        if not TENANT_RE.match(tenant):
            raise ValueError("tenant must match [a-z0-9][a-z0-9_.-]{0,31}")
        token = "qlab_" + secrets.token_urlsafe(32)
        tenants = self._load()
        tenants[tenant] = {"sha256": _hash(token), "created": int(time.time())}
        self._save(tenants)
        return token

    def revoke(self, tenant: str) -> bool:
        tenants = self._load()
        if tenants.pop(tenant, None) is None:
            return False
        self._save(tenants)
        return True

    def lookup(self, token: str) -> str | None:
        """Return the tenant owning `token`, or None."""
        digest = _hash(token)
        found = None
        for tenant, entry in self._load().items():
            if hmac.compare_digest(entry["sha256"], digest):
                found = tenant
        return found

    def ensure_default(self) -> str:
        """Make sure the `default` tenant exists; its plaintext lives in <config>/token (0600)."""
        plain = self.path.parent / "token"
        if plain.exists() and self.lookup(plain.read_text().strip()) == DEFAULT_TENANT:
            return plain.read_text().strip()
        token = self.create(DEFAULT_TENANT)
        _write_private(plain, token + "\n")
        return token
