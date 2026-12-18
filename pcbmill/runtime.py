"""Run times: estimated (from the G-code) vs measured (from the machine).

Why this exists (2026-12-18): asked how long the carrier job would take,
the only answer was path length / feed, and nobody remembered how long
flamebus took three days earlier. The machine's own record was sitting in
Home Assistant the whole time: `binary_sensor.tormach_cycle_running` is on
while a program runs, to the second. This module turns that history into
per-program measured times stored IN THE JOB (`runtimes.json`), next to the
estimate for the same file, so the next estimate can be checked against
what the last cut actually took.

Three parts:

* estimate_gcode / estimate_probe - the estimator. Cutting programs are
  path length / feed + rapids at the 1100MX's rapid rates + G4 dwells +
  a fixed time per G37. The probe program is a loop of G38 moves that a
  line-by-line reader cannot follow (it read 12 min for a 3.5 min run), so
  it is modelled from its own #-parameters instead.

* fetch_history / spans - HA history -> cycle-on spans with spindle time.
  Each M6 is followed by M0, which ends the cycle: the 1-4 s before it
  (G30, spindle stop dwell) shows as a short blip and the program proper
  starts on the next cycle start. Blips under min_seconds are dropped, so
  a measured time is "cycle start after the tool change to program end",
  which excludes the operator's tool change.

* propose - matches spans to the job's programs. First by NAME: HA's
  sensor.tormach_program holds the file each run used, so a span that ran
  <basename>_back_comp.ngc is the isolation, and the spindle warm-up or
  another job's file is left out. Only spans with no name (history from
  before that sensor, or a gap) are fitted by estimate. It never guesses: a span
  can only match a program whose estimate it is within RATIO_BAND of and
  whose kind agrees (the probe never runs the spindle; cutting programs
  do), and two spans that both fit one program make the whole proposal
  AMBIGUOUS, which `pcbmill runtimes --write` refuses without --assign.
"""

import datetime as dt
import hashlib
import json
import math
import os
import re
import time

from .gcodeio import WORD, strip_comments

# 1100MX rapid rates, in/min (Tormach spec: 300 X/Y, 230 Z). LinuxCNC
# limits a coordinated rapid by its slowest axis.
RAPID_XY_IPM = 300.0
RAPID_Z_IPM = 230.0

# One G37 (ETS measure: rapid to the setter, two-speed probe, retract).
# From flamebus 12-15: the outline's spindle came on 31 s after its cycle
# start, and G37 + G30 + a 1 s spindle-up dwell are all that sits in
# between. One measurement, so a model constant, not a fact.
G37_SECONDS = 28.0

# Probe program per-point overhead beyond the motion (G38 accel/latch,
# per-row LOGCLOSE/LOGAPPEND). CALIBRATED on flamebus 12-15 (two full runs,
# 208.6 and 210.8 s, 168 points): flamebus's probe ratio is ~1.0 by
# construction and proves nothing; the next job's probe ratio is the test.
PROBE_POINT_OVERHEAD_S = 0.27

ENTITY_CYCLE = "binary_sensor.tormach_cycle_running"
ENTITY_SPINDLE = "binary_sensor.tormach_spindle"
# The loaded program (state = file name, attribute path = full path). It
# flips to PathPilot's own subroutines (nc_subs/, subroutines/) during tool
# changes and G37; only paths under a gcode/ folder are user programs.
ENTITY_PROGRAM = "sensor.tormach_program"
ENTITY_RPM = "sensor.tormach_spindle_rpm"
# The plugin's events, payload as attributes; cycle_complete carries
# program + elapsed_s (its own whole-second count), kept as a cross-check.
ENTITY_EVENT = "sensor.tormach_last_event"

# PathPilot's warm-up (Examples/spindle_warmup.ngc): 1100MX 5 x 4 min
# stepping to 10k RPM, 20:00 (12-15: 19:59.5, 2200/4150/6100/8050/10000).
# Run before the first job after the machine sat; never part of a job.
WARMUP_FILE = "spindle_warmup.ngc"

# measured / estimated outside this band = not a match
RATIO_BAND = (0.6, 1.7)

STORE = "runtimes.json"


# ----------------------------------------------------------------- programs

# Canonical run order. Matching is ordered within the cutting programs, so
# this order is an assumption about how the job is run: isolation first,
# outline last.
ORDER = ["probe", "back", "drill", "clear", "outline"]

LABELS = {
    "probe": "Probe grid",
    "back": "Isolation",
    "drill": "Drill",
    "clear": "Keepout clear",
    "outline": "Outline",
}


