"""Probe map picture (probe/probe-map.svg), written by probe-import.

Scott, 2026-12-18: "can you generate a visual map? that would be a nice ck
for the user". The QA numbers say whether the map is smooth; the picture
says whether it is IN THE RIGHT PLACE: the board outline from the job's
own Edge.Cuts over the probed field, the blank around it, and in red every
toolpath point that falls outside the map, where applymap clamps (verify
check 6). A board edge or a cut running off the coloured area is the thing
to catch before cycle start.

Colour: viridis, yellow = high = nearer the cutter. Field = bilinear
interpolation of the grid, drawn only inside the probed extents (no
extrapolation: grey = not probed).
"""

import bisect
import html
import math
import os

from .gcodeio import GCodeAnalysis
from .probegen import ProbeMap

MM_PER_IN = 25.4
VIRIDIS = [(68, 1, 84), (72, 40, 120), (62, 74, 137), (49, 104, 142),
           (38, 130, 142), (31, 158, 137), (53, 183, 121), (109, 205, 89),
           (180, 222, 44), (253, 231, 37)]
LEVELS = 48                      # colour quantisation: lets runs merge
SAMPLE_IN = 0.025                # = applymap's max segment
EDGE_OPS = ("outline",)
EDGE_OP_COLOUR = "#ff8c00"


def colour(t):
    t = min(1.0, max(0.0, t)) * (len(VIRIDIS) - 1)
    i = min(int(t), len(VIRIDIS) - 2)
    f = t - i
    a, b = VIRIDIS[i], VIRIDIS[i + 1]
    return "#%02x%02x%02x" % tuple(round(a[k] + (b[k] - a[k]) * f)
                                   for k in range(3))


def bilinear(pmap, x, y):
    xs, ys, g = pmap.xs, pmap.ys, pmap.grid
    if len(xs) < 2 or len(ys) < 2:
        return pmap.zmean
    i = max(0, min(len(xs) - 2, bisect.bisect_right(xs, x) - 1))
    j = max(0, min(len(ys) - 2, bisect.bisect_right(ys, y) - 1))
    u = (x - xs[i]) / (xs[i + 1] - xs[i])
    v = (y - ys[j]) / (ys[j + 1] - ys[j])
    corners = [(g.get((i, j)), (1 - u) * (1 - v)), (g.get((i + 1, j)), u * (1 - v)),
               (g.get((i, j + 1)), (1 - u) * v), (g.get((i + 1, j + 1)), u * v)]
    have = [(z, w) for z, w in corners if z is not None]
    if not have:
        return None
    wsum = sum(w for _, w in have)
    if wsum < 1e-12:
        return sum(z for z, _ in have) / len(have)
    return sum(z * w for z, w in have) / wsum


# ------------------------------------------------------------- job inputs

def outline_g54(job):
    """Edge.Cuts polylines in G54 inches, or None (no .kicad_pcb / frame).

    Same transform as `pcbmill regions` / `clear`: the back side is
    mirrored, x = -x_offset - x_mm/25.4, y = y_offset - y_mm/25.4.
    """
    from .kicadpcb import Board
    pcb = job.input_path("kicad_pcb")
    cam = job.params["cam"]
    if not pcb or not os.path.exists(pcb) or cam.get("x_offset") is None:
        return None
    mx, my = -cam["x_offset"], cam["y_offset"]
    return [[(mx - x / MM_PER_IN, my - y / MM_PER_IN) for x, y in poly]
            for poly in Board(pcb).edge_cuts()]


def toolpath_programs(job):
    """Uncompensated cutting programs: what applymap will be asked about."""
    out = []
    for art, label in (("back", "isolation"), ("drillfile", "drill"),
                       ("outline", "outline")):
        if art == "outline" and not job.params["cam"].get("outline_enabled"):
            continue
        p = job.artifact_path(art)
        if os.path.exists(p):
            out.append((label, p))
    outdir = job.path("out")
    if os.path.isdir(outdir):
        for name in sorted(os.listdir(outdir)):
            if name.endswith(".ngc") and "clear" in name and not name.endswith("_comp.ngc"):
                out.append(("clear", os.path.join(outdir, name)))
    return out


def outside_points(programs, extents, step=SAMPLE_IN, tol=1e-6):
    """{label: [(x, y), ...]} feed-move points outside the map extents,
    sampled every `step` along each G1 move (as applymap splits them),
    de-duplicated to a 0.01 in grid."""
    x0, y0, x1, y1 = extents
    res = {}
    for label, path in programs:
        seen = set()
        pts = []
        for (ax, ay, _), (bx, by, _) in GCodeAnalysis(path).cut_segments:
            if ax is None or bx is None:
                continue
            n = max(1, int(math.hypot(bx - ax, by - ay) / step))
            for k in range(n + 1):
                x = ax + (bx - ax) * k / n
                y = ay + (by - ay) * k / n
                if x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol:
                    continue
                key = (round(x, 2), round(y, 2))
                if key not in seen:
                    seen.add(key)
                    pts.append((x, y))
        if pts:
            res[label] = res.get(label, []) + pts
    return res


