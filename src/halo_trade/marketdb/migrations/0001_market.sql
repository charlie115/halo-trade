-- The market database: what the market did, as this service saw it and as it was filled in later.
-- Every market row carries the time the value is about and `seen_at`, the time this service knew it,
-- so a backtest deciding at T reads only `seen_at <= T`. Rows filled in from history are marked
-- `backfill` and get `seen_at` = the bar's close (or the settlement) plus a fixed delay.

CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE SCHEMA IF NOT EXISTS market;
CREATE SCHEMA IF NOT EXISTS ops;

-- 1-minute candles. Sources: 'binance-futures' (BTCUSDT, the analysis prices) and 'injective-mainnet'
-- (the market's own trades, which can skip quiet minutes). Longer bars are continuous aggregates.
CREATE TABLE market.candles_1m (
    source     text             NOT NULL,
    symbol     text             NOT NULL,
    open_time  timestamptz      NOT NULL,
    open       double precision NOT NULL,
    high       double precision NOT NULL,
    low        double precision NOT NULL,
    close      double precision NOT NULL,
    volume     double precision,
    seen_at    timestamptz      NOT NULL,
    backfill   boolean          NOT NULL DEFAULT false,
    PRIMARY KEY (source, symbol, open_time),
    CONSTRAINT candle_prices CHECK (low > 0 AND high >= greatest(open, close) AND low <= least(open, close)),
    CONSTRAINT candle_minute CHECK (date_trunc('minute', open_time) = open_time),
    CONSTRAINT candle_seen CHECK (seen_at >= open_time + interval '1 minute')
);
SELECT create_hypertable('market.candles_1m', by_range('open_time', INTERVAL '7 days'));
ALTER TABLE market.candles_1m SET (timescaledb.compress, timescaledb.compress_segmentby = 'source, symbol', timescaledb.compress_orderby = 'open_time');
SELECT add_compression_policy('market.candles_1m', INTERVAL '14 days');

-- Settled funding by venue, as a rate per funding interval (Binance and OKX 8 h, Bybit 8 h for BTC).
CREATE TABLE market.funding (
    venue        text             NOT NULL,
    symbol       text             NOT NULL,
    settle_time  timestamptz      NOT NULL,
    rate         double precision NOT NULL,
    seen_at      timestamptz      NOT NULL,
    backfill     boolean          NOT NULL DEFAULT false,
    PRIMARY KEY (venue, symbol, settle_time),
    CONSTRAINT funding_rate CHECK (abs(rate) < 0.05)
);

-- The Injective book for the market's ticker, every few seconds, as the server's recorder read it.
CREATE TABLE market.book_snapshots (
    network          text             NOT NULL,
    market_id        text             NOT NULL,
    seen_at          timestamptz      NOT NULL,
    event_time       timestamptz      NOT NULL,
    height           bigint,
    mark             double precision NOT NULL,
    best_bid         double precision,
    best_ask         double precision,
    funding_rate     double precision,
    depth_10bps_bid  double precision,
    depth_10bps_ask  double precision,
    depth_50bps_bid  double precision,
    depth_50bps_ask  double precision,
    depth_100bps_bid double precision,
    depth_100bps_ask double precision,
    bids             jsonb,
    asks             jsonb,
    PRIMARY KEY (network, market_id, seen_at),
    CONSTRAINT book_mark CHECK (mark > 0)
);
SELECT create_hypertable('market.book_snapshots', by_range('seen_at', INTERVAL '1 day'));
CREATE INDEX book_snapshots_event ON market.book_snapshots (market_id, event_time DESC);
ALTER TABLE market.book_snapshots SET (timescaledb.compress, timescaledb.compress_segmentby = 'network, market_id', timescaledb.compress_orderby = 'seen_at');
SELECT add_compression_policy('market.book_snapshots', INTERVAL '3 days');

-- Narrow numeric series: open interest, long/short, implied volatility, fear and greed, market size,
-- funding as the desk read it. A new metric is a new `metric` value, never a new table.
CREATE TABLE market.metrics (
    source   text             NOT NULL,
    metric   text             NOT NULL,
    ts       timestamptz      NOT NULL,
    value    double precision NOT NULL,
    seen_at  timestamptz      NOT NULL,
    PRIMARY KEY (source, metric, ts)
);
SELECT create_hypertable('market.metrics', by_range('ts', INTERVAL '30 days'));
ALTER TABLE market.metrics SET (timescaledb.compress, timescaledb.compress_segmentby = 'source, metric', timescaledb.compress_orderby = 'ts');
SELECT add_compression_policy('market.metrics', INTERVAL '30 days');

-- Every value the market desk stored, whole, as it changed: the numbers and the words (headlines, the
-- analyst's brief). The documents and their search come in a later stage; nothing here is lost meanwhile.
CREATE TABLE market.intel (
    kind        text        NOT NULL,
    seen_at     timestamptz NOT NULL,
    event_time  timestamptz NOT NULL,
    market      text,
    payload     jsonb       NOT NULL,
    PRIMARY KEY (kind, seen_at)
);
SELECT create_hypertable('market.intel', by_range('seen_at', INTERVAL '30 days'));

-- Scheduled events, FOMC decisions first.
CREATE TABLE market.events (
    kind           text        NOT NULL,
    scheduled_at   timestamptz NOT NULL,
    source         text        NOT NULL,
    first_seen_at  timestamptz NOT NULL,
    last_seen_at   timestamptz NOT NULL,
    PRIMARY KEY (kind, scheduled_at)
);

-- What the collector has read of the recorder's files, so each line goes in once.
CREATE TABLE ops.archive_offsets (
    file        text        PRIMARY KEY,  -- '<folder>/<day>', whichever of .jsonl or .jsonl.gz holds it
    lines       bigint      NOT NULL,
    updated_at  timestamptz NOT NULL
);

-- Data quality: one row per dataset per check.
CREATE TABLE ops.quality (
    checked_at  timestamptz NOT NULL,
    dataset     text        NOT NULL,
    status      text        NOT NULL CHECK (status IN ('ok', 'warn', 'bad')),
    detail      jsonb       NOT NULL,
    PRIMARY KEY (dataset, checked_at)
);

CREATE TABLE ops.alerts (
    id          bigserial   PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    level       text        NOT NULL,
    kind        text        NOT NULL,
    detail      text        NOT NULL,
    dedupe_key  text        UNIQUE
);

CREATE TABLE ops.heartbeat (
    component  text        PRIMARY KEY,
    beat_at    timestamptz NOT NULL,
    detail     jsonb       NOT NULL
);