def job_programs(job):
    """[(key, abs path)] for every runnable program the job has, in ORDER.

    Clear is `<basename>_clear_comp.ngc` (`pcbmill clear all`, the one
    deploy ships); single-area clears (`clear_areaN_comp.ngc`) each get
    their own key `clear-areaN`.
    """
    out = []
    p = job.artifact_path("probe_program")
    if os.path.exists(p):
        out.append(("probe", p))
    # Before probing there are no _comp files; the uncompensated program has
    # the same XY path, so it gives the same estimate (status shows the file).
    for key, art, raw in (("back", "back_comp", "back"),
                          ("drill", "drill_comp", "drillfile")):
        for a in (art, raw):
            p = job.artifact_path(a)
            if os.path.exists(p):
                out.append((key, p))
                break
    clear_all = job.path("out/%s_clear_comp.ngc" % job.basename)
    if os.path.exists(clear_all):
        out.append(("clear", clear_all))
    outdir = job.path("out")
    if os.path.isdir(outdir):
        for name in sorted(os.listdir(outdir)):
            m = re.match(r"clear_area(\d+)_comp\.ngc$", name)
            if m:
                out.append(("clear-area%s" % m.group(1), os.path.join(outdir, name)))
    if job.params["cam"].get("outline_enabled"):
        for a in ("outline_comp", "outline"):
            p = job.artifact_path(a)
            if os.path.exists(p):
                out.append(("outline", p))
                break
    return out


def deployed_name(job, key):
    """The file name a program runs under on the controller (deploy.py)."""
    b = job.basename
    if key == "probe":
        return "%s_probe.ngc" % b
    if key.startswith("clear-area"):
        return "clear_area%s_comp.ngc" % key[len("clear-area"):]
    art = {"back": "back_comp", "drill": "drill_comp", "outline": "outline_comp",
           "clear": "clear_comp"}.get(key, key)
    return "%s_%s.ngc" % (b, art)


def label(key):
    if key.startswith("clear-area"):
        return "Clear area %s" % key[len("clear-area"):]
    return LABELS.get(key, key)


def kind(key):
    return "probe" if key == "probe" else "cut"


def _order_index(key):
    base = "clear" if key.startswith("clear") else key
    return ORDER.index(base) if base in ORDER else len(ORDER)


# ---------------------------------------------------------------- estimator

def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def estimate_gcode(path):
    """Seconds to run a straight-line program (pcb2gcode/applymap output).

    Feed moves: length / F (arcs by their arc length). Rapids: slowest
    axis at RAPID_XY/RAPID_Z. G4 P dwells (seconds). G37: G37_SECONDS each.
    Not modelled: acceleration (it shows as ratio > 1 on short-segment
    programs such as the raster clear), G30 travel, M6/M0 (the operator's
    time, outside the measured span anyway).
    """
    x = y = z = 0.0
    motion = 0
    feed = None
    t_feed = t_rapid = t_dwell = 0.0
    len_feed = len_rapid = 0.0
    g37 = m6 = 0
    with open(path, errors="replace") as fh:
        for raw in fh:
            code = strip_comments(raw).upper()
            if not code.strip():
                continue
            words = [(w.group(1).upper(), float(w.group(2)))
                     for w in WORD.finditer(code)]
            gs = [v for k, v in words if k == "G"]
            ms = [v for k, v in words if k == "M"]
            d = {k: v for k, v in words if k not in ("G", "M")}
            if 6 in ms:
                m6 += 1
            if "F" in d:
                feed = d["F"]
            if any(abs(g - 37) < 1e-6 for g in gs):
                g37 += 1
                continue
            if any(abs(g - 4) < 1e-6 for g in gs):
                t_dwell += d.get("P", 0.0)
                continue
            if any(abs(g - 30) < 1e-6 or abs(g - 28) < 1e-6 for g in gs):
                continue
            for g in gs:
                if g in (0, 1, 2, 3):
                    motion = int(g)
            if not any(k in d for k in "XYZ"):
                continue
            nx, ny, nz = d.get("X", x), d.get("Y", y), d.get("Z", z)
            dx, dy, dz = nx - x, ny - y, nz - z
            if motion == 0:
                t_rapid += max(abs(dx) / RAPID_XY_IPM, abs(dy) / RAPID_XY_IPM,
                               abs(dz) / RAPID_Z_IPM) * 60.0
                len_rapid += math.hypot(dx, dy)
            else:
                if motion in (2, 3) and ("I" in d or "J" in d):
                    i, j = d.get("I", 0.0), d.get("J", 0.0)
                    r = math.hypot(i, j)
                    cx, cy = x + i, y + j
                    a0 = math.atan2(y - cy, x - cx)
                    a1 = math.atan2(ny - cy, nx - cx)
                    sweep = (a0 - a1) if motion == 2 else (a1 - a0)
                    sweep %= 2 * math.pi
                    if sweep < 1e-9:
                        sweep = 2 * math.pi
                    seg = math.hypot(r * sweep, dz)
                else:
                    seg = math.sqrt(dx * dx + dy * dy + dz * dz)
                len_feed += seg
                if feed:
                    t_feed += seg / feed * 60.0
            x, y, z = nx, ny, nz
    total = t_feed + t_rapid + t_dwell + g37 * G37_SECONDS
    return {
        "seconds": round(total, 1),
        "model": "gcode",
        "reliable": True,
        "parts": {"feed_s": round(t_feed, 1), "rapid_s": round(t_rapid, 1),
                  "dwell_s": round(t_dwell, 1), "g37": g37,
                  "g37_s": round(g37 * G37_SECONDS, 1), "m6": m6,
                  "feed_in": round(len_feed, 2), "rapid_in": round(len_rapid, 2)},
    }


