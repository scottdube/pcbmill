"""Copy runnable G-code to the machine (FR7.11).

The share is the last point at which pcbmill can tell the difference between
a verified job and a broken one. Once a file is on /Volumes/Tormach/gcode it
is indistinguishable from any other file, and the next thing that happens to
it is cycle start. So deploy is gated on the persisted verification result
rather than being a plain copy.

Naming on the share is flat: <basename>_<op>.ngc. The out/ artifacts already
carry that shape ({basename}_back_comp.ngc etc); only the probe program needs
renaming, since it lives at probe/smartprobe_job.ngc inside the job.

Overwriting a file PathPilot currently has loaded is safe: it detects the
change and prompts

    "File changed on disk.  Reload?"   [CANCEL] [OK]

leaving the operator in control. Confirmed on the machine 2026-08-13. So
there is deliberately no overwrite guard here - adding one would trade a
real prompt at the console for a false obstacle at the laptop.
"""

import os
import shutil

# Artifacts that are actually run on the machine. The uncompensated back /
# drillfile / outline are intermediates - deploying them just invites loading
# the wrong file at the console.
RUNNABLE = ["back_comp", "drill_comp", "outline_comp"]

# `pcbmill clear all` output (2026-12-14). Not a regen artifact, so verify's
# staleness check does not cover it: plan() ships it only if it was written
# after the current probe map, i.e. compensated against the map in use.
CLEAR_ALL = "out/%s_clear_comp.ngc"


class DeployError(Exception):
    pass


def plan(job):
    """Return [(source_abs, dest_name, gated), ...] without touching disk.

    gated=False for the probe program. It is not a cutting program, and it
    can never satisfy the verification gate by construction: verify needs
    regen, regen needs the height map, and the height map needs this very
    file to have been run on the machine. Gating it would make --force the
    only way to ship it, which trains people to reach for --force on the one
    file where the guard matters least - and the habit carries over to the
    files where it matters most.

    Raises DeployError if nothing runnable exists yet.
    """
    items = []

    probe = job.artifact_path("probe_program")
    if os.path.exists(probe):
        items.append((probe, "%s_probe.ngc" % job.basename, False))

    for name in RUNNABLE:
        path = job.artifact_path(name)
        if os.path.exists(path):
            items.append((path, os.path.basename(path), True))

    clear = job.path(CLEAR_ALL % job.basename)
    if os.path.exists(clear):
        pm = job.probe_map_path
        if pm and os.path.exists(pm) and os.path.getmtime(clear) < os.path.getmtime(pm):
            raise DeployError(
                "%s is older than the probe map - re-run 'pcbmill clear all ...' "
                "so it is compensated against this map" % os.path.basename(clear))
        items.append((clear, os.path.basename(clear), True))

    if not items:
        raise DeployError(
            "nothing to deploy: no probe program and no compensated output.\n"
            "  run 'pcbmill probe-gen' first, or 'pcbmill regen' after "
            "importing a probe map")
    return items


def check_ready(job):
    """None if the job verified clean, else the reason it didn't."""
    v = job.data.get("verification") or {}
    if not v:
        return "job has never been verified - run 'pcbmill verify'"
    if not v.get("ready"):
        fails = [c["id"] for c in v.get("checks", [])
                 if c.get("status") == "FAIL"]
        return ("verification FAILED (checks: %s) - run 'pcbmill verify'"
                % (", ".join(str(f) for f in fails) or "see report"))
    return None


def deploy(job, force=False, dry_run=False, log=print):
    """Copy the runnable set to params["machine"]["gcode_dir"]."""
    dest_dir = job.params["machine"].get("gcode_dir")
    if not dest_dir:
        raise DeployError("machine.gcode_dir is not set")

    items = plan(job)
    skipped = []

    # The gate means "do not CUT unverified G-code". It applies to the
    # cutting programs only; see plan() for why the probe program is exempt.
    reason = check_ready(job)
    if reason:
        if force:
            log("WARNING: %s" % reason)
            log("WARNING: deploying cutting programs anyway - --force given")
        else:
            skipped = [i for i in items if i[2]]
            items = [i for i in items if not i[2]]
            if not items:
                raise DeployError(
                    "%s\n  refusing to put unverified cutting G-code on the "
                    "machine.\n  override with --force if you know what you "
                    "are doing" % reason)

    if dry_run:
        log("would copy to %s:" % dest_dir)
        for src, name, _ in items:
            log("  cp %s %s" % (src, os.path.join(dest_dir, name)))
        for _, name, _ in skipped:
            log("  SKIP %s - %s" % (name, reason))
        return {"written": [n for _, n, _ in items],
                "skipped": [n for _, n, _ in skipped]}

    # Fail loudly on an unmounted share rather than silently creating a plain
    # local directory at the mountpoint, which looks identical afterwards and
    # means the machine never sees the files.
    if not os.path.isdir(dest_dir):
        raise DeployError(
            "%s is not a mounted directory.\n"
            "  mount the Tormach SMB share, or set a different destination:\n"
            "    pcbmill set machine.gcode_dir <path>" % dest_dir)

    written = []
    for src, name, _ in items:
        dest = os.path.join(dest_dir, name)
        existed = os.path.exists(dest)
        shutil.copyfile(src, dest)
        log("  %s %s" % ("overwrote" if existed else "wrote    ", dest))
        written.append(name)

    log("")
    log("deployed %d file(s) to %s" % (len(written), dest_dir))
    log("PathPilot will prompt to reload any of these it already has open.")
    if skipped:
        log("")
        log("NOT deployed - %s:" % reason)
        for _, name, _ in skipped:
            log("  SKIPPED %s" % name)
        log("run 'pcbmill verify' and deploy again before cutting")
    return {"written": written, "skipped": [n for _, n, _ in skipped]}
