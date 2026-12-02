"""Data quality: is each dataset complete and fresh. One `ops.quality` row per dataset per check, and
an `ops.alerts` row (once per dataset per hour) when one is bad."""
from __future__ import annotations

import json
from typing import Any

import psycopg

from . import store

BINANCE = "binance-futures"
INJECTIVE = "injective-mainnet"


def _one(conn: psycopg.Connection, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def check(conn: psycopg.Connection, symbol: str, *, full_history: bool = False) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}

    # Binance minutes: no gap in the last 48 hours, and the newest closed minute is here.
    lag = _one(conn, "SELECT extract(epoch FROM date_trunc('minute', now()) - max(open_time)) FROM market.candles_1m WHERE source = %s AND symbol = %s", (BINANCE, symbol))
    missing = _one(conn, """
        SELECT count(*) FROM generate_series(date_trunc('minute', now()) - interval '48 hours', date_trunc('minute', now()) - interval '3 minutes', interval '1 minute') AS g(minute)
        WHERE NOT EXISTS (SELECT 1 FROM market.candles_1m c WHERE c.source = %s AND c.symbol = %s AND c.open_time = g.minute)""", (BINANCE, symbol))
    detail: dict[str, Any] = {"lag_s": None if lag is None else float(lag), "missing_minutes_48h": missing}
    if full_history:
        detail["rows"] = _one(conn, "SELECT count(*) FROM market.candles_1m WHERE source = %s AND symbol = %s", (BINANCE, symbol))
        detail["first"] = str(_one(conn, "SELECT min(open_time) FROM market.candles_1m WHERE source = %s AND symbol = %s", (BINANCE, symbol)))
        detail["missing_minutes_all"] = _one(conn, """
            SELECT (extract(epoch FROM max(open_time) - min(open_time)) / 60 + 1)::bigint - count(*) FROM market.candles_1m WHERE source = %s AND symbol = %s""", (BINANCE, symbol))
    bad = lag is None or lag > 600 or (missing or 0) > 5
    results["candles_binance"] = {"status": "bad" if bad else "warn" if missing else "ok", **detail}

    # Injective's own minutes skip quiet ones: only freshness, and loosely.
    lag = _one(conn, "SELECT extract(epoch FROM now() - max(open_time)) FROM market.candles_1m WHERE source = %s", (INJECTIVE,))
    results["candles_injective"] = {"status": "warn" if lag is None or lag > 6 * 3600 else "ok", "lag_s": None if lag is None else float(lag)}

    # The recorder's book: about one row each 5 s.
    lag = _one(conn, "SELECT extract(epoch FROM now() - max(seen_at)) FROM market.book_snapshots")
    hour = _one(conn, "SELECT count(*) FROM market.book_snapshots WHERE seen_at > now() - interval '1 hour'")
    status = "bad" if lag is None or lag > 120 else "warn" if (hour or 0) < 600 else "ok"
    results["book"] = {"status": status, "lag_s": None if lag is None else float(lag), "rows_last_hour": hour}

    # Funding settles every 8 h on each venue.
    for venue in ("binance", "bybit", "okx"):
        lag = _one(conn, "SELECT extract(epoch FROM now() - max(settle_time)) FROM market.funding WHERE venue = %s", (venue,))
        status = "bad" if lag is None or lag > 24 * 3600 else "warn" if lag > 9 * 3600 else "ok"
        results[f"funding_{venue}"] = {"status": status, "lag_s": None if lag is None else float(lag)}

    # Injective settles every hour; the chain has paused for a few hours at times.
    lag = _one(conn, "SELECT extract(epoch FROM now() - max(settle_time)) FROM market.funding WHERE venue = 'injective'")
    status = "bad" if lag is None or lag > 12 * 3600 else "warn" if lag > 2 * 3600 else "ok"
    results["funding_injective"] = {"status": status, "lag_s": None if lag is None else float(lag)}

    # A Fed meeting ahead is on the calendar.
    ahead = _one(conn, "SELECT count(*) FROM market.events WHERE kind = 'fomc_decision' AND scheduled_at > now()")
    results["events_fomc"] = {"status": "ok" if ahead else "warn", "ahead": ahead}

    with conn.transaction():
        for dataset, result in results.items():
            conn.execute("INSERT INTO ops.quality (checked_at, dataset, status, detail) VALUES (now(), %s, %s, %s)", (dataset, result["status"], json.dumps(result)))
            if result["status"] == "bad":
                store.alert(conn, "warn", "marketdb_quality", f"{dataset}: {json.dumps(result)}", f"quality:{dataset}:" + str(_one(conn, "SELECT to_char(now(), 'YYYY-MM-DD HH24')")))
    return results