def _probe_config(path):
    """#1..#8 and the probe F from a smartprobe program's config section."""
    cfg = {}
    with open(path, errors="replace") as fh:
        for raw in fh:
            s = raw.split("(")[0].strip().upper()
            m = re.match(r"#(\d+)\s*=\s*(-?[\d.]+)$", s)
            if m and int(m.group(1)) <= 8:
                cfg[int(m.group(1))] = float(m.group(2))
            m = re.match(r"F\s*([\d.]+)$", s)
            if m and "F" not in cfg:
                cfg["F"] = float(m.group(1))
            if "END CONFIGURATION" in raw.upper():
                break
    return cfg


def estimate_probe(path, copper_z=0.0):
    """Model the smartprobe loop from its own parameters.

    Per row: rapid Y, one G38.2 from #7 down to the copper, then x_count-1
    probing traverses of #2 at F (G38.3) each followed by a contact-length
    G38.2; G0 back to #7 at the row end. Plus PROBE_POINT_OVERHEAD_S per
    point (calibrated, see above). copper_z: where the copper sits in the
    probe's frame (the map mean if one is imported; 0 otherwise).
    """
    c = _probe_config(path)
    need = (1, 2, 3, 4, 5, 6, 7, "F")
    if any(k not in c for k in need):
        return {"seconds": None, "model": "probe", "reliable": False,
                "parts": {"error": "could not read #1-#7/F from the program"}}
    f = c["F"]
    nx, ny = int(c[3]), int(c[6])
    z7 = c[7]
    traverse_s = ny * (nx - 1) * c[2] / f * 60.0
    descend_s = ny * (z7 - copper_z) / f * 60.0
    # rapids: G0 Z#7 at each row end, G0 Y to the next row, and the final
    # G0 X#1 Y#4 home (from the far X end when the row count is odd).
    x_span = (nx - 1) * c[2] if ny % 2 else 0.0
    rapid_s = (ny * (z7 - copper_z) / RAPID_Z_IPM
               + (ny - 1) * c[5] / RAPID_XY_IPM
               + max(x_span, (ny - 1) * c[5]) / RAPID_XY_IPM) * 60.0
    overhead_s = nx * ny * PROBE_POINT_OVERHEAD_S
    total = traverse_s + descend_s + rapid_s + overhead_s
    return {
        "seconds": round(total, 1),
        "model": "probe",
        "reliable": True,
        "parts": {"points": nx * ny, "traverse_s": round(traverse_s, 1),
                  "descend_s": round(descend_s, 1), "rapid_s": round(rapid_s, 1),
                  "overhead_s": round(overhead_s, 1),
                  "overhead_per_point_s": PROBE_POINT_OVERHEAD_S,
                  "calibrated_on": "flamebus 2026-12-15"},
    }


def estimate(job, key, path):
    if key == "probe":
        zc = 0.0
        pm = job.data.get("probe_map") or {}
        qa = pm.get("qa") or {}
        z = qa.get("z") or {}
        if isinstance(z.get("mean"), (int, float)):
            zc = z["mean"]
        e = estimate_probe(path, copper_z=zc)
    else:
        e = estimate_gcode(path)
    e["file"] = os.path.relpath(path, job.root)
    e["sha256"] = _sha256(path)
    return e


# --------------------------------------------------------------- HA history

def ha_config():
    """(url, token) for SLN Home Assistant. Neither lives in this repo.

    url: $PCBMILL_HA_URL, else "url" in ~/.pcbmill/ha.json.
    token: the env var named by "token_env" in that file (default HA_TOKEN).
    """
    cfg = {}
    p = os.path.expanduser("~/.pcbmill/ha.json")
    if os.path.exists(p):
        with open(p) as fh:
            cfg = json.load(fh)
    url = os.environ.get("PCBMILL_HA_URL") or cfg.get("url")
    token_env = cfg.get("token_env", "HA_TOKEN")
    token = os.environ.get(token_env)
    if not url:
        raise RuntimeError("no Home Assistant URL: set PCBMILL_HA_URL or put "
                           '{"url": "http://<ha>:8123"} in ~/.pcbmill/ha.json')
    if not token:
        raise RuntimeError("$%s is not set (a long-lived token for the HA that "
                           "has %s)" % (token_env, ENTITY_CYCLE))
    return url.rstrip("/"), token


