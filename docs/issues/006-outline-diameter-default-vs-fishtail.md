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

## Done (desklrd)

- `pcbmill set cam.outline_tool_diameter 0.0945`. T615 stays out of
  `~/.pcbmill/tools.json`: nothing reads the outline diameter from there, and a
  second copy would drift.
- `manual/make_ramped_outline.py` copied from eyes-carrier-v2. Depth now comes
  from `cam.zcut_outline` (-0.080 below local copper; 0.018 into the MDF on
  0.062 stock, same as eyes-carrier's 0.0185) and thickness from
  `blank.thickness_in`. The cutter label now says fishtail, without nested
  parentheses (a `(` inside a G-code comment ends it early).

## Still open

- Make the ramped, height-compensated profile a pcbmill step, so each job
  stops needing its own script.
- Decide whether the defaults should be 0.0945 / 615.
