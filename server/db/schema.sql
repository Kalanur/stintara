CREATE TABLE IF NOT EXISTS drivers (
    id uuid PRIMARY KEY,
    slug text NOT NULL UNIQUE,
    display_name text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS driver_identities (
    id uuid PRIMARY KEY,
    driver_id uuid NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    provider text NOT NULL,
    external_id text NOT NULL,
    current_display_name text,
    current_handle text,
    verified boolean NOT NULL DEFAULT false,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(provider, external_id)
);

CREATE TABLE IF NOT EXISTS agents (
    id uuid PRIMARY KEY,
    driver_id uuid NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    name text NOT NULL UNIQUE,
    token_sha256 text NOT NULL UNIQUE,
    enabled boolean NOT NULL DEFAULT true,
    last_seen_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id uuid PRIMARY KEY,
    simulator_provider text NOT NULL,
    official boolean NOT NULL DEFAULT false,
    external_event_id text,
    name text,
    track_name text,
    scheduled_start timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_events_external
    ON events(simulator_provider, external_event_id)
    WHERE external_event_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS races (
    id uuid PRIMARY KEY,
    event_id uuid REFERENCES events(id) ON DELETE SET NULL,
    simulator_provider text NOT NULL,
    official boolean NOT NULL DEFAULT false,
    external_race_id text,
    split_number integer,
    scheduled_start timestamptz,
    identity_status text NOT NULL DEFAULT 'pending',
    identity_confidence real,
    fingerprint text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_races_external
    ON races(simulator_provider, external_race_id)
    WHERE external_race_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS sessions (
    id uuid PRIMARY KEY,
    race_id uuid REFERENCES races(id) ON DELETE SET NULL,
    simulator_provider text NOT NULL,
    external_session_id text,
    session_type text NOT NULL,
    track_name text,
    track_length_m double precision,
    game_version text,
    session_laps integer,
    session_minutes double precision,
    status text NOT NULL DEFAULT 'live',
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now()
);
-- Session limits (#20), written only after a SessionInfo is bracketed by frames of this very session.
-- session_end_et_seconds: end of the session on the provider's session clock (same clock as the scoring
-- session_time), NOT a duration. session_duration_seconds: configured duration, only when derived reliably.
-- Legacy session_minutes is no longer written; its old values are not trustworthy and are never read.
-- session_laps_confirmed: provenance of session_laps. A lap limit counts only when it was bound by session_meta
-- (bracketed, repeated). Rows written before that rule keep their value untouched but default to false, so an
-- old, unverified value (for example a placeholder) is treated as unknown and never as a race length.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS session_laps_confirmed boolean NOT NULL DEFAULT false;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS session_end_et_seconds double precision
    CHECK (session_end_et_seconds IS NULL OR session_end_et_seconds > 0);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS session_duration_seconds double precision
    CHECK (session_duration_seconds IS NULL OR session_duration_seconds > 0);
-- Persisted Practice -> Qualifying -> Race order (#43): set only from a directly observed same-agent
-- transition, never inferred afterwards. One successor per session; races/events carry the shared context.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS previous_session_id uuid
    REFERENCES sessions(id) ON DELETE SET NULL CHECK (previous_session_id IS NULL OR previous_session_id <> id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sessions_previous ON sessions(previous_session_id)
    WHERE previous_session_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_sessions_race ON sessions(race_id) WHERE race_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_sessions_live ON sessions(status, started_at DESC);
-- History browser (newest start first) and Home "recent results" (completed races by completion time).
CREATE INDEX IF NOT EXISTS ix_sessions_history ON sessions(started_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_sessions_recent_races ON sessions(ended_at DESC, id DESC)
    WHERE status='complete' AND session_type='Race' AND ended_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS session_observations (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    agent_id uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    started_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    UNIQUE(session_id, agent_id)
);

CREATE TABLE IF NOT EXISTS session_participants (
    id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    driver_id uuid REFERENCES drivers(id) ON DELETE SET NULL,
    provider text NOT NULL,
    external_driver_id text,
    local_vehicle_id integer NOT NULL,
    display_name text NOT NULL,
    team_name text,
    car_name text,
    car_class text,
    car_number integer,
    position integer,
    total_laps integer NOT NULL DEFAULT 0,
    last_lap_time double precision,
    best_lap_time double precision,
    gap_to_leader double precision,
    laps_behind_leader integer,
    in_pits boolean NOT NULL DEFAULT false,
    pitstops integer NOT NULL DEFAULT 0,
    finish_status integer NOT NULL DEFAULT 0,
    has_telemetry boolean NOT NULL DEFAULT false,
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(session_id, local_vehicle_id)
);
CREATE INDEX IF NOT EXISTS ix_participants_driver ON session_participants(driver_id);

CREATE TABLE IF NOT EXISTS laps (
    id uuid PRIMARY KEY,
    session_participant_id uuid NOT NULL REFERENCES session_participants(id) ON DELETE CASCADE,
    lap_number integer NOT NULL,
    position integer,
    lap_time double precision,
    sector1 double precision,
    sector2 double precision,
    sector3 double precision,
    gap_to_leader double precision,
    gap_ahead double precision,
    fuel_remaining_l double precision,
    fuel_capacity_l double precision,
    compound_front text,
    compound_rear text,
    tyre_remaining_fl double precision,
    tyre_remaining_fr double precision,
    tyre_remaining_rl double precision,
    tyre_remaining_rr double precision,
    in_pits boolean NOT NULL DEFAULT false,
    pitstops integer NOT NULL DEFAULT 0,
    finish_status integer NOT NULL DEFAULT 0,
    has_telemetry boolean NOT NULL DEFAULT false,
    source text NOT NULL DEFAULT 'live',
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(session_participant_id, lap_number)
);

CREATE TABLE IF NOT EXISTS strategy_samples (
    id uuid PRIMARY KEY,
    session_participant_id uuid NOT NULL REFERENCES session_participants(id) ON DELETE CASCADE,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    session_time double precision,
    speed_ms double precision,
    rpm double precision,
    gear integer,
    fuel_l double precision,
    fuel_capacity_l double precision,
    fuel_avg_consumption_lap double precision,
    fuel_laps_remaining double precision,
    fuel_stint_number integer,
    fuel_stint_laps integer,
    fuel_stint_consumption_l double precision,
    water_temp_c double precision,
    oil_temp_c double precision,
    tyre_remaining_fl double precision,
    tyre_remaining_fr double precision,
    tyre_remaining_rl double precision,
    tyre_remaining_rr double precision,
    tyre_pressure_fl_kpa double precision,
    tyre_pressure_fr_kpa double precision,
    tyre_pressure_rl_kpa double precision,
    tyre_pressure_rr_kpa double precision,
    tyre_temp_fl_c double precision,
    tyre_temp_fr_c double precision,
    tyre_temp_rl_c double precision,
    tyre_temp_rr_c double precision
);
CREATE INDEX IF NOT EXISTS ix_strategy_samples_participant_time
    ON strategy_samples(session_participant_id, recorded_at);

-- Additive compatibility changes for existing V0.1 databases.
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS weather jsonb NOT NULL DEFAULT '{}';
-- Optional provider-normalized energy context on the existing 1 Hz sample.
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS energy_current_fraction double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS energy_available boolean;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS energy_kind text;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS energy_history jsonb;
ALTER TABLE session_observations ADD COLUMN IF NOT EXISTS last_seen_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE session_observations ADD COLUMN IF NOT EXISTS last_session_time double precision;
ALTER TABLE laps ADD COLUMN IF NOT EXISTS tyre_snapshot jsonb;
ALTER TABLE laps ADD COLUMN IF NOT EXISTS damage jsonb;
ALTER TABLE laps ADD COLUMN IF NOT EXISTS energy_remaining_fraction double precision;

-- #101 PR A: explicit lap time validity. Additive; the default `valid` keeps writers of earlier versions correct
-- (they only ever stored positive times). `lap_completed_et` is provider provenance only (never a lap time).
ALTER TABLE laps ADD COLUMN IF NOT EXISTS lap_time_status text NOT NULL DEFAULT 'valid';
ALTER TABLE laps ADD COLUMN IF NOT EXISTS lap_completed_et double precision;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'laps'::regclass AND conname = 'ck_laps_time_status') THEN
    ALTER TABLE laps ADD CONSTRAINT ck_laps_time_status CHECK (
      (lap_time_status = 'valid'
        AND lap_time IS NOT NULL AND lap_time > 0 AND lap_time < 'Infinity'::double precision)
     OR (lap_time_status IN ('invalid','unknown') AND lap_time IS NULL)) NOT VALID;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'laps'::regclass AND conname = 'ck_laps_completed_et') THEN
    ALTER TABLE laps ADD CONSTRAINT ck_laps_completed_et CHECK (
      lap_completed_et IS NULL
      OR (lap_completed_et > '-Infinity'::double precision AND lap_completed_et < 'Infinity'::double precision)) NOT VALID;
  END IF;
  -- Validation only when every existing row satisfies the contract: legacy violations must never stop the server from
  -- starting (the constraint then keeps guarding every new and changed row; a later start validates it).
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'laps'::regclass AND conname = 'ck_laps_time_status'
             AND NOT convalidated)
     AND NOT EXISTS (SELECT 1 FROM laps WHERE NOT (
      (lap_time_status = 'valid'
        AND lap_time IS NOT NULL AND lap_time > 0 AND lap_time < 'Infinity'::double precision)
     OR (lap_time_status IN ('invalid','unknown') AND lap_time IS NULL))) THEN
    ALTER TABLE laps VALIDATE CONSTRAINT ck_laps_time_status;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'laps'::regclass AND conname = 'ck_laps_completed_et'
             AND NOT convalidated)
     AND NOT EXISTS (SELECT 1 FROM laps WHERE NOT (lap_completed_et IS NULL
      OR (lap_completed_et > '-Infinity'::double precision AND lap_completed_et < 'Infinity'::double precision))) THEN
    ALTER TABLE laps VALIDATE CONSTRAINT ck_laps_completed_et;
  END IF;
END $$;
CREATE INDEX IF NOT EXISTS ix_observations_agent ON session_observations(agent_id);
CREATE INDEX IF NOT EXISTS ix_observations_active ON session_observations(last_seen_at) WHERE ended_at IS NULL;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_inner_fl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_mid_fl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_outer_fl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_brake_temp_fl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_inner_fr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_mid_fr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_outer_fr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_brake_temp_fr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_inner_rl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_mid_rl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_outer_rl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_brake_temp_rl_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_inner_rr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_mid_rr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_temp_outer_rr_c double precision;
ALTER TABLE strategy_samples ADD COLUMN IF NOT EXISTS tyre_brake_temp_rr_c double precision;

-- Learned track centerlines (simulator-neutral). Only fully accepted, closed geometry is stored; raw simulator
-- coordinates are kept unrotated. Identity is (provider, track name, rounded track length) and never fuzzy.
-- No vehicle positions and no race-control history are persisted here.
CREATE TABLE IF NOT EXISTS track_geometries (
    id uuid PRIMARY KEY,
    provider text NOT NULL,
    track_name text NOT NULL,
    track_length_key integer NOT NULL,
    schema_version integer NOT NULL,
    length_m double precision NOT NULL,
    points jsonb NOT NULL,
    distances jsonb NOT NULL,
    sector_observations jsonb,
    sector_boundaries_m jsonb,
    learned_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(provider, track_name, track_length_key)
);
