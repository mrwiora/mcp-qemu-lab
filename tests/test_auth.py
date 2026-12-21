import stat

from mcp_qemu_lab.auth import TokenStore


def test_tokens_hashed_and_isolated(tmp_path):
    ts = TokenStore(tmp_path / "cfg" / "tokens.json")
    a, b = ts.create("alice"), ts.create("bob")
    assert ts.lookup(a) == "alice" and ts.lookup(b) == "bob" and ts.lookup("nope") is None
    assert a not in ts.path.read_text()
    assert stat.S_IMODE(ts.path.stat().st_mode) == 0o600
    a2 = ts.create("alice")  # rotation invalidates the old token
    assert ts.lookup(a) is None and ts.lookup(a2) == "alice"
    assert ts.revoke("bob") and ts.lookup(b) is None


def test_default_token_is_stable(tmp_path):
    ts = TokenStore(tmp_path / "tokens.json")
    t1 = ts.ensure_default()
    assert ts.ensure_default() == t1 and ts.lookup(t1) == "default"


def test_project_tenants(tmp_path):
    import subprocess

    from mcp_qemu_lab.auth import TENANT_RE
    from mcp_qemu_lab.project import project_root, sanitize, tenant_for

    repo = tmp_path / "My Repo!"
    (repo / "src" / "deep").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    plain = tmp_path / "plain" / "dir"
    plain.mkdir(parents=True)
    assert project_root(repo / "src" / "deep", env={}) == repo.resolve()  # git toplevel
    assert project_root(plain, env={}) == plain.resolve()  # not a repo: the directory itself
    assert project_root(plain, env={"CLAUDE_PROJECT_DIR": str(repo)}) == repo.resolve()
    t = tenant_for(repo.resolve())
    assert t.startswith("my-repo-") and TENANT_RE.match(t) and len(t) == len("my-repo-") + 6
    other = tmp_path / "elsewhere" / "My Repo!"
    other.mkdir(parents=True)
    assert tenant_for(other.resolve()) != t  # same basename, different place
    assert tenant_for(repo.resolve()) == t  # stable
    assert sanitize("..__ÄÖÜ weird//name__..") == "weird-name"
    assert sanitize("x" * 60) == "x" * 24 and sanitize("!!!") == "project"
    for name in ("a", "x" * 80, "--.--", "Ünïcödé"):
        assert TENANT_RE.match(tenant_for(tmp_path / name))
