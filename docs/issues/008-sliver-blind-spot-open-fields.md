# 008 — sliver prediction misses floating copper that reaches the copper's outer edge

**Found 2026-12-14** on the tonie-rocket flame bus board (`~/PCBMill/flamebus`, iso 0.030).

## What happens

`sliver.predict()` renders only the copper Gerber and drops every left-over region that touches
the image border, as "the un-milled outer sheet ... the rest of the blank". That is right for the
sheet OUTSIDE the board, which the profile cut removes. It is wrong for a field INSIDE the board
outline that reaches the copper's outer boundary, directly or through a channel as narrow as
0.13 mm (two isolation bands that almost meet): that field is also dropped, and it stays on the
board as floating copper.

Measured on flamebus: verify check 9 reported 4 islands, 104 mm² in all. Masking the left-over
copper with the Edge.Cuts outline instead finds **8 islands, 346 mm²**, including a field ~17 mm
wide between L2.D and L1.D and a 0.66 mm strip along the top edge.
Picture: tonie-rocket `kicad/flame-bus/plots/islands-iso030.png` (copper dark red, left-over
copper orange). Script that measured it: Edge.Cuts polygon rasterised in the same frame as the
copper, left-over = (not copper) & (distance > effective isolation) & inside the outline.

Boards with a full ground pour (every earlier job) have no such open fields, which is why it never
showed: the pour reaches the board edge and leaves nothing to drop.

## Fix (not done)

Use the `edge_cuts` input when present: keep only left-over pixels inside the board outline
instead of dropping border-connected regions. Without an Edge.Cuts input, keep today's rule but
say in the report that open fields are not checked.

## Workaround used on flamebus (2026-12-14)

`~/code/tonie-rocket/kicad/check_bus_islands.py` masks the left-over by the board outline, takes
away what each `pcbmill clear` rule area sweeps (rectangle with cutter-radius corners), and checks
the cutter's distance to copper. It went 8 islands → 0 after the board was redesigned for
clearing. That masking (plus the rule-area subtraction) is the shape of the fix above.

Found on the same job: **a rounded pad corner beside a clearing area leaves a speck** where the
isolation band pulls away from the area's corner; square pad corners next to clear areas fixed it.
Clear programs are also not in `deploy`'s RUNNABLE list, so they go to the share by hand.
