"""pcbmill CLI - every UI action has a CLI entry point (§7)."""

import argparse
import json
import os
import sys

from . import (camconfig, deploy as deploy_mod, pipeline, probegen, runsheet,
               runtime, verify)
from .excellon import DrillFile
from .kicadpcb import Board
from .manifest import ARTIFACTS, Job
from .toollib import (ToolLibrary, check_feed, consolidate_drills,
                      mill_diameter_for, annulus_check)

MM_PER_IN = 25.4


def _job(args):
    root = getattr(args, "job", None) or os.getcwd()
    try:
        return Job.load(root)
    except FileNotFoundError:
        sys.exit("no job.json in %s - run 'pcbmill new' first or pass --job" % root)


def cmd_new(args):
    job = Job.create(args.dir, name=args.name)
    print("created job at", job.root)
    if args.back:
        job.set_input("gerber_back", args.back)
        print("  gerber_back =", args.back)
    if args.drill:
        job.set_input("drill", args.drill)
        _warn_drill(job)
    if args.pcb:
        job.set_input("kicad_pcb", args.pcb)
        print("  kicad_pcb =", args.pcb)
    if args.edge:
        job.set_input("edge_cuts", args.edge)
        print("  edge_cuts =", args.edge)


def _warn_drill(job):
    d = DrillFile(job.input_path("drill"))
    if not d.is_mixed_plating:
        print("  *** DRILL FILE REJECTED CHECK: header does not declare "
              "MixedPlating - this looks like a SPLIT PTH/NPTH file. Export "
              "ONE merged Excellon from KiCad. ***")
    print("  drill = %d tools, %d holes" % (len(d.tools), d.hole_count()))


def cmd_input(args):
    job = _job(args)
    job.set_input(args.key, args.file)
    print("set", args.key)
    if args.key == "drill":
        _warn_drill(job)


def cmd_status(args):
    job = _job(args)
    print("job:", job.data["name"], " (", job.root, ")")
    print("inputs:")
    for k in ("gerber_back", "drill", "kicad_pcb", "edge_cuts"):
        rec = job.data["inputs"].get(k)
        print("  %-12s %s" % (k, rec["file"] if rec else "-"))
    pm = job.data.get("probe_map")
    print("probe map:", pm["file"] if pm else "NOT IMPORTED")
    print("artifacts:")
    for name, state in job.states().items():
        mark = {"fresh": "ok    ", "stale": "STALE ", "missing": "missing",
                "tampered": "TAMPERED", "skipped": "-     "}[state]
        print("  %-14s %s" % (name, mark))
    v = job.data.get("verification")
    if v:
        print("verification: %s (ran %s)"
              % ("READY" if v["ready"] else "NOT READY", v["ran"]))
    else:
        print("verification: never run")
    _print_runtimes(job)
    _print_warmup(job)


def _print_warmup(job=None):
    """Machine's last warm-up; and whether this job's cut days had one."""
    last = runtime.last_warmup()
    print("spindle warm-up: last %s" % (runtime.warmup_text(last) if last else
          "NONE LOGGED ('pcbmill warmups --since YYYY-MM-DD' reads HA)"))
    if job is None:
        return
    runs = runtime.load(job).get("runs", [])
    firsts = {}
    for r in runs:
        firsts.setdefault(r["start"][:10], r)
    for day, r in sorted(firsts.items()):
        w = runtime.warmup_before(r["start"])
        print("  %s first run %s %s: %s" % (
            day, r["start"][11:16], r["program"],
            ("warmed up " + runtime.warmup_text(w)[11:]) if w
            else "NO warm-up logged before it"))


def _pieces_note(sp):
    """' [3 pieces, tool-change prompt 4:53, wall 9:46]' for a run the cycle
    sensor split at its tool changes; '' for a one-piece run."""
    bits = []
    if sp.get("pieces", 1) > 1:
        bits.append("%d pieces" % sp["pieces"])
    if sp.get("prompt_s"):
        bits.append("tool-change prompt %s" % runtime.fmt_dur(sp["prompt_s"]))
    if bits:
        bits.append("wall %s" % runtime.fmt_dur(sp.get("wall_s")))
        if sp.get("plugin_elapsed_s") is not None:
            bits.append("plugin %s" % runtime.fmt_dur(sp["plugin_elapsed_s"]))
    return "  [%s]" % ", ".join(bits) if bits else ""