# ------------------------------------------------------------------ render

def render(pmap, blank_w, blank_h, outline=None, outside=None, qa=None,
           title="Probe map", subtitle=""):
    """SVG text. pmap: ProbeMap; outline: [[(x, y)...]] G54 in; outside:
    {label: [(x, y)]}; qa: ProbeMap.qa() dict."""
    qa = qa or pmap.qa()
    outside = outside or {}
    S = min(900.0 / blank_w, 520.0 / blank_h)          # px per inch
    M, TOP = 56, 70
    BAR = 110
    W = int(blank_w * S + 2 * M + BAR)
    H = int(blank_h * S + TOP + 132 + 16 * len((qa or {}).get("flags") or []))
    X = lambda x: M + x * S
    Y = lambda y: TOP + (blank_h - y) * S
    zmin, zmax = pmap.zmin, pmap.zmax
    zr = (zmax - zmin) or 1e-9
    o = ['<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
         'viewBox="0 0 %d %d" font-family="Helvetica,Arial,sans-serif" '
         'font-size="13">' % (W, H, W, H),
         '<rect width="%d" height="%d" fill="white"/>' % (W, H),
         '<text x="%d" y="26" font-size="17" font-weight="bold">%s</text>'
         % (M, html.escape(title)),
         '<text x="%d" y="46" fill="#555">%s</text>' % (M, html.escape(subtitle)),
         '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="#e6e6e6" '
         'stroke="#777"/>' % (X(0), Y(blank_h), blank_w * S, blank_h * S)]

    # field: quantised colour, horizontal runs merged
    ex0, ey0, ex1, ey1 = pmap.extents
    cell = max((ex1 - ex0), (ey1 - ey0)) / 160.0 or 0.02
    nx = max(1, int(math.ceil((ex1 - ex0) / cell)))
    ny = max(1, int(math.ceil((ey1 - ey0) / cell)))
    cw, ch = (ex1 - ex0) / nx, (ey1 - ey0) / ny
    o.append('<g shape-rendering="crispEdges">')
    for j in range(ny):
        y = ey0 + (j + 0.5) * ch
        run_start, run_col = 0, None
        for i in range(nx + 1):
            c = None
            if i < nx:
                z = bilinear(pmap, ex0 + (i + 0.5) * cw, y)
                c = None if z is None else colour(
                    round((z - zmin) / zr * (LEVELS - 1)) / (LEVELS - 1))
            if c != run_col:
                if run_col is not None:
                    o.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" '
                             'fill="%s"/>' % (X(ex0 + run_start * cw),
                                              Y(ey0 + (j + 1) * ch),
                                              (i - run_start) * cw * S + 0.5,
                                              ch * S + 0.5, run_col))
                run_start, run_col = i, c
    o.append('</g>')

    # board outline (halo for contrast on yellow)
    for poly in outline or []:
        d = "M" + " L".join("%.1f %.1f" % (X(x), Y(y)) for x, y in poly)
        o.append('<path d="%s" fill="none" stroke="#000" stroke-opacity=".55" '
                 'stroke-width="4.5"/>' % d)
        o.append('<path d="%s" fill="none" stroke="#fff" stroke-width="2"/>' % d)

    # probe points
    for x, y, _ in pmap.points:
        o.append('<circle cx="%.1f" cy="%.1f" r="1.7" fill="#000" '
                 'fill-opacity=".5"/>' % (X(x), Y(y)))

    # toolpath outside the map
    # red = a cut whose depth comes from a clamped (edge) height; orange =
    # the profile, which runs round outside the board by design (check 6
    # allows clamping on edge ops)
    n_out = sum(len(v) for v in outside.values())
    # edge ops first so the red cutting points are drawn on top of them
    for label, pts in sorted(outside.items(), key=lambda kv: kv[0] not in EDGE_OPS):
        fill = EDGE_OP_COLOUR if label in EDGE_OPS else "#e00000"
        for x, y in pts:
            o.append('<circle cx="%.1f" cy="%.1f" r="2.4" fill="%s"/>'
                     % (X(x), Y(y), fill))

    # min / max
    for z0, lab in ((zmax, "high"), (zmin, "low")):
        x, y, _ = next(p for p in pmap.points if p[2] == z0)
        right = x > blank_w / 2
        o.append('<circle cx="%.1f" cy="%.1f" r="7" fill="none" stroke="#e00000" '
                 'stroke-width="2.2"/>' % (X(x), Y(y)))
        o.append('<text x="%.1f" y="%.1f" text-anchor="%s" fill="#c00000" '
                 'font-weight="bold" stroke="white" stroke-width="3" '
                 'paint-order="stroke">%s %+.1f</text>'
                 % (X(x) + (-11 if right else 11),
                    Y(y) + (16 if y > blank_h * 0.8 else -10),
                    "end" if right else "start", lab, z0 * 1000))

    o.append('<text x="%.1f" y="%.1f" fill="#555" font-size="11">G54 X0 Y0 = '
             'blank lower-left · blank %.3f × %.3f in</text>'
             % (X(0), Y(0) + 16, blank_w, blank_h))

    # colour bar
    lx, ly, lh = X(blank_w) + 26, Y(blank_h), blank_h * S
    for k in range(64):
        t = k / 63.0
        o.append('<rect x="%.1f" y="%.1f" width="20" height="%.1f" fill="%s"/>'
                 % (lx, ly + t * lh, lh / 63 + 0.6, colour(1 - t)))
    o.append('<text x="%.1f" y="%.1f">%+.1f</text>' % (lx + 26, ly + 10, zmax * 1000))
    o.append('<text x="%.1f" y="%.1f">%+.1f</text>' % (lx + 26, ly + lh, zmin * 1000))
    o.append('<text x="%.1f" y="%.1f">thou</text>' % (lx + 26, ly + lh / 2))
    o.append('<text x="%.1f" y="%.1f" font-size="11" fill="#555">Z vs G54 Z0</text>'
             % (lx - 4, ly - 8))

    # footer
    z, pl, rg = qa["z"], qa["plane"], qa["roughness"]
    fy = Y(0) + 40
    o.append('<text x="%d" y="%.1f" fill="#222">%d points (%d × %d) · span %.1f '
             'thou · mean %+.1f thou · min %+.1f · max %+.1f thou</text>'
             % (M, fy, qa["points"], qa["grid"][0], qa["grid"][1],
                z["span"] * 1000, z["mean"] * 1000, z["min"] * 1000,
                z["max"] * 1000))
    o.append('<text x="%d" y="%.1f" fill="#222">plane tilt X %+.2f, Y %+.2f '
             'thou/in · plane residual %.2f thou rms · roughness %.2f thou '
             'rms</text>' % (M, fy + 18, pl["tilt_x_in_per_in"] * 1000,
                             pl["tilt_y_in_per_in"] * 1000,
                             pl["residual_rms"] * 1000, rg["rms"] * 1000))
    legend = ("yellow = high = nearer the cutter · white line = board edge "
              "(Edge.Cuts)" if outline else
              "yellow = high = nearer the cutter · NO board outline "
              "(no .kicad_pcb input or frame not set)")
    o.append('<text x="%d" y="%.1f" fill="#555">%s</text>' % (M, fy + 36, legend))
    if n_out:
        cut = {k: v for k, v in outside.items() if k not in EDGE_OPS}
        edge = {k: v for k, v in outside.items() if k in EDGE_OPS}
        line = []
        if cut:
            line.append('<tspan fill="#c00000" font-weight="bold">● %d cutting '
                        'points outside the map (%s): their depth comes from the '
                        'map edge</tspan>' % (sum(len(v) for v in cut.values()),
                                              ", ".join("%s %d" % (k, len(v))
                                                        for k, v in cut.items())))
        if edge:
            line.append('<tspan fill="%s" font-weight="bold">● %s %d outside '
                        '(edge op, allowed)</tspan>'
                        % (EDGE_OP_COLOUR, ", ".join(edge), sum(len(v) for v in edge.values())))
        o.append('<text x="%d" y="%.1f">%s</text>' % (M, fy + 54, "  ".join(line)))
    else:
        o.append('<text x="%d" y="%.1f" fill="#1a7f37">every cutting toolpath '
                 'point is inside the map</text>' % (M, fy + 54))
    for k, f in enumerate(qa.get("flags") or []):
        o.append('<text x="%d" y="%.1f" fill="#c00000">⚠ %s</text>'
                 % (M, fy + 72 + 16 * k, html.escape(f)))
    o.append('</svg>')
    return "\n".join(o)


def write_for_job(job, out_rel="probe/probe-map.svg"):
    """Render the job's imported map to probe/probe-map.svg. Returns
    (path, outside_count)."""
    pm = job.probe_map_path
    if not pm or not os.path.exists(pm):
        raise ValueError("no probe map imported")
    pmap = ProbeMap(pm)
    blank = job.params["blank"]
    progs = toolpath_programs(job)
    outside = outside_points(progs, pmap.extents)
    rec = job.data.get("probe_map") or {}
    sub = "%s · imported %s" % (os.path.basename(pm),
                                (rec.get("imported") or "?").replace("T", " "))
    if not progs:
        sub += " · no toolpaths generated yet: outside-map check not run"
    svg = render(pmap, blank["width"], blank["height"],
                 outline=outline_g54(job), outside=outside,
                 qa=rec.get("qa") or pmap.qa(),
                 title="%s probe map" % job.data["name"], subtitle=sub)
    out = job.path(out_rel)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as fh:
        fh.write(svg)
    return out, sum(len(v) for v in outside.values())