def _ha_get(path, params):
    import urllib.parse
    import urllib.request
    url, token = ha_config()
    req = urllib.request.Request(
        "%s%s?%s" % (url, path, urllib.parse.urlencode(params)),
        headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _period(start):
    import urllib.parse
    return "/api/history/period/" + urllib.parse.quote(
        start.astimezone(dt.timezone.utc).isoformat())


def fetch_history(start, end):
    """{entity_id: [(datetime_utc, state), ...]} from HA's REST history.

    ENTITY_PROGRAM comes as [(t, file, path)] and from 12 h before start,
    so a program loaded well before the window is still known.
    """
    end_utc = end.astimezone(dt.timezone.utc).isoformat()
    out = {}
    data = _ha_get(_period(start), {
        "filter_entity_id": ",".join((ENTITY_CYCLE, ENTITY_SPINDLE, ENTITY_RPM)),
        "end_time": end_utc, "minimal_response": "", "no_attributes": ""})
    for series in data:
        if series:
            out[series[0]["entity_id"]] = [(parse_ts(x["last_changed"]), x["state"])
                                           for x in series]
    data = _ha_get(_period(start - dt.timedelta(hours=12)), {
        "filter_entity_id": ",".join((ENTITY_PROGRAM, ENTITY_EVENT)),
        "end_time": end_utc})
    for series in data:
        if not series:
            continue
        eid = series[0]["entity_id"]
        if eid == ENTITY_PROGRAM:
            out[eid] = [(parse_ts(x["last_changed"]), x["state"],
                         (x.get("attributes") or {}).get("path") or "")
                        for x in series]
        else:
            out[eid] = [(parse_ts(x["last_changed"]), x["state"],
                         x.get("attributes") or {}) for x in series]
    return out


def plugin_elapsed(events, end):
    """elapsed_s of the plugin's cycle_complete at this span's end, if any."""
    for t, state, attrs in events or []:
        if state == "cycle_complete" and abs((t - end).total_seconds()) <= 3:
            v = attrs.get("elapsed_s")
            return float(v) if isinstance(v, (int, float)) else None
    return None


def max_rpm(rpm_series, a, b):
    best = None
    for t, st in rpm_series or []:
        if a - dt.timedelta(seconds=1) <= t <= b:
            try:
                v = float(st)
            except ValueError:
                continue
            best = v if best is None else max(best, v)
    return best


def program_at(series, when):
    """File name of the user program loaded at `when` (None if unknown)."""
    name = None
    for t, state, path in series or []:
        if t > when + dt.timedelta(seconds=1):
            break
        if "/gcode/" in path and state.lower().endswith((".ngc", ".nc", ".tap")):
            name = state
    return name


def warmup_staircase(rpm_series, a, b):
    """True if the RPM climbs through >= 4 rising steps to >= 9000 inside
    [a, b]: the warm-up's signature, for spans with no program name."""
    levels = []
    for t, st in rpm_series or []:
        if t < a - dt.timedelta(seconds=1) or t > b:
            continue
        try:
            v = float(st)
        except ValueError:
            continue
        if v > 0 and (not levels or v != levels[-1]):
            levels.append(v)
    rising = sum(1 for x, y in zip(levels, levels[1:]) if y > x)
    return rising >= 4 and bool(levels) and max(levels) >= 9000


def parse_ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# HA marks the sensors unavailable/unknown when the MQTT link or HA blips;
# the machine keeps running. A blip this short with the same state on both
# sides is bridged (12-18 08:51:22: under 1 s, mid warm-up, spindle kept
# stepping). Longer gaps end the span: the state is not known.
BRIDGE_GAP_S = 120.0


def _clean(series):
    """Drop unavailable/unknown stretches <= BRIDGE_GAP_S; return
    (series, {time_of_gap: seconds}) with the gaps that were bridged."""
    out, gaps = [], {}
    i = 0
    while i < len(series):
        t, st = series[i][0], series[i][1]
        if st in ("unavailable", "unknown"):
            j = i
            while j < len(series) and series[j][1] in ("unavailable", "unknown"):
                j += 1
            if j < len(series) and out and \
                    (series[j][0] - t).total_seconds() <= BRIDGE_GAP_S:
                gaps[t] = (series[j][0] - t).total_seconds()
                i = j
                continue
        out.append(series[i])
        i += 1
    return out, gaps


def _on_intervals(series, end, gaps_out=None):
    """[(start, end)] where state == 'on' (short sensor gaps bridged)."""
    series, gaps = _clean(list(series))
    if gaps_out is not None:
        gaps_out.update(gaps)
    out = []
    on_at = None
    for t, st in series:
        if st == "on" and on_at is None:
            on_at = t
        elif st != "on" and on_at is not None:
            out.append((on_at, t))
            on_at = None
    if on_at is not None:
        out.append((on_at, end))
    return out


PROMPT_FILE = "prompt.ngc"
EVENT_TOL_S = 3.0


def _event_at(events, name, when, tol=EVENT_TOL_S):
    return any(st == name and abs((t - when).total_seconds()) <= tol
               for t, st, _ in events or [])


def _resumed(events, prev_end, next_start):
    """True if the cycle that ended at prev_end was PAUSED (M0 after a
    manual tool change, or a feed hold) and the one starting at next_start
    RESUMED it: two pieces of one run. A cycle_complete, or a fresh
    cycle_start, makes them separate runs."""
    return (_event_at(events, "cycle_paused", prev_end)
            and _event_at(events, "cycle_resumed", next_start)
            and not _event_at(events, "cycle_complete", prev_end))


def prompt_intervals(program_series, end):
    """[(a, b)] while PathPilot's manual tool-change prompt (prompt.ngc) was
    the active program: the operator swapping bits, with the cycle still
    'running'. Carrier 12-18 drill: 3:12 and 1:41 of its 9:41."""
    out = []
    series = list(program_series or [])
    for i, (t, state, _path) in enumerate(series):
        if state == PROMPT_FILE:
            b = series[i + 1][0] if i + 1 < len(series) else end
            out.append((t, b))
    return out


def _overlap(intervals, a, b):
    return sum(max(0.0, (min(b, d) - max(a, c)).total_seconds())
               for c, d in intervals)


def spans(history, end, min_seconds=10.0):
    """Program runs from the cycle sensor; (kept, blips).

    One run can be several cycle_running pieces: PathPilot drops the cycle
    at the M0 after each manual tool change, so carrier's 3-drill program
    (12-18) read as 3 spans. Pieces joined by the plugin's cycle_paused /
    cycle_resumed are merged into one run (issue: runtimes x3, 2026-12-18).

    Per run: cycle_s = cycle-on time summed over its pieces; prompt_s = the
    part of that spent at the tool-change prompt (the operator, not the
    machine); seconds = cycle_s - prompt_s, the machine time the estimate
    models and the ratio uses; wall_s = first start to last end (pauses
    included); plugin_elapsed_s = the plugin's own figure for the run."""
    gaps = {}
    cyc = _on_intervals(history.get(ENTITY_CYCLE, []), end, gaps)
    spin = _on_intervals(history.get(ENTITY_SPINDLE, []), end)
    events = history.get(ENTITY_EVENT)
    prog = history.get(ENTITY_PROGRAM)
    prompts = prompt_intervals(prog, end)

    groups = []                       # [[pieces], file]
    for a, b in cyc:
        f = program_at(prog, a)
        if groups and _resumed(events, groups[-1][0][-1][1], a) and (
                f is None or groups[-1][1] is None or f == groups[-1][1]):
            groups[-1][0].append((a, b))
            groups[-1][1] = groups[-1][1] or f
        else:
            groups.append([[(a, b)], f])

    kept, blips = [], []
    for pieces, fname in groups:
        a, b = pieces[0][0], pieces[-1][1]
        cycle_s = sum((d - c).total_seconds() for c, d in pieces)
        prompt_s = sum(_overlap(prompts, c, d) for c, d in pieces)
        sp = sum(_overlap(spin, c, d) for c, d in pieces)
        first_a, first_b = pieces[0]
        rec = {"start": a, "end": b,
               "seconds": round(cycle_s - prompt_s, 1),
               "cycle_s": round(cycle_s, 1),
               "prompt_s": round(prompt_s, 1),
               "wall_s": round((b - a).total_seconds(), 1),
               "pieces": len(pieces),
               "spindle_s": round(sp, 1), "open": b == end, "file": fname,
               "warmup": (fname == WARMUP_FILE if fname else
                          warmup_staircase(history.get(ENTITY_RPM), a, b)),
               "max_rpm": max_rpm(history.get(ENTITY_RPM), a, b),
               "sensor_gap_s": round(sum(v for k, v in gaps.items()
                                         if a <= k <= b), 1),
               "plugin_elapsed_s": plugin_elapsed(events, b)}
        (kept if cycle_s >= min_seconds else blips).append(rec)
    return kept, blips


# ----------------------------------------------------------------- matching

def _ratio_ok(measured, est):
    if not est:
        return False
    r = measured / est
    return RATIO_BAND[0] <= r <= RATIO_BAND[1]


def span_kind(sp):
    # The probe program never starts the spindle; every cutting program
    # runs it for most of its length.
    return "probe" if sp["spindle_s"] < 1.0 else "cut"


def propose(span_list, estimates, names=None):
    """Match spans to programs. Returns (rows, problems).

    rows: one per span: {"i", "span", "program" or None, "ratio", "why"}.
    problems: reasons --write must refuse (ambiguity, unmatched spans).

    Probe spans each match "probe" if within the band (re-runs are real
    runs and are all recorded). Cutting spans align IN ORDER to the cutting
    programs (ORDER), each program at most once, maximising the number
    matched then the closeness of ratio. If any matched program has another
    cutting span in the window that also fits it, the result is AMBIGUOUS.
    """
    rows = [{"i": i + 1, "span": sp, "program": None, "ratio": None, "why": "",
             "how": None, "excluded": None}
            for i, sp in enumerate(span_list)]
    problems = []

    # 1. By name: HA's sensor.tormach_program says which file ran. A
    #    warm-up or another job's file is simply not this job: excluded,
    #    not a problem. Only spans with no name fall through to fitting.
    by_file = {v: k for k, v in (names or {}).items()}
    for row in rows:
        sp = row["span"]
        if sp.get("warmup"):
            row["excluded"] = "warmup"
            row["why"] = ("spindle warm-up (%s)" % sp["file"] if sp.get("file")
                          else "spindle warm-up (RPM staircase)")
        elif sp.get("file") and sp["file"] in by_file:
            row["program"] = by_file[sp["file"]]
            row["how"] = "file"
            row["why"] = "ran %s" % sp["file"]
        elif sp.get("file"):
            row["excluded"] = "other"
            row["why"] = "not this job: %s" % sp["file"]
    pending = [r for r in rows if not r["program"] and not r["excluded"]]

    est_s = {k: (e.get("seconds") if e.get("reliable") else None)
             for k, e in estimates.items()}

    for row in pending:
        sp = row["span"]
        if span_kind(sp) != "probe":
            continue
        if "probe" not in est_s:
            row["why"] = "no spindle, but the job has no probe program"
        elif _ratio_ok(sp["seconds"], est_s["probe"]):
            row["program"] = "probe"
            row["how"] = "estimate"
            row["why"] = "no spindle; fits the probe estimate"
        else:
            row["why"] = ("no spindle, but %.2fx the probe estimate"
                          % (sp["seconds"] / est_s["probe"]) if est_s["probe"]
                          else "no spindle; probe estimate unavailable")

    cut_rows = [r for r in pending if span_kind(r["span"]) == "cut"]
    progs = sorted([k for k in estimates if kind(k) == "cut"], key=_order_index)

    # DP over (span i, program j): ordered, each used at most once.
    n, m = len(cut_rows), len(progs)

    def fits(i, j):
        return _ratio_ok(cut_rows[i]["span"]["seconds"], est_s.get(progs[j]))

    def cost(i, j):
        return abs(math.log(cut_rows[i]["span"]["seconds"] / est_s[progs[j]]))

    def align(forbid=None):
        memo = {}

        def solve(i, j):
            if i == n or j == m:
                return (0, 0.0, [])
            if (i, j) in memo:
                return memo[(i, j)]
            opts = [solve(i + 1, j), solve(i, j + 1)]   # skip span / program
            if fits(i, j) and (i, j) != forbid:
                c = solve(i + 1, j + 1)
                opts.append((c[0] + 1, c[1] + cost(i, j), [(i, j)] + c[2]))
            memo[(i, j)] = max(opts, key=lambda o: (o[0], -o[1]))
            return memo[(i, j)]
        return solve(0, 0)

    count, _, pairs = align()
    for i, j in pairs:
        r = cut_rows[i]
        r["program"] = progs[j]
        r["how"] = "estimate"
        r["why"] = "spindle; in order; fits the estimate"
    # Ambiguous = some other ordered assignment matches just as many spans
    # without this pair, i.e. order + estimate did not decide it. (Two
    # spans fitting one program is fine when order rules one of them out.)
    for i, j in pairs:
        alt_count, _, alt = align(forbid=(i, j))
        if alt_count == count:
            others = [cut_rows[a]["i"] for a, b in alt
                      if b == j] or [cut_rows[a]["i"] for a, b in alt
                                     if a != i and (a, b) not in pairs]
            problems.append(
                "AMBIGUOUS: span %d is %s by the best fit, but %s fits as "
                "well - order and estimate do not decide it"
                % (cut_rows[i]["i"], progs[j],
                   ("span %s" % ", ".join(map(str, others))) if others
                   else "another assignment"))
    for r in cut_rows:
        if r["program"] is None and not r["why"]:
            r["why"] = "spindle, but fits no remaining cutting program"

    for r in rows:
        if r["program"]:
            e = est_s.get(r["program"])
            r["ratio"] = round(r["span"]["seconds"] / e, 3) if e else None
        elif r["excluded"]:
            pass
        else:
            problems.append("span %d (%s, %s) is unmatched: %s"
                            % (r["i"], fmt_clock(r["span"]["start"]),
                               fmt_dur(r["span"]["seconds"]), r["why"]))
        if r["span"].get("open"):
            problems.append("span %d was still running at the end of the window"
                            % r["i"])
    return rows, problems


def parse_assign(text, n_spans, valid_keys):
    """'1=probe,2=probe,3=back,4=-' -> {1: 'probe', ..., 4: None}."""
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError("bad --assign item %r (want N=program)" % part)
        a, b = part.split("=", 1)
        i = int(a)
        if not 1 <= i <= n_spans:
            raise ValueError("span %d does not exist (1..%d)" % (i, n_spans))
        b = b.strip()
        if b in ("-", "skip", "none"):
            out[i] = None
        elif b in valid_keys:
            out[i] = b
        else:
            raise ValueError("%r is not a program of this job (%s)"
                             % (b, ", ".join(valid_keys)))
    return out


# -------------------------------------------------------------------- store

def store_path(job):
    return job.path(STORE)


def load(job):
    p = store_path(job)
    if not os.path.exists(p):
        return {"runs": []}
    with open(p) as fh:
        return json.load(fh)


def save(job, data):
    p = store_path(job)
    tmp = p + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, p)


