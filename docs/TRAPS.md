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

## Nobody sets Z0 before probing; the probe program depends on it (2026-12-15)
Scott (flamebus, and he believes desklrd too): Z0 was never set before the probe run, though the
program header says ZERO Z ON THE COPPER. The map is recorded against whatever G54 Z was left
over; flamebus's copper read -0.020..-0.028, so the leftover zero happened to sit ~0.02 above
the copper. That is fine for the map (it only needs a fixed frame) but z_safe (+0.25) and the
depth limit (-0.05) are relative to that zero: copper more than 0.05 below it aborts G38.2, and
a zero below the copper drags the probe on the traverse. Make "probe down, main-page Z = 0" a
real step. Also: typing the V-bit's node value into the MAIN-page Z DRO moves G54 (shifts every
ETS-measured tool, e.g. the outline); electrically touched tools go in TOUCH Z on the tool page.

## Probe map vs electrical touch: 0.0015 at the far corner (2026-12-15, flamebus)
Second map (Z0 set by PathPilot's Z probe), V-bit touched off at the highest node X0.37 Y0.87:
X2.29 Y0.57 read 0.0005 high, X3.73 Y0.12 (4.2 in away) read 0.0015 high, node re-read exact.
The map runs low toward the far end; cause not established. With zwork -0.002 on 1 oz copper
(0.0014) that leaves copper, so flamebus was cut at zwork -0.0035 and clear -0.0045. Always touch
the two validate points before cutting.

## Run-time estimates: x1.4 corner factor was ~40 % high; the probe can't be read line by line (2026-12-18)
The run sheet's "path / feed x 1.4" read ~29 min for flamebus's isolation; HA's cycle sensor says
it took 21:15, and path / feed + rapids alone is 20:36 (1.03). A line-by-line estimator read the
probe program at 12 min against 3:30 measured: its motion is a `while` loop over #-parameters.
Both replaced by `pcbmill/runtime.py`; measured times are in each job's `runtimes.json`
(`pcbmill runtimes`). The same day held an unrelated 20:00 spindle cycle (09:25) that fit the
isolation estimate as well as the real run did: a whole-day match is ambiguous, so the matcher
refuses it rather than picking the closer ratio.
That 09:25 cycle was `spindle_warmup.ngc` (Scott: the first-thing warm-up; RPM 2200 → 10000 in
4-min steps, 19:59.5). HA's `sensor.tormach_program` names the file of every run, so matching is
by name now and the estimate fit is only the fallback. The sensor flips to PathPilot subroutines
(`nc_subs/`, `subroutines/`) during tool changes and G37: take the last name under a `gcode/` path.

## HA "unavailable" for a second is not the cycle ending (2026-12-18)
Today's warm-up (08:39) read as two runs, 12:18 then 3:56: at 08:51:22 every tormach sensor went
`unavailable`/`unknown` for under a second and came back `on`, while the RPM kept stepping
(6100 → 8050 → 10000 on schedule). Treating any non-`on` state as "stopped" split it. Gaps up to
2 min with the same state on both sides are now bridged and recorded as `sensor_gap_s`; longer
ones still end the span (the state is unknown, not known-running).
The plugin's own `elapsed_s` (cycle_complete, kept per run as `plugin_elapsed_s`) runs 0-6 s longer
than the measured span on programs with a tool change: it counts from the first cycle start, before
the M6/M0 stop (flamebus isolation 1281 = 12:18:02-12:39:23; measured 1275 from 12:18:08). History
of the tormach sensors starts 2026-12-05 evening (when the plugin went in): nothing to backfill before.


## PathPilot's Z-probe zero vs the G38.2 map: ~0.003 apart at the same spot (2026-12-18, carrier)
Measured: Scott set G54 Z0 with PathPilot's Probe-tab Z probe at roughly the map's high node
(about X1.35-1.67, Y1.24-1.53; not a precise position), then ran the map at F10. That node
(X1.673 Y1.530) logged **-0.0029**, not 0. Cause not established; trigger overtravel at the
map's probing feed is a candidate, untested. Consequence: the V-bit is unaffected (touched off
electrically at a node and given that node's map value), but the G37-measured tools (outline,
drills) reference G54 Z0, so the offset rides into their compensated depth: about 0.003 deeper
than commanded, if the map is the one that is off.

## Drill T numbers were positional, not the library's (2026-12-18, carrier, issue 010)
postdrill.py numbers drills 605, 606, 607... by the order sizes are used, so carrier's 1/8 drill came out
**T607**, which the library and PathPilot's tool table call the 1/16. The MSG named the right bit and G37
measured what was loaded, so the cut was right; the T number was not. Fixed: drill T numbers now come
from the tool library by size, and verify check 13 fails a mismatch. `tools.drill_t_base` is not read.

## A program run is several cycle spans; the bit swap is INSIDE one (2026-12-18, carrier drill)
`binary_sensor.tormach_cycle_running` drops at the M0 after each manual tool change and comes back
1-5 s later, so carrier's 3-drill program read as 4 spans and `pcbmill runtimes` recorded "0:39 (x3
runs), ratio 0.23". The obvious fix, "cutting time = sum of the spans", is wrong too: the spans sum to
9:41 against 9:48 wall, because the operator's bit swap happens *inside* a span, at PathPilot's
tool-change prompt (`sensor.tormach_program` = `prompt.ngc`: 3:12 and 1:41). Runs are now the pieces the
plugin's cycle_paused/cycle_resumed join, and the ratio uses cycle-on minus prompt time (4:47).

## Drill estimate reads ~1.7x low; the excess is in the holes, not the G37s (2026-12-18, carrier)
Measured: 89 plain-G1 holes at F25 (~75 s of feed in the estimate) ran with the spindle on 3:05; the
three G37s took ~34, 22, 23 s against 28 s each modelled. So ~1.2 s per hole is unaccounted for. Cause
not established (Z acceleration on the short reversing G1 moves is a candidate, untested). Not yet
folded into the estimator: one job's numbers.
