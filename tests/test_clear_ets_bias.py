"""The keepout clear measures its end mill on the ETS (G37), and the ETS
reads +4.1 thou off the work frame (ets_frame_offset_in). On a 5 thou clear
that is as little as 0.9 thou of cut, less than 1 oz copper (1.4 thou).
Scott, 2026-12-08: keep the G37 on the flat end mill (width does not
depend on depth, a little fiberglass does no harm) and deepen the
commanded depth by the bias instead. Only the V-bit is touched off
electrically.
"""

import re

from pcbmill.auxgen import clear_gcode

SQUARE = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]


def _plunges(code):
    return {float(m) for m in re.findall(r"G01 Z(-?[\d.]+) F", code)}


def test_bias_deepens_every_plunge():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610, ets_bias=0.0041)
    assert _plunges(code) == {-0.0091}


def test_header_names_requested_depth_and_bias():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610, ets_bias=0.0041)
    assert "requested -0.0050" in code
    assert "ETS bias 0.0041" in code


def test_g37_stays():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610, ets_bias=0.0041)
    assert "G37 H610" in code


def test_no_bias_by_default():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610)
    assert _plunges(code) == {-0.005}


# Scott, 2026-12-14 (flamebus): option to touch the end mill off electrically
# like the V-bit. Then a G37 would overwrite the touched-off length, and the
# bias must not be applied.

def test_electrical_drops_g37_and_bias():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610, ets_bias=0.0041,
                          electrical=True)
    assert not re.search(r"^G37\b", code, flags=re.M)
    assert re.search(r"^G43 H610\b", code, flags=re.M)
    assert _plunges(code) == {-0.005}
    assert "ELECTRICAL" in code


def test_electrical_g43_follows_m0():
    code, _ = clear_gcode(SQUARE, 0.125, -0.005, 610, electrical=True)
    lines = code.split("\n")
    i = next(n for n, l in enumerate(lines) if l.startswith("M0 "))
    assert lines[i + 1].startswith("G43 H610")


# One program for many areas, one tool change (Scott, 2026-12-14: flamebus had
# 10 areas = 10 tool-change prompts for 2.5 min of cutting).

def test_many_regions_one_tool_change():
    from pcbmill.auxgen import clear_gcode_many
    sq2 = [(x + 2.0, y) for x, y in SQUARE]
    code, regions = clear_gcode_many([SQUARE, sq2], 0.125, -0.005, 610,
                                     electrical=True, labels=["3", "7"])
    assert len(regions) == 2
    assert len(re.findall(r"^M6\b", code, flags=re.M)) == 1
    assert len(re.findall(r"^G43 H610\b", code, flags=re.M)) == 1
    assert "(region 3:" in code and "(region 7:" in code
    assert code.rstrip().endswith("M2")
    xs = [float(v) for v in re.findall(r"X(-?[\d.]+)", code)]
    assert max(xs) > 2.0                 # second square was cut


def test_many_refuses_a_region_too_small_by_name():
    import pytest
    from pcbmill.auxgen import clear_gcode_many
    tiny = [(0, 0), (0.1, 0), (0.1, 0.1), (0, 0.1)]
    with pytest.raises(ValueError, match="region 9"):
        clear_gcode_many([SQUARE, tiny], 0.125, -0.005, 610, labels=["1", "9"])