ABOUT = (
    "Measured run times of this job's programs, from Home Assistant. A run "
    "is one program from cycle start to cycle_complete; PathPilot drops "
    "binary_sensor.tormach_cycle_running at the M0 after each manual tool "
    "change, so a run can be several pieces (merged when the plugin's "
    "cycle_paused/cycle_resumed join them). cycle_s = cycle-on time over "
    "the pieces; prompt_s = time at the tool-change prompt (prompt.ngc: the "
    "operator swapping bits); measured_s = cycle_s - prompt_s, the machine "
    "time the estimate models and the ratio uses; wall_s = first start to "
    "last end; plugin_elapsed_s = the plugin's cycle_complete elapsed_s "
    "(wall clock from the first cycle start). Blips under 10 s that no "
    "pause/resume joins to a run are dropped. ran_file = "
    "sensor.tormach_program at the start; matched_by file | estimate | "
    "assign. estimate = pcbmill/runtime.py on the job's file at the time "
    "of recording (sha256 recorded).")


def record(job, matched, estimates, how):
    """matched: [(key, span) or (key, span, how)]."""
    """Append runs; a run already recorded (same program + start) is
    replaced, so re-running the same window is idempotent."""
    data = load(job)
    data["about"] = ABOUT
    runs = data.setdefault("runs", [])
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for item in matched:
        key, sp = item[0], item[1]
        by = item[2] if len(item) > 2 and item[2] else how
        e = estimates[key]
        start = sp["start"].astimezone().isoformat(timespec="seconds")
        end = sp["end"].astimezone().isoformat(timespec="seconds")
        rec = {
            "program": key,
            "start": start,
            "end": end,
            "measured_s": sp["seconds"],
            "cycle_s": sp.get("cycle_s", sp["seconds"]),
            "prompt_s": sp.get("prompt_s", 0.0),
            "wall_s": sp.get("wall_s", sp["seconds"]),
            "pieces": sp.get("pieces", 1),
            "spindle_s": sp["spindle_s"],
            "estimate_s": e.get("seconds"),
            "estimate_model": e.get("model"),
            "estimate_parts": e.get("parts"),
            "ratio": (round(sp["seconds"] / e["seconds"], 3)
                      if e.get("seconds") else None),
            "file": e.get("file"),
            "file_sha256": e.get("sha256"),
            "ran_file": sp.get("file"),
            "plugin_elapsed_s": sp.get("plugin_elapsed_s"),
            "matched_by": by,
            "recorded": now,
        }
        # replace any run of this program this one overlaps: re-recording
        # a window is idempotent, and a run once stored as pieces is
        # replaced by the merged run
        runs[:] = [r for r in runs
                   if not (r["program"] == key
                           and parse_ts(r["start"]) <= sp["end"]
                           and parse_ts(r["end"]) >= sp["start"])]
        runs.append(rec)
    runs.sort(key=lambda r: r["start"])
    save(job, data)
    return data


