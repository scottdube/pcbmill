"""Run sheet (FR9): printable per-job operator document."""

import os
import time

from . import runtime
from .gcodeio import GCodeAnalysis
from .toollib import drill_sizes_by_t
from .probegen import ProbeMap


def build(job):
    """Returns the run sheet as a dict; render with to_text()/to_html()."""
    p = job.params
    cam = p["cam"]
    tools = p["tools"]
    m = p["machine"]

    # Estimate per program from runtime.py (path / feed + rapids + G37),
    # and the latest measured run from the job's runtimes.json. The old
    # "path / feed x 1.4 corner factor" read 29 min for flamebus's isolation;
    # it took 21:15 (2026-12-15), 1.03x the new estimate.
    times = {r["program"]: r for r in runtime.summary(job)}

    def timing(key):
        t = times.get(key) or {}
        est = t.get("estimate_s")
        return {
            "estimate_txt": runtime.fmt_dur(est) if est else None,
            "measured_txt": (runtime.fmt_dur(t["measured_s"])
                             if t.get("measured_s") else None),
            "runtime_min": round(est / 60.0, 1) if est else None,
            "estimate_s": est,
            "measured_s": t.get("measured_s"),
            "measured_on": (t.get("measured_on") or "")[:10] or None,
            "ratio": t.get("ratio"),
            "runs": t.get("runs", 0),
            "file_changed": t.get("file_changed", False),
        }

    ops = []
    probe_prog = job.artifact_path("probe_program")
    if os.path.exists(probe_prog):
        ops.append({
            "op": "Probe the blank",
            "file": os.path.basename(probe_prog),
            "sha256": (job.data["artifacts"].get("probe_program") or {}).get("sha256", "-"),
            "tool": "Probe", "t_number": m["probe_tool"],
            "touch_off": "probe loaded as T%d/H%d" % (m["probe_tool"], m["probe_h"]),
            "note": "Z0 = electrical touch on the COPPER; run smartprobe, then IMPORT probe-results.ngc into the job",
            **timing("probe"),
        })

    def add_gcode_op(art, label, tool_label, t_number, touch_off, key,
                     path=None, sha=None):
        path = path or job.artifact_path(art)
        if not os.path.exists(path):
            return
        rec = job.data["artifacts"].get(art) or {}
        ops.append({
            "op": label,
            "file": os.path.basename(path),
            "sha256": sha or rec.get("sha256", "UNRECORDED"),
            "tool": tool_label, "t_number": t_number,
            "touch_off": touch_off,
            "note": "",
            **timing(key),
        })

    add_gcode_op("back_comp", "Isolation milling",
                 tools["isolation_tool"], tools["isolation_t_number"],
                 "ELECTRICAL touch-off - MANDATORY for the isolation cutter "
                 "(ETS reads +%.1f thou high vs work frame)"
                 % (m["ets_frame_offset_in"] * 1000),
                 "back")
    # T per size as written (the library's numbers, issue 010)
    drill_path = job.artifact_path("drill_comp")
    drill_ts = (drill_sizes_by_t(open(drill_path).read())
                if os.path.exists(drill_path) else {})
    add_gcode_op("drill_comp", "Drilling",
                 "drills " + (", ".join("T%d = %g in" % (t, d)
                                        for t, d in sorted(drill_ts.items())
                                        if d is not None) or "-"),
                 "/".join(str(t) for t in sorted(drill_ts)) or "-",
                 "G37/ETS in-program (acceptable for drills)",
                 "drill")
    clear = job.path("out/%s_clear_comp.ngc" % job.basename)
    if os.path.exists(clear):
        # T number as written: clear's --tool-number may differ from outline's
        clear_t = (GCodeAnalysis(clear).tools or [tools["outline_t_number"]])[0]
        add_gcode_op(None, "Keepout clear", "flat end mill (pcbmill clear all)",
                     clear_t,
                     "as written in the program header (G37 + ETS-bias depth, "
                     "or electrical)", "clear", path=clear,
                     sha=runtime._sha256(clear))
    if cam.get("outline_enabled"):
        add_gcode_op("outline_comp", "Outline / edge cuts",
                     "profile cutter, ramped %d-pass, later laps x%g feed"
                     % (cam["outline_passes"], cam.get("outline_later_feed_factor", 1.0)),
                     tools["outline_t_number"],
                     "G37/ETS in-program (4.1 thou bias is nothing on a through cut)",
                     "outline")

    touch = None
    if job.probe_map_path and os.path.exists(job.probe_map_path):
        try:
            touch = ProbeMap(job.probe_map_path).touch_off()
        except ValueError:
            touch = None

    preflight = [
        "Tool length is NOT 0.0000 for every tool in the job",
        "G54 unchanged since probing (do not re-touch-off between ops)",
        "#7 (probe Z safety, %.3f) clears the work and clamps" % p["probe"]["z_safe"],
        "Probe loaded as T%d for probing ops" % m["probe_tool"],
        "ETS position set + spindle nose referenced since last Z reference "
        "(required by G37 in the drill program)",
        "Verification suite is GREEN (job ready)",
    ]

    return {
        "job": job.data["name"],
        "generated": time.strftime("%Y-%m-%d %H:%M"),
        "ready": bool((job.data.get("verification") or {}).get("ready")),
        "ops": ops,
        "touch_off": touch,
        "preflight": preflight,
    }


def runtime_text(op):
    """'est 20:36  measured 21:15 on 2026-12-15 (1.03x)'"""
    est = op.get("estimate_s")
    t = "est %s" % (runtime.fmt_dur(est) if est else "-")
    if op.get("measured_s"):
        t += "   measured %s on %s (%.2fx%s)%s" % (
            runtime.fmt_dur(op["measured_s"]), op["measured_on"],
            op["ratio"] or 0,
            ", %d runs, latest" % op["runs"] if op.get("runs", 0) > 1 else "",
            "  file changed since" if op.get("file_changed") else "")
    else:
        t += "   measured: none yet (pcbmill runtimes --date ...)"
    return t


def to_text(sheet):
    L = []
    L.append("RUN SHEET - %s        (generated %s)" % (sheet["job"], sheet["generated"]))
    L.append("job ready: %s" % ("YES" if sheet["ready"] else "NO - DO NOT CUT"))
    L.append("")
    L.append("OPERATIONS (in order)")
    for i, op in enumerate(sheet["ops"], 1):
        L.append("%d. %s" % (i, op["op"]))
        L.append("   file      : %s" % op["file"])
        L.append("   sha256    : %s" % op["sha256"][:16])
        L.append("   tool      : %s   T%s" % (op["tool"], op["t_number"]))
        L.append("   touch-off : %s" % op["touch_off"])
        L.append("   runtime   : " + runtime_text(op))
        if op["note"]:
            L.append("   note      : %s" % op["note"])
        L.append("")
    if sheet["touch_off"]:
        L.append("TOUCH-OFF (from the probe map - fail-safe highest node)")
        for line in sheet["touch_off"]["instructions"]:
            L.append("   " + line)
        L.append("")
    L.append("PRE-FLIGHT")
    for item in sheet["preflight"]:
        L.append("   [ ] " + item)
    L.append("")
    return "\n".join(L)
