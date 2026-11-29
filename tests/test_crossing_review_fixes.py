"""Regressions for the independent review of PR #95 (five P2, two P3). Synthetic data only."""
import dataclasses
import io
import json
import sys
from collections import Counter, deque

import pytest

from tests.crossing_synthetic import build, candidates, crossing_time, reasons, rejected, run
from tools.crossing import cli
from tools.crossing.detector import Config, Detector, Dist, Recent, Reservoir
from tools.crossing.lmu_raw import number, read
from tools.crossing.model import ClockObs, ScoringObs, SessionMeta, TelemetryObs, VehicleObs
from tools.crossing.stats import summary


# ---------------------------------------------------------------- P2-01 bounded memory
def retained(detector):
    """Every long-lived container of the detector with its size."""
    sizes = {}
    for name, value in vars(detector).items():
        if isinstance(value, (list, dict, set, deque, Counter)):
            sizes[name] = len(value)
        elif isinstance(value, (Reservoir, Dist)):
            sizes[name] = len(value.items)
        elif isinstance(value, Recent):
            sizes[name] = len(value.keys)
    return sizes


def test_every_retained_structure_stays_bounded_far_beyond_max_records():
    config = Config(max_records=3, sample_size=8, max_points=8, seen_window=4, telemetry_buffer=64, max_pending=4)
    crossings = tuple(5.0 * k for k in range(1, 101))
    detector, report = run(build(crossings, end=crossings[-1] + 5.0), config)
    assert report["counts"]["diagnostic_candidates"] == 100                       # exact counter, not a sample
    sizes = retained(detector)
    allowed = {"crossings": 3, "wraps": 3, "tel": 64, "tel_ls_changes": 64, "pair_log": 128}
    for name, size in sizes.items():
        limit = 40 if isinstance(getattr(detector, name), Counter) else allowed.get(name, 8 + 4)  # fixed vocabularies
        assert size <= limit, (name, size, sizes)             # nothing grows with the 100 laps
    assert report["input"]["records_omitted"] == 97 and report["input"]["wraps_omitted"] == 97
    width = report["interval"]["width_s_candidates"]
    assert width["n"] == 100 and width["sample_size"] == 8 and width["sample_exact"] is False
    assert width["min"] is not None and width["max"] >= width["median"]          # exact extremes survive sampling
    for key in ("unfiltered", "filtered", "reference_comparable"):
        block = report["dispersion"][key]
        assert block["population_n"] == 100 and block["sample_size"] == 8 and block["sample_exact"] is False
    assert "reservoir" in report["statistics"]["sampling"] and report["config"]["sample_size"] == 8


def test_small_populations_are_reported_as_exact():
    _, report = run(build((10.0, 20.0, 30.0)))
    assert report["interval"]["width_s_candidates"]["sample_exact"] is True
    assert report["dispersion"]["filtered"]["sample_exact"] is True


def test_duplicate_lap_detection_is_limited_to_the_segment_and_window_and_says_so():
    seen = Recent(3)
    assert [seen.seen(k) for k in (1, 2, 3, 1)] == [False, False, False, True]
    assert [seen.seen(k) for k in (4, 1)] == [False, False]                      # 1 fell out of the window of 3
    assert len(seen.keys) == len(seen.order) == 3
    _, report = run(build((10.0,)))
    assert "never across segments" in report["statistics"]["duplicate_lap_detection"]


def test_layout_and_player_inventories_are_capped_and_the_overflow_is_counted():
    detector = Detector(Config(max_layouts=2, max_players=2))
    for i in range(20):
        detector.feed(SessionMeta(float(i), f"Circuit {i}", 5000.0 + i))
        vehicle = VehicleObs(100 + i, 0, -1.0, 10.0, 0.0, 0.0, False)
        detector.feed(ScoringObs(i + 0.5, float(i), "Race", 100 + i, (vehicle,)))
    detector.finish()
    report = detector.report()
    assert len(report["provenance"]["layout"]["keys_seen"]) == 2 and report["input"]["layouts_omitted"] == 18
    assert len(report["provenance"]["vehicle"]["scoring_player_keys_seen"]) == 2
    assert report["input"]["player_keys_omitted"] == 18
    assert report["provenance"]["layout"]["layout_changes"] == 19                 # the count itself stays exact


