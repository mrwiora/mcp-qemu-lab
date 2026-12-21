import pytest

from mcp_qemu_lab.serial import SerialLog, compile_expect, safe_end, serial_key_bytes, strip


def test_strip_removes_ansi_and_cr():
    clean, _, _ = strip(b"\x1b[0;32m  OK  \x1b[0m] Started\r\n\x1b]0;title\x07prompt$ ")
    assert clean == b"  OK  ] Started\nprompt$ "


def test_safe_end_holds_back_partial_sequences():
    assert safe_end(b"abc\x1b[0;3") == 3
    assert safe_end("ab\u00e4".encode()[:-1]) == 2
    assert safe_end(b"abc\x1b[0m") == 7


def test_read_cursor_and_tail(tmp_path):
    p = tmp_path / "serial.log"
    p.write_bytes(b"line1\r\n\x1b[1mline2\x1b[0m\r\n")
    log = SerialLog(p)
    text, start, cur = log.read(0, 1000)
    assert text == "line1\nline2\n" and start == 0 and cur == p.stat().st_size
    text, _, cur2 = log.read(cur, 1000)
    assert text == "" and cur2 == cur
    with open(p, "ab") as f:
        f.write(b"more")
    assert log.read(cur, 1000)[0] == "more"
    assert log.read(None, 4)[0] == "more"  # tail


def test_search_maps_cursor_to_raw_offsets(tmp_path):
    p = tmp_path / "serial.log"
    raw = b"boot\x1b[0m\r\nlogin: \x1b[1mroot\x1b[0m\r\n# "
    p.write_bytes(raw)
    log = SerialLog(p)
    r = log.search(compile_expect(r"login: (\w+)"), 0)
    assert r.matched and r.groups == ("root",) and r.before == "boot\n"
    assert raw[:r.cursor].endswith(b"root")
    r2 = log.search(compile_expect(r"login:"), r.cursor)
    assert not r2.matched and r2.cursor == len(raw)


def test_serial_keys():
    assert serial_key_bytes("ctrl+c") == b"\x03"
    assert serial_key_bytes("^D") == b"\x04"
    assert serial_key_bytes("up") == b"\x1b[A"
    assert serial_key_bytes("alt+x") == b"\x1bx"
    with pytest.raises(ValueError):
        serial_key_bytes("hyper+q")


def test_invalid_regex():
    with pytest.raises(ValueError, match="invalid regex"):
        compile_expect("(")