def _print_runtimes(job):
    rows = runtime.summary(job)
    if not rows:
        return
    print("run times (estimate from the G-code; measured from HA, "
          "'pcbmill runtimes'):")
    print("  %-14s %-30s %9s %9s %7s  %s" % ("program", "file", "estimate",
                                            "measured", "ratio", "measured on"))
    for r in rows:
        print("  %-14s %-30s %9s %9s %7s  %s%s" % (
            r["program"], r["file"], runtime.fmt_dur(r["estimate_s"]),
            runtime.fmt_dur(r["measured_s"]),
            "%.2f" % r["ratio"] if r["ratio"] else "-",
            (r["measured_on"] or "never")[:16].replace("T", " "),
            ("  (x%d runs)" % r["runs"] if r["runs"] > 1 else "")
            + ("  FILE CHANGED since" if r["file_changed"] else "")))


def cmd_runtimes(args):
    """Measured run times from HA's tormach cycle sensor, into the job.

    No --date: show what is recorded. With --date: fetch that day's cycle
    spans (optionally --from/--to, local time), propose which program each
    span was, and with --write record them in runtimes.json. --write
    refuses an ambiguous or incomplete proposal; --assign states the
    mapping outright (it is then recorded as given).
    """
    import datetime as dt
    job = _job(args)
    if not args.date:
        if args.write or args.assign:
            sys.exit("--write/--assign need --date")
        _print_runtimes(job)
        runs = runtime.load(job).get("runs", [])
        if runs:
            print("recorded runs (%s):" % runtime.STORE)
            for r in runs:
                print("  %s  %-8s %-10s %8s  est %8s  ratio %s%s" % (
                    r["start"][:10], r["start"][11:19], r["program"],
                    runtime.fmt_dur(r["measured_s"]),
                    runtime.fmt_dur(r["estimate_s"]),
                    "%.2f" % r["ratio"] if r.get("ratio") else "-",
                    _pieces_note(r)))
        else:
            print("no measured runs recorded - 'pcbmill runtimes --date "
                  "YYYY-MM-DD' reads them from Home Assistant")
        return

    try:
        day = dt.date.fromisoformat(args.date)
    except ValueError:
        sys.exit("--date wants YYYY-MM-DD")

    def at(hhmm, default):
        if not hhmm:
            return default
        h, m = (int(x) for x in hhmm.split(":")[:2])
        return dt.datetime(day.year, day.month, day.day, h, m).astimezone()

    start = at(args.frm, dt.datetime(day.year, day.month, day.day).astimezone())
    end = at(args.to, start.replace(hour=0, minute=0) + dt.timedelta(days=1))
    now = dt.datetime.now().astimezone()
    end = min(end, now)
    try:
        hist = runtime.fetch_history(start, end)
    except Exception as e:  # noqa: BLE001 - network/auth: say which, stop
        sys.exit("could not read Home Assistant history: %s" % e)
    if runtime.ENTITY_CYCLE not in hist:
        sys.exit("HA returned no history for %s" % runtime.ENTITY_CYCLE)
    spans, blips = runtime.spans(hist, end, min_seconds=args.min_seconds)

    estimates = {k: runtime.estimate(job, k, p)
                 for k, p in runtime.job_programs(job)}
    print("job %s - programs and estimates:" % job.data["name"])
    for k, e in estimates.items():
        print("  %-12s %8s  %s%s" % (k, runtime.fmt_dur(e.get("seconds")),
                                     e["file"],
                                     "" if e.get("reliable") else "  (UNRELIABLE)"))
    print()
    print("cycle spans %s %s-%s (>= %gs):" % (
        day.isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M"),
        args.min_seconds))
    if not spans:
        print("  none")
        return
    names = {k: runtime.deployed_name(job, k) for k in estimates}
    rows, problems = runtime.propose(spans, estimates, names)

    assigned = None
    if args.assign:
        try:
            assigned = runtime.parse_assign(args.assign, len(spans),
                                            list(estimates))
        except ValueError as e:
            sys.exit("--assign: %s" % e)

    print("   #  start     end       measured  spindle  proposed   est      "
          "ratio  file (HA)")
    print("      (measured = machine time: cycle-on minus time at the "
          "tool-change prompt)")
    for r in rows:
        sp = r["span"]
        prog = r["program"]
        if assigned is not None:
            prog = assigned.get(r["i"])
        est = estimates[prog]["seconds"] if prog else None
        shown = prog or (r["excluded"] and "(%s)" % r["excluded"]) or "-"
        print("  %2d  %s  %s  %8s  %7s  %-10s %7s  %5s  %s" % (
            r["i"], runtime.fmt_clock(sp["start"]), runtime.fmt_clock(sp["end"]),
            runtime.fmt_dur(sp["seconds"]), runtime.fmt_dur(sp["spindle_s"]),
            shown, runtime.fmt_dur(est),
            ("%.2f" % (sp["seconds"] / est)) if est else "-",
            (sp.get("file") or ("(no name) " + r["why"] if not prog else
                                "(no name) by estimate"))
            + _pieces_note(sp)))
    if blips:
        print("  ignored blips (< %gs, the pre-M0 start before a tool change "
              "or an aborted start): %s" % (args.min_seconds, ", ".join(
                  "%s %gs" % (runtime.fmt_clock(b["start"]), b["seconds"])
                  for b in blips)))

    if assigned is not None:
        missing = [r["i"] for r in rows if r["i"] not in assigned]
        if missing:
            sys.exit("--assign must name every span (use N=- to skip): "
                     "missing %s" % ", ".join(map(str, missing)))
        matched = [(assigned[r["i"]], r["span"]) for r in rows
                   if assigned.get(r["i"])]
        how = "assign"
    else:
        if problems:
            print()
            for p in problems:
                print("  * " + p)
        matched = [(r["program"], r["span"], r["how"]) for r in rows
                   if r["program"]]
        how = "auto"

    if not args.write:
        print()
        print("not written (dry run). Record with --write%s." % (
            "" if assigned is not None or not problems else
            ", after narrowing --from/--to or stating the mapping with "
            "--assign '1=probe,2=back,3=-'"))
        return
    if how == "auto" and problems:
        sys.exit("REFUSED: the proposal has problems (above). Narrow the "
                 "window with --from/--to, or state it with --assign.")
    if not matched:
        sys.exit("nothing to record")
    runtime.record(job, matched, estimates, how)
    n = runtime.log_warmups(spans)
    print()
    print("recorded %d run(s) in %s" % (len(matched), runtime.store_path(job)))
    if n:
        print("logged %d new warm-up(s) in %s" % (n, runtime.WARMUP_LOG))
    _print_runtimes(job)


