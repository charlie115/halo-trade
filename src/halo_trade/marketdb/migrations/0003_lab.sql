-- The backtest lab (docs/RUNBOOK.md 9e): studies, which are the work queue too, the replays each one
-- ran, and what the replay screen reads. Written only by the halo_lab role; market data stays read-only to it.
CREATE SCHEMA IF NOT EXISTS lab;

CREATE TABLE lab.studies (
    id bigserial PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('replay', 'sweep', 'robustness')),
    name text NOT NULL DEFAULT '',
    spec jsonb NOT NULL,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancel', 'cancelled')),
    progress jsonb NOT NULL DEFAULT '{}',
    result jsonb,
    error text,
    engine text,        -- a digest of the engine's code that ran it
    data_version text,  -- of the market history it read
    worker text,
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT study_done_has_result CHECK (status <> 'done' OR result IS NOT NULL)
);
CREATE INDEX studies_waiting ON lab.studies (id) WHERE status = 'queued';

-- One replay. The same run_key (engine, data, preset, settings, period, options) gives the same
-- answer, so a later study copies a run instead of replaying it again.
CREATE TABLE lab.runs (
    id bigserial PRIMARY KEY,
    study_id bigint NOT NULL REFERENCES lab.studies (id) ON DELETE CASCADE,
    run_key text NOT NULL,
    role text NOT NULL,  -- candidate, base, offset, costs, random, replay
    label text NOT NULL DEFAULT '',
    preset text NOT NULL,
    tuning jsonb NOT NULL,
    options jsonb NOT NULL,
    from_time timestamptz NOT NULL,
    to_time timestamptz NOT NULL,
    summary jsonb NOT NULL,
    segments jsonb,
    curve jsonb,
    seconds real NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (study_id, run_key)
);
CREATE INDEX runs_by_key ON lab.runs (run_key);

CREATE TABLE lab.trades (
    run_id bigint NOT NULL REFERENCES lab.runs (id) ON DELETE CASCADE,
    n int NOT NULL,
    trade jsonb NOT NULL,
    PRIMARY KEY (run_id, n)
);

-- Every decision of a run opened in the replay screen: what the rules saw and what was done.
CREATE TABLE lab.decisions (
    run_id bigint NOT NULL REFERENCES lab.runs (id) ON DELETE CASCADE,
    t timestamptz NOT NULL,
    decision jsonb NOT NULL,
    PRIMARY KEY (run_id, t)
);

CREATE TABLE lab.workers (
    name text PRIMARY KEY,
    beat_at timestamptz NOT NULL,
    study_id bigint,
    detail jsonb NOT NULL DEFAULT '{}'
);
