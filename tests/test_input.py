import pytest

from mcp_qemu_lab.input import ABS_MAX, InputError, key_events, to_abs


def test_corners_map_to_axis_extremes():
    assert to_abs(0, 0, 1280, 800) == (0, 0)
    assert to_abs(1279, 799, 1280, 800) == (ABS_MAX, ABS_MAX)
    x, y = to_abs(640, 400, 1280, 800)
    assert abs(x - ABS_MAX / 2) < 20 and abs(y - ABS_MAX / 2) < 30


def test_out_of_screen_rejected():
    with pytest.raises(InputError):
        to_abs(1280, 10, 1280, 800)
    with pytest.raises(InputError):
        to_abs(1, 1, 0, 0)


def test_key_release_order_is_reversed():
    down = key_events(["ctrl", "alt", "f2"], True)
    up = key_events(["ctrl", "alt", "f2"], False)
    assert [e["data"]["key"]["data"] for e in down] == ["ctrl", "alt", "f2"]
    assert [e["data"]["key"]["data"] for e in up] == ["f2", "alt", "ctrl"]
    assert all(not e["data"]["down"] for e in up)
