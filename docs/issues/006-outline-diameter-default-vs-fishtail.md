# 006: Outline cutter diameter defaults to 0.125 when the profile tool is the 0.0945 fishtail

**Found by:** setting up desklrd (the LRD copy of deskv1), 2026-12-08.

## What

`manifest.py` defaults `cam.outline_tool_diameter` to **0.125** and
`tools.outline_t_number` to 610 (the 1/8" end mill). In this shop the profile
cutter is **T615, the PreciseBits RCC08-0945-039F 0.0945" fishtail** (Scott,
2026-12-08). The deskv1 job had `outline_t_number` 615 but left the diameter at
the 0.125 default, so its generated outline was offset by the wrong radius
(0.0625 vs 0.04725, i.e. the board would come out 0.031" small in each axis).

It never cut a board, because deskv1's profile was **hand-written**
(`~/PCBMill/deskv1/manual/deskv1_profile.ngc`: tool radius 0.04725, three
ramped depth passes to Z -0.030, F16.5, not height-compensated). pcbmill's
generated outline has therefore **never run on this board**.

## Done

desklrd: `pcbmill set cam.outline_tool_diameter 0.0945`. T615 is still not in
`~/.pcbmill/tools.json`. It wasn't added there because nothing reads the
outline diameter from the library, and a second place to keep it would drift.

## Still open

- The generated outline is a **single full-depth pass** (`cut-infeed` =
  |`zcut_outline`| = 0.080) at F15, unlike the hand profile's three passes.
  Before running it, look at it against the hand profile, or cut desklrd
  with a hand profile again.
- Whether the defaults should become 0.0945 / 615. Not changed: other jobs
  may rely on them.
