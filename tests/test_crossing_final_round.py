"""Regressions for the second review round of PR #95 (two P2, one P3). Synthetic data only."""
import dataclasses

import pytest

from tests.crossing_synthetic import DT, build, candidates, crossing_time, reasons, rejected, run
from tools.crossing.detector import Detector
from tools.crossing.model import PhaseObs, ScoringObs, TelemetryObs


# ---------------------------------------------------------------- P2: same-tick conflict after "complete" evidence
def conflict_at_tick_end(change, **kwargs):
    """All metadata and samples are in; the contradiction arrives as the LAST snapshot of the counter's own tick."""
    events = build((10.0,), **kwargs)
    first = next(i for i, e in enumerate(events) if isinstance(e, ScoringObs) and e.vehicles[0].laps == 4)
    tick = events[first].session_time
    last = max(i for i, e in enumerate(events) if isinstance(e, ScoringObs) and e.session_time == tick)
    end = last + 1
    while end < len(events) and isinstance(events[end], TelemetryObs) and events[end].rec_t == events[last].rec_t:
        end += 1
    original, clash = events[first], change(dataclasses.replace(events[last]))
    return events[:end] + [clash, dataclasses.replace(original, rec_t=events[last].rec_t)] + events[end:]


def counter_back(s):
    return dataclasses.replace(s, vehicles=tuple(dataclasses.replace(v, laps=v.laps - 1) for v in s.vehicles))


def player_gone(s):
    return dataclasses.replace(s, player_key=None)


@pytest.mark.parametrize("change", [counter_back, player_gone], ids=["counter", "player_missing"])
def test_late_same_tick_conflict_rejects_even_with_all_metadata_and_samples_present(change):
    detector, report = run(conflict_at_tick_end(change))                      # normal metadata arrival, no lag
    assert detector.counters["scoring_conflict_same_time"] >= 1
    assert candidates(report) == []
    assert reasons(report) == ["scoring_conflict_same_time"]


def test_without_a_conflict_the_same_stream_is_accepted_after_the_tick_closes():
    _, report = run(build((10.0,)))
    [crossing] = candidates(report)
    assert crossing["crossing_et"] == pytest.approx(crossing_time(10.0))


def test_mutation_without_holding_transitions_until_the_tick_closes_the_regression_would_fail(monkeypatch):
    monkeypatch.setattr(Detector, "_tick_closed", lambda self, p: True)
    _, report = run(conflict_at_tick_end(counter_back))
    assert len(candidates(report)) == 1                                       # the hold is what rejects it


def test_a_transition_whose_tick_never_closes_is_rejected_not_accepted():
    events = [e for e in build((10.0,), end=11.0) if not (isinstance(e, ScoringObs) and e.session_time > 1010.1)]
    events += [dataclasses.replace(e, rec_t=e.rec_t + 0.01 * k) for k, e in enumerate(
        [PhaseObs(11.0, "green")] * 3, start=1)]
    _, report = run(events)
    assert candidates(report) == []


# ---------------------------------------------------------------- P2: poisoned neighbours
def poison(events, offset, dy=0.0):
    """Give the sample at crossing + offset a contradicting twin (same time, other place); optionally displace it."""
    moment = crossing_time(10.0) + offset
    out = []
    for e in events:
        if isinstance(e, TelemetryObs) and abs(e.et - moment) < 1e-9:
            e = dataclasses.replace(e, gy=e.gy + dy)
            out += [e, dataclasses.replace(e, gx=e.gx + 5.0)]
        elif isinstance(e, ScoringObs) and dy and abs(e.rec_t + 1000.0 - moment) < 1e-9:
            out.append(dataclasses.replace(e, vehicles=tuple(dataclasses.replace(v, gy=v.gy + dy)
                                                             if v.key == e.player_key else v for v in e.vehicles)))
        else:
            out.append(e)
    return out


def test_exact_hit_with_only_poisoned_neighbours_is_rejected():
    events = poison(poison(build((10.0,)), -DT), +DT)
    detector, report = run(events)
    assert detector.counters["telemetry_conflict_same_time"] == 2
    assert candidates(report) == []
    [bad] = rejected(report)
    assert bad["neighbour_checks"] == {"previous": "poisoned", "next": "poisoned"}
    assert bad["continuity_checked"] == "none" and bad["reasons"] == ["no_neighbour_evidence"]


