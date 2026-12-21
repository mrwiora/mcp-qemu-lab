import pytest

from mcp_qemu_lab.keymaps import KeymapError, parse_combo, text_to_strokes


def test_us_text():
    s = text_to_strokes("aZ!\n", "us")
    assert [(x.key, x.mods) for x in s] == [("a", ()), ("z", ("shift",)), ("1", ("shift",)), ("ret", ())]


def test_de_layout_differs():
    s = text_to_strokes("yz@-", "de")
    assert [(x.key, x.mods) for x in s] == [("z", ()), ("y", ()), ("q", ("alt_r",)), ("slash", ())]
    assert text_to_strokes("ä", "de")[0].key == "apostrophe"
    assert text_to_strokes("^", "de")[0].dead
    assert not text_to_strokes("^", "de-nodeadkeys")[0].dead


def test_unmappable_characters_error():
    with pytest.raises(KeymapError, match="ä"):
        text_to_strokes("bär", "us")
    with pytest.raises(KeymapError, match="unsupported keymap"):
        text_to_strokes("a", "fr")


def test_combos():
    assert parse_combo("ctrl+alt+F2") == ["ctrl", "alt", "f2"]
    assert parse_combo("Return") == ["ret"]
    assert parse_combo("super") == ["meta_l"]
    assert parse_combo("ctrl+shift+t") == ["ctrl", "shift", "t"]
    assert parse_combo("ctrl+z", "de") == ["ctrl", "y"]  # physical key producing 'z' on QWERTZ
    assert parse_combo("Page_Up") == ["pgup"]
    with pytest.raises(KeymapError):
        parse_combo("ctrl+nosuchkey")
