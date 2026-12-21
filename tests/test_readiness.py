from mcp_qemu_lab.readiness import classify, parse_probe, reached
from mcp_qemu_lab.screen import content_stats

GREETER = """SYSTEM=running
--
Class=greeter
Type=wayland
Name=sddm
State=online
Active=yes
DISPLAY_SERVER=yes
"""
DESKTOP = GREETER + """--
Class=user
Type=wayland
Name=tester
State=active
Active=yes
"""


def test_levels():
    assert classify(parse_probe("SYSTEM=starting\n"), "tester") == "agent"
    assert classify(parse_probe("SYSTEM=degraded\n--\nClass=user\nType=tty\nName=root\n"), "tester") == "login"
    assert classify(parse_probe(GREETER), "tester") == "greeter"
    assert classify(parse_probe(GREETER.replace("DISPLAY_SERVER=yes\n", "")), "tester") == "login"
    assert classify(parse_probe(DESKTOP), "tester") == "desktop"
    assert classify(parse_probe(DESKTOP), "someoneelse") == "greeter"
    assert reached("desktop", "greeter") and reached("login", "agent") and not reached("login", "greeter")


def frame(w, h, fill=(0, 0, 0), boxes=()):
    px = bytearray(bytes(fill) * w * h)
    for (x0, y0, x1, y1) in boxes:
        for y in range(y0, y1):
            for x in range(x0, x1):
                px[(y * w + x) * 3:(y * w + x) * 3 + 3] = b"\xff\xff\xff"
    return w, h, bytes(px)


def test_content_stats():
    assert content_stats(frame(320, 200)) == {"content_ratio": 0.0, "black": True}
    cursor = content_stats(frame(320, 200, boxes=[(0, 0, 8, 16)]))
    assert cursor["black"] and cursor["content_ratio"] < 0.005
    blue = content_stats(frame(320, 200, fill=(0, 0, 200)))
    assert blue["content_ratio"] == 0 and not blue["black"]
    busy = content_stats(frame(320, 200, boxes=[(0, 0, 160, 100)]))
    assert busy["content_ratio"] > 0.2 and not busy["black"]


def test_changed_ratio_threshold_and_ignore():
    from mcp_qemu_lab.screen import changed_ratio
    base = frame(1280, 800, fill=(30, 30, 60))
    cursor = frame(1280, 800, fill=(30, 30, 60), boxes=[(100, 100, 108, 116)])  # 8x16 text cursor
    clock = frame(1280, 800, fill=(30, 30, 60), boxes=[(560, 300, 720, 340)])  # 160x40 clock digits
    redraw = frame(1280, 800, fill=(30, 30, 60), boxes=[(200, 200, 1000, 600)])  # a window appears
    assert changed_ratio(base, base) == 0
    assert changed_ratio(base, cursor) < 0.0005
    assert changed_ratio(base, redraw) > 0.1
    assert changed_ratio(base, frame(640, 480)) == 1.0
    assert changed_ratio(base, clock, ignore=[(550, 290, 200, 60)]) == 0
    assert changed_ratio(base, redraw, ignore=[(0, 0, 1280, 800)]) == 0
