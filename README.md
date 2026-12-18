# pcbmill

Cockpit for milling PCBs on the Tormach 1100MX. Wraps the proven pipeline —
`pcb2gcode → post.py / postdrill.py → applymap.py` plus the smartprobe
grid-probing program — behind one job directory, one **Regenerate all**
button, a 10-point verification suite, and a printable run sheet.

It runs the existing tools (vendored unchanged in `pcbmill/vendor/`); it does
not reimplement CAM and never talks to the machine.

## Install

```bash
cd pcbmill
python3 -m venv .venv
.venv/bin/pip install -e .
```

External requirements (Homebrew): `pcb2gcode` (3.0.4) and `gerbv`
(used to rasterise the Gerber for sliver prediction).

## Web UI

```bash
.venv/bin/pcbmill serve --jobs-root ~/PCBMill
```

Then open http://127.0.0.1:8337. Left rail = pipeline stages with status
badges; the verification report is the landing page for a job. The command
is run from the repo root (`.venv` is relative).

**PCBMill.app** does both from Finder/Dock/Spotlight: `app/build.sh` builds it
into `~/Applications`. It starts the server only if nothing answers on 8337,
then opens the browser. The server is detached and keeps running after the app
exits; log in `~/Library/Logs/pcbmill.log`, stop with `pkill -f 'pcbmill serve'`.
The repo path is baked in at build time, so rebuild if the repo moves.

## CLI (every UI action, scriptable)

```bash
pcbmill new jobdir --back B_Cu.gbr --drill merged.drl --pcb board.kicad_pcb
cd jobdir
pcbmill status                 # inputs, artifact staleness, readiness
pcbmill drill-info             # parsed drill table (before anything generates)
pcbmill consolidate            # drill->bit mapping + annulus check
pcbmill set cam.isolation_width 0.030
pcbmill frame 4.3372 3.2478 --verify   # fixed frame from the KiCad-page
                               # transform (FR5.3): x-offset=-MX, y-offset=MY;
                               # --verify proves drill byte-stability
pcbmill solve-offsets          # measurement-based placement solver
pcbmill probe-gen              # emit smartprobe program (frozen motion + config)
pcbmill probe-import --from-mill        # fetch the log off the controller, QA: span, plane, roughness
pcbmill probe-map              # (re)draw probe/probe-map.svg (import + regen do it too)
pcbmill touchoff               # highest-node touch-off + validation nodes
pcbmill regen                  # the WHOLE chain, then verify
pcbmill verify                 # 10-check suite; blocks "job ready" on FAIL
pcbmill runsheet               # printable operator sheet
pcbmill runtimes               # estimate vs MEASURED time per program (below)
pcbmill runtimes --date 2026-12-15 --from 10:30 --to 13:30 [--write]
```

## Probe map picture

`probe-import` (CLI and web) writes **`probe/probe-map.svg`**, shown on the
web Probe page: the probed heights as a viridis field (yellow = high =
nearer the cutter; grey = not probed, never extrapolated), the probe points,
min/max circled in thou, the blank, the **board edge from the job's own
`.kicad_pcb` Edge.Cuts** (same mirrored transform as `regions`/`clear`), a
colour bar, and the QA numbers. Every cutting point outside the map, where
applymap clamps (verify check 6), is a dot: **red** for isolation/drill/clear,
**orange** for the profile, which runs outside the board by design. `regen`
redraws it, since the dots follow the toolpaths. The point of it: see that
the board sits on the map before cycle start.

## Run times: look here before estimating

