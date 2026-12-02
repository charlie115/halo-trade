-- no-transaction
-- Longer bars as continuous aggregates of the 1-minute candles, so every length agrees with the
-- others by construction. `minutes` says how many 1-minute candles a bar was built from: a full hour
-- has 60, and a gap in the source shows up here. The newest bars are computed on read until the
-- refresh job has written them (materialized_only = false).

CREATE MATERIALIZED VIEW market.candles_15m WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT source, symbol, time_bucket(INTERVAL '15 minutes', open_time) AS open_time,
       first(open, open_time) AS open, max(high) AS high, min(low) AS low, last(close, open_time) AS close,
       sum(volume) AS volume, count(*) AS minutes
FROM market.candles_1m
GROUP BY source, symbol, time_bucket(INTERVAL '15 minutes', open_time)
WITH NO DATA;

CREATE MATERIALIZED VIEW market.candles_1h WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT source, symbol, time_bucket(INTERVAL '1 hour', open_time) AS open_time,
       first(open, open_time) AS open, max(high) AS high, min(low) AS low, last(close, open_time) AS close,
       sum(volume) AS volume, count(*) AS minutes
FROM market.candles_1m
GROUP BY source, symbol, time_bucket(INTERVAL '1 hour', open_time)
WITH NO DATA;

CREATE MATERIALIZED VIEW market.candles_4h WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT source, symbol, time_bucket(INTERVAL '4 hours', open_time) AS open_time,
       first(open, open_time) AS open, max(high) AS high, min(low) AS low, last(close, open_time) AS close,
       sum(volume) AS volume, sum(minutes) AS minutes
FROM market.candles_1h
GROUP BY source, symbol, time_bucket(INTERVAL '4 hours', open_time)
WITH NO DATA;

CREATE MATERIALIZED VIEW market.candles_1d WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT source, symbol, time_bucket(INTERVAL '1 day', open_time) AS open_time,
       first(open, open_time) AS open, max(high) AS high, min(low) AS low, last(close, open_time) AS close,
       sum(volume) AS volume, sum(minutes) AS minutes
FROM market.candles_1h
GROUP BY source, symbol, time_bucket(INTERVAL '1 day', open_time)
WITH NO DATA;

SELECT add_continuous_aggregate_policy('market.candles_15m', start_offset => INTERVAL '2 days', end_offset => INTERVAL '1 minute', schedule_interval => INTERVAL '1 minute');
SELECT add_continuous_aggregate_policy('market.candles_1h', start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 minute', schedule_interval => INTERVAL '5 minutes');
SELECT add_continuous_aggregate_policy('market.candles_4h', start_offset => INTERVAL '7 days', end_offset => INTERVAL '1 hour', schedule_interval => INTERVAL '30 minutes');
SELECT add_continuous_aggregate_policy('market.candles_1d', start_offset => INTERVAL '30 days', end_offset => INTERVAL '1 hour', schedule_interval => INTERVAL '1 hour');
