"""Offline lap-counter crossing *evidence* detector.

Detects true lap-counter transitions N -> N+1 of the scoring player's vehicle, separates them from bare lap-distance
wraps, determines the crossing time from ``lap_start_et`` and looks up the telemetry position by interpolating strictly
between two enclosing samples (never extrapolating).

This module produces **diagnostic evidence only**. It computes no start/finish anchor, offers no accepted marker and is
not connected to production transport, ingest or ``TrackModel``. Every provenance dimension that the history cannot
prove (source epoch, telemetry vehicle identity, layout identity) is reported as unknown/unverified.

Memory: every long-lived structure is bounded by ``Config``. Exact quantities are running counters (n, min, max, sum);
distributions and dispersion use deterministic reservoir samples whose size and exactness are reported. Duplicate
lap-transition detection is exact only within the current continuity segment and its most recent ``seen_window`` laps.
"""
import math
import random
from collections import Counter, deque
from dataclasses import asdict, dataclass, field

from .model import ClockObs, LinkObs, PhaseObs, ScoringObs, SessionMeta, TelemetryObs
from .stats import dispersion, summary

SCHEMA = "crossing-evidence-diagnostic-v1"
CONFIG_SCHEMA = "crossing-config-v1"
EPS = 1e-9
QUANTILES = ("median/p90: linear interpolation between order statistics (position q*(n-1)); "
             "p90_nearest_rank: sorted[ceil(0.9*n)-1]; computed on the retained sample, n is the sample size")


@dataclass(frozen=True, slots=True)
class Config:
    gap_s: float = 5.0                  # recorder silence (any message) that ends a continuity segment
    source_gap_s: float = 5.0           # silence of ONE source (scoring or telemetry) that ends a segment
    clock_tol_s: float = 0.5            # tolerated disagreement between scoring and telemetry clocks
    max_bracket_s: float = 0.5          # widest telemetry interval that may be interpolated / used as a neighbour
    metadata_wait_s: float = 5.0        # how long a missing lap_start_et update is awaited (session clock)
    settle_s: float = 1.0               # wait for the second metadata source before resolving
    ls_conflict_tol_s: float = 0.05     # scoring vs telemetry lap_start_et disagreement
    wrap_drop_frac: float = 0.5         # lap_dist drop (fraction of track length) that counts as a wrap
    near_line_before_m: float = 50.0    # lap_dist window after the crossing: [-before, after] ...
    near_line_after_m: float = 150.0
    near_line_wrap_m: float = 50.0      # ... or the last metres before the wrap
    min_speed_ms: float = 10.0
    pit_cooldown_s: float = 0.0         # 0: only the transition's own scoring ticks count as pit context
    max_step_speed_ms: float = 120.0    # displacement per bracket above this is not a plausible car
    binding_tol_m: float = 1.0          # telemetry vs scoring-player position, same recorder instant
    pair_window_s: float = 0.5          # recorder-time window around the crossing for that comparison
    accepted_phases: tuple = ("green", "full_course_yellow")
    telemetry_buffer: int = 4096
    ls_change_buffer: int = 64
    max_records: int = 20000            # retained per-crossing and wrap records (first N; the rest is counted)
    max_segments: int = 512
    max_pending: int = 16
    sample_size: int = 1024             # reservoir size for every distribution
    max_points: int = 20000             # reservoir size for dispersion points
    seen_window: int = 512              # duplicate-lap detection window within a segment
    max_layouts: int = 32               # distinct layout keys kept (the rest is counted)
    max_players: int = 64               # distinct player keys kept (the rest is counted)


class Reservoir:
    """Deterministic reservoir sample (algorithm R) with exact count."""

    def __init__(self, size, seed):
        self.size, self.n, self.items = size, 0, []
        self.rng = random.Random(seed)

    def add(self, item):
        self.n += 1
        if len(self.items) < self.size:
            self.items.append(item)
        else:
            slot = self.rng.randrange(self.n)
            if slot < self.size:
                self.items[slot] = item

    @property
    def exact(self):
        return self.n == len(self.items)


class Dist(Reservoir):
    """Numeric distribution: exact n/min/max/mean plus quantiles from the reservoir sample."""

    def __init__(self, size, seed):
        super().__init__(size, seed)
        self.low = self.high = None
        self.total = 0.0

    def add(self, value):
        super().add(value)
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)
        self.total += value

    def report(self):
        result = summary(self.items)
        result.update(n=self.n, min=self.low, max=self.high, mean=self.total / self.n if self.n else None,
                      sample_size=len(self.items), sample_exact=self.exact)
        return result


class Recent:
    """Bounded duplicate filter: remembers the last ``size`` keys."""

    def __init__(self, size):
        self.size, self.order, self.keys = size, deque(), set()

    def seen(self, key):
        if key in self.keys:
            return True
        self.keys.add(key)
        self.order.append(key)
        if len(self.order) > self.size:
            self.keys.discard(self.order.popleft())
        return False

    def clear(self):
        self.order.clear()
        self.keys.clear()


@dataclass(slots=True)
class Pending:
    segment: int
    lap_from: int
    lap_to: int
    prev_s: ScoringObs
    cur_s: ScoringObs
    prev_pv: object
    cur_pv: object
    phase: str
    wrap: bool
    ls_old: float | None
    t_scoring: float | None = None
    t_scoring_obs: float | None = None
    t_scoring_rec: float | None = None
    t_scoring_late: bool = False
    t_tel: float | None = None
    t_tel_obs: float | None = None
    t_tel_rec: float | None = None
    t_tel_late: bool = False
    last_pit_time: float | None = None
    invalid: str | None = None