**Every job records how long its programs actually took** in
`job/runtimes.json`, next to the estimate for the same file; `pcbmill status`
and the run sheet show estimate, measured and the ratio. Look there (and at
other jobs' `runtimes.json`) before quoting a time. flamebus (2026-12-15) is
the first record: isolation 21:15 measured vs 20:36 estimated (1.03).

The measured time comes from Home Assistant's
`binary_sensor.tormach_cycle_running` (to the second), and
`sensor.tormach_program` says which file each run used. After a cut, run
`pcbmill runtimes --date <day>` in the job: it lists that day's cycle spans
with the file that ran, and matches the job's programs **by file name**
(`<basename>_probe.ngc`, `<basename>_back_comp.ngc`, ...). The spindle
warm-up (`spindle_warmup.ngc`, 5 x 4 min to 10k RPM, 20:00) and other jobs'
files are labelled and left out, so a whole day records without narrowing.
Spans with no file name (history gaps) fall back to fitting by estimate (no
spindle = probe; spindle spans in run order isolation, drill, clear,
outline; within 0.6–1.7x); a warm-up there is known by its RPM staircase.
It is a dry run until `--write`, and `--write` **refuses** an ambiguous fit
or an unmatched span: narrow the window with `--from/--to`, or state the
mapping with `--assign '1=probe,2=back,3=-'`.

**One program run can be several cycle spans**: PathPilot drops the cycle at
the M0 after every manual tool change, so a 3-drill program reads as 4
spans. Spans the plugin's `cycle_paused` / `cycle_resumed` join are one run
(a `cycle_start` after a pause is a re-run, kept apart). The bit swap itself
happens inside a span, at PathPilot's tool-change prompt (`prompt.ngc`), so
each run stores `cycle_s` (cycle-on), `prompt_s` (the operator at the
prompt), **`measured_s` = cycle_s − prompt_s** (machine time: what the
estimate models and the ratio uses) and `wall_s` (first start to last end,
which agrees with the plugin's `elapsed_s` to the second). Carrier's drill,
12-18: wall 9:49, of which 4:53 at the prompt, machine 4:47 vs 2:52
estimated. Leftover spans under 10 s are dropped.

**Spindle warm-ups are logged per machine, not per job**, in
`~/.pcbmill/warmups.json` (PathPilot `spindle_warmup.ngc`, 5 x 4 min to
10k RPM = 20:00; `full` = ran at least 19:45). `pcbmill status` shows the
machine's last warm-up and, for each day the job cut, whether a warm-up came
before its first run. `pcbmill warmups` shows the log;
`pcbmill warmups --since YYYY-MM-DD` reads HA and logs what it finds, and
`pcbmill runtimes --write` logs any warm-up in its window. Each run also
keeps the PathPilot plugin's own `elapsed_s` (`sensor.tormach_last_event`
cycle_complete) as a cross-check. HA sensor dropouts up to 2 min inside a
run are bridged, not counted as the run ending.

The estimate (`pcbmill/runtime.py`) is path ÷ feed + rapids (300 ipm X/Y,
230 Z) + G4 dwells + 28 s per G37. The probe program is modelled from its
grid; its per-point overhead is fitted to flamebus, so its ratio there is
1.0 by construction. Acceleration is not modelled: the raster clear reads
~1.2x. HA is reached with `$HA_TOKEN` and the URL in `~/.pcbmill/ha.json`
(or `$PCBMILL_HA_URL`); neither is in this repo.

## Job model

A job is one self-contained directory:

```
job/
  job.json      manifest: params, input hashes, artifact fingerprints
  inputs/       copies of the KiCad exports
  probe/        generated probe program + imported probe-results.ngc
  out/          generated G-code - NEVER edited by hand (edits are detected)
```

Any parameter or input change flips downstream artifacts **stale**
(fingerprint mismatch); hand edits in `out/` show as **TAMPERED**. Both
block "job ready" until you Regenerate all.

## The verification suite (why this exists)

0. Inputs — back Gerber present; ONE merged MixedPlating Excellon (split
   PTH/NPTH pairs rejected)
1. Extents — every file vs blank and probe map
2. Mirror proof — drill X histogram must match the Excellon reversed;
   spans equal to 4 decimals; top column group lands on the mirrored side
3. Hole count — G-code plunges == Excellon holes
4. Tool block audit — T-numbers in the assigned set (≥600 so M6 never
   fires the ATC), G43 H match, G54, G30, no bare feed-before-tool
5. Z audit — cutting Z == map ± zwork; rapids == zsafe + map mean; drill
   breakthrough ≥ 3 thou into backer but above the damage limit; retracts
   clear copper; probe #7 clears copper
6. Clamp count — 0 for cutting ops (map must cover the toolpath)
7. Comment/paren lint — PathPilot-safe: balanced, no nesting, O-words paired
8. Staleness — all hashes current
9. Sliver prediction — gerbv render + distance transform; gap regions the
   isolation band won't consume = floating copper. FAIL within 1 mm of a
   solderable pad, PLANNED inside declared pour-exclusion rule areas,
   WARN elsewhere. Suggests the minimum isolation-width that zeroes FAILs.
10. Design intake lint (report-only) — zone clearance, solid pours, round
    pads on fine-pitch rows, pour-exclusion areas
12. Fixed frame (FR5.3) — zero-start is forbidden (the bounding-box origin
    silently shifts every output when isolation-width changes); explicit
    offsets required; full verify regenerates at a second isolation-width
    and proves the drill G-code is byte-identical
13. Drill T numbers — each drill's T is the tool library's T for the size
    its tool-change message names (postdrill numbers by position; the
    pipeline renumbers from the library and refuses a size it lacks;
    issue 010)

## Machine conventions baked in (configurable per job)

- **G54 X0 Y0 is the blank's lower-left corner**: Scott finds the corner
  and sets 0,0 there, so `blank.x0` / `blank.y0` stay 0 and are never
  "measured" (Scott, 2026-12-08). Only the blank's width, height and
  thickness (calipers) are per-job inputs
- G54 Z0 on the **copper**, set with the probe before probing (since
  2026-09-26; a used MDF backer carries wax and never gives a true zero).
  **Two zeros:** the probe's zero only frames the map and need not be
  exact; G54 Z is then left alone, and the cuts run on the V-bit's own
  electrical touch-off at the map's highest node (`pcbmill touchoff`).
  The map carries the copper's deviation; applymap runs in absolute mode (relative mode requires an explicit
  confirmation — its failure mode is a 70-thou crash)
