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

* propose - matches spans to the job's programs. It never guesses: a span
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


def fetch_history(start, end, entities=(ENTITY_CYCLE, ENTITY_SPINDLE)):
    """{entity_id: [(datetime_utc, state), ...]} from HA's REST history."""
    import urllib.parse
    import urllib.request
    url, token = ha_config()
    q = urllib.parse.urlencode({
        "filter_entity_id": ",".join(entities),
        "end_time": end.astimezone(dt.timezone.utc).isoformat(),
        "minimal_response": "", "no_attributes": "",
    })
    req = urllib.request.Request(
        "%s/api/history/period/%s?%s"
        % (url, urllib.parse.quote(start.astimezone(dt.timezone.utc).isoformat()), q),
        headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    out = {}
    for series in data:
        if not series:
            continue
        eid = series[0]["entity_id"]
        out[eid] = [(parse_ts(s["last_changed"]), s["state"]) for s in series]
    return out


def parse_ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _on_intervals(series, end):
    """[(start, end)] where state == 'on'."""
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


def spans(history, end, min_seconds=10.0):
    """Cycle-on spans with spindle-on seconds; (kept, blips)."""
    cyc = _on_intervals(history.get(ENTITY_CYCLE, []), end)
    spin = _on_intervals(history.get(ENTITY_SPINDLE, []), end)
    kept, blips = [], []
    for a, b in cyc:
        sec = (b - a).total_seconds()
        sp = sum(max(0.0, (min(b, d) - max(a, c)).total_seconds())
                 for c, d in spin)
        rec = {"start": a, "end": b, "seconds": round(sec, 1),
               "spindle_s": round(sp, 1), "open": b == end}
        (kept if sec >= min_seconds else blips).append(rec)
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


def propose(span_list, estimates):
    """Match spans to programs. Returns (rows, problems).

    rows: one per span: {"i", "span", "program" or None, "ratio", "why"}.
    problems: reasons --write must refuse (ambiguity, unmatched spans).

    Probe spans each match "probe" if within the band (re-runs are real
    runs and are all recorded). Cutting spans align IN ORDER to the cutting
    programs (ORDER), each program at most once, maximising the number
    matched then the closeness of ratio. If any matched program has another
    cutting span in the window that also fits it, the result is AMBIGUOUS.
    """
    rows = [{"i": i + 1, "span": sp, "program": None, "ratio": None, "why": ""}
            for i, sp in enumerate(span_list)]
    problems = []

    est_s = {k: (e.get("seconds") if e.get("reliable") else None)
             for k, e in estimates.items()}

    for row in rows:
        sp = row["span"]
        if span_kind(sp) != "probe":
            continue
        if "probe" not in est_s:
            row["why"] = "no spindle, but the job has no probe program"
        elif _ratio_ok(sp["seconds"], est_s["probe"]):
            row["program"] = "probe"
            row["why"] = "no spindle; fits the probe estimate"
        else:
            row["why"] = ("no spindle, but %.2fx the probe estimate"
                          % (sp["seconds"] / est_s["probe"]) if est_s["probe"]
                          else "no spindle; probe estimate unavailable")

    cut_rows = [r for r in rows if span_kind(r["span"]) == "cut"]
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
            r["ratio"] = round(r["span"]["seconds"] / est_s[r["program"]], 3)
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


def record(job, matched, estimates, how):
    """Append runs; a run already recorded (same program + start) is
    replaced, so re-running the same window is idempotent."""
    data = load(job)
    data.setdefault("about", (
        "Measured run times of this job's programs. measured = "
        "binary_sensor.tormach_cycle_running on-span from Home Assistant "
        "(cycle start after the tool change to program end; blips under "
        "10 s dropped). estimate = pcbmill/runtime.py on the job's file "
        "at the time of recording (sha256 recorded)."))
    runs = data.setdefault("runs", [])
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for key, sp in matched:
        e = estimates[key]
        start = sp["start"].astimezone().isoformat(timespec="seconds")
        rec = {
            "program": key,
            "start": start,
            "end": sp["end"].astimezone().isoformat(timespec="seconds"),
            "measured_s": sp["seconds"],
            "spindle_s": sp["spindle_s"],
            "estimate_s": e.get("seconds"),
            "estimate_model": e.get("model"),
            "estimate_parts": e.get("parts"),
            "ratio": (round(sp["seconds"] / e["seconds"], 3)
                      if e.get("seconds") else None),
            "file": e.get("file"),
            "file_sha256": e.get("sha256"),
            "matched_by": how,
            "recorded": now,
        }
        runs[:] = [r for r in runs
                   if not (r["program"] == key and r["start"] == start)]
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


# ------------------------------------------------------------------ display

def fmt_dur(s):
    if s is None:
        return "-"
    s = int(round(s))
    return "%d:%02d" % (s // 60, s % 60) if s < 3600 else \
        "%d:%02d:%02d" % (s // 3600, (s % 3600) // 60, s % 60)


def fmt_clock(t):
    return t.astimezone().strftime("%H:%M:%S")
