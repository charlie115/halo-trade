"""python -m halo_trade.marketdb migrate | collect | backfill | quality | status

Connection strings come from the environment and are never printed:
  HALO_MARKETDB_OWNER_URL  migrate, backfill (the database owner)
  HALO_MARKETDB_URL        collect, quality (the halo_collector role)
  HALO_MARKETDB_READ_URL   status (the halo_reader role; the collector's works too)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import psycopg


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"{name} is not set")
    return value


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request would bury the rest
    parser = argparse.ArgumentParser(prog="halo_trade.marketdb")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="apply new migrations and update the login roles")
    sub.add_parser("collect", help="run the collector until stopped")
    fill = sub.add_parser("backfill", help="fill in history")
    fill.add_argument("--since", default="2019-09-08")
    fill.add_argument("--only", default="binance,funding,injective,archive,fomc")
    fill.add_argument("--binance-csv", type=Path)
    fill.add_argument("--ticker", help="another market than HALO_MARKET_TICKER, e.g. 'ETH/USDC PERP'")
    sub.add_parser("quality", help="run the quality checks once, with the full history")
    sub.add_parser("status", help="row counts and the newest row of each dataset")
    args = parser.parse_args(argv)
    ticker = os.environ.get("HALO_MARKET_TICKER", "BTC/USDC PERP")
    # Markets collected beside the main one, comma-separated (the lab and the shadow book read them).
    extra = tuple(t.strip() for t in os.environ.get("HALO_MARKETDB_EXTRA_TICKERS", "").split(",") if t.strip())
    archive = Path(os.environ["HALO_ARCHIVE_DIR"]) if os.environ.get("HALO_ARCHIVE_DIR") else None

    if args.command == "migrate":
        from . import migrate

        with psycopg.connect(_env("HALO_MARKETDB_OWNER_URL")) as conn:
            applied = migrate.apply(conn)
            roles = migrate.grant(conn)
        print(json.dumps({"applied": applied, "roles": roles}))
    elif args.command == "collect":
        from .collector import Collector

        asyncio.run(Collector(_env("HALO_MARKETDB_URL"), archive, ticker, extra=extra).run())
    elif args.command == "backfill":
        from . import backfill

        only = tuple(part for part in args.only.split(",") if part in backfill.PARTS)
        done = asyncio.run(backfill.run(_env("HALO_MARKETDB_OWNER_URL"), args.ticker or ticker, args.since, only, archive, args.binance_csv))
        print(json.dumps(done, default=str))
    elif args.command == "quality":
        from . import collector, quality

        with psycopg.connect(_env("HALO_MARKETDB_URL"), autocommit=True) as conn:
            print(json.dumps(quality.check(conn, collector.symbols(ticker)["binance"], full_history=True), default=str, indent=1))
    elif args.command == "status":
        url = os.environ.get("HALO_MARKETDB_READ_URL") or _env("HALO_MARKETDB_URL")
        with psycopg.connect(url, autocommit=True) as conn:
            rows = {
                "candles_1m": conn.execute("SELECT source, symbol, count(*), min(open_time), max(open_time) FROM market.candles_1m GROUP BY 1, 2 ORDER BY 1").fetchall(),
                "funding": conn.execute("SELECT venue, count(*), min(settle_time), max(settle_time) FROM market.funding GROUP BY 1 ORDER BY 1").fetchall(),
                "book_snapshots": conn.execute("SELECT count(*), min(seen_at), max(seen_at) FROM market.book_snapshots").fetchall(),
                "metrics": conn.execute("SELECT source, metric, count(*), max(ts) FROM market.metrics GROUP BY 1, 2 ORDER BY 1, 2").fetchall(),
                "intel": conn.execute("SELECT kind, count(*), max(seen_at) FROM market.intel GROUP BY 1 ORDER BY 1").fetchall(),
                "events": conn.execute("SELECT kind, count(*), min(scheduled_at), max(scheduled_at) FROM market.events GROUP BY 1").fetchall(),
                "heartbeat": conn.execute("SELECT component, beat_at, detail FROM ops.heartbeat").fetchall(),
            }
        print(json.dumps(rows, default=str, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
