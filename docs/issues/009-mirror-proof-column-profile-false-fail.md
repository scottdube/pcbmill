# 009 — Mirror proof (check 2) fails on a correctly mirrored drill program

Found 2026-12-16 on the tonie-rocket carrier job (`~/PCBMill/carrier`, 89 holes, 4 tools, Ø96 round board).

**What happened.** `pcbmill regen` reported check 2 FAIL: "COLUMN PROFILE DOES NOT MATCH THE MIRRORED
EXCELLON". X spans agree (2.7706 in both); the column profiles differ (G-code has a column of 7 that
the Excellon profile does not).

**What was measured.** Every plunge in `out/carrier_drill.ngc` compared point by point with the
Excellon holes, each set shifted to its own min corner, tolerance 0.002 in:
as-is 2/89, **mirrored in X 89/89**, mirrored in Y 0/89. The drill program is the correct mirror.

**Cause: not established.** Likely the column binning (holes a hair apart in X land in different bins
on the two sides), but not checked in the code. Until fixed, prove a check-2 FAIL with the point-by-point
comparison before trusting or overriding it; do not deploy with `--force` on the strength of this note alone.