def test_reservoir_is_deterministic_and_keeps_exact_extremes():
    def fill():
        dist = Dist(5, 42)
        for value in range(1000):
            dist.add(float(value))
        return dist

    first, second = fill(), fill()
    assert first.items == second.items and len(first.items) == 5
    report = first.report()
    assert (report["n"], report["min"], report["max"], report["mean"]) == (1000, 0.0, 999.0, 499.5)


# ---------------------------------------------------------------- P2-02 same-tick conflicts
def with_same_tick_conflict(change):
    """Counter-increase tick followed, inside the same tick, by a contradicting snapshot, then the original again."""
    events = build((10.0,), tel_ls_lag=1e9)                                       # keeps the transition open
    first = next(i for i, e in enumerate(events) if isinstance(e, ScoringObs) and e.vehicles[0].laps == 4)
    original = events[first]
    clash = change(dataclasses.replace(original))
    return events[:first + 1] + [clash, dataclasses.replace(original)] + events[first + 1:]


def conflicting_counter(s):
    return dataclasses.replace(s, vehicles=tuple(dataclasses.replace(v, laps=v.laps - 1) for v in s.vehicles))


def missing_player(s):
    return dataclasses.replace(s, player_key=None)


@pytest.mark.parametrize("change", [conflicting_counter, missing_player], ids=["counter", "player_missing"])
def test_same_tick_conflict_voids_the_open_transition_for_good(change):
    detector, report = run(with_same_tick_conflict(change))
    assert detector.counters["scoring_conflict_same_time"] >= 1
    assert candidates(report) == []
    assert reasons(report) == ["scoring_conflict_same_time"]
    [bad] = rejected(report)
    assert bad["position"] is None                                                # later repeats did not rehabilitate it


def test_mutation_without_the_conflict_invalidation_the_regression_would_fail(monkeypatch):
    monkeypatch.setattr(Detector, "_invalidate_tick", lambda self, tick_time, reason: None)
    _, report = run(with_same_tick_conflict(conflicting_counter))
    assert candidates(report) != []        # the protection is what keeps this out; the tests above would fail


# ---------------------------------------------------------------- P2-03 contradicting event time
def shift_telemetry_ls(events, delta):
    return [dataclasses.replace(e, lap_start_et=e.lap_start_et + delta)
            if isinstance(e, TelemetryObs) and e.lap_start_et > 0 else e for e in events]


def test_one_source_contradicting_the_other_rejects_instead_of_being_ignored():
    _, report = run(shift_telemetry_ls(build((10.0,)), 100.0))                    # scoring plausible, telemetry +100 s
    assert candidates(report) == [] and reasons(report) == ["lap_start_et_conflict"]
    [bad] = rejected(report)
    assert bad["lap_start_et_values"]["telemetry"] - bad["lap_start_et_values"]["scoring"] == pytest.approx(100.0)


def test_missing_metadata_is_not_a_conflict_and_matching_late_metadata_still_works():
    _, never = run(build((10.0,), tel_ls_lag=1e9))                                # telemetry never reports: fine
    assert len(candidates(never)) == 1
    _, late = run(build((10.03,), tel_ls_lag=0.5))                                # reports later but agrees: fine
    assert len(candidates(late)) == 1 and candidates(late)[0]["lap_start_et_late"] is True


# ---------------------------------------------------------------- P2-04 exact-hit continuity
def displaced_after(events, moment, metres):
    out = []
    for e in events:
        if isinstance(e, TelemetryObs) and e.et > moment:
            e = dataclasses.replace(e, gx=e.gx + metres)
        elif isinstance(e, ScoringObs) and e.rec_t + 1000.0 > moment:
            e = dataclasses.replace(e, vehicles=tuple(dataclasses.replace(v, gx=v.gx + metres)
                                                      if v.key == e.player_key else v for v in e.vehicles))
        out.append(e)
    return out


def test_exact_hit_with_a_1000_m_jump_to_its_neighbour_is_rejected():
    # The sample on the event time looks fine alone; its next neighbour is 1000 m away. Scoring is moved with it, so
    # the position correlation cannot be what catches this.
    events = displaced_after(build((10.0,)), crossing_time(10.0), 1000.0)
    _, report = run(events)
    assert candidates(report) == []
    [bad] = rejected(report)
    assert "bracket_position_jump" in bad["reasons"] and bad["position"] is None
    assert bad["exact_hit"] is True and bad["neighbour_checks"]["next"] == "jump"
    assert bad["vehicle_binding"] if "vehicle_binding" in bad else True