def test_poisoned_neighbour_is_one_sided_evidence_at_best_and_never_supplies_direction():
    # The previous sample is poisoned AND 30 m off to the side: using it would turn the direction by ~25 degrees.
    _, report = run(poison(build((10.0,)), -DT, dy=30.0))
    [crossing] = candidates(report)
    assert crossing["neighbour_checks"] == {"previous": "poisoned", "next": "ok"}
    assert crossing["continuity_checked"] == "one_side"
    assert crossing["direction"][0] == pytest.approx(1.0, abs=1e-6) and crossing["direction"][1] == pytest.approx(0.0, abs=1e-6)
    _, mirrored = run(poison(build((10.0,)), +DT, dy=30.0))
    [crossing] = candidates(mirrored)
    assert crossing["neighbour_checks"] == {"previous": "ok", "next": "poisoned"}
    assert crossing["continuity_checked"] == "one_side"
    assert crossing["direction"][1] == pytest.approx(0.0, abs=1e-6)


def test_clean_neighbours_on_both_sides_remain_both_sides_evidence():
    _, report = run(build((10.0,)))
    [crossing] = candidates(report)
    assert crossing["continuity_checked"] == "both_sides" and crossing["direction"] == pytest.approx([1.0, 0.0])


def test_mutation_when_poisoned_samples_count_as_evidence_the_both_poisoned_case_would_pass(monkeypatch):
    monkeypatch.setattr(Detector, "_usable", staticmethod(lambda entry: True))
    _, report = run(poison(poison(build((10.0,)), -DT), +DT))
    assert len(candidates(report)) == 1


# ---------------------------------------------------------------- P3: permanent source loss
def drop_after(events, moment, kind):
    return [e for e in events if not (isinstance(e, kind) and e.rec_t > moment)]


def test_permanent_telemetry_loss_is_detected_while_scoring_keeps_arriving_and_counted_once():
    detector, report = run(drop_after(build((10.0, 40.0), end=60.0), 20.0, TelemetryObs))
    fresh = report["source_freshness"]
    assert fresh["telemetry"]["gaps_over_limit"] == 1 and fresh["telemetry"]["lost_at_end"] is True
    assert fresh["telemetry"]["silence_at_end_s"] == pytest.approx(40.0, abs=0.2)
    assert fresh["scoring"]["gaps_over_limit"] == 0 and fresh["scoring"]["lost_at_end"] is False
    assert report["provenance"]["continuity"]["break_reasons"] == {"telemetry_gap": 1}
    assert detector.counters["events"] > 0


def test_permanent_scoring_loss_is_detected_while_telemetry_keeps_arriving():
    _, report = run(drop_after(build((10.0, 40.0), end=60.0), 20.0, ScoringObs))
    fresh = report["source_freshness"]
    assert fresh["scoring"]["gaps_over_limit"] == 1 and fresh["scoring"]["lost_at_end"] is True
    assert fresh["telemetry"]["gaps_over_limit"] == 0
    assert report["provenance"]["continuity"]["break_reasons"] == {"scoring_gap": 1}


def test_both_sources_lost_while_other_messages_continue_are_each_counted_once():
    events = [e for e in build((10.0,), end=40.0) if isinstance(e, PhaseObs) or e.rec_t <= 20.0]
    detector, report = run(events)
    fresh = report["source_freshness"]
    assert fresh["scoring"]["gaps_over_limit"] == 1 and fresh["telemetry"]["gaps_over_limit"] == 1
    assert fresh["scoring"]["lost_at_end"] and fresh["telemetry"]["lost_at_end"]
    assert sum(report["provenance"]["continuity"]["break_reasons"].values()) == 1      # one segment break, not two
    before = (fresh["scoring"]["gaps_over_limit"], fresh["telemetry"]["gaps_over_limit"])
    detector.finish()                                                                  # the end of file adds nothing
    again = detector.report()["source_freshness"]
    assert (again["scoring"]["gaps_over_limit"], again["telemetry"]["gaps_over_limit"]) == before


def test_resuming_source_does_not_count_the_same_outage_twice():
    silent = lambda et: not crossing_time(20.0) < et < crossing_time(30.0)             # noqa: E731
    _, report = run(build((10.0, 40.0), tel_keep=silent))
    fresh = report["source_freshness"]
    assert fresh["telemetry"]["gaps_over_limit"] == 1 and fresh["telemetry"]["lost_at_end"] is False
    assert fresh["telemetry"]["max_gap_s"] == pytest.approx(10.0, abs=0.2)
    assert report["provenance"]["continuity"]["break_reasons"] == {"telemetry_gap": 1}


def test_short_silences_and_healthy_streams_report_no_loss():
    _, report = run(build((10.0,)))
    for name in ("scoring", "telemetry"):
        assert report["source_freshness"][name]["gaps_over_limit"] == 0
        assert report["source_freshness"][name]["lost_at_end"] is False
    short = lambda et: not crossing_time(20.0) < et < crossing_time(23.0)              # noqa: E731
    _, report = run(build((10.0,), tel_keep=short))
    assert report["source_freshness"]["telemetry"]["gaps_over_limit"] == 0