def summary(job):
    """Per program: current estimate, latest measured run, run count."""
    progs = job_programs(job)
    data = load(job)
    out = []
    seen = set()
    for key, path in progs:
        seen.add(key)
        e = estimate(job, key, path)
        runs = [r for r in data.get("runs", []) if r["program"] == key]
        last = runs[-1] if runs else None
        out.append({
            "program": key, "label": label(key), "file": os.path.basename(path),
            "estimate_s": e.get("seconds"), "estimate": e,
            "measured_s": last["measured_s"] if last else None,
            "measured_on": last["start"] if last else None,
            "ratio": (round(last["measured_s"] / e["seconds"], 3)
                      if last and e.get("seconds") else None),
            "file_changed": bool(last and last.get("file_sha256")
                                 and last["file_sha256"] != e["sha256"]),
            "runs": len(runs),
        })
    # runs recorded for programs the job no longer has
    for r in data.get("runs", []):
        if r["program"] not in seen:
            seen.add(r["program"])
            runs = [x for x in data["runs"] if x["program"] == r["program"]]
            last = runs[-1]
            out.append({"program": r["program"], "label": label(r["program"]),
                        "file": os.path.basename(last.get("file") or "-"),
                        "estimate_s": last.get("estimate_s"), "estimate": None,
                        "measured_s": last["measured_s"],
                        "measured_on": last["start"], "ratio": last.get("ratio"),
                        "file_changed": False, "runs": len(runs)})
    return out