def test_exact_hit_jump_to_the_previous_neighbour_is_rejected_too():
    events = [dataclasses.replace(e, gx=e.gx + 1000.0) if isinstance(e, TelemetryObs) and e.et < crossing_time(10.0)
              else e for e in build((10.0,))]
    _, report = run(events)
    assert candidates(report) == [] and "bracket_position_jump" in reasons(report)


def test_mutation_without_the_neighbour_check_the_1000_m_case_would_pass(monkeypatch):
    monkeypatch.setattr(Detector, "_step", lambda self, a, b: ("ok", None))
    _, report = run(displaced_after(build((10.0,)), crossing_time(10.0), 1000.0))
    assert len(candidates(report)) == 1


def test_exact_hit_continuity_is_reported_and_missing_neighbours_are_never_high_quality():
    _, both = run(build((10.0,)))
    [crossing] = candidates(both)
    assert crossing["continuity_checked"] == "both_sides"
    assert crossing["neighbour_checks"] == {"previous": "ok", "next": "ok"}
    _, one = run(build((10.0,), tel_keep=lambda et: et <= crossing_time(10.0)))
    [single] = candidates(one)
    assert single["continuity_checked"] == "one_side" and single["neighbour_checks"]["next"] == "missing"
    alone = lambda et: abs(et - crossing_time(10.0)) < 1e-9                       # noqa: E731
    _, none = run(build((10.0,), tel_keep=alone))
    assert candidates(none) == []
    [bad] = rejected(none)
    assert bad["reasons"] == ["no_neighbour_evidence"] and bad["continuity_checked"] == "none"
    assert bad["position"] is not None                                            # kept for diagnosis, never a candidate


def test_position_correlation_is_documented_as_not_independent_evidence():
    _, report = run(build((10.0,)))
    vehicle = report["provenance"]["vehicle"]
    assert vehicle["position_correlation_independence"].startswith("not_independent")
    assert vehicle["status"] == "unverified_position_correlation_only"


# ---------------------------------------------------------------- P2-05 populations and quantiles
def test_last_lap_time_defines_a_separate_stricter_population_without_changing_the_candidates():
    last = lambda laps: -1.0 if laps == 5 else 90.0                               # noqa: E731
    _, report = run(build((10.0, 20.0, 30.0), last_lap=last))
    assert len(candidates(report)) == 3                                           # the broad population is unchanged
    flags = [c["last_lap_time_positive"] for c in report["crossings"]]
    assert flags == [True, False, True]
    assert report["counts"]["candidates_with_positive_last_lap_time"] == 2
    assert report["dispersion"]["filtered"]["population_n"] == 3
    assert report["dispersion"]["reference_comparable"]["population_n"] == 2
    assert "positive last_lap_time" in report["dispersion"]["populations"]["reference_comparable"]


def test_both_quantile_methods_are_reported_and_differ_where_expected():
    values = [float(v) for v in range(1, 11)]
    result = summary(values)
    assert result["p90"] == pytest.approx(9.1)                                    # linear interpolation, n = 10
    assert result["p90_nearest_rank"] == 9.0                                      # ceil(0.9 * 10) - 1
    _, report = run(build((10.0,)))
    assert "nearest_rank" in report["statistics"]["quantiles"] and "linear" in report["statistics"]["quantiles"]


def test_late_metadata_has_two_separate_definitions():
    # Same recorder timestamp, processed after the counter message: late by arrival order, not measurably delayed.
    _, report = run(build((10.03,), tel_ls_lag=0.05))
    counts = report["counts"]
    assert counts["lap_start_et_after_counter_message"]["transitions"] >= counts["lap_start_et_measurably_delayed"][
        "transitions"]
    _, delayed = run(build((10.0,), ls_late_ticks=3, tel_ls_lag=1e9))
    [crossing] = candidates(delayed)
    assert crossing["lap_start_et_late"] and crossing["lap_start_et_measurably_delayed"] is True
    _, same_instant = run(build((10.03,), tel_ls_lag=0.5))
    [crossing] = candidates(same_instant)
    assert crossing["lap_start_et_late"] is True
    assert crossing["lap_start_et_seen"]["telemetry"]["recorder_delay_s"] >= 0.0


# ---------------------------------------------------------------- P3-01 invalid RAW fields
def observations(stream):
    return [e for e in stream if not isinstance(e, ClockObs)]


HEADER = json.dumps({"record_type": "header", "format": "stintara-pitwall-capture", "version": 1,
                     "source": "synthetic"}) + "\n"


