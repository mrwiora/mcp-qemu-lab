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
