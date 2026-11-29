"""Regressions for the third review round of PR #95 (one P2, one P3). Synthetic data only."""
import dataclasses
import io
import json
from collections import Counter

import pytest

from tests.crossing_synthetic import DT, OFFSET, build, candidates, crossing_time, reasons, rejected, run
from tests.test_crossing_final_round import poison
from tools.crossing import cli
from tools.crossing.detector import Detector
from tools.crossing.lmu_raw import fast_time, read
from tools.crossing.model import ClockObs, TelemetryObs

GAP = 0.3125                                   # 5 samples: inside the 0.5 s neighbour limit


# ---------------------------------------------------------------- P2: a late twin of a sample a candidate relies on
def sparse_after_exact_hit(**kwargs):
    """Exact hit at 10.0 s; the next sample only follows after a 0.3125 s hole (allowed as a neighbour)."""
    hole = lambda et: not crossing_time(10.0) + 1e-6 < et < crossing_time(10.0) + GAP - 1e-6   # noqa: E731
    return build((10.0,), tel_keep=hole, **kwargs)


def with_twin_after(events, moment, metres=1000.0):
    out = []
    for e in events:
        out.append(e)
        if isinstance(e, TelemetryObs) and abs(e.et - moment) < 1e-9:
            out.append(dataclasses.replace(e, gx=e.gx + metres))            # same time, 1000 m away, right behind it
    return out


def reviewer_scenario():
    events = poison(sparse_after_exact_hit(), -DT)                          # previous neighbour already contradicted
    return with_twin_after(events, crossing_time(10.0) + GAP)               # next neighbour contradicted a moment later


def test_late_contradiction_of_the_next_neighbour_leaves_no_candidate():
    detector, report = run(reviewer_scenario())
    assert detector.counters["telemetry_conflict_same_time"] == 2
    assert candidates(report) == [] and report["counts"]["diagnostic_candidates"] == 0
    [bad] = rejected(report)
    assert bad["neighbour_checks"] == {"previous": "poisoned", "next": "poisoned"}
    assert bad["reasons"] == ["no_neighbour_evidence"] and bad["continuity_checked"] == "none"
    assert report["interval"]["width_s_candidates"]["n"] == 0               # no statistics left behind either
    assert report["dispersion"]["filtered"]["population_n"] == 0


def test_mutation_without_the_finalisation_window_the_late_twin_would_leave_a_candidate(monkeypatch):
    monkeypatch.setattr(Detector, "_entry_closed", lambda self, entry: True)
    _, report = run(reviewer_scenario())
    [crossing] = candidates(report)                                         # the reviewer's false candidate
    assert crossing["neighbour_checks"]["next"] == "ok"                     # ... even claiming a confirmed neighbour


def test_unchanged_telemetry_is_not_rejected_by_the_window():
    events = poison(sparse_after_exact_hit(), -DT)                          # no twin on the next sample
    _, report = run(events)
    [crossing] = candidates(report)
    assert crossing["neighbour_checks"] == {"previous": "poisoned", "next": "ok"}
    assert crossing["continuity_checked"] == "one_side"
    _, clean = run(build((10.0,)))
    assert clean["crossings"][0]["continuity_checked"] == "both_sides" and len(candidates(clean)) == 1


def test_a_twin_of_the_enclosing_sample_still_rejects_an_interpolated_crossing():
    events = with_twin_after(build((10.03,)), crossing_time(10.0) + DT)
    _, report = run(events)
    assert candidates(report) == [] and reasons(report) == ["conflicting_samples_same_time"]


def test_the_window_is_bounded_when_telemetry_stops_after_the_neighbour():
    # Nothing follows the last sample; the recorder keeps moving, so the sample closes after settle_s and counts.
    cut = lambda et: et <= crossing_time(10.0) + DT                         # noqa: E731
    detector, report = run(build((10.0,), tel_keep=cut))
    assert len(candidates(report)) <= 1
    assert detector.pendings == [] and OFFSET > 0
    [crossing] = report["crossings"]
    assert crossing["reasons"] in ([], ["segment_break_before_resolution"])  # decided, never left hanging


# ---------------------------------------------------------------- P3: RAW lines that carry only recorder time
HEADER = json.dumps({"record_type": "header", "format": "stintara-pitwall-capture", "version": 1,
                     "source": "synthetic"}) + "\n"


