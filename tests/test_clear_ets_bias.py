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