def raw_line(t, message):
    return json.dumps({"record_type": "message", "t": t, "message": message}) + "\n"


def good_scoring(t):
    vehicle = {"id": 1, "total_laps": 1, "lap_start_et": 1.0, "lap_dist": 5.0, "pos_x": 0.0, "pos_z": 0.0,
               "in_pits": False}
    return raw_line(t, {"type": "ScoringUpdate", "session_type": "Race", "session_time": t, "vehicles": [vehicle],
                        "player_vehicle_id": 1})


def test_malformed_field_types_are_counted_and_do_not_stop_the_evaluation():
    huge = 10 ** 400
    lines = [raw_line(0.1, {"type": []}), raw_line(0.2, {"type": {"a": 1}}),
             raw_line(0.3, {"type": "TelemetryUpdate", "current_et": huge, "position": {"x": 1, "z": 1}}),
             raw_line(0.4, {"type": "ScoringUpdate", "session_time": huge, "vehicles": []}),
             raw_line(0.5, {"type": "ScoringUpdate", "session_time": 1.0, "vehicles": [{"id": huge}], "extra": [1]}),
             raw_line(0.6, {"type": "ScoringUpdate", "session_time": 1.0, "vehicles": [{"id": 1, "lap_dist": huge,
                                                                                        "total_laps": huge}]}),
             raw_line(0.7, [1, 2]), raw_line(0.8, {"type": None}), '{"record_type":"message","t":1e999,"message":{}}\n',
             good_scoring(0.9)]
    stats = Counter()
    events = observations(read(io.BytesIO((HEADER + "".join(lines)).encode()), stats))
    assert [type(e).__name__ for e in events] == ["ScoringUpdate".replace("Update", "Obs")] * 3
    assert stats["invalid_lines"] >= 2 and stats["records"] >= 6
    assert number(huge) is None and number(True) is None and number("1") is None and number(float("inf")) is None


def test_invalid_input_never_echoes_payload_content(tmp_path, capsys):
    secret = "SECRET-PAYLOAD-123"
    source = tmp_path / "bad.jsonl"
    source.write_text(HEADER + raw_line(0.1, {"type": [secret]}) + raw_line(0.2, {"type": secret}) +
                      good_scoring(0.3), encoding="utf-8")
    cli.run(source)
    out = capsys.readouterr().out
    assert secret not in out


# ---------------------------------------------------------------- P3-02 reproducible diagnostics
def test_report_carries_the_effective_versioned_configuration():
    config = Config(min_speed_ms=33.0, pit_cooldown_s=12.0, max_bracket_s=0.4)
    _, report = run(build((10.0,)), config)
    block = report["config"]
    assert block["config_schema"] == "crossing-config-v1"
    assert (block["min_speed_ms"], block["pit_cooldown_s"], block["max_bracket_s"]) == (33.0, 12.0, 0.4)
    assert block["accepted_phases"] == ["green", "full_course_yellow"]
    assert block["sample_size"] == Config().sample_size


def test_cli_options_reach_the_report_configuration(tmp_path, monkeypatch):
    source = tmp_path / "capture.jsonl"
    source.write_text(HEADER + good_scoring(0.3), encoding="utf-8")
    output = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["crossing", str(source), "--output", str(output), "--pit-cooldown-s", "45",
                                      "--sample-size", "16", "--max-bracket-s", "0.3"])
    cli.cli()
    config = json.loads(output.read_text(encoding="utf-8"))["config"]
    assert (config["pit_cooldown_s"], config["sample_size"], config["max_bracket_s"]) == (45.0, 16, 0.3)


def test_recorder_continuity_is_separate_from_per_source_freshness():
    # Telemetry falls silent for 8 s while scoring keeps arriving: the recorder is alive, one source is not.
    silent = lambda et: not crossing_time(20.0) < et < crossing_time(28.0)        # noqa: E731
    _, report = run(build((10.0, 40.0), tel_keep=silent))
    freshness = report["source_freshness"]
    assert freshness["telemetry"]["max_gap_s"] == pytest.approx(8.0, abs=0.2)
    assert freshness["telemetry"]["gaps_over_limit"] == 1 and freshness["scoring"]["gaps_over_limit"] == 0
    assert freshness["recorder"]["max_gap_s"] < 1.0
    assert report["provenance"]["continuity"]["break_reasons"] == {"telemetry_gap": 1}
    assert freshness["limit_s"] == 5.0 and freshness["recorder"]["limit_s"] == 5.0
