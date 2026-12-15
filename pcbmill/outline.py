"""Ramped, multi-pass profile cut (2026-12-08).

pcb2gcode's outline goes straight down to full depth (F5) and goes round once.
Every board that was profiled needed a ramped program written beside the job
afterwards: deskv1 (2026-08-13, manual/deskv1_profile.ngc) and eyes-carrier-v2
(2026-09-26, manual/make_ramped_outline.py), and Scott had to ask for the ramp.
regen now rewrites the post-processed outline into:

  - `passes` laps, each `depth / passes` deeper than the last;
  - each lap entered on a ramp at `ramp_angle_deg` along the path, never
    straight down into material (the fishtail is aggressive, so steeper than
    the old fixed 1 in ramps, which were about 1 degree);
  - a final levelling run over the ramp section at full depth, because the
    last ramp leaves a wedge there;
  - climb milling with M3: an outside profile runs CCW (part on the left),
    an inner cutout CW;
  - the laps after the first run at `later_feed` (2026-12-14): the first lap
    cuts through the copper, after which only FR4 is left, and Scott doubled
    the feed by hand from there on a real board with no trouble. Ramps stay at
    `ramp_feed` (each one enters new material).

Z here is relative to the copper surface, exactly like pcb2gcode's output.
Height compensation stays applymap's job (outline -> outline_comp), so the
clamp count and the rest of verify apply unchanged.
"""

import math
import re

_MOVE = re.compile(r"^\s*G0*([0123])(?![0-9])([^(]*)")
_WORD = re.compile(r"([XYZFIJR])\s*(-?\d*\.?\d+)")


class OutlineError(ValueError):
    pass


def _words(line):
    m = _MOVE.match(line)
    if not m:
        return None, {}
    return int(m.group(1)), dict((k, float(v)) for k, v in _WORD.findall(m.group(2)))


def _sections(lines):
    """[(plunge_idx, last_idx, pts)] for each cutting section.

    A section starts at a G01 that moves Z below zero with no XY (the
    plunge), and runs over its G01 XY moves until the next G00 or Z move."""
    out = []
    i, n = 0, len(lines)
    pos = (None, None)
    while i < n:
        g, w = _words(lines[i])
        if g in (2, 3):
            raise OutlineError("line %d: arc (G%d) in the outline - pcbmill only "
                               "ramps straight segments: %s" % (i + 1, g, lines[i].strip()))
        if g is not None:
            pos = (w.get("X", pos[0]), w.get("Y", pos[1]))
        if g == 1 and "Z" in w and w["Z"] < 0 and "X" not in w and "Y" not in w:
            if None in pos:
                raise OutlineError("line %d: cut starts with no XY position" % (i + 1))
            start, pts, last = i, [pos], i
            j = i + 1
            while j < n:
                g2, w2 = _words(lines[j])
                if g2 in (2, 3):
                    raise OutlineError("line %d: arc (G%d) in the outline - pcbmill "
                                       "only ramps straight segments: %s"
                                       % (j + 1, g2, lines[j].strip()))
                if g2 == 0 or (g2 == 1 and "Z" in w2):
                    break
                if g2 == 1 and ("X" in w2 or "Y" in w2):
                    p = (w2.get("X", pts[-1][0]), w2.get("Y", pts[-1][1]))
                    if p != pts[-1]:
                        pts.append(p)
                    last = j
                j += 1
            out.append((start, last, pts))
            pos = pts[-1]
            i = j
            continue
        i += 1
    return out


def _area(pts):
    return sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:])) / 2