def cmd_warmups(args):
    """The machine's spindle warm-up log (~/.pcbmill/warmups.json).

    No --since: show it. --since: read HA from that day to --until (default
    now), one week per request, and log every finished warm-up found
    (idempotent; --dry-run only lists them).
    """
    import datetime as dt
    if args.since:
        try:
            a = dt.datetime.combine(dt.date.fromisoformat(args.since),
                                    dt.time()).astimezone()
            b = (dt.datetime.combine(dt.date.fromisoformat(args.until),
                                     dt.time()).astimezone() + dt.timedelta(days=1)
                 if args.until else dt.datetime.now().astimezone())
        except ValueError:
            sys.exit("--since/--until want YYYY-MM-DD")
        b = min(b, dt.datetime.now().astimezone())
        found = []
        t = a
        while t < b:
            u = min(t + dt.timedelta(days=7), b)
            try:
                hist = runtime.fetch_history(t, u)
            except Exception as e:  # noqa: BLE001
                sys.exit("could not read Home Assistant history: %s" % e)
            kept, _ = runtime.spans(hist, u)
            found += [sp for sp in kept if sp["warmup"]]
            t = u
        # a span cut by a chunk boundary shows as open; skip, say so
        for sp in found:
            e = runtime.warmup_entry(sp)
            if sp["open"]:
                print("  %s %s-  %s so far  RUNNING NOW (or split by the "
                      "window) - not logged" % (e["date"], e["start"][11:16],
                                                runtime.fmt_dur(e["seconds"])))
                continue
            print("  %s  (by %s%s)" % (
                runtime.warmup_text(e), e["identified_by"],
                ", HA sensor gap %gs bridged" % e["sensor_gap_s"]
                if e["sensor_gap_s"] else ""))
        if not found:
            print("no warm-ups in HA history %s..%s" % (a.date(), b.date()))
        if not args.dry_run:
            n = runtime.log_warmups(found)
            print("logged %d new warm-up(s) in %s" % (n, runtime.WARMUP_LOG))
        print()
    ws = runtime.load_warmups().get("warmups", [])
    print("warm-up log (%s): %d entries" % (runtime.WARMUP_LOG, len(ws)))
    for w in ws[-args.last:]:
        print("  " + runtime.warmup_text(w))
    today = dt.date.today().isoformat()
    print("today (%s): %s" % (today, "warmed up" if any(
        w["date"] == today for w in ws) else "NO warm-up logged"))