# ----------------------------------------------------------- warm-up log

# The warm-up belongs to the machine, not a job (Scott, 2026-12-18: "should
# be trackable"), so it is logged outside every job, next to tools.json.
WARMUP_LOG = os.path.expanduser("~/.pcbmill/warmups.json")
WARMUP_FULL_S = 1200.0          # 5 x 4 min
WARMUP_FULL_TOL_S = 15.0        # 12-15 read 1199.5 s


def warmup_entry(sp):
    full = sp["seconds"] >= WARMUP_FULL_S - WARMUP_FULL_TOL_S
    return {
        "date": sp["start"].astimezone().date().isoformat(),
        "start": sp["start"].astimezone().isoformat(timespec="seconds"),
        "end": sp["end"].astimezone().isoformat(timespec="seconds"),
        "seconds": sp["seconds"],
        "full": full,
        "max_rpm": sp.get("max_rpm"),
        "plugin_elapsed_s": sp.get("plugin_elapsed_s"),
        "file": sp.get("file"),
        "identified_by": "file" if sp.get("file") else "rpm staircase",
        "sensor_gap_s": sp.get("sensor_gap_s") or 0.0,
    }


def load_warmups(path=None):
    path = path or WARMUP_LOG
    if not os.path.exists(path):
        return {"warmups": []}
    with open(path) as fh:
        return json.load(fh)