@dataclass(slots=True)
class Entry:
    et: float
    rec_t: float
    gx: float
    gy: float
    gz: float | None
    speed: float | None
    vx: float | None
    vy: float | None
    ls: float | None
    poisoned: bool = False


@dataclass(slots=True)
class SegmentInfo:
    index: int
    start_rec_t: float | None
    start_reason: str
    end_rec_t: float | None = None
    scoring_obs: int = 0
    telemetry_obs: int = 0
    counter_increases: int = 0
    accepted: int = 0


def phase_reason(state):
    return "phase_" + state


@dataclass
class Detector:
    cfg: Config = field(default_factory=Config)

    def __post_init__(self):
        cfg = self.cfg
        self.counters = Counter()
        self.rejections_first = Counter()
        self.rejections_any = Counter()
        self.late_order = Counter()        # lap_start_et processed after the counter message (arrival order)
        self.late_delay = Counter()        # ... and with a measurable recorder-time delay
        self.crossings = []
        self.wraps = []
        self.pts_all = Reservoir(cfg.max_points, 1)
        self.pts_candidates = Reservoir(cfg.max_points, 2)
        self.pts_reference = Reservoir(cfg.max_points, 3)
        self.d_width_resolved = Dist(cfg.sample_size, 4)
        self.d_width_cand = Dist(cfg.sample_size, 5)
        self.d_travel_cand = Dist(cfg.sample_size, 6)
        self.d_late = Dist(cfg.sample_size, 7)
        self.d_clock = Dist(cfg.sample_size, 8)
        self.d_binding = Dist(cfg.sample_size, 9)
        self.binding = Counter()
        self.segments = []
        self.break_reasons = Counter()
        self.layouts = {}
        self.layout_changes = 0
        self.player_keys = set()
        self.seen = Recent(cfg.seen_window)
        self.poisoned_ticks = deque(maxlen=64)
        self.pendings = []
        self.segment = -1
        self.track = None
        self.phase = "unknown"
        self.kind = None
        self.last_rec = None
        self.last_scoring = None
        self.prev_player = None
        self.last_session_time = None
        self.tel = deque()
        self.tel_ls_changes = deque()
        self.last_tel_ls = None
        self.latest_et = None
        self.last_pair_scoring = None
        self.last_pair_done = True
        self.last_pit_time = None
        self.pair_log = deque(maxlen=128)
        self.src_last = {"scoring": None, "telemetry": None}
        self.src_stats = {k: {"events": 0, "max_gap_s": 0.0, "gaps_over_limit": 0} for k in self.src_last}
        self.outage = {k: False for k in self.src_last}   # an over-limit silence already counted, not yet resumed
        self.max_recorder_gap = 0.0
        self.last_break_rec = None
        self._new_segment("stream_start", None)

    # ------------------------------------------------------------------ segments
    def _new_segment(self, reason, rec_t):
        self.segment += 1
        if len(self.segments) < self.cfg.max_segments:
            self.segments.append(SegmentInfo(self.segment, rec_t, reason))
        else:
            self.counters["segments_omitted"] += 1
        self.last_scoring = None
        self.prev_player = None
        self.last_session_time = None
        self.tel.clear()
        self.tel_ls_changes.clear()
        self.last_tel_ls = None
        self.latest_et = None
        self.phase = "unknown"
        self.last_pair_scoring = None
        self.last_pair_done = True
        self.pair_log.clear()
        self.last_pit_time = None
        self.seen.clear()
        self.poisoned_ticks.clear()

    def _info(self):
        return self.segments[self.segment] if self.segment < len(self.segments) else None

    def _break(self, reason, rec_t):
        for pending in self.pendings:
            self._reject_unresolved(pending, "segment_break_before_resolution")
        self.pendings = []
        info = self._info()
        if info is not None:
            info.end_rec_t = self.last_rec if self.last_rec is not None else rec_t
        self.break_reasons[reason] += 1
        self.last_break_rec = rec_t
        self._new_segment(reason, rec_t)

    # ------------------------------------------------------------------ dispatch
    def feed(self, event):
        self.counters["events"] += 1
        rec_t = event.rec_t
        if self.last_rec is not None:
            gap = rec_t - self.last_rec
            self.max_recorder_gap = max(self.max_recorder_gap, gap)
            if rec_t < self.last_rec - EPS:
                self.counters["recorder_time_regression"] += 1
                self._break("recorder_time_regression", rec_t)
            elif gap > self.cfg.gap_s:
                self._break("recorder_gap", rec_t)
        self.last_rec = rec_t
        source = "scoring" if isinstance(event, ScoringObs) else "telemetry" if isinstance(event, TelemetryObs) else None
        self._freshness(source, rec_t)
        if isinstance(event, TelemetryObs):
            self._telemetry(event)
        elif isinstance(event, ScoringObs):
            self._scoring(event)
        elif isinstance(event, PhaseObs):
            self.phase = event.state
        elif isinstance(event, SessionMeta):
            self._meta(event)
        elif isinstance(event, LinkObs):
            self.counters["link_events"] += 1
            if not event.connected:
                self._break("game_disconnected", rec_t)
        elif isinstance(event, ClockObs):
            self._resolve()  # a finalisation window may close through recorder time alone

    def _freshness(self, source, rec_t, final=False):
        """Per-source silence, independent for scoring and telemetry and apart from global recorder continuity.

        Every incoming message (of any kind) checks both sources, so a source that never comes back is noticed while
        the others keep arriving and at the end of the file. One silence is counted once: when first seen over the
        limit, not again when the source resumes.
        """
        limit = self.cfg.source_gap_s
        for name, last in self.src_last.items():
            stats = self.src_stats[name]
            if name == source:
                stats["events"] += 1
            if last is None or rec_t < last:
                if name == source:
                    self.src_last[name] = rec_t
                continue
            gap = rec_t - last
            stats["max_gap_s"] = max(stats["max_gap_s"], gap)
            if gap > limit and not self.outage[name]:
                stats["gaps_over_limit"] += 1
                self.outage[name] = True
                if not final and self.last_break_rec != rec_t:  # a global gap may have ended the segment already
                    self._break(name + "_gap", rec_t)
            if name == source:
                self.outage[name] = False
                self.src_last[name] = rec_t

    def finish(self):
        if self.last_rec is not None:
            self._freshness(None, self.last_rec, final=True)
            self._resolve()  # windows that the last recorder time has closed are decided, not discarded
        for pending in self.pendings:
            self._reject_unresolved(pending, "stream_ended_unresolved")
        self.pendings = []
        info = self._info()
        if info is not None and info.end_rec_t is None:
            info.end_rec_t = self.last_rec

    # ------------------------------------------------------------------ layout / session
    def _meta(self, meta):
        key = (meta.track_key, round(meta.track_length, 1))
        if key in self.layouts or len(self.layouts) < self.cfg.max_layouts:
            self.layouts[key] = self.layouts.get(key, 0) + 1
        else:
            self.counters["layouts_omitted"] += 1
        previous, self.track = self.track, key
        if previous is not None and previous != key:
            self.layout_changes += 1
            self._break("layout_change", meta.rec_t)

    # ------------------------------------------------------------------ scoring
    @staticmethod
    def _tick(s):
        """Fields that only change on a scoring tick (5 Hz); live positions are deliberately excluded."""
        return (s.player_key, tuple((v.key, v.laps, v.lap_start_et, v.lap_dist, v.in_pits, v.last_lap_time)
                                    for v in s.vehicles))

    def _invalidate_tick(self, tick_time, reason):
        """A contradiction inside one scoring tick voids every open transition that rests on that tick, for good."""
        self.poisoned_ticks.append(tick_time)
        for pending in self.pendings:
            if pending.segment == self.segment and tick_time in (pending.prev_s.session_time,
                                                                 pending.cur_s.session_time):
                pending.invalid = reason

    def _scoring(self, s):
        self.counters["scoring_obs"] += 1
        if s.session_kind is not None:
            if self.kind is not None and self.kind != s.session_kind:
                self._break("session_change", s.rec_t)
            self.kind = s.session_kind
        last = self.last_scoring
        player = self._player(s)
        if self.last_session_time is not None:
            if s.session_time < self.last_session_time - EPS:
                self.counters["scoring_time_regression"] += 1
                self._break("scoring_time_regression", s.rec_t)
                last = None
            elif abs(s.session_time - self.last_session_time) <= EPS and last is not None:
                # Same scoring tick. The wire delivers several snapshots per tick with live positions; only a
                # contradiction in the tick fields themselves (counter, lap start, distance, player) is a conflict.
                if self._tick(s) == self._tick(last):
                    self.counters["scoring_same_tick"] += 1
                    if s.vehicles == last.vehicles:
                        self.counters["scoring_duplicate"] += 1
                else:
                    self.counters["scoring_conflict_same_time"] += 1
                    self.prev_player = None  # no transition may span contradicting snapshots
                    self._invalidate_tick(s.session_time, "scoring_conflict_same_time")
                self._pair(s, player)
                self._resolve()
                return
        self.last_scoring = s
        self.last_session_time = s.session_time
        info = self._info()
        if info is not None:
            info.scoring_obs += 1
        self.latest_et = max(self.latest_et, s.session_time) if self.latest_et is not None else s.session_time
        self._pair(s, player)
        if player is None:
            if self.prev_player is not None:
                self._break("player_absent", s.rec_t)
            self._resolve()
            return
        if player.key in self.player_keys or len(self.player_keys) < self.cfg.max_players:
            self.player_keys.add(player.key)
        else:
            self.counters["player_keys_omitted"] += 1
        if player.in_pits:
            self.last_pit_time = s.session_time
        prev = self.prev_player
        if prev is not None and prev[1].key != player.key:
            self._break("player_change", s.rec_t)
            prev = None
            self.last_scoring = s
            self.last_session_time = s.session_time
            self.latest_et = s.session_time
        if prev is not None:
            self._compare(prev[0], prev[1], s, player)
        self.prev_player = (s, player)
        self._late_scoring_metadata(player)
        self._resolve()

    # Same-instant pairing: scoring and telemetry snapshots stamped with the same recorder time describe the same
    # instant. For the player's own car the scoring position equals the telemetry position. NOTE: both may stem from
    # one underlying source, so agreement is a consistency check, never independent proof of vehicle identity.
    def _pair(self, s, player):
        self.last_pair_scoring = (s, player)
        self.last_pair_done = False
        self._pair_check()

    def _pair_check(self):
        if self.last_pair_scoring is None or self.last_pair_done or not self.tel:
            return
        s, player = self.last_pair_scoring
        entry = self.tel[-1]
        if abs(entry.rec_t - s.rec_t) > 0.01:
            return
        self.last_pair_done = True
        if player is None or player.gx is None or player.gy is None:
            status, deviation = "not_comparable", None
        else:
            deviation = math.hypot(entry.gx - player.gx, entry.gy - player.gy)
            near = any(v.key != player.key and v.gx is not None and v.gy is not None
                       and math.hypot(entry.gx - v.gx, entry.gy - v.gy) <= self.cfg.binding_tol_m
                       for v in s.vehicles)
            if deviation > self.cfg.binding_tol_m:
                status = "position_inconsistent"
            else:
                status = "ambiguous_multiple_vehicles" if near else "position_consistent"
        self.pair_log.append((entry.rec_t, status, deviation))

    def _player(self, s):
        if s.player_key is None:
            return None
        matches = [v for v in s.vehicles if v.key == s.player_key]
        if len(matches) > 1:
            self.counters["ambiguous_player_vehicle"] += 1
            return None
        return matches[0] if matches else None

    def _compare(self, prev_s, prev_pv, cur_s, cur_pv):
        info = self._info()
        length = self.track[1] if self.track else None
        wrap = (prev_pv.lap_dist is not None and cur_pv.lap_dist is not None and length is not None
                and prev_pv.lap_dist - cur_pv.lap_dist > self.cfg.wrap_drop_frac * length)
        if prev_pv.laps is None or cur_pv.laps is None:
            self.counters["lap_counter_missing"] += 1
            return
        step = cur_pv.laps - prev_pv.laps
        if wrap:
            self.counters["wrap_candidates"] += 1
            self.counters["wrap_with_counter_increase" if step == 1 else "wrap_without_counter_increase"] += 1
            if len(self.wraps) < self.cfg.max_records:
                self.wraps.append({"segment": self.segment, "session_time": cur_s.session_time,
                                   "lap_from": prev_pv.laps, "lap_to": cur_pv.laps, "counter_increased": step == 1,
                                   "phase": self.phase, "in_pits": bool(prev_pv.in_pits or cur_pv.in_pits)})
            else:
                self.counters["wraps_omitted"] += 1
        if step == 1:
            self.counters["counter_increases"] += 1
            if not wrap:
                self.counters["counter_increase_without_wrap"] += 1
            if info is not None:
                info.counter_increases += 1
            self._open(prev_s, prev_pv, cur_s, cur_pv, wrap)
        elif step != 0:
            self.counters["counter_decrease" if step < 0 else "counter_jump"] += 1

    def _open(self, prev_s, prev_pv, cur_s, cur_pv, wrap):
        if len(self.pendings) >= self.cfg.max_pending:
            self.counters["pending_overflow"] += 1
            return
        pending = Pending(self.segment, prev_pv.laps, cur_pv.laps, prev_s, cur_s, prev_pv, cur_pv, self.phase, wrap,
                          prev_pv.lap_start_et, last_pit_time=self.last_pit_time)
        self._scoring_candidate(pending, cur_pv, cur_s.session_time, cur_s.rec_t, late=False)
        for observed_et, observed_rec, new, _old in self.tel_ls_changes:
            if self._changed(pending, new):
                pending.t_tel, pending.t_tel_obs, pending.t_tel_rec = new, observed_et, observed_rec
        if {prev_s.session_time, cur_s.session_time} & set(self.poisoned_ticks):
            pending.invalid = "scoring_conflict_same_time"
        self.pendings.append(pending)

    @staticmethod
    def _changed(pending, new):
        return new is not None and (pending.ls_old is None or new > pending.ls_old + 1e-6)

    def _scoring_candidate(self, pending, pv, observed_et, observed_rec, late):
        if pending.t_scoring is None and pv.laps == pending.lap_to and self._changed(pending, pv.lap_start_et):
            pending.t_scoring, pending.t_scoring_obs = pv.lap_start_et, observed_et
            pending.t_scoring_rec, pending.t_scoring_late = observed_rec, late

    def _late_scoring_metadata(self, player):
        for pending in self.pendings:
            if pending.segment == self.segment and pending.t_scoring is None:
                self._scoring_candidate(pending, player, self.last_session_time, self.last_rec, late=True)

    # ------------------------------------------------------------------ telemetry
    def _telemetry(self, t):
        self.counters["telemetry_obs"] += 1
        if self.tel:
            last = self.tel[-1]
            if t.et < last.et - EPS:
                self.counters["telemetry_time_regression"] += 1
                self._break("telemetry_time_regression", t.rec_t)
            elif abs(t.et - last.et) <= EPS:
                same = (abs(t.gx - last.gx) < 1e-6 and abs(t.gy - last.gy) < 1e-6 and t.lap_start_et == last.ls)
                if same:
                    self.counters["telemetry_duplicate"] += 1
                else:
                    self.counters["telemetry_conflict_same_time"] += 1
                    last.poisoned = True
                return
        self.tel.append(Entry(t.et, t.rec_t, t.gx, t.gy, t.gz, t.speed, t.vx, t.vy, t.lap_start_et))
        while len(self.tel) > self.cfg.telemetry_buffer:
            self.tel.popleft()
        self._pair_check()
        info = self._info()
        if info is not None:
            info.telemetry_obs += 1
        self.latest_et = max(self.latest_et, t.et) if self.latest_et is not None else t.et
        ls = t.lap_start_et
        if ls is not None:
            if self.last_tel_ls is not None and ls > self.last_tel_ls + 1e-6:
                self.tel_ls_changes.append((t.et, t.rec_t, ls, self.last_tel_ls))
                while len(self.tel_ls_changes) > self.cfg.ls_change_buffer:
                    self.tel_ls_changes.popleft()
                for pending in self.pendings:
                    if pending.segment == self.segment and pending.t_tel is None and self._changed(pending, ls):
                        pending.t_tel, pending.t_tel_obs, pending.t_tel_rec = ls, t.et, t.rec_t
                        pending.t_tel_late = True
            self.last_tel_ls = ls
        self._resolve()

    # ------------------------------------------------------------------ resolution
    def _resolve(self):
        self.pendings = [p for p in self.pendings if p.segment == self.segment and not self._try(p)]

    def _try(self, p):
        """True when the pending transition has been finalised (accepted or rejected)."""
        cfg = self.cfg
        if p.invalid:
            self._finalise(p, None, [p.invalid], None)
            return True
        lo, hi = p.prev_s.session_time - cfg.clock_tol_s, p.cur_s.session_time + cfg.clock_tol_s
        present = {name: value for name, value in (("scoring_lap_start_et", p.t_scoring),
                                                   ("telemetry_lap_start_et", p.t_tel)) if value is not None}
        plausible = {name: value for name, value in present.items() if lo <= value <= hi}
        latest = self.latest_et if self.latest_et is not None else p.cur_s.session_time
        if not present:
            if latest > p.cur_s.session_time + cfg.metadata_wait_s:
                self._finalise(p, None, ["no_crossing_time"], None)
                return True
            return False
        if not plausible:
            self._finalise(p, None, ["lap_start_et_implausible"], None)
            return True
        # Missing metadata is not the same as contradicting metadata: a source that did report a value which the
        # other source or the tick interval contradicts rejects the transition instead of being ignored.
        if len(plausible) < len(present):
            self._finalise(p, None, ["lap_start_et_conflict"], None)
            return True
        if len(plausible) == 2 and abs(p.t_scoring - p.t_tel) > cfg.ls_conflict_tol_s:
            self._finalise(p, None, ["lap_start_et_conflict"], None)
            return True
        both = len(plausible) == 2
        if not both and latest < p.cur_s.session_time + cfg.settle_s:
            return False
        if not self._tick_closed(p):
            # A contradicting snapshot may still arrive inside the tick the counter came from: hold the transition.
            if latest > p.cur_s.session_time + cfg.metadata_wait_s:
                self._finalise(p, None, ["scoring_tick_not_closed"], None)
                return True
            return False
        source = "scoring_lap_start_et" if "scoring_lap_start_et" in plausible else "telemetry_lap_start_et"
        crossing = plausible[source]
        if not self.tel or self.tel[-1].et < crossing - EPS:
            if latest > crossing + cfg.max_bracket_s + cfg.metadata_wait_s:
                self._finalise(p, crossing, ["no_enclosing_sample"], {"source": source})
                return True
            return False
        if self.tel[-1].et <= crossing + EPS and latest < crossing + cfg.max_bracket_s:
            return False  # an exact hit also needs its later neighbour (or the wait to run out)
        newest = self._newest_used(crossing)
        if newest is not None and not self._entry_closed(newest):
            return False  # a contradicting twin of a sample we rely on may still follow it
        self._finalise(p, crossing, [], {"source": source, "both": both})
        return True

    def _tick_closed(self, p):
        """True once a later scoring tick has been seen: the counter's own tick can no longer be contradicted."""
        return self.last_session_time is not None and self.last_session_time > p.cur_s.session_time + EPS

    def _reject_unresolved(self, p, reason):
        self._finalise(p, None, [reason], None)

    def _locate(self, crossing):
        """The enclosing telemetry pair, or (None, None, reason). Never extrapolates."""
        lower = upper = None
        for entry in reversed(self.tel):
            if entry.et >= crossing - EPS:
                upper = entry
            if entry.et <= crossing + EPS:
                lower = entry
                break
        if lower is None or upper is None:
            return None, None, "no_enclosing_sample"
        if lower.poisoned or upper.poisoned:
            return None, None, "conflicting_samples_same_time"
        return lower, upper, None

    def _newest_used(self, crossing):
        """The latest telemetry sample the continuity/interpolation decision for this crossing relies on."""
        lower, upper, why = self._locate(crossing)
        if why:
            return None
        if lower is upper or abs(lower.et - crossing) <= EPS or abs(upper.et - crossing) <= EPS:
            exact = lower if abs(lower.et - crossing) <= EPS else upper
            _, newer = self._neighbours(exact)
            if newer is not None and 0 < newer.et - exact.et <= self.cfg.max_bracket_s:
                return newer
            return exact
        return upper

    def _entry_closed(self, entry):
        """A sample is final once telemetry has moved past it or the recorder has moved on for ``settle_s``.

        Contradicting duplicates of a sample arrive right behind it. Until it is closed, anything built on it stays
        pending, so a late twin can never leave a finished candidate behind (bounded finalisation window).
        """
        return self.tel[-1] is not entry or (self.last_rec - entry.rec_t) > self.cfg.settle_s

    def _neighbours(self, entry):
        newer = None
        found = False
        for candidate in reversed(self.tel):  # newest first
            if found:
                return candidate, newer
            if candidate is entry:
                found = True
            else:
                newer = candidate
        return (None, newer) if found else (None, None)

    @staticmethod
    def _usable(entry):
        """A sample marked by contradicting telemetry (same time, different place) confirms nothing."""
        return not entry.poisoned

    def _step(self, a, b):
        """Continuity between two consecutive samples: ok, poisoned/missing (no evidence) or the hard reason."""
        if not (self._usable(a) and self._usable(b)):
            return "poisoned", None
        width = abs(b.et - a.et)
        if width <= EPS or width > self.cfg.max_bracket_s:
            return "missing", None
        if abs(abs(b.rec_t - a.rec_t) - width) > self.cfg.clock_tol_s:
            return "clock", "bracket_clock_inconsistent"
        if math.hypot(b.gx - a.gx, b.gy - a.gy) / width > self.cfg.max_step_speed_ms:
            return "jump", "bracket_position_jump"
        return "ok", None

    def _finalise(self, p, crossing, reasons, meta):
        cfg = self.cfg
        record = {"since_pit_s": None, "segment": p.segment, "lap_from": p.lap_from, "lap_to": p.lap_to,
                  "session_time": p.cur_s.session_time, "wrap": p.wrap, "phase": p.phase,
                  "crossing_et": crossing, "crossing_source": meta.get("source") if meta else None,
                  "lap_start_et_values": {"scoring": p.t_scoring, "telemetry": p.t_tel},
                  "last_lap_time_positive": bool(p.cur_pv.last_lap_time is not None and p.cur_pv.last_lap_time > 0)}
        position = lower = upper = None
        hard = list(reasons)
        if not hard and crossing is not None:
            lower, upper, why = self._locate(crossing)
            if why:
                hard.append(why)
            else:
                position = self._interpolate(crossing, lower, upper, hard, record)
        soft = []
        if position is not None and not hard:
            soft = self._quality(p, crossing, lower, upper, position, record)
        if crossing is not None and p.last_pit_time is not None:
            record["since_pit_s"] = crossing - p.last_pit_time
        if crossing is not None:
            self._lateness(p, record)
        if not hard and self.seen.seen((p.segment, p.lap_to)):
            soft.append("duplicate_lap_transition")
        all_reasons = self._context(p, crossing) + hard + soft
        record["status"] = "diagnostic_rejected" if all_reasons else "diagnostic_candidate"
        record["reasons"] = all_reasons
        record["position"] = list(position[:3]) if position else None
        self.counters["transitions_resolved"] += 1
        if all_reasons:
            self.rejections_first[all_reasons[0]] += 1
            for reason in all_reasons:
                self.rejections_any[reason] += 1
        else:
            self.counters["diagnostic_candidates"] += 1
            if record["last_lap_time_positive"]:
                self.counters["candidates_with_positive_last_lap_time"] += 1
            self.d_width_cand.add(record["interval_width_s"])
            self.d_travel_cand.add(record["interval_travel_m"])
            info = self._info()
            if info is not None and p.segment == self.segment:
                info.accepted += 1
        if position is not None:
            point = (position[0], position[1], position[3], position[4])
            self.pts_all.add(point)
            if not all_reasons:
                self.pts_candidates.add(point)
                if record["last_lap_time_positive"]:
                    self.pts_reference.add(point)
        if len(self.crossings) < cfg.max_records:
            self.crossings.append(record)
        else:
            self.counters["records_omitted"] += 1

    def _lateness(self, p, record):
        """Two different notions, kept apart: arrival order and measurable recorder-time delay."""
        seen = {}
        for name, rec, late in (("scoring", p.t_scoring_rec, p.t_scoring_late),
                                ("telemetry", p.t_tel_rec, p.t_tel_late)):
            if rec is not None:
                delay = rec - p.cur_s.rec_t
                seen[name] = {"after_counter_message": late, "recorder_delay_s": delay,
                              "measurable_delay": late and delay > EPS}
        record["lap_start_et_seen"] = seen
        order = [n for n, i in seen.items() if i["after_counter_message"]]
        measurable = [n for n, i in seen.items() if i["measurable_delay"]]
        record["lap_start_et_late"] = bool(order)
        record["lap_start_et_measurably_delayed"] = bool(measurable)
        if order:
            self.counters["late_by_arrival_order"] += 1
            self.late_order.update(order)
        if measurable:
            self.counters["late_measurable_delay"] += 1
            self.late_delay.update(measurable)
            self.d_late.add(max(seen[n]["recorder_delay_s"] for n in measurable))

    def _interpolate(self, crossing, lower, upper, hard, record):
        cfg = self.cfg
        if abs(lower.et - crossing) <= EPS or lower is upper:
            exact, a, b, fraction, width = True, lower, lower, 0.0, 0.0
        elif abs(upper.et - crossing) <= EPS:
            exact, a, b, fraction, width = True, upper, upper, 0.0, 0.0
        else:
            exact, a, b = False, lower, upper
            width = upper.et - lower.et
            fraction = (crossing - lower.et) / width
        record.update(exact_hit=exact, interval_width_s=width, interval_et=[lower.et, upper.et])
        if exact:
            # A sample on the event time is still only trusted if it fits its time neighbours.
            older, newer = self._neighbours(a)
            checks, confirmed = {}, {}
            for name, other, pair in (("previous", older, (older, a)), ("next", newer, (a, newer))):
                if other is None:
                    checks[name] = "missing"
                    continue
                status, why = self._step(*pair)
                checks[name] = status
                if status == "ok":
                    confirmed[name] = other
                if why:
                    hard.append(why)
            record["neighbour_checks"] = checks
            record["continuity_checked"] = ("both_sides" if set(checks.values()) == {"ok"} else
                                            "one_side" if "ok" in checks.values() else "none")
            if hard:
                return None
        else:
            if width > cfg.max_bracket_s:
                hard.append("bracket_too_wide")
            else:
                _status, why = self._step(lower, upper)
                if why:
                    hard.append(why)
            record["continuity_checked"] = "bracket"
            if hard:
                return None
        gx = a.gx + (b.gx - a.gx) * fraction
        gy = a.gy + (b.gy - a.gy) * fraction
        gz = a.gz + (b.gz - a.gz) * fraction if a.gz is not None and b.gz is not None else None
        speed = None
        if a.speed is not None and b.speed is not None:
            speed = a.speed + (b.speed - a.speed) * fraction
        elif lower.vx is not None and lower.vy is not None:
            speed = math.hypot(lower.vx, lower.vy)
        direction = self._direction(a, b, confirmed) if exact else self._direction(a, b)
        record["direction"] = list(direction) if direction else None
        record["speed_ms"] = speed
        self.d_width_resolved.add(width)
        record["interval_travel_m"] = (speed or 0.0) * width
        dx, dy = direction if direction else (0.0, 0.0)
        return gx, gy, gz, dx, dy, speed, direction

    @staticmethod
    def _direction(a, b, confirmed=None):
        """Direction of travel. For an exact hit only a neighbour that passed the continuity check may supply it."""
        if confirmed is not None:
            if "previous" in confirmed:
                a, b = confirmed["previous"], a
            elif "next" in confirmed:
                a, b = a, confirmed["next"]
        dx, dy = b.gx - a.gx, b.gy - a.gy
        norm = math.hypot(dx, dy)
        if norm > 0.05 and (confirmed is None or confirmed):
            return dx / norm, dy / norm
        if b.vx is not None and b.vy is not None:
            norm = math.hypot(b.vx, b.vy)
            if norm > 1.0:
                return b.vx / norm, b.vy / norm
        return None

    def _quality(self, p, crossing, lower, upper, position, record):
        cfg = self.cfg
        speed, direction = position[5], position[6]
        reasons = []
        if speed is None:
            reasons.append("speed_unknown")
        elif speed < cfg.min_speed_ms:
            reasons.append("low_speed")
        if direction is None:
            reasons.append("direction_unknown")
        if record.get("continuity_checked") == "none":
            reasons.append("no_neighbour_evidence")
        offset_gap = (p.cur_s.rec_t - p.cur_s.session_time) - (lower.rec_t - lower.et + upper.rec_t - upper.et) / 2
        record["clock_offset_gap_s"] = offset_gap
        self.d_clock.add(abs(offset_gap))
        if abs(offset_gap) > cfg.clock_tol_s:
            reasons.append("clock_offset_mismatch")
        status, deviation = self._bind(crossing, lower, upper)
        record["vehicle_binding"] = status
        record["scoring_position_deviation_m"] = deviation
        self.binding[status] += 1
        if deviation is not None:
            self.d_binding.add(deviation)
        if status in ("position_inconsistent", "ambiguous_multiple_vehicles"):
            reasons.append("vehicle_binding_" + status)
        return reasons

    def _context(self, p, crossing):
        """Filters that need no position: pit activity, race phase and where on the lap the counter moved."""
        cfg = self.cfg
        reasons = []
        if p.prev_pv.in_pits or p.cur_pv.in_pits:
            reasons.append("pit_context")
        elif (cfg.pit_cooldown_s and crossing is not None and p.last_pit_time is not None
              and crossing - p.last_pit_time < cfg.pit_cooldown_s):
            reasons.append("recent_pit_activity")
        if p.phase not in cfg.accepted_phases:
            reasons.append(phase_reason(p.phase))
        length = self.track[1] if self.track else None
        distance = p.cur_pv.lap_dist
        if distance is None or length is None:
            reasons.append("lap_dist_unknown")
        elif not (-cfg.near_line_before_m <= distance <= cfg.near_line_after_m
                  or length - cfg.near_line_wrap_m <= distance <= length):
            reasons.append("lap_dist_not_near_line")
        return reasons

    def _bind(self, crossing, lower, upper):
        """Vehicle binding around the crossing from same-instant scoring/telemetry pairs (see ``_pair``)."""
        ratio = (upper.rec_t - lower.rec_t) / (upper.et - lower.et) if upper.et > lower.et else 1.0
        rec_cross = lower.rec_t + (crossing - lower.et) * ratio
        window = [(status, dev) for rec, status, dev in self.pair_log if abs(rec - rec_cross) <= self.cfg.pair_window_s]
        statuses = {status for status, _ in window}
        deviations = [dev for _, dev in window if dev is not None]
        deviation = max(deviations) if deviations else None
        for status in ("position_inconsistent", "ambiguous_multiple_vehicles", "position_consistent"):
            if status in statuses:
                return status, deviation
        return "not_comparable", deviation

    # ------------------------------------------------------------------ report
    def _dispersion(self, sample):
        result = dispersion(sample.items)
        result.update(population_n=sample.n, sample_size=len(sample.items), sample_exact=sample.exact)
        return result

    def report(self):
        c, cfg = self.counters, self.cfg
        return {
            "schema": SCHEMA,
            "evidence_class": "diagnostic_only",
            "anchor": {"computed": False, "production_accepted": False,
                       "note": "Diagnostic candidates are evidence for review, never an accepted start/finish marker."},
            "config": {"config_schema": CONFIG_SCHEMA, **{k: (list(v) if isinstance(v, tuple) else v)
                                                          for k, v in asdict(cfg).items()}},
            "statistics": {"quantiles": QUANTILES,
                           "sampling": f"deterministic reservoir (algorithm R); distributions keep up to "
                                       f"{cfg.sample_size} values, dispersion up to {cfg.max_points} points; "
                                       f"n/min/max/mean are exact, quantiles and dispersion come from the sample "
                                       f"and say so via sample_exact",
                           "duplicate_lap_detection": f"exact within one continuity segment, last {cfg.seen_window} "
                                                      f"laps; never across segments",
                           "retained_records": f"first {cfg.max_records} crossings and wraps; the rest only counted"},
            "counts": {
                "wrap_candidates": c["wrap_candidates"],
                "wrap_with_counter_increase": c["wrap_with_counter_increase"],
                "wrap_without_counter_increase": c["wrap_without_counter_increase"],
                "counter_increases": c["counter_increases"],
                "counter_increase_without_wrap": c["counter_increase_without_wrap"],
                "counter_anomalies": {"decrease": c["counter_decrease"], "jump": c["counter_jump"]},
                "transitions_resolved": c["transitions_resolved"],
                "diagnostic_candidates": c["diagnostic_candidates"],
                "distinct_candidate_lap_crossings": c["diagnostic_candidates"],
                "candidates_with_positive_last_lap_time": c["candidates_with_positive_last_lap_time"],
                "lap_start_et_after_counter_message": {"transitions": c["late_by_arrival_order"],
                                                       "by_source": dict(sorted(self.late_order.items()))},
                "lap_start_et_measurably_delayed": {"transitions": c["late_measurable_delay"],
                                                    "by_source": dict(sorted(self.late_delay.items()))},
            },
            "input": {k: v for k, v in sorted(c.items()) if k in (
                "events", "scoring_obs", "telemetry_obs", "link_events", "scoring_same_tick", "scoring_duplicate",
                "scoring_conflict_same_time", "scoring_time_regression", "telemetry_duplicate",
                "telemetry_conflict_same_time", "telemetry_time_regression", "recorder_time_regression",
                "ambiguous_player_vehicle", "lap_counter_missing", "pending_overflow", "records_omitted",
                "wraps_omitted", "segments_omitted", "layouts_omitted", "player_keys_omitted")},
            "rejections": {"first_reason": dict(sorted(self.rejections_first.items())),
                           "any_reason": dict(sorted(self.rejections_any.items()))},
            "interval": {"width_s_resolved": self.d_width_resolved.report(),
                         "width_s_candidates": self.d_width_cand.report(),
                         "travel_m_candidates": self.d_travel_cand.report(),
                         "measurable_delay_s": self.d_late.report()},
            "dispersion": {"unfiltered": self._dispersion(self.pts_all),
                           "filtered": self._dispersion(self.pts_candidates),
                           "reference_comparable": self._dispersion(self.pts_reference),
                           "populations": {"unfiltered": "every transition with an interpolated position",
                                           "filtered": "all diagnostic candidates (broad diagnostic population)",
                                           "reference_comparable": "candidates that also have a positive "
                                                                   "last_lap_time on the counter tick (stricter)"},
                           "note": "Descriptive spread about the sample median; not a surveyed line."},
            "clock_alignment": {"scoring_minus_telemetry_offset_s": {"abs": self.d_clock.report()}},
            "source_freshness": {
                "limit_s": cfg.source_gap_s,
                **{name: {**stats, "lost_at_end": self.outage[name],
                          "silence_at_end_s": (self.last_rec - self.src_last[name])
                          if self.src_last[name] is not None and self.last_rec is not None else None}
                   for name, stats in self.src_stats.items()},
                "recorder": {"max_gap_s": self.max_recorder_gap, "limit_s": cfg.gap_s}},
            "provenance": {
                "source": {"authentication": "none_offline_file", "source_epoch": None,
                           "source_epoch_status": "unknown_not_recorded_in_history",
                           "segments_are_connection_epochs": False},
                "vehicle": {"scoring_player_keys_seen": sorted(self.player_keys),
                            "telemetry_vehicle_identity": "absent_from_wire_format",
                            "position_correlation": {k: self.binding[k] for k in (
                                "position_consistent", "position_inconsistent", "ambiguous_multiple_vehicles",
                                "not_comparable")},
                            "position_correlation_independence": "not_independent: scoring and telemetry positions "
                                                                 "may share one underlying source",
                            "scoring_position_deviation_m": self.d_binding.report(),
                            "status": "unverified_position_correlation_only"},
                "layout": {"keys_seen": [{"track_key": k[0], "length_m": k[1], "meta_messages": n}
                                         for k, n in sorted(self.layouts.items())],
                           "layout_changes": self.layout_changes, "status": "unverified_track_key_only"},
                "continuity": {"segment_kind": "derived_diagnostic_segment", "segments": self.segment + 1,
                               "break_reasons": dict(sorted(self.break_reasons.items()))},
            },
            "segments": [{"index": s.index, "start_rec_t": s.start_rec_t, "end_rec_t": s.end_rec_t,
                          "start_reason": s.start_reason, "scoring_obs": s.scoring_obs,
                          "telemetry_obs": s.telemetry_obs, "counter_increases": s.counter_increases,
                          "diagnostic_candidates": s.accepted, "production_epoch": False}
                         for s in self.segments],
            "wraps": self.wraps,
            "crossings": self.crossings,
        }
