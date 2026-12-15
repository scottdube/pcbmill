# pcbmill traps

## cam.zdrill default (-0.075) is for 1.6 mm stock (2026-12-15)
flamebus on 0.8 mm (thickness_in 0.0315) failed verify check 5 after probe import: holes 0.044 in
into the backer (limit 0.030). Check 5 only runs once comp files exist, so it surfaces after
probing, not at job setup. Fix: `pcbmill set cam.zdrill -0.050` (0.019 in through). Set zdrill
with the blank thickness when the job is made.

## Adding a key to a params default group stales the probe program (2026-12-15)
`probe.pad` was added to the defaults; the flamebus probe program, already run, then read STALE
in check 8 because the params hash changed. `pcbmill probe-gen` (no --replan) rewrote it
byte-identical to the one that ran (cmp'd) and cleared it.
