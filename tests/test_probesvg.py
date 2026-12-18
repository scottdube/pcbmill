"""probe/probe-map.svg (probesvg.py, 2026-12-18).

The picture exists to show two things the QA numbers cannot: whether the
board (its real Edge.Cuts, not an assumed shape) sits on the probed area,
and which toolpath points fall off the map, where applymap clamps.
"""

import math
import os
import re

from pcbmill import probesvg
from pcbmill.kicadpcb import Board, _arc3
from pcbmill.manifest import Job
from pcbmill.probegen import ProbeMap

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
MAP = os.path.join(FIX, "proberesults_test_A_2.ngc")

PCB = """(kicad_pcb
  (gr_line (start 0 0) (end 10 0) (layer "Edge.Cuts"))
  (gr_line (start 0 0) (end 0 5) (layer "F.SilkS"))
  (gr_circle (center 50 50) (end 56 50) (layer "Edge.Cuts"))
  (gr_arc (start 10 0) (mid 17.0711 2.9289) (end 20 10) (layer "Edge.Cuts"))
  (gr_rect (start 0 20) (end 4 22) (layer "Edge.Cuts"))
)
"""


def test_edge_cuts_reads_every_edge_shape_and_only_edges(tmp_path):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(PCB)
    polys = Board(str(p)).edge_cuts()
    assert len(polys) == 4                       # silkscreen line left out
    circle = max(polys, key=len)
    assert all(abs(math.hypot(x - 50, y - 50) - 6) < 1e-9 for x, y in circle)
    rect = [q for q in polys if len(q) == 5][0]
    assert rect[0] == rect[-1] == (0.0, 20.0)


def test_three_point_arc_passes_through_its_mid():
    pts = _arc3((1, 0), (0, 1), (-1, 0), 0.05)
    assert pts[0] == (1, 0) or math.isclose(pts[0][0], 1)
    assert math.isclose(pts[-1][0], -1, abs_tol=1e-9)
    assert all(y >= -1e-9 for _, y in pts)       # the upper half, via mid


def test_outside_points_finds_cuts_off_the_map(tmp_path):
    g = tmp_path / "x.ngc"
    g.write_text("G20 G90\nG0 X0.5 Y0.5\nG1 Z-0.002 F5\nG1 X1.5 Y0.5 F9\n")
    out = probesvg.outside_points([("isolation", str(g))], (0.0, 0.0, 1.0, 1.0))
    xs = [x for x, _ in out["isolation"]]
    assert xs and min(xs) > 1.0 and max(xs) <= 1.5 + 1e-9
    assert probesvg.outside_points([("isolation", str(g))],
                                   (0.0, 0.0, 2.0, 1.0)) == {}


def test_render_draws_field_outline_dots_bar_and_footer():
    pm = ProbeMap(MAP)
    x0, y0, x1, y1 = pm.extents
    square = [[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]]
    svg = probesvg.render(pm, x1 + 0.2, y1 + 0.2, outline=square,
                          outside={"isolation": [(x1 + 0.1, y0)],
                                   "outline": [(x1 + 0.1, y1)]},
                          title="t")
    assert svg.startswith("<svg") and svg.rstrip().endswith("</svg>")
    assert svg.count('stroke="#fff" stroke-width="2"') == 1      # the outline
    red = svg.index('r="2.4" fill="#e00000"')
    orange = svg.index('fill="%s"/>' % probesvg.EDGE_OP_COLOUR)
    assert orange < red                    # red cutting points drawn on top
    assert "1 cutting points outside the map (isolation 1)" in svg
    assert "outline 1 outside (edge op, allowed)" in svg
    assert "high %+.1f" % (pm.zmax * 1000) in svg
    assert re.search(r"span [\d.]+ thou", svg) and "plane residual" in svg


def test_import_writes_the_picture_even_with_no_board_file(tmp_path):
    job = Job.create(str(tmp_path / "j"))
    job.set_probe_map(MAP)
    out, n = probesvg.write_for_job(job)
    svg = open(out).read()
    assert out.endswith("probe/probe-map.svg") and n == 0
    assert "NO board outline" in svg
    assert "no toolpaths generated yet" in svg
