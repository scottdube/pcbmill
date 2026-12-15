"""The profile cut is ramped, in passes, never plunged (2026-12-08).

pcb2gcode's outline plunges the cutter straight to full depth and goes round
once. Every board that was profiled (deskv1 2026-08-13, eyes-carrier-v2
2026-09-26) needed a ramped multi-pass program written beside the job after
the fact, and Scott had to ask for the ramp. regen now emits it.
"""

import math
import os
import re

import pytest

from pcbmill import outline, pipeline, verify
from pcbmill.manifest import Job

FIX = os.path.join(os.path.dirname(__file__), "fixtures")

HEADER = """( pcb2gcode 3.0.4 )
G94 ( Inches per minute feed rate. )
G20 ( Units == INCHES. )
G90 ( Absolute coordinates. )
G54 (work offset)
G00 S10000 ( RPM spindle speed. )
F15.00000 ( Feedrate. )
G30 (retract to tool change position)
T615
M5      (Spindle stop.)
(MSG, Change tool bit to cutter diameter 0.09450in)
M6      (Tool change.)
M0      (Temporary machine stop.)
G37 H615 (measure this tool on the ETS)
G43 H615 (apply the length G37 just stored)
G30 (clear of the ETS before descending)
G00 X{x0} Y{y0} (over the work first)
M3 ( Spindle on clockwise. )
G00 Z0.10000 ( retract )
"""

FOOTER = """
G04 P0 ( dwell for no time -- G64 should not smooth over this point )
G30 (retract to tool change position)
M5 ( Spindle off. )
M2 ( Program end. )
"""


def loop_section(pts, depth=-0.08):
    lines = ["G00 X%.5f Y%.5f ( rapid move to begin. )" % pts[0],
             "G01 Z%.5f F5.00000 ( plunge. )" % depth,
             "G04 P0 ( dwell for no time -- G64 should not smooth over this point )",
             "G01 F15.00000"]
    lines += ["G01 X%.5f Y%.5f" % p for p in pts[1:]]
    lines.append("G00 Z0.10000 ( retract )")
    return "\n".join(lines) + "\n"


def rect(x0, y0, x1, y1, ccw=True):
    p = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    return p if ccw else p[::-1]


def program(*loops):
    first = loops[0][0]
    return (HEADER.format(x0="%.5f" % first[0], y0="%.5f" % first[1])
            + "".join(loop_section(l) for l in loops) + FOOTER)


CUT = dict(depth=-0.080, passes=3, ramp_angle_deg=5.0, ramp_feed=10.0,
           cut_feed=15.0)

MOVE = re.compile(r"^G0*([01])\b([^(]*)")
WORD = re.compile(r"([XYZF])(-?\d*\.?\d+)")


def moves(text):
    """[(g, x, y, z, line)] with modal X/Y/Z carried forward."""
    x = y = z = None
    out = []
    for line in text.splitlines():
        m = MOVE.match(line.strip())
        if not m:
            continue
        w = dict((k, float(v)) for k, v in WORD.findall(m.group(2)))
        x, y, z = w.get("X", x), w.get("Y", y), w.get("Z", z)
        out.append((int(m.group(1)), x, y, z, line))
    return out


def test_never_plunges_below_the_surface():
    text, _ = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)), **CUT)
    prev = None
    for g, x, y, z, line in moves(text):
        if prev and g == 1 and z is not None and prev[3] is not None:
            dz = prev[3] - z
            dxy = math.hypot(x - prev[1], y - prev[2])
            if dz > 1e-9 and z < 0:          # descending into material
                assert dxy > 0, "vertical plunge into material: %s" % line
                angle = math.degrees(math.atan2(dz, dxy))
                assert angle <= CUT["ramp_angle_deg"] + 0.05, \
                    "%.2f deg ramp > %.1f: %s" % (angle, CUT["ramp_angle_deg"], line)
        prev = (g, x, y, z)


def test_reaches_depth_in_the_set_number_of_passes_and_no_deeper():
    text, info = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)), **CUT)
    zs = [z for g, x, y, z, _ in moves(text) if g == 1 and z is not None]
    assert min(zs) == pytest.approx(-0.080, abs=1e-5)
    levels = sorted({round(z, 4) for z in zs if z < 0}, reverse=True)
    assert [-0.0267, -0.0533, -0.08] == [l for l in levels if l in (-0.0267, -0.0533, -0.08)]
    assert info["loops"][0]["passes"] == 3


def test_every_point_of_the_loop_is_cut_at_final_depth():
    """The last ramp leaves a wedge; it is levelled at full depth."""
    pts = rect(0.5, 0.5, 4.0, 3.0)
    text, _ = outline.ramp_program(program(pts), **CUT)
    final = [(x, y) for g, x, y, z, _ in moves(text)
             if g == 1 and z is not None and abs(z - -0.08) < 1e-6]
    # sample the perimeter: every sample lies on a segment cut at final depth
    segs = [(a, b) for a, b in zip(final, final[1:]) if a != b]

    def on_some_seg(p):
        for (ax, ay), (bx, by) in segs:
            L = math.hypot(bx - ax, by - ay)
            t = ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / L ** 2
            if -1e-6 <= t <= 1 + 1e-6:
                cx, cy = ax + t * (bx - ax), ay + t * (by - ay)
                if math.hypot(p[0] - cx, p[1] - cy) < 1e-4:
                    return True
        return False

    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        for i in range(21):
            t = i / 20
            p = (ax + t * (bx - ax), ay + t * (by - ay))
            assert on_some_seg(p), "not cut at final depth: %s" % (p,)