def cmd_drill_info(args):
    job = _job(args)
    d = DrillFile(job.input_path("drill"))
    s = d.summary()
    print(json.dumps(s, indent=2))
    if not s["mixed_plating"]:
        sys.exit("*** not a merged MixedPlating drill file ***")


def cmd_consolidate(args):
    job = _job(args)
    d = DrillFile(job.input_path("drill"))
    lib = ToolLibrary()
    avail = job.params["tools"]["drills_available"]
    mapping = consolidate_drills(
        d.tools, avail,
        undersize_limit=job.params["machine"]["drill_undersize_limit_in"])
    print("drill consolidation (pcb2gcode rounds to NEAREST, not up):")
    for m in mapping:
        line = ("  T%-3d nominal %.4f\" -> bit %.4f\"  error %+.4f\""
                % (m["excellon_tool"], m["nominal_in"],
                   m["chosen_in"] or 0, m["error_in"] or 0))
        if m["flag"]:
            line += "   *** " + m["flag"]
        print(line)
    pcb = job.input_path("kicad_pcb")
    if pcb:
        pads = [{"pad_size_mm": p["size_mm"], "drill_mm": p["drill_mm"],
                 "ref": "%s.%s" % (p["ref"], p["pad"]), "type": p["type"]}
                for p in Board(pcb).drilled_pads()]
        problems = annulus_check(
            pads, mapping,
            annulus_min_mm=job.params["machine"]["annulus_min_mm"])
        if problems:
            print("ANNULUS FAILURES ((pad-drill)/2 < %.2f mm, no plating!):"
                  % job.params["machine"]["annulus_min_mm"])
            for pr in problems:
                print("  %s: pad %s mm, bit %.3f mm -> ring %.3f mm"
                      % (pr["ref"], pr["pad_mm"], pr["drill_actual_mm"],
                         pr["annulus_mm"]))
        else:
            print("annulus check: all rings >= %.2f mm"
                  % job.params["machine"]["annulus_min_mm"])


def cmd_set(args):
    job = _job(args)
    if "." not in args.param:
        job.params[args.param] = args.value
        job.save()
        print("set %s = %r (downstream artifacts are now stale)"
              % (args.param, args.value))
        return
    group, key = args.param.split(".", 1)
    val = args.value
    for cast in (int, float):
        try:
            val = cast(args.value)
            break
        except ValueError:
            continue
    if args.value in ("true", "false"):
        val = args.value == "true"
    if group == "machine" and key == "applymap_mode" and val == "relative":
        if not args.yes_i_know:
            sys.exit("relative applymap mode's failure mode is a 70-thou "
                     "crash. Re-run with --yes-i-know if you really zeroed "
                     "Z on the work surface.")
    job.update_params(group, {key: val})
    print("set %s.%s = %r (downstream artifacts are now stale)" % (group, key, val))