- The probe log is **not on the NAS**: PathPilot's LOGOPEN takes a bare
  filename and writes the controller's own `~/gcode/probe-results.ngc`
  (the NAS is mounted there as `~/gcode/NAS`). `probe-import --from-mill`
  scp's it from `operator@192.168.1.100` into the job, timestamped, so
  nobody carries it by hand. Each probe run overwrites it.
- **Caliper the blank before `probe-gen`.** desklrd's #223 was entered at
  its inventory size, 4.0 in wide; it measured 99.6 mm (3.921). The last
  probe column at X 3.95 rode the edge from the first row and aborted
  on row 9 (2026-12-08).
- Isolation cutter touch-off is **electrical**, mandatory (ETS reads
  +4.1 thou high vs the work frame), and its program applies H600 with
  **no G37**; every other tool (drills, outline cutter) is measured by
  G37/ETS in-program
- The keepout clear (`pcbmill clear`) keeps its G37 and is instead cut
  **deeper by the ETS bias** (`machine.ets_frame_offset_in`): `--depth
  -0.005` commands -0.0091, so the cut reaches the copper's full 1.4 thou
  even if the bias is real. A flat end mill's width does not change with
  depth and a few thou into the fiberglass does no harm, so an electrical
  touch-off was not worth it (Scott, 2026-12-08). Before this a 5 thou clear
  could have cut 0.9 thou and left copper.
- The profile cut is **ramped, never plunged** (`pcbmill/outline.py`,
  2026-12-08): regen rewrites pcb2gcode's straight-down, one-lap outline into
  `cam.outline_passes` laps (default 3), each entered on a
  `cam.outline_ramp_angle` ramp (default 5°, at `outline_ramp_feed` 10 ipm),
  then levels the last ramp at full depth. Climb with M3: outside profile
  CCW, inner cutouts CW. applymap then compensates it like any other program.
  The profile cutter is the 0.0945″ fishtail, T615: the defaults since
  2026-12-18 (`cam.outline_tool_diameter` 0.0945, `tools.outline_t_number`
  615; issue 006). A clear with a different cutter needs `--tool-number`
- Probe is T99/H99; spindle max 10k RPM; manual-prompt tools ≥ T600
- The pcb2gcode autoleveller is never emitted (`al-*` produces Mach3 G31)
- The coordinate frame is always `zero-start=0` with explicit offsets from
  the KiCad-page transform (`x-offset = −MX`, `y-offset = MY`, optionally a
  DRO-read placement delta); on this mirrored back-side board x-offset acts
  in mirrored X — frames are verified by measurement, never assumption

## Tests

```bash
.venv/bin/python -m pytest tests/
```

19 tests: byte-level recreation of board 1 (sln-geo-aux-heat) from its
real inputs, plus one test per historical bug (front=, split drills,
positive x-offset on the mirrored frame, stale/tampered outputs, probe #7
below copper, short probe grid, ATC tool numbers, single-pass slivers on
the ESP32 rows).
