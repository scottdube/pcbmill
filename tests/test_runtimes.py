"""Run-time estimates and measured-span matching (runtime.py, 2026-12-18).

The matcher's job is to never silently guess: on 2026-12-15 an unrelated
20:00 spindle cycle at 09:25 fit flamebus's isolation estimate (20:36) as
well as the real 21:15 run at 12:18 did. The spans below are that day's,
from SLN HA.
"""

import datetime as dt

import pytest

from pcbmill import probegen, runtime
from pcbmill.auxgen import clear_t_number

EST = dt.timezone(dt.timedelta(hours=-5))


def t(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return dt.datetime(2026, 12, 15, h, m, s, tzinfo=EST)


def span(a, b, spindle):
    return {"start": t(a), "end": t(b),
            "seconds": (t(b) - t(a)).total_seconds(),
            "spindle_s": spindle, "open": False}


# flamebus estimates as computed from its files (seconds)
ESTIMATES = {k: {"seconds": v, "reliable": True} for k, v in
             {"probe": 210.9, "back": 1235.7, "drill": 33.2,
              "clear": 154.0, "outline": 108.0}.items()}

FLAMEBUS = [
    span("10:57:38", "11:01:06", 0),
    span("11:51:02", "11:54:33", 0),
    span("12:18:08", "12:39:23", 1274),
    span("12:40:32", "12:43:43", 189),
    span("12:44:26", "12:46:29", 91),
]
OTHER_JOB = span("09:25:31", "09:45:30", 1199)


def test_flamebus_window_matches_cleanly():
    rows, problems = runtime.propose(FLAMEBUS, ESTIMATES)
    assert problems == []
    assert [r["program"] for r in rows] == ["probe", "probe", "back",
                                            "clear", "outline"]
    assert rows[2]["ratio"] == pytest.approx(1.032, abs=0.002)


def test_whole_day_is_ambiguous_not_guessed():
    rows, problems = runtime.propose([OTHER_JOB] + FLAMEBUS, ESTIMATES)
    assert any(p.startswith("AMBIGUOUS") and "back" in p for p in problems)


def test_order_settles_two_spans_that_fit_one_program():
    # outline's 2:03 also fits clear's 2:34 estimate; order rules it out
    rows, problems = runtime.propose(FLAMEBUS[3:], ESTIMATES)
    assert [r["program"] for r in rows] == ["clear", "outline"]
    assert problems == []


def test_span_far_off_every_estimate_is_unmatched_and_reported():
    rows, problems = runtime.propose([span("13:00:00", "14:30:00", 5400)],
                                     ESTIMATES)
    assert rows[0]["program"] is None
    assert any("unmatched" in p for p in problems)


def test_spindle_span_never_matches_the_probe():
    # a 3:30 cut is the probe's length, but the probe never runs the spindle
    rows, _ = runtime.propose([span("13:00:00", "13:03:30", 200)],
                              {"probe": ESTIMATES["probe"]})
    assert rows[0]["program"] is None


def test_spans_drop_blips_and_count_spindle():
    hist = {
        runtime.ENTITY_CYCLE: [(t("12:18:02"), "on"), (t("12:18:05"), "off"),
                               (t("12:18:08"), "on"), (t("12:39:23"), "off")],
        runtime.ENTITY_SPINDLE: [(t("12:18:08"), "on"), (t("12:39:22"), "off")],
    }
    kept, blips = runtime.spans(hist, t("13:00:00"))
    assert len(kept) == 1 and len(blips) == 1
    assert kept[0]["seconds"] == 1275.0
    assert kept[0]["spindle_s"] == 1274.0


def test_assign_must_name_real_spans_and_programs():
    assert runtime.parse_assign("1=probe,2=-", 2, ["probe"]) == {1: "probe", 2: None}
    with pytest.raises(ValueError):
        runtime.parse_assign("3=probe", 2, ["probe"])
    with pytest.raises(ValueError):
        runtime.parse_assign("1=isolation", 2, ["probe", "back"])


def test_gcode_estimate_feed_rapid_dwell_g37(tmp_path):
    p = tmp_path / "x.ngc"
    p.write_text("G20 G90\nG0 X3 Y0\nG4 P2\nG37 H615\n"
                 "G1 Z-0.01 F5\nG1 X3 Y1 F10\nG3 X4 Y2 I0 J1\n")
    e = runtime.estimate_gcode(str(p))["parts"]
    assert e["rapid_s"] == pytest.approx(0.6)          # 3 in at 300 ipm
    assert e["dwell_s"] == 2.0 and e["g37"] == 1
    # 0.01 at 5 + 1 in at 10 + quarter circle r=1 at 10
    want = (0.01 / 5 + 1 / 10 + (3.14159265 / 2) / 10) * 60
    assert e["feed_s"] == pytest.approx(want, abs=0.1)


def test_probe_estimate_reads_the_program(tmp_path):
    out = tmp_path / "probe.ngc"
    probegen.generate_program({"x_start": 0.05, "x_step": 0.16, "x_count": 28,
                               "y_start": 0.12, "y_step": 0.15, "y_count": 6,
                               "z_safe": 0.25, "z_limit": -0.05}, str(out))
    e = runtime.estimate_probe(str(out), copper_z=-0.0084)
    # flamebus 12-15 measured 208.6 and 210.8 s (the overhead is fitted to it)
    assert e["reliable"] and e["seconds"] == pytest.approx(209.7, rel=0.03)
    assert e["parts"]["points"] == 168


def test_clear_borrows_outline_t_only_for_the_outline_cutter():
    tools, cam = {"outline_t_number": 615}, {"outline_tool_diameter": 0.0945}
    assert clear_t_number(0.0945, tools, cam) == 615
    assert clear_t_number(0.125, tools, cam, given=610) == 610
    with pytest.raises(ValueError):
        clear_t_number(0.125, tools, cam)


# --- by name (sensor.tormach_program) and the spindle warm-up -------------

NAMES = {"probe": "flamebus_probe.ngc", "back": "flamebus_back_comp.ngc",
         "drill": "flamebus_drill_comp.ngc", "clear": "flamebus_clear_comp.ngc",
         "outline": "flamebus_outline_comp.ngc"}
NC = "/home/operator/gcode/NAS/gcode/"
SUB = "/home/operator/v2.14.4/configs/tormach_mill/nc_subs/"


def named(sp, f):
    return dict(sp, file=f, warmup=f == runtime.WARMUP_FILE)


def test_whole_day_records_by_name_and_skips_the_warmup():
    # Scott, 12-18: the 09:25 20:00 run "is probably the spindle warm up";
    # HA's program sensor says spindle_warmup.ngc
    day = ([named(OTHER_JOB, "spindle_warmup.ngc")]
           + [named(sp, NAMES[k]) for sp, k in
              zip(FLAMEBUS, ["probe", "probe", "back", "clear", "outline"])])
    rows, problems = runtime.propose(day, ESTIMATES, NAMES)
    assert problems == []
    assert rows[0]["program"] is None and rows[0]["excluded"] == "warmup"
    assert [r["program"] for r in rows[1:]] == ["probe", "probe", "back",
                                                "clear", "outline"]
    assert {r["how"] for r in rows[1:]} == {"file"}


def test_another_jobs_file_is_excluded_not_matched():
    # 20:00 of spindle fits flamebus's isolation, but it ran desklrd's file
    rows, problems = runtime.propose(
        [named(OTHER_JOB, "desklrd_back_comp.ngc")], ESTIMATES, NAMES)
    assert rows[0]["program"] is None and rows[0]["excluded"] == "other"
    assert problems == []


def test_warmup_without_a_name_is_known_by_its_rpm_staircase():
    rpm = [(t("09:25:31"), "2200"), (t("09:29:31"), "4150"),
           (t("09:33:31"), "6100"), (t("09:37:31"), "8050"),
           (t("09:41:30"), "10000"), (t("09:45:30"), "0")]
    hist = {runtime.ENTITY_CYCLE: [(t("09:25:31"), "on"), (t("09:45:30"), "off")],
            runtime.ENTITY_SPINDLE: [(t("09:25:31"), "on"), (t("09:45:30"), "off")],
            runtime.ENTITY_RPM: rpm}
    kept, _ = runtime.spans(hist, t("10:00:00"))
    assert kept[0]["file"] is None and kept[0]["warmup"] is True
    # a real cut at one speed is not a warm-up
    hist[runtime.ENTITY_RPM] = [(t("09:25:31"), "10000"), (t("09:45:30"), "0")]
    kept, _ = runtime.spans(hist, t("10:00:00"))
    assert kept[0]["warmup"] is False


def test_unnamed_spans_still_refuse_real_ambiguity():
    # no program names (older history): fitting by estimate, as before
    rows, problems = runtime.propose([OTHER_JOB] + FLAMEBUS, ESTIMATES, NAMES)
    assert any(p.startswith("AMBIGUOUS") for p in problems)


def test_program_at_skips_pathpilot_subroutines():
    series = [(t("12:17:02"), "flamebus_back_comp.ngc", NC + "flamebus_back_comp.ngc"),
              (t("12:18:02"), "tormach_tool_change.ngc", SUB + "tormach_tool_change.ngc")]
    assert runtime.program_at(series, t("12:18:08")) == "flamebus_back_comp.ngc"
    assert runtime.program_at(series, t("12:00:00")) is None


# --- machine warm-up log (Scott 12-18: "should be trackable") -------------

def warm(a, b, full_rpm=True):
    sp = span(a, b, (t(b) - t(a)).total_seconds())
    return dict(sp, file="spindle_warmup.ngc", warmup=True,
                max_rpm=10000.0 if full_rpm else 6100.0, plugin_elapsed_s=None)


def test_warmup_log_is_idempotent_and_flags_full(tmp_path):
    log = str(tmp_path / "warmups.json")
    spans_ = [warm("09:25:31", "09:45:30"), warm("08:00:00", "08:00:14"),
              dict(warm("10:00:00", "10:05:00"), open=True),
              named(FLAMEBUS[2], "flamebus_back_comp.ngc")]
    assert runtime.log_warmups(spans_, log) == 2       # open + job run skipped
    assert runtime.log_warmups(spans_, log) == 0       # same starts: no dupes
    ws = runtime.load_warmups(log)["warmups"]
    assert [w["full"] for w in ws] == [False, True]    # sorted by start
    assert ws[1]["seconds"] == 1199.0


def test_warmup_before_a_run_same_day_prefers_the_full_one(tmp_path):
    log = str(tmp_path / "warmups.json")
    runtime.log_warmups([warm("08:00:00", "08:20:00"),
                         warm("09:00:00", "09:00:14")], log)
    w = runtime.warmup_before(t("10:57:38"), log)
    assert w["start"].startswith("2026-12-15T08:00") and w["full"]
    assert runtime.warmup_before(t("07:00:00"), log) is None
    nextday = t("10:00:00") + dt.timedelta(days=1)
    assert runtime.warmup_before(nextday, log) is None


def test_short_ha_sensor_gap_does_not_split_a_run():
    # 12-18 08:51:22: HA lost the sensors for under a second mid warm-up
    cyc = [(t("08:39:03"), "on"), (t("08:51:22"), "unavailable"),
           (t("08:51:22"), "unknown"), (t("08:51:23"), "on"),
           (t("08:59:03"), "off")]
    kept, _ = runtime.spans({runtime.ENTITY_CYCLE: cyc}, t("09:30:00"))
    assert len(kept) == 1 and kept[0]["seconds"] == 1200.0
    assert kept[0]["sensor_gap_s"] == 1.0
    # a long gap is not bridged: the state is not known
    cyc[3] = (t("08:55:00"), "on")
    kept, _ = runtime.spans({runtime.ENTITY_CYCLE: cyc}, t("09:30:00"))
    assert len(kept) == 2


def test_plugin_elapsed_is_read_from_cycle_complete():
    ev = [(t("09:25:31"), "cycle_start", {"program": "spindle_warmup.ngc"}),
          (t("09:45:30"), "cycle_complete", {"elapsed_s": 1200,
                                             "program": "spindle_warmup.ngc"})]
    assert runtime.plugin_elapsed(ev, t("09:45:30")) == 1200.0
    assert runtime.plugin_elapsed(ev, t("10:00:00")) is None


# ---- carrier 12-18 drill: one run, four cycle pieces (SLN HA, verbatim) ----
# PathPilot drops cycle_running at the M0 after each manual tool change;
# Scott swaps the bit at prompt.ngc, which runs INSIDE a piece. runtimes
# first recorded this as 3 runs, the last "0:39, ratio 0.23".

DRILL = "carrier_drill_comp.ngc"
GC = "/home/operator/gcode/NAS/gcode/"
SUB = "/home/operator/v2.14.4/configs/tormach_mill/nc_subs/"


def carrier_drill_history(fresh_start_at_3=False):
    cyc = [(t("12:33:00"), "off"), (t("12:33:53"), "on"), (t("12:33:54"), "off"),
           (t("12:33:55"), "on"), (t("12:39:44"), "off"),
           (t("12:39:49"), "on"), (t("12:43:01"), "off"),
           (t("12:43:02"), "on"), (t("12:43:41"), "off")]
    spin = [(t("12:33:00"), "off"), (t("12:34:34"), "on"), (t("12:36:30"), "off"),
            (t("12:40:20"), "on"), (t("12:41:19"), "off"),
            (t("12:43:30"), "on"), (t("12:43:40"), "off")]
    prog = [(t("12:33:53"), "tormach_tool_change.ngc", SUB + "tormach_tool_change.ngc"),
            (t("12:33:54"), DRILL, GC + DRILL),
            (t("12:33:55"), "g371remap.ngc", "/s/g371remap.ngc"),
            (t("12:34:29"), "tormach_tool_change.ngc", SUB + "tormach_tool_change.ngc"),
            (t("12:36:31"), "prompt.ngc", SUB + "prompt.ngc"),
            (t("12:39:43"), "tormach_tool_change.ngc", SUB + "tormach_tool_change.ngc"),
            (t("12:39:44"), DRILL, GC + DRILL),
            (t("12:39:49"), "g371remap.ngc", "/s/g371remap.ngc"),
            (t("12:40:11"), "tormach_tool_change.ngc", SUB + "tormach_tool_change.ngc"),
            (t("12:41:20"), "prompt.ngc", SUB + "prompt.ngc"),
            (t("12:43:01"), DRILL, GC + DRILL),
            (t("12:43:02"), "g371remap.ngc", "/s/g371remap.ngc"),
            (t("12:43:25"), DRILL, GC + DRILL)]
    ev = [(t("12:33:52"), "cycle_start", {}),
          (t("12:33:54"), "cycle_paused", {"program": DRILL}),
          (t("12:33:55"), "cycle_resumed", {}),
          (t("12:39:44"), "cycle_paused", {"program": DRILL}),
          (t("12:39:49"), "cycle_resumed", {}),
          (t("12:43:01"), "cycle_paused", {"program": DRILL}),
          (t("12:43:02"), "cycle_start" if fresh_start_at_3 else "cycle_resumed", {}),
          (t("12:43:41"), "cycle_complete", {"elapsed_s": 588, "program": DRILL})]
    return {runtime.ENTITY_CYCLE: cyc, runtime.ENTITY_SPINDLE: spin,
            runtime.ENTITY_PROGRAM: prog, runtime.ENTITY_EVENT: ev}


def test_tool_change_pieces_are_one_run_rated_on_machine_time():
    kept, blips = runtime.spans(carrier_drill_history(), t("13:00:00"))
    assert blips == [] and len(kept) == 1
    r = kept[0]
    assert r["file"] == DRILL and r["pieces"] == 4
    assert r["start"] == t("12:33:53") and r["end"] == t("12:43:41")
    assert r["cycle_s"] == 1 + 349 + 192 + 39
    assert r["prompt_s"] == (192 + 101)            # 3:12 + 1:41 at prompt.ngc
    assert r["seconds"] == r["cycle_s"] - r["prompt_s"]
    assert r["wall_s"] == 588 and r["plugin_elapsed_s"] == 588.0
    assert r["spindle_s"] == 116 + 59 + 10
    rows, problems = runtime.propose(kept, {"drill": {"seconds": 171.7,
                                                      "reliable": True}},
                                     names={"drill": DRILL})
    assert problems == []
    assert rows[0]["program"] == "drill"
    assert rows[0]["ratio"] == pytest.approx(288 / 171.7, abs=0.002)


def test_a_fresh_cycle_start_is_a_separate_run():
    # paused, then a cycle_start (reset and re-run), not a resume
    kept, _ = runtime.spans(carrier_drill_history(fresh_start_at_3=True),
                            t("13:00:00"))
    assert [k["pieces"] for k in kept] == [3, 1]
    assert kept[0]["plugin_elapsed_s"] is None
    assert kept[1]["plugin_elapsed_s"] == 588.0


def test_merged_run_replaces_the_pieces_recorded_before(tmp_path):
    class J:
        def path(self, rel):
            return str(tmp_path / rel)
    est = {"drill": {"seconds": 171.7, "file": "out/d.ngc", "sha256": "x"}}
    old = [span("12:33:55", "12:39:44", 116), span("12:39:49", "12:43:01", 59),
           span("12:43:02", "12:43:41", 10)]
    runtime.record(J(), [("drill", s) for s in old], est, "file")
    assert len(runtime.load(J())["runs"]) == 3
    kept, _ = runtime.spans(carrier_drill_history(), t("13:00:00"))
    data = runtime.record(J(), [("drill", kept[0])], est, "file")
    assert len(data["runs"]) == 1
    run = data["runs"][0]
    assert run["pieces"] == 4 and run["wall_s"] == 588
    assert run["measured_s"] == 288 and run["cycle_s"] == 581
    assert run["ratio"] == pytest.approx(288 / 171.7, abs=0.001)
    # idempotent
    data = runtime.record(J(), [("drill", kept[0])], est, "file")
    assert len(data["runs"]) == 1