def cmd_clear(args):
    """FR8 keepout clearing - the CLI twin of the aux page.

    Aux ops were reachable only through `pcbmill serve`, so clearing a
    keepout meant importing auxgen in a Python shell and calling applymap by
    hand. That put the one operation with hard safety refusals on the least
    scripted path. Generates AND compensates, because an uncompensated aux
    program is not runnable.
    """
    import subprocess
    from . import auxgen
    job = _job(args)
    pcb = job.input_path("kicad_pcb")
    if not pcb:
        sys.exit("no kicad_pcb input - 'pcbmill input kicad_pcb <file>' first")
    board = Board(pcb)
    areas = board.rule_areas()
    if str(args.region).lower() == "all":
        # Every rule area, in index order, one program and one tool change
        # (2026-12-14). Strict: one refused area refuses the run, because a
        # silently skipped area is exactly the floating copper it exists for.
        picked = areas
        if not picked:
            sys.exit("no rule areas in the board")
    else:
        try:
            idx = int(args.region)
        except ValueError:
            sys.exit("region must be a rule-area number or 'all'")
        picked = [r for r in areas if r["index"] == idx]
        if not picked:
            avail = ", ".join(str(r["index"]) for r in areas) or "none"
            sys.exit("no rule area %d - available: %s" % (idx, avail))

    # Same refusals the web path enforces; the policy lives in auxgen so it
    # is testable without a job.
    for ra in picked:
        contents = board.region_contents(ra["polygon_mm"])
        why = auxgen.keepout_refusal(ra["restrictions"], contents["empty"])
        if why:
            sys.exit("REFUSED: region %d %s" % (ra["index"], why))

    cam = job.params["cam"]
    if cam.get("x_offset") is None:
        sys.exit("run 'pcbmill solve-offsets' first - the region has to be "
                 "placed in the same frame as the toolpaths")
    mx, my = -cam["x_offset"], cam["y_offset"]
    polys = [[(mx - x / MM_PER_IN, my - y / MM_PER_IN)
              for x, y in ra["polygon_mm"]] for ra in picked]

    pm = job.probe_map_path
    map_bounds = probegen.ProbeMap(pm).extents if pm else None
    try:
        t_number = auxgen.clear_t_number(args.tool, job.params["tools"], cam,
                                         args.tool_number)
        code, regions = auxgen.clear_gcode_many(
            polys, args.tool, args.depth, t_number, map_bounds=map_bounds,
            ets_bias=job.params["machine"].get("ets_frame_offset_in", 0.0),
            electrical=args.electrical,
            labels=[str(ra["index"]) for ra in picked])
    except ValueError as e:
        sys.exit("REFUSED: %s" % e)

    if len(picked) == 1 and str(args.region).lower() != "all":
        out = job.path("out/clear_area%d.ngc" % picked[0]["index"])
        what = "%d-corner inset region" % len(regions[0])
    else:
        # deploy ships this one (deploy.py, CLEAR_ALL)
        out = job.path("out/%s_clear.ngc" % job.basename)
        what = "%d regions, one tool change" % len(regions)
    with open(out, "w") as fh:
        fh.write(code)
    print("wrote %s (%s, T%d%s)" % (out, what, t_number,
                                    ", electrical" if args.electrical else ""))

    if not pm:
        sys.exit("no probe map imported - wrote the UNCOMPENSATED program "
                 "only. Import one and re-run before cutting.")
    dst = out.replace(".ngc", "_comp.ngc")
    proc = subprocess.run(
        [sys.executable, os.path.join(pipeline.VENDOR, "applymap.py"),
         "-m", pm, "-i", out, "-o", dst,
         "--mode", job.params["machine"]["applymap_mode"]],
        capture_output=True, text=True)
    if proc.returncode:
        sys.exit("applymap failed: %s" % proc.stderr[-400:])
    print("wrote %s" % dst)
    tail = [l for l in proc.stderr.strip().split("\n") if l]
    if tail:
        print("  %s" % tail[-1])


def _copper_extents(job):
    """(x0, y0, x1, y1) from solve-offsets, or None if never solved."""
    ce = job.data.get("copper_extents")
    return (ce["x0"], ce["y0"], ce["x1"], ce["y1"]) if ce else None


def cmd_probe_gen(args):
    job = _job(args)
    p = job.params["probe"]
    if p["x_start"] is None or args.replan:
        blank = job.params["blank"]
        grid = probegen.plan_grid(blank["x0"], blank["y0"], blank["width"],
                                  blank["height"], p["inset"],
                                  p["target_points"],
                                  copper=_copper_extents(job),
                                  pad=p.get("pad", 0.03))
        job.update_params("probe", grid)
        p = job.params["probe"]
        print("planned grid:", json.dumps(grid))
    out = job.artifact_path("probe_program")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    info = probegen.generate_program(p, out)
    job.record_artifact("probe_program")
    print("wrote %s (%d points, X to %.3f, Y to %.3f)"
          % (out, info["points"], info["x_end"], info["y_end"]))


def _fetch_probe_log(job):
    """Copy the controller's probe log into the job, timestamped. Returns the path."""
    import subprocess, time
    from .constants import MACHINE_DEFAULTS
    m = job.params["machine"]
    host = m.get("mill_ssh", MACHINE_DEFAULTS["mill_ssh"])
    remote = m.get("mill_probe_log", MACHINE_DEFAULTS["mill_probe_log"])
    dest = os.path.join(job.root, "probe",
                        "from-mill-%s.ngc" % time.strftime("%Y%m%d-%H%M%S"))
    r = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                        "%s:%s" % (host, remote), dest],
                       capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("could not fetch %s:%s\n%s" % (host, remote, r.stderr.strip()))
    print("fetched %s:%s -> %s" % (host, remote, dest))
    return dest


def cmd_probe_import(args):
    job = _job(args)
    if args.from_mill == bool(args.file):
        sys.exit("give a file or --from-mill, not both or neither")
    if args.from_mill:
        args.file = _fetch_probe_log(job)
    pmap = probegen.ProbeMap(args.file)
    m = job.params["machine"]
    qa = pmap.qa(roughness_rms_limit=m["roughness_rms_limit_in"],
                 roughness_point_limit=m["roughness_point_limit_in"])
    job.set_probe_map(args.file, qa=qa)
    print(json.dumps(qa, indent=2))
    if not qa["ok"]:
        print("*** RED FLAGS above - do not cut before investigating ***")
    _draw_map(job)


