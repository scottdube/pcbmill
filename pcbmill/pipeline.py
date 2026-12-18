"""The regeneration chain (FR1.3, FR6):

    millproject -> pcb2gcode -> post.py / postdrill.py -> outline ramp
                -> applymap.py x n

One action, always the full chain, always in order. The vendored scripts
are run exactly as proven; the only post-step the app adds is tool
RENUMBERING: post.py writes T600 (-> the job's isolation/outline T);
postdrill.py writes T605+ by position, renumbered to the tool library's
T for each drill size (issue 010).
"""

import os
import re
import subprocess
import sys
import time

from . import camconfig, outline as outline_mod
from .manifest import ARTIFACTS
from .toollib import ToolLibrary, drill_sizes_by_t

VENDOR = os.path.join(os.path.dirname(__file__), "vendor")
PY = sys.executable


class PipelineError(RuntimeError):
    pass


def _run(cmd, cwd, log_lines, timeout=600):
    log_lines.append("$ " + " ".join(cmd))
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          timeout=timeout)
    if proc.stdout:
        log_lines.extend(proc.stdout.rstrip().split("\n"))
    if proc.stderr:
        log_lines.extend(proc.stderr.rstrip().split("\n"))
    if proc.returncode != 0:
        raise PipelineError("%s failed (exit %d)\n%s\n%s"
                            % (cmd[0], proc.returncode,
                               proc.stdout[-1000:], proc.stderr[-1000:]))
    return proc


def _renumber(path, mapping):
    """Renumber T/H words (T, G43 H, G37 H) per {old: new}."""
    if not mapping or all(k == v for k, v in mapping.items()):
        return
    text = open(path).read()

    def sub_word(word, m_):
        n = int(m_.group(1))
        return "%s%d" % (word, mapping.get(n, n))

    text = re.sub(r"\bT(\d+)", lambda m_: sub_word("T", m_), text)
    text = re.sub(r"\bH(\d+)", lambda m_: sub_word("H", m_), text)
    with open(path, "w") as fh:
        fh.write(text)


def drill_t_map(drill_path, tool_library=None):
    """{T as postdrill wrote it: T of the library drill of that size}.

    postdrill.py numbers drills 605, 606, ... per size USED, so a job
    without the #56 drill got T606 for its 1/16 and every job got T607 for
    its 1/8 - which the library and PathPilot's tool table call T608
    (issue 010). The size comes from pcb2gcode's tool-change MSG; a size
    with no library drill is refused, never numbered by position."""
    lib = tool_library or ToolLibrary()
    sizes = drill_sizes_by_t(open(drill_path).read())
    mapping, used = {}, {}
    for t, d in sorted(sizes.items()):
        if d is None:
            raise PipelineError("drill program T%d has no 'Change tool bit "
                                "to drill size' message - cannot tell its "
                                "size" % t)
        try:
            tool = lib.drill_for(d)
        except LookupError as e:
            raise PipelineError("drill T%d (%g in): %s" % (t, d, e))
        new = int(tool["t_number"])
        if new in used:
            raise PipelineError("drills %g and %g in both map to library "
                                "T%d" % (used[new], d, new))
        used[new] = d
        mapping[t] = new
    return mapping


def regenerate(job, log=print, tool_library=None):
    """Run the full chain. Requires inputs; the applymap stages also
    require an imported probe map (skipped with a loud note otherwise)."""
    lines = []
    t0 = time.time()
    out_dir = job.path("out")
    os.makedirs(out_dir, exist_ok=True)

    # 1. millproject ------------------------------------------------------
    mp_text = camconfig.build_millproject(job)
    mp_path = job.artifact_path("millproject")
    with open(mp_path, "w") as fh:
        fh.write(mp_text)
    job.record_artifact("millproject")
    log("millproject written")

    # 2. pcb2gcode --------------------------------------------------------
    _run([camconfig.PCB2GCODE, "--config", os.path.relpath(mp_path, job.root)],
         job.root, lines)
    back = job.artifact_path("back")
    drill = job.artifact_path("drillfile")
    for f, name in ((back, "back"), (drill, "drill")):
        if not os.path.exists(f):
            raise PipelineError("pcb2gcode did not produce %s" % f)
    log("pcb2gcode ok")

    # 3. post.py / postdrill.py (vendored, run as proven) -----------------
    # The isolation cutter is touched off ELECTRICALLY on the copper and is
    # never re-measured on the ETS (+4.1 thou off the work frame, on a 2 thou
    # cut). Every other tool - drills, outline cutter - goes through G37.
    _run([PY, os.path.join(VENDOR, "post.py"),
          os.path.relpath(back, job.root), "--electrical"], job.root, lines)
    _run([PY, os.path.join(VENDOR, "postdrill.py"),
          os.path.relpath(drill, job.root)], job.root, lines)

    # renumber if the job wants different T-numbers than the scripts emit
    iso_t = job.params["tools"]["isolation_t_number"]
    _renumber(back, {600: iso_t})
    _renumber(drill, drill_t_map(drill, tool_library))

    outline = None
    if job.params["cam"].get("outline_enabled"):
        outline = job.artifact_path("outline")
        if os.path.exists(outline):
            _run([PY, os.path.join(VENDOR, "post.py"),
                  os.path.relpath(outline, job.root)], job.root, lines)
            _renumber(outline, {600: job.params["tools"]["outline_t_number"]})
            # pcb2gcode goes straight down to full depth and round once.
            # Ramp it, in passes, before applymap compensates it.
            cam = job.params["cam"]
            try:
                text, info = outline_mod.ramp_program(
                    open(outline).read(), depth=cam["zcut_outline"],
                    passes=cam["outline_passes"],
                    ramp_angle_deg=cam["outline_ramp_angle"],
                    ramp_feed=cam["outline_ramp_feed"],
                    cut_feed=cam["outline_feed"],
                    later_feed=cam["outline_feed"]
                    * cam.get("outline_later_feed_factor", 1.0))
            except outline_mod.OutlineError as e:
                raise PipelineError("outline ramp: %s" % e)
            with open(outline, "w") as fh:
                fh.write(text)
            lines.append(info["summary"])
        else:
            outline = None
            lines.append("NOTE: outline enabled but pcb2gcode produced none")

    job.record_artifact("back")
    job.record_artifact("drillfile")
    if outline:
        job.record_artifact("outline")
    log("post-processing ok")

    # 4. applymap.py per file --------------------------------------------
    pm = job.probe_map_path
    if not pm:
        lines.append("NO PROBE MAP IMPORTED - compensation SKIPPED. The job "
                     "cannot become ready without _comp files.")
        log("WARNING: no probe map; skipped applymap")
    else:
        mode = job.params["machine"].get("applymap_mode", "absolute")
        pairs = [(back, job.artifact_path("back_comp"), "back_comp"),
                 (drill, job.artifact_path("drill_comp"), "drill_comp")]
        if outline:
            pairs.append((outline, job.artifact_path("outline_comp"),
                          "outline_comp"))
        for src, dst, name in pairs:
            _run([PY, os.path.join(VENDOR, "applymap.py"),
                  "-m", os.path.relpath(pm, job.root),
                  "-i", os.path.relpath(src, job.root),
                  "-o", os.path.relpath(dst, job.root),
                  "--mode", mode], job.root, lines)
            job.record_artifact(name)
        log("applymap ok (%s mode)" % mode)

    lines.append("regeneration finished in %.1f s" % (time.time() - t0))
    with open(job.path("out/regen.log"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return lines