def _bbox(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _inside(a, b):
    """bbox a strictly inside bbox b."""
    return a[0] > b[0] and a[1] > b[1] and a[2] < b[2] and a[3] < b[3]


def _seg(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def ramp_program(text, depth, passes, ramp_angle_deg, ramp_feed, cut_feed,
                 later_feed=None):
    """Rewrite a post-processed pcb2gcode outline program. Returns
    (new_text, info) where info["loops"] describes each loop."""
    if depth >= 0:
        raise OutlineError("outline depth %.4f is not below the surface" % depth)
    if int(passes) != passes or passes < 1:
        raise OutlineError("outline passes must be a whole number >= 1, got %r" % passes)
    if not 0 < ramp_angle_deg <= 45:
        raise OutlineError("ramp angle %.2f deg outside (0, 45]" % ramp_angle_deg)
    passes = int(passes)
    if later_feed is None:
        later_feed = cut_feed
    if later_feed <= 0:
        raise OutlineError("later-pass feed %r must be positive" % later_feed)

    lines = text.splitlines()
    sections = _sections(lines)
    if not sections:
        raise OutlineError("no cutting section found in the outline program")

    closed = []
    for _, _, pts in sections:
        pts = list(pts)
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        closed.append(pts)
    boxes = [_bbox(p) for p in closed]

    step = -depth / passes
    ramp_len = step / math.tan(math.radians(ramp_angle_deg))
    loops, blocks = [], []
    for k, pts in enumerate(closed):
        inner = any(_inside(boxes[k], boxes[o]) for o in range(len(closed)) if o != k)
        want_ccw = not inner
        reversed_ = (_area(pts) > 0) != want_ccw
        if reversed_:
            pts = pts[::-1]
        lap = sum(_seg(a, b) for a, b in zip(pts, pts[1:]))
        if ramp_len >= lap:
            raise OutlineError(
                "loop %d: the ramp (%.3f in at %.1f deg for %.4f per pass) is "
                "longer than the loop (%.3f in) - raise outline_ramp_angle or "
                "outline_passes" % (k + 1, ramp_len, ramp_angle_deg, step, lap))
        blocks.append(_loop_block(pts, passes, step, ramp_len, ramp_angle_deg,
                                  ramp_feed, cut_feed, later_feed,
                                  "outside CCW" if want_ccw
                                  else "inner cutout CW"))
        loops.append({"points": len(pts), "lap_length": lap, "passes": passes,
                      "ramp_length": ramp_len, "reversed": reversed_,
                      "direction": "ccw" if want_ccw else "cw"})

    out = list(lines)
    for (start, last, _), block in reversed(list(zip(sections, blocks))):
        out[start:last + 1] = block
    laps = ("laps at F%g" % cut_feed if passes == 1 or later_feed == cut_feed
            else "lap 1 at F%g, later laps at F%g" % (cut_feed, later_feed))
    summary = ("(outline ramped by pcbmill: %d pass%s to Z%.4f, %.4f per pass, "
               "ramp %.1f deg over %.3f in at F%g, %s, climb with M3)"
               % (passes, "" if passes == 1 else "es", depth, step,
                  ramp_angle_deg, ramp_len, ramp_feed, laps))
    out.insert(0, summary)
    return "\n".join(out) + "\n", {"loops": loops, "summary": summary}


def _loop_block(pts, passes, step, ramp_len, angle, ramp_feed, cut_feed,
                later_feed, label):
    b = ["(%s: %d point loop; ramped entry, never straight down into material)"
         % (label, len(pts)),
         "G01 Z0.00000 F%.5f (down to the copper surface over the start)" % ramp_feed]
    feed = [ramp_feed]

    def move(p, z, f):
        if f != feed[0]:
            b.append("G01 X%.5f Y%.5f Z%.5f F%.5f" % (p[0], p[1], z, f))
            feed[0] = f
        else:
            b.append("G01 X%.5f Y%.5f Z%.5f" % (p[0], p[1], z))

    prev = 0.0
    for n in range(1, passes + 1):
        z = -step * n
        lap_feed = cut_feed if n == 1 else later_feed
        b.append("(pass %d of %d: ramp %.1f deg from Z%.4f to Z%.4f over %.3f in, "
                 "then the rest of the lap at F%g)"
                 % (n, passes, angle, prev, z, ramp_len, lap_feed))
        run = 0.0
        for a, c in zip(pts, pts[1:]):
            L = _seg(a, c)
            if run < ramp_len:
                if run + L > ramp_len:
                    f = (ramp_len - run) / L
                    mid = (a[0] + f * (c[0] - a[0]), a[1] + f * (c[1] - a[1]))
                    move(mid, z, ramp_feed)
                    move(c, z, lap_feed)
                else:
                    move(c, prev + (z - prev) * (run + L) / ramp_len, ramp_feed)
            else:
                move(c, z, lap_feed)
            run += L
        prev = z
    b.append("(level the last ramp at full depth)")
    run = 0.0
    for a, c in zip(pts, pts[1:]):
        L = _seg(a, c)
        if run + L >= ramp_len:              # stop where the ramp ended
            f = (ramp_len - run) / L
            move((a[0] + f * (c[0] - a[0]), a[1] + f * (c[1] - a[1])), prev, lap_feed)
            break
        move(c, prev, lap_feed)
        run += L
    return b