def _draw_map(job):
    """probe/probe-map.svg; a failure to draw never fails the import."""
    from . import probesvg
    try:
        out, n_out = probesvg.write_for_job(job)
    except Exception as e:  # noqa: BLE001
        print("map picture not drawn: %s" % e)
        return
    print("map picture: %s" % out)
    if n_out:
        print("  %d toolpath points fall OUTSIDE the map (red/orange dots)" % n_out)


def cmd_probe_map(args):
    _draw_map(_job(args))


def cmd_touchoff(args):
    job = _job(args)
    if not job.probe_map_path:
        sys.exit("no probe map imported")
    t = probegen.ProbeMap(job.probe_map_path).touch_off()
    for line in t["instructions"]:
        print(line)


def cmd_frame(args):
    """FR5.3: set the fixed frame from the KiCad-page transform."""
    job = _job(args)
    res = camconfig.set_frame_from_page_transform(job, args.mx, args.my,
                                                  dx=args.dx, dy=args.dy)
    print("fixed frame set: x-offset %(x_offset)s, y-offset %(y_offset)s "
          "(zero-start=0)" % res)
    if args.verify:
        ok, msg = camconfig.drill_frame_stability(job)
        print(msg)
        if not ok:
            sys.exit(1)


def cmd_solve_offsets(args):
    job = _job(args)
    res = camconfig.solve_offsets(job)
    print(json.dumps(res, indent=2))


def cmd_regen(args):
    job = _job(args)
    pipeline.regenerate(job)
    if job.probe_map_path:
        _draw_map(job)          # the outside-map dots follow the toolpaths
    print("regenerated; running verification...")
    rep = verify.run(job, deep=not args.quick)
    _print_report(rep)


def cmd_verify(args):
    job = _job(args)
    rep = verify.run(job, deep=not args.quick, log=print)
    _print_report(rep)


def _print_report(rep):
    for c in rep["checks"]:
        print("[%s] %2s. %s" % (c["status"].ljust(4), c["id"], c["name"]))
        for d in c["details"]:
            print("        " + d)
    print()
    print("JOB READY" if rep["ready"] else "JOB NOT READY - fix the FAILs above")


def cmd_runsheet(args):
    job = _job(args)
    sheet = runsheet.build(job)
    text = runsheet.to_text(sheet)
    out = job.path("out/runsheet.txt")
    with open(out, "w") as fh:
        fh.write(text)
    print(text)
    print("(saved to %s)" % out)


def cmd_deploy(args):
    job = _job(args)
    try:
        res = deploy_mod.deploy(job, force=args.force, dry_run=args.dry_run)
    except deploy_mod.DeployError as e:
        sys.exit("deploy refused: %s" % e)
    # Probe-stage deploys have nothing gated and exit 0. A non-zero exit here
    # means cutting programs existed and were held back.
    if res["skipped"]:
        sys.exit(1)


def cmd_tools(args):
    lib = ToolLibrary()
    print("tool library (%s):" % lib.path)
    for t in lib.tools:
        extra = ""
        if t["kind"] == "vbit":
            extra = "  tip %.4f\" %g deg" % (t["tip_diameter"], t["included_angle"])
        else:
            extra = "  dia %.4f\"" % t["diameter"]
        print("  %-14s T%-4d %-28s%s" % (t["id"], t.get("t_number", 0),
                                         t["label"], extra))
    hazards = lib.atc_hazards()
    if hazards:
        print("*** ATC HAZARD: tools below T600 will fire the changer: %s"
              % ", ".join(t["id"] for t in hazards))


def cmd_kerf(args):
    lib = ToolLibrary()
    t = lib.get(args.tool)
    if not t or t["kind"] != "vbit":
        sys.exit("%s is not a V-bit in the library" % args.tool)
    d = mill_diameter_for(t, args.zwork)
    print("kerf at zwork %g: %.4f in  (tip %.4f + 2*tan(%g/2)*%g)"
          % (args.zwork, d, t["tip_diameter"], t["included_angle"],
             abs(args.zwork)))


def cmd_feedcheck(args):
    c, warning = check_feed(args.feed, args.flutes, args.rpm)
    print("chipload: %.6f in/tooth" % c)
    print(warning or "within the %.4f-%.4f window" % (0.0002, 0.001))