def log_warmups(span_list, path=None):
    """Add finished warm-up spans to the machine log (idempotent on start).
    Returns the number new."""
    path = path or WARMUP_LOG
    data = load_warmups(path)
    data.setdefault("about", (
        "Spindle warm-ups on the 1100MX (PathPilot spindle_warmup.ngc, "
        "5 x 4 min to 10k RPM = 20:00), from Home Assistant's tormach "
        "sensors via pcbmill. full = ran >= 19:45. Machine-level: not "
        "part of any job."))
    have = {w["start"] for w in data.setdefault("warmups", [])}
    new = 0
    for sp in span_list:
        if not sp.get("warmup") or sp.get("open"):
            continue
        e = warmup_entry(sp)
        if e["start"] in have:
            continue
        data["warmups"].append(e)
        have.add(e["start"])
        new += 1
    data["warmups"].sort(key=lambda w: w["start"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return new


def warmup_before(when, path=None):
    """The last logged warm-up that ended before `when` on the same local
    day, or None. `when`: aware datetime or ISO string."""
    if isinstance(when, str):
        when = dt.datetime.fromisoformat(when)
    day = when.astimezone().date().isoformat()
    hits = [w for w in load_warmups(path).get("warmups", [])
            if w["date"] == day and dt.datetime.fromisoformat(w["end"]) <= when]
    full = [w for w in hits if w["full"]]     # an aborted try then a full run
    return (full or hits)[-1] if hits else None


def last_warmup(path=None):
    ws = load_warmups(path).get("warmups", [])
    return ws[-1] if ws else None


def warmup_text(w):
    return "%s %s-%s  %s%s%s" % (
        w["date"], w["start"][11:16], w["end"][11:16], fmt_dur(w["seconds"]),
        "  full" if w["full"] else "  CUT SHORT (under 19:45)",
        "  max %d RPM" % w["max_rpm"] if w.get("max_rpm") else "")


# ------------------------------------------------------------------ display

def fmt_dur(s):
    if s is None:
        return "-"
    s = int(round(s))
    return "%d:%02d" % (s // 60, s % 60) if s < 3600 else \
        "%d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)


def fmt_clock(t):
    return t.astimezone().strftime("%H:%M:%S")
