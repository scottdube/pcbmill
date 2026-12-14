# 007 — a board with no holes cannot become a job

**Found 2026-12-14** on the tonie-rocket flame bus board (all SMD pads, no holes).

## What happens

KiCad writes a valid merged MixedPlating Excellon with zero tools. pcb2gcode then writes no
`<basename>_drill.ngc`, and `pipeline.regenerate()` raises
`PipelineError: pcb2gcode did not produce .../out/<basename>_drill.ngc`. Even past that, three
checks lean on the drill program: 2 (mirror proof from the drill X histogram), 3 (hole count) and
12 (frame proof: drill G-code byte-identical across isolation widths), plus check 11, which
demands `drill_comp`.

## Workaround used

Two 0.8128 mm NPTH holes in empty spots, placed off-centre so the mirror proof can tell mirrored
from not, and the drill program is **skipped at the machine** (Scott: the holes are only a software
check). Full verify then runs as on any board.

## Proper fix (not done)

When the Excellon has zero holes: skip postdrill/applymap for the drill, drop `drillfile` /
`drill_comp` from the required artifacts, and replace the two proofs:

- **frame (12):** the outline G-code comes from Edge.Cuts, not the copper, so it should be
  byte-identical across isolation widths just like the drill program; prove that instead.
- **mirror (2):** needs something asymmetric from the copper itself, e.g. Gerber pad flashes
  mapped through the solved transform must land inside the isolation contours, and must NOT
  when the transform is unmirrored.

Rejected for the 2026-12-15 cut: new code in the safety checks the night before cutting.