def cmd_regions(args):
    job = _job(args)
    pcb = job.input_path("kicad_pcb")
    if not pcb:
        sys.exit("no kicad_pcb input")
    b = Board(pcb)
    cam = job.params["cam"]
    mx = -cam["x_offset"] if cam["x_offset"] is not None else None
    my = cam["y_offset"]
    pmap = probegen.ProbeMap(job.probe_map_path) if job.probe_map_path else None
    for ra in b.rule_areas():
        contents = b.region_contents(ra["polygon_mm"])
        print("RULE AREA %d  layer %s  %.1f mm2" % (ra["index"], ra["layer"],
                                                    ra["area_mm2"]))
        print("  restrictions:", " ".join("%s=%s" % kv
                                          for kv in ra["restrictions"].items()))
        if mx is not None:
            gx = [mx - x / MM_PER_IN for x, y in ra["polygon_mm"]]
            gy = [my - y / MM_PER_IN for x, y in ra["polygon_mm"]]
            line = ("  G54 bounds X %.4f..%.4f Y %.4f..%.4f"
                    % (min(gx), max(gx), min(gy), max(gy)))
            if pmap:
                e = pmap.extents
                inmap = (min(gx) >= e[0] and max(gx) <= e[2]
                         and min(gy) >= e[1] and max(gy) <= e[3])
                line += "  [%s]" % ("inside probe map" if inmap
                                    else "EXTENDS OUTSIDE PROBE MAP")
            print(line)
        print("  contents: %s" % ("EMPTY - safe to raster" if contents["empty"]
                                  else "HAS COPPER - do NOT raster (%s, %d track ends, %d vias)"
                                  % (", ".join(contents["footprints"]) or "no fps",
                                     contents["track_ends"], contents["vias"])))


