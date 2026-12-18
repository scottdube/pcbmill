# 010 — Drill T numbers were assigned by position, not from the tool library

Found 2026-12-18 on the tonie-rocket carrier job (`~/PCBMill/carrier`), live, while Scott was drilling.

**What happened.** Carrier drills 0.032, 0.0465 and 0.125. Its drill program emitted T605 (0.032),
T606 (0.0465) and **T607 with "(MSG, Change tool bit to drill size 0.125inch)"**. The tool library
(`~/.pcbmill/tools.json`) and PathPilot's tool table have T607 = 1/16" 0.0625 and T608 = 1/8" 0.125.

**Cause.** The vendored `postdrill.py` numbers drills 605, 606, 607... in the order the sizes are *used*
(`BASE + len(seen)`), and the pipeline only shifted that by `tools.drill_t_base`. Nothing looked at the
library. Any job without one of the owned sizes was renumbered under it; every job so far that used the
1/8 drill (board 1 included: `tests/fixtures/proven_out/geoaux_drill.ngc` has T607 for 0.125) got T607.

**Consequence.** The cut was right: the MSG names the right bit and G37 measures whatever is loaded, so
the length applied is the loaded tool's. What was wrong is the T the operator reads, and PathPilot's tool
table row it touches: "T607" for a 1/8 drill writes the 1/8's measured length into the 1/16's row.

**Fix (pcbmill, 2026-12-18).**
- `pipeline.drill_t_map()` reads each T's size from pcb2gcode's tool-change MSG and renumbers it to the
  library drill of that size (`ToolLibrary.drill_for`, 0.0005 in tolerance). A size with no library drill,
  two library drills of one size, or a T with no size message stops the regen (`PipelineError`): a
  T number is never invented.
- Verify **check 13** (blocking) fails any drill program whose T disagrees with the library for the size
  its MSG names. Check 4's assigned set is now the library's drill T numbers, not `drill_t_base`..+7.
- The run sheet lists the drill T per size ("T605 = 0.032 in, T606 = 0.0465 in, T608 = 0.125 in").
- `tools.drill_t_base` is no longer read; the key stays so existing jobs' fingerprints don't change.
  The web Tools page no longer offers it.
- The board-1 golden comparison remaps the proven file's T607 to T608: same program, library numbers.

**Existing jobs.** A job regenerated after this fix gets library numbers. Carrier's files on 12-18 still
have T607 for the 1/8 (left alone, Scott was drilling); `pcbmill verify` on it now fails check 13 until
it is regenerated. Checked on a copy of `carrier_drill_comp.ngc`: the fix changes only the T/H words
(607 → 608), nothing else.
