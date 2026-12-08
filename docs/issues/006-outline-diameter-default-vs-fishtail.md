# 006: Outline cutter diameter defaults to 0.125 when the profile tool is the 0.0945 fishtail

**Found by:** setting up desklrd (the LRD copy of deskv1), 2026-12-08.

## What

`manifest.py` defaults `cam.outline_tool_diameter` to **0.125** and
`tools.outline_t_number` to 610 (the 1/8" end mill). In this shop the profile
cutter is **T615, the PreciseBits RCC08-0945-039F 0.0945" fishtail** (Scott,
2026-12-08). A new job gets the wrong diameter unless someone sets it.

## How the earlier jobs actually cut the outline

Neither ran pcbmill's own outline program (`*_outline_comp.ngc`): pcb2gcode
plunges and does one full-depth lap. A Claude session generated a ramped
3-pass profile next to each job:

| Job | Date | Profile program | Diameter in job.json |
|---|---|---|---|
| deskv1 | 2026-08-13 | `manual/deskv1_profile.ngc`: a rectangle written directly, 3 ramped passes, not height-compensated | **0.125 (wrong, unused)** |
| eyes-carrier-v2 | 2026-09-26 | `manual/make_ramped_outline.py` → `out/*_outline_ramp.ngc`: the pcb2gcode path, 3 ramped passes, height-compensated from the probe map | 0.0945 |

A first version of this note called the deskv1 profile "hand-written". That
was wrong. It was generated in a session, not typed by Scott.

eyes-carrier-v2's script labelled T615 "1/8 in flat end mill" in its header
and in the operator MSG line, so the tool-change prompt named the wrong cutter.

## Done

- desklrd: `pcbmill set cam.outline_tool_diameter 0.0945`. T615 stays out of
  `~/.pcbmill/tools.json`: nothing reads the outline diameter from there, and a
  second copy would drift.
- **The ramp is a pcbmill step now (2026-12-08, Scott: "that was a mistake
  and I had to tell you to add the ramp after the fact").** `pcbmill/outline.py`
  runs inside regen between post.py and applymap, so `*_outline_comp.ngc` is
  the ramped, compensated program and no per-job script is needed. Settings:
  `cam.outline_passes` 3, `cam.outline_ramp_angle` 5°, `cam.outline_ramp_feed`
  10 ipm. Scott said the old ramps were too shallow and the fishtail is an
  aggressive cutter: the fixed 1 in ramps were about 1° (eyes-carrier 0.0167
  per 1 in, deskv1 about 0.021). 5° puts the ramp at 0.305 in for 0.0267 per
  pass. Tests: `tests/test_outline_ramp.py`. The desklrd copy of the
  eyes-carrier script was deleted unused.

## Still open

- Whether the defaults should be 0.0945 / 615 (left at 0.125 / 610).
- 5° confirmed by Scott 2026-12-08 ("Keep 5°"), not yet cut. The first board at it is desklrd.