def cmd_serve(args):
    from .server import create_app
    app = create_app(jobs_root=os.path.abspath(args.jobs_root))
    print("pcbmill UI on http://127.0.0.1:%d  (jobs root: %s)"
          % (args.port, args.jobs_root))
    app.run(host="127.0.0.1", port=args.port, debug=args.debug)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pcbmill",
                                 description="PCB mill pipeline cockpit")
    ap.add_argument("--job", help="job directory (default: cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("new", help="create a job directory")
    s.add_argument("dir")
    s.add_argument("--name")
    s.add_argument("--back", help="back-copper Gerber (B.Cu; never front=)")
    s.add_argument("--drill", help="ONE merged Excellon (MixedPlating)")
    s.add_argument("--pcb", help=".kicad_pcb for region tools (optional)")
    s.add_argument("--edge", help="Edge_Cuts Gerber (optional)")
    s.set_defaults(fn=cmd_new)

    s = sub.add_parser("input", help="set/replace one input file")
    s.add_argument("key", choices=["gerber_back", "drill", "kicad_pcb", "edge_cuts"])
    s.add_argument("file")
    s.set_defaults(fn=cmd_input)

    s = sub.add_parser("status", help="job + artifact staleness overview")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("runtimes", help="measured run time per program, "
                       "from HA's tormach cycle sensor, vs the estimate")
    s.add_argument("--date", help="local day to read, YYYY-MM-DD "
                   "(omit: show what is recorded)")
    s.add_argument("--from", dest="frm", help="window start HH:MM, local")
    s.add_argument("--to", help="window end HH:MM, local")
    s.add_argument("--min-seconds", type=float, default=10.0,
                   help="drop cycle spans shorter than this (default 10)")
    s.add_argument("--assign", help="state the mapping: '1=probe,2=back,3=-' "
                   "(span numbers as listed; - = not this job)")
    s.add_argument("--write", action="store_true",
                   help="record the runs in the job's runtimes.json")
    s.set_defaults(fn=cmd_runtimes)

    s = sub.add_parser("warmups", help="spindle warm-up log (machine-level, "
                       "from HA); --since D reads and logs HA history")
    s.add_argument("--since", help="read HA from this day, YYYY-MM-DD")
    s.add_argument("--until", help="to this day inclusive (default: now)")
    s.add_argument("--dry-run", action="store_true", help="list, do not log")
    s.add_argument("--last", type=int, default=10, help="entries to show")
    s.set_defaults(fn=cmd_warmups)

    s = sub.add_parser("drill-info", help="parse + display the drill file (FR2.2)")
    s.set_defaults(fn=cmd_drill_info)

    s = sub.add_parser("consolidate", help="drill size mapping + annulus check")
    s.set_defaults(fn=cmd_consolidate)

    s = sub.add_parser("clear", help="FR8: raster-clear a copper keepout "
                                     "region, then height-compensate it")
    s.add_argument("region", help="rule-area index from the .kicad_pcb, or 'all' "
                   "for one program clearing every area with one tool change")
    s.add_argument("--tool", type=float, required=True,
                   help="cutter diameter, inches")
    s.add_argument("--depth", type=float, required=True,
                   help="cut depth, inches (negative)")
    s.add_argument("--tool-number", type=int, default=None,
                   help="T number (default: tools.outline_t_number, only when "
                        "--tool is the outline cutter's diameter)")
    s.add_argument("--electrical", action="store_true",
                   help="cutter is touched off electrically on the copper: "
                        "no G37, no ETS bias")
    s.set_defaults(fn=cmd_clear)

    s = sub.add_parser("deploy", help="copy runnable G-code to machine.gcode_dir")
    s.add_argument("--dry-run", action="store_true",
                   help="print what would be copied, touch nothing")
    s.add_argument("--force", action="store_true",
                   help="deploy even though verification did not pass")
    s.set_defaults(fn=cmd_deploy)

    s = sub.add_parser("set", help="set a job parameter, e.g. cam.isolation_width 0.03")
    s.add_argument("param", help="group.key")
    s.add_argument("value")
    s.add_argument("--yes-i-know", action="store_true")
    s.set_defaults(fn=cmd_set)

    s = sub.add_parser("probe-gen", help="generate the probe program")
    s.add_argument("--replan", action="store_true", help="re-derive the grid")
    s.set_defaults(fn=cmd_probe_gen)

    s = sub.add_parser("probe-import", help="import probe-results.ngc + QA")
    s.add_argument("file", nargs="?")
    s.add_argument("--from-mill", action="store_true",
                   help="fetch the log from the controller over SSH first")
    s.set_defaults(fn=cmd_probe_import)

    s = sub.add_parser("probe-map", help="(re)draw probe/probe-map.svg: heights, "
                       "board edge, toolpath outside the map")
    s.set_defaults(fn=cmd_probe_map)

    s = sub.add_parser("touchoff", help="touch-off assistant (FR4.4)")
    s.set_defaults(fn=cmd_touchoff)

    s = sub.add_parser("frame", help="set fixed frame from the KiCad-page "
                                     "transform (FR5.3): x-offset=-MX, y-offset=MY")
    s.add_argument("mx", type=float, help="MX constant (board 1: 4.3372)")
    s.add_argument("my", type=float, help="MY constant (board 1: 3.2478)")
    s.add_argument("--dx", type=float, default=0.0,
                   help="blank placement delta X (G54 in, from DRO)")
    s.add_argument("--dy", type=float, default=0.0)
    s.add_argument("--verify", action="store_true",
                   help="prove drill G-code is byte-identical across "
                        "isolation widths")
    s.set_defaults(fn=cmd_frame)

    s = sub.add_parser("solve-offsets", help="measure-based placement solver "
                                             "(centres copper on the blank)")
    s.set_defaults(fn=cmd_solve_offsets)

    s = sub.add_parser("regen", help="regenerate ALL artifacts, then verify")
    s.add_argument("--quick", action="store_true", help="skip sliver render")
    s.set_defaults(fn=cmd_regen)

    s = sub.add_parser("verify", help="run the verification suite")
    s.add_argument("--quick", action="store_true", help="skip sliver render")
    s.set_defaults(fn=cmd_verify)

    s = sub.add_parser("runsheet", help="print + save the run sheet")
    s.set_defaults(fn=cmd_runsheet)

    s = sub.add_parser("tools", help="show the tool library")
    s.set_defaults(fn=cmd_tools)

    s = sub.add_parser("kerf", help="V-bit kerf at a zwork")
    s.add_argument("tool")
    s.add_argument("zwork", type=float)
    s.set_defaults(fn=cmd_kerf)

    s = sub.add_parser("feedcheck", help="chipload sanity for a feed")
    s.add_argument("feed", type=float)
    s.add_argument("--flutes", type=int, default=2)
    s.add_argument("--rpm", type=int, default=10000)
    s.set_defaults(fn=cmd_feedcheck)

    s = sub.add_parser("regions", help="rule-area browser (FR8)")
    s.set_defaults(fn=cmd_regions)

    s = sub.add_parser("serve", help="run the web UI")
    s.add_argument("--port", type=int, default=8337)
    s.add_argument("--jobs-root", default=os.path.expanduser("~/PCBMill"))
    s.add_argument("--debug", action="store_true")
    s.set_defaults(fn=cmd_serve)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
