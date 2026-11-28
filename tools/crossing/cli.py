"""Local, read-only diagnostic CLI: ``python -m tools.crossing <capture.jsonl> [--output report.json]``.

Reads one v1 Pitwall RAW capture, never writes next to it and never touches Stintara, the agent or a database. The
optional report is exclusive-create and, for non-synthetic captures, must stay under the ignored ``data/`` directory.
Nothing printed or written here is an accepted start/finish marker.
"""
import json
from collections import Counter
from pathlib import Path

from tools.replay.common import Parser, output_location, run_cli

from .detector import Config, Detector
from .lmu_raw import read

REPORT_SCHEMA = "crossing-evidence-report-v1"


def analyse(path, config=None):
    """Stream one capture through the adapter and detector; returns the full report dictionary."""
    stats = Counter()
    detector = Detector(config or Config())
    with Path(path).open("rb") as stream:
        for event in read(stream, stats):
            detector.feed(event)
    detector.finish()
    report = detector.report()
    report["report_schema"] = REPORT_SCHEMA
    report["input"].update({k: v for k, v in sorted(stats.items())})
    return report


def render(report):
    counts, interval = report["counts"], report["interval"]
    filtered, raw = report["dispersion"]["filtered"], report["dispersion"]["unfiltered"]

    def line(label, block):
        if not block or not block.get("n"):
            return f"  {label}: n=0"
        return (f"  {label}: n={block['n']} median={block['median']:.3f} p90={block['p90']:.3f} "
                f"max={block['max']:.3f}")

    reference = report["dispersion"]["reference_comparable"]
    out = ["DIAGNOSTIC EVIDENCE ONLY - no start/finish anchor is computed or accepted.",
           f"Schema {report['schema']} | source header: {report['input'].get('source_header')}",
           "Input: " + json.dumps({k: v for k, v in report["input"].items() if k.startswith(("type:", "records"))}),
           f"Wrap candidates {counts['wrap_candidates']} "
           f"(with counter increase {counts['wrap_with_counter_increase']}, "
           f"without {counts['wrap_without_counter_increase']}); "
           f"counter increases {counts['counter_increases']} "
           f"(outside wrap list {counts['counter_increase_without_wrap']}); anomalies "
           f"{json.dumps(counts['counter_anomalies'])}",
           f"Resolved {counts['transitions_resolved']}; diagnostic candidates {counts['diagnostic_candidates']}; "
           f"distinct candidate lap crossings {counts['distinct_candidate_lap_crossings']}; "
           f"lap_start_et after the counter message (arrival order) "
           f"{counts['lap_start_et_after_counter_message']['transitions']} "
           f"{json.dumps(counts['lap_start_et_after_counter_message']['by_source'])}; measurable recorder delay "
           f"{counts['lap_start_et_measurably_delayed']['transitions']} "
           f"{json.dumps(counts['lap_start_et_measurably_delayed']['by_source'])}",
           f"Candidates with positive last lap time (stricter comparison population): "
           f"{counts['candidates_with_positive_last_lap_time']} of {counts['diagnostic_candidates']}",
           "Rejections (first reason): " + json.dumps(report["rejections"]["first_reason"]),
           "Rejections (any reason):   " + json.dumps(report["rejections"]["any_reason"]),
           "Interval width [s] (candidates) -> " + line("", interval["width_s_candidates"]).strip(),
           "Interval travel [m] (candidates) -> " + line("", interval["travel_m_candidates"]).strip(),
           "Radial dispersion [m] (linear-interpolated quantiles, n = sample size, see report statistics):",
           line("unfiltered", raw["radial_m"]), line("filtered (all candidates)", filtered["radial_m"]),
           line("reference-comparable (positive last lap time)", reference["radial_m"])]
    for axis in ("longitudinal_m", "lateral_m"):
        out.append(f"{axis} (absolute):")
        for label, block in (("unfiltered", raw), ("filtered", filtered)):
            out.append(line(label, block[axis]))
    provenance = report["provenance"]
    out += ["Provenance: source_epoch=" + str(provenance["source"]["source_epoch"])
            + f" ({provenance['source']['source_epoch_status']}); vehicle: {provenance['vehicle']['status']}"
            + f" {json.dumps(provenance['vehicle']['position_correlation'])};"
            + f" layout: {provenance['layout']['status']}, changes {provenance['layout']['layout_changes']}",
            "Source freshness (max silence, s): scoring "
            f"{report['source_freshness']['scoring']['max_gap_s']:.1f}, telemetry "
            f"{report['source_freshness']['telemetry']['max_gap_s']:.1f}, recorder "
            f"{report['source_freshness']['recorder']['max_gap_s']:.1f}",
            f"Continuity: {provenance['continuity']['segments']} derived diagnostic segment(s) (not connection "
            f"epochs); breaks {json.dumps(provenance['continuity']['break_reasons'])}"]
    return "\n".join(out)


def write_report(report, output):
    destination = output_location(output, report["input"].get("source_header", "unknown"))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, allow_nan=False, indent=2)
        stream.write("\n")


def run(path, output=None, config=None):
    report = analyse(path, config)
    if output:
        write_report(report, output)
    print(render(report))


def cli():
    parser = Parser(description=__doc__)
    parser.add_argument("capture")
    parser.add_argument("--output", help="New JSON report path (under data/ for real-derived captures)")
    parser.add_argument("--pit-cooldown-s", type=float, default=Config().pit_cooldown_s,
                        help="Also reject crossings this long after the player was last in the pits (default off)")
    parser.add_argument("--max-bracket-s", type=float, default=Config().max_bracket_s)
    parser.add_argument("--sample-size", type=int, default=Config().sample_size)
    parser.add_argument("--max-records", type=int, default=Config().max_records)
    args = parser.parse_args()
    config = Config(pit_cooldown_s=args.pit_cooldown_s, max_bracket_s=args.max_bracket_s,
                    sample_size=args.sample_size, max_records=args.max_records)
    run_cli(lambda: run(args.capture, args.output, config))


if __name__ == "__main__":
    cli()