def line(t, message):
    return json.dumps({"record_type": "message", "t": t, "message": message}, separators=(",", ":")) + "\n"


def live_pair(t):
    scoring = {"type": "ScoringUpdate", "session_type": "Race", "session_time": t, "player_vehicle_id": 1,
               "vehicles": [{"id": 1, "total_laps": 1, "lap_start_et": 0.5, "lap_dist": 10.0, "pos_x": 0.0,
                             "pos_z": 0.0, "in_pits": False}]}
    telemetry = {"type": "TelemetryUpdate", "current_et": t, "lap_start_et": 0.5, "speed_ms": 50.0,
                 "position": {"x": 0.0, "y": 0.0, "z": 0.0}, "velocity": {"x": 50.0, "y": 0.0, "z": 0.0}}
    return line(t, scoring) + line(t, telemetry)


@pytest.mark.parametrize("tail_type", ["AllDriversUpdate", "ElectronicsUpdate", "VersionInfo", "UnrelatedUpdate"])
def test_ignored_messages_at_the_end_still_reveal_permanent_loss_of_both_sources(tmp_path, tail_type):
    tail = "".join(line(float(t), {"type": tail_type, "payload": list(range(50))}) for t in range(1, 11))
    source = tmp_path / "tail.jsonl"
    source.write_text(HEADER + live_pair(0.0) + tail, encoding="utf-8")
    report = cli.analyse(source)
    assert report["input"]["records"] == 12
    for name in ("scoring", "telemetry"):
        fresh = report["source_freshness"][name]
        assert fresh["lost_at_end"] is True and fresh["gaps_over_limit"] == 1          # counted once per source
        assert fresh["silence_at_end_s"] == pytest.approx(10.0) and fresh["max_gap_s"] == pytest.approx(10.0)
    assert report["source_freshness"]["recorder"]["max_gap_s"] == pytest.approx(1.0)  # the recorder itself is alive
    assert report["segments"][-1]["end_rec_t"] == pytest.approx(10.0)                 # not 0.0 as before


def test_mutation_when_ignored_lines_carry_no_clock_the_tail_regression_would_fail(tmp_path, monkeypatch):
    original = Detector.feed
    monkeypatch.setattr(Detector, "feed", lambda self, event: None if isinstance(event, ClockObs)
                        else original(self, event))
    source = tmp_path / "tail.jsonl"
    source.write_text(HEADER + live_pair(0.0) + "".join(line(float(t), {"type": "AllDriversUpdate"})
                                                       for t in range(1, 11)), encoding="utf-8")
    report = cli.analyse(source)
    assert report["source_freshness"]["scoring"]["lost_at_end"] is False       # the undetected outage of the review


def test_resuming_after_ignored_only_stretch_counts_the_outage_once(tmp_path):
    tail = "".join(line(float(t), {"type": "ElectronicsUpdate"}) for t in range(1, 11))
    source = tmp_path / "resume.jsonl"
    source.write_text(HEADER + live_pair(0.0) + tail + live_pair(11.0) + live_pair(11.5), encoding="utf-8")
    report = cli.analyse(source)
    for name in ("scoring", "telemetry"):
        fresh = report["source_freshness"][name]
        assert fresh["gaps_over_limit"] == 1 and fresh["lost_at_end"] is False
    assert report["provenance"]["continuity"]["break_reasons"] == {"scoring_gap": 1}   # one break, not four


def test_bulk_payloads_are_still_never_parsed_and_their_clock_is_validated():
    garbage = b'{"record_type":"message","t":3.5,"message":{"type":"AllDriversUpdate","d":[{{{ not json'
    assert fast_time(garbage) == 3.5
    for bad in (b'{"record_type":"message","t":-1,"message":{"type":"AllDriversUpdate"', b'{"t":NaN,"x":1}',
                b'{"record_type":"message","t":1e999,"message":{', b'{"record_type":"message","message":{}}'):
        assert fast_time(bad) is None
    stats = Counter()
    header = HEADER.encode()
    events = list(read(io.BytesIO(header + garbage + b"\n" + b'{"record_type":"message","t":-1,"message":{'
                                  b'"type":"AllDriversUpdate"}}\n'), stats))
    assert [type(e).__name__ for e in events] == ["ClockObs"] and stats["type:AllDriversUpdate"] == 1