def test_ramp_is_steeper_than_the_old_one_inch_ramp():
    """Scott 2026-12-08: the fishtail is aggressive; the 1 in ramps
    (about 1 deg) were too shallow. The ramp length follows the angle."""
    _, info = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)), **CUT)
    L = info["loops"][0]["ramp_length"]
    assert L == pytest.approx(0.08 / 3 / math.tan(math.radians(5.0)), rel=1e-3)
    assert L < 0.5


def test_outside_profile_is_made_counterclockwise():
    """CCW round the part = part on the left = climb with M3."""
    text, info = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0, ccw=False)), **CUT)
    pts = [(x, y) for g, x, y, z, _ in moves(text) if g == 1 and z is not None and z < 0]
    area = sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:]))
    assert area > 0
    assert info["loops"][0]["reversed"] is True


def test_inner_cutout_is_made_clockwise():
    """Inside a cutout the part is outside the loop: climb is CW."""
    outer = rect(0.5, 0.5, 4.0, 3.0)
    inner = rect(1.5, 1.5, 2.5, 2.0, ccw=True)
    _, info = outline.ramp_program(program(outer, inner), **CUT)
    assert [l["direction"] for l in info["loops"]] == ["ccw", "cw"]


def test_tool_block_and_footer_are_kept():
    src = program(rect(0.5, 0.5, 4.0, 3.0))
    text, _ = outline.ramp_program(src, **CUT)
    head = text.split("( rapid move to begin. )")[0]
    assert "G37 H615" in head and "G43 H615" in head
    assert head.index("G37 H615") < head.index("G43 H615")
    assert text.rstrip().endswith("M2 ( Program end. )")
    assert "plunge" not in text.lower().replace("never plunged", "")


def test_ramp_longer_than_the_loop_is_refused():
    tiny = rect(1.0, 1.0, 1.05, 1.05)
    with pytest.raises(outline.OutlineError):
        outline.ramp_program(program(tiny), depth=-0.08, passes=1,
                             ramp_angle_deg=1.0, ramp_feed=10, cut_feed=15)


def test_arcs_are_refused():
    src = program(rect(0.5, 0.5, 4.0, 3.0)).replace(
        "G01 X4.00000 Y0.50000", "G02 X4.00000 Y0.50000 I0 J1")
    with pytest.raises(outline.OutlineError):
        outline.ramp_program(src, **CUT)


# ---------------------------------------------------------------- end to end

def test_regen_emits_a_ramped_compensated_outline(tmp_path):
    job = Job.create(str(tmp_path / "e2e"), name="e2e")
    job.params["basename"] = "geoaux"
    job.set_input("gerber_back", os.path.join(FIX, "sln-geo-aux-heat-B_Cu.gbr"))
    job.set_input("drill", os.path.join(FIX, "sln-geo-aux-heat.drl"))
    job.set_input("edge_cuts", os.path.join(FIX, "sln-geo-aux-heat-Edge_Cuts.gbr"))
    job.set_input("kicad_pcb", os.path.join(FIX, "sln-geo-aux-heat.kicad_pcb"))
    job.update_params("cam", {"x_offset": -4.3372, "y_offset": 3.2478,
                              "zero_start": 0, "outline_enabled": True,
                              "outline_tool_diameter": 0.0945})
    job.update_params("tools", {"outline_t_number": 615})
    job.update_params("blank", {"x0": 0.39, "y0": 0.44,
                                "width": 3.98, "height": 2.80})
    job.set_probe_map(os.path.join(FIX, "proberesults_test_A_2.ngc"))
    pipeline.regenerate(job, log=lambda *a: None)

    raw = open(job.artifact_path("outline")).read()
    assert "ramped" in raw and "plunge." not in raw
    comp = open(job.artifact_path("outline_comp")).read()
    assert "Height-compensated by applymap.py" in comp
    report = verify.run(job, deep=False)
    tool = next(c for c in report["checks"] if c["id"] == 4)
    assert tool["status"] == "PASS", tool


# Laps after the first run faster (Scott, 2026-12-14): the first lap cuts the
# copper through, then only FR4 is left, and doubling the feed by hand at
# that point worked on a real board.

def _feeds_by_depth(text):
    """{z level: set of feeds} for flat G01 moves (no Z change), modal F."""
    out, f, z = {}, None, None
    for line in text.splitlines():
        m = MOVE.match(line.strip())
        if not m:
            continue
        w = dict((k, float(v)) for k, v in WORD.findall(m.group(2)))
        f = w.get("F", f)
        nz = w.get("Z", z)
        if int(m.group(1)) == 1 and nz is not None and nz == z and nz < 0:
            out.setdefault(round(nz, 4), set()).add(f)
        z = nz
    return out


def test_first_lap_at_cut_feed_later_laps_faster():
    text, info = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)),
                                      later_feed=30.0, **CUT)
    by = _feeds_by_depth(text)
    assert by[-0.0267] == {15.0}
    assert by[-0.0533] == {30.0}
    assert by[-0.08] == {30.0}          # incl. the levelling run
    assert "later laps at F30" in info["summary"]


def test_ramps_stay_at_ramp_feed_when_later_laps_are_faster():
    text, _ = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)),
                                   later_feed=30.0, **CUT)
    f, z = None, None
    for line in text.splitlines():
        m = MOVE.match(line.strip())
        if not m:
            continue
        w = dict((k, float(v)) for k, v in WORD.findall(m.group(2)))
        f = w.get("F", f)
        nz = w.get("Z", z)
        if int(m.group(1)) == 1 and z is not None and nz is not None and nz < z - 1e-9 and nz < 0:
            assert f == CUT["ramp_feed"], line
        z = nz


def test_later_feed_defaults_to_cut_feed():
    text, info = outline.ramp_program(program(rect(0.5, 0.5, 4.0, 3.0)), **CUT)
    assert all(fs == {15.0} for fs in _feeds_by_depth(text).values())
    assert "laps at F15" in info["summary"]
