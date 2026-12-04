"""python -m halo_trade.cup add | import | deactivate | window | sync | run | scores | status

Connection string from HALO_MARKETDB_URL (the halo_collector role, which may write the cup's
tables); never printed. Perpetual fills only; HALO_CUP_SPOT=on also reads spot fills, and
`scores --with-spot` counts them. Times are ISO 8601 in UTC, e.g. 2026-12-06T00:00Z.

  add ADDRESS [--label L] [--account A] [--registered-at T] [--source S]
  import FILE.csv [--source S]          columns: address, label, account, registered_at (the last three optional)
  deactivate ADDRESS                    out of the cup: no more reads, left out of scores and CP (nothing is deleted)
  window NAME START END                 a scored window, e.g. r1 2026-12-06T00:00Z 2026-12-11T00:00Z
  sync                                  one pass now
  run                                   a pass every 5 minutes until stopped
  scores [--window NAME ...|all] [--csv FILE|-] [--json] [--cp-pool N] [--cp-per-trade N]
         [--min-trade-usd X] [--daily-cap N] [--since-registration] [--with-spot]
  status                                wallets, rows, newest fill, last pass
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import psycopg

from . import score, sources, store

CSV_COLUMNS = (
    "rank_volume", "address", "evm", "label", "account", "trades", "fills", "cp", "volume_usd", "maker_usd", "taker_usd",
    "self_trade_usd", "unpriced_fills", "liquidations", "realized_usd", "fees_usd", "funding_usd", "result_usd",
    "start_value_usd", "end_value_usd", "return_pct", "rank_return", "first_trade", "last_trade",
)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"{name} is not set")
    return value


def parse_time(value: str) -> int:
    text = value.strip().replace("Z", "+00:00")
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def iso(ms: Optional[int]) -> str:
    return "" if ms is None else datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def wallet_of(address: str, label: Optional[str], account: Optional[str], registered: Optional[str], source: str) -> store.Wallet:
    evm = sources.evm_of(address)
    return store.Wallet(
        address=sources.inj_of(evm), evm=evm, label=(label or None) and label.strip()[:80], account=(account or None) and account.strip()[:80],
        registered_ms=parse_time(registered) if registered else int(time.time() * 1000), source=source[:32],
    )


def compute(conn: psycopg.Connection, names: list[str], rules: score.Rules) -> list[score.Row]:
    windows = store.windows(conn)
    if not windows:
        raise SystemExit("no window yet: add one with `window NAME START END`")
    spans = score.spans_of(names, windows)
    every = [(w.start_ms, w.end_ms) for w in windows]
    first, last = min(s for s, _ in every), max(e for _, e in every)
    wallets = store.wallets(conn)  # a deactivated wallet is out of the scores and the CP; its rows stay
    fills = store.fills_between(conn, first, last)
    cp = score.award_cp(score.trades(score.counted(fills, rules)), every, {w.address: w.registered_ms for w in wallets}, rules)
    lo, hi = min(s for s, _ in spans), max(e for _, e in spans)
    return score.score(wallets, spans, fills, store.funding_between(conn, lo, hi), store.values_between(conn, lo, hi), cp, rules)


def _cell(row: score.Row, column: str) -> Any:
    if column == "first_trade":
        return iso(row.first_ms)
    if column == "last_trade":
        return iso(row.last_ms)
    value = getattr(row, column)
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal("0.000001")), "f") if column != "return_pct" else format(value, "f")
    return "" if value is None else value


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="halo_trade.cup")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add")
    add.add_argument("address")
    add.add_argument("--label")
    add.add_argument("--account")
    add.add_argument("--registered-at")
    add.add_argument("--source", default="form")
    imp = sub.add_parser("import")
    imp.add_argument("file", type=Path)
    imp.add_argument("--source", default="form")
    off = sub.add_parser("deactivate")
    off.add_argument("address")
    win = sub.add_parser("window")
    win.add_argument("name")
    win.add_argument("start")
    win.add_argument("end")
    sub.add_parser("sync")
    sub.add_parser("run")
    sc = sub.add_parser("scores")
    sc.add_argument("--window", nargs="+", default=["all"])
    sc.add_argument("--csv", type=Path)
    sc.add_argument("--json", action="store_true")
    sc.add_argument("--cp-pool", type=int, default=score.Rules.cp_pool)
    sc.add_argument("--cp-per-trade", type=int, default=score.Rules.cp_per_trade)
    sc.add_argument("--min-trade-usd", type=Decimal, default=score.Rules.min_trade_usd)
    sc.add_argument("--daily-cap", type=int)
    sc.add_argument("--since-registration", action="store_true")
    sc.add_argument("--with-spot", action="store_true", help="count spot fills too (read only with HALO_CUP_SPOT=on)")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    dsn = _env("HALO_MARKETDB_URL")

    if args.command in ("sync", "run"):
        from .tracker import Tracker

        tracker = Tracker(dsn, spot=os.environ.get("HALO_CUP_SPOT", "") == "on")
        if args.command == "run":
            asyncio.run(tracker.run())
        else:
            print(json.dumps(asyncio.run(tracker.pass_once())))
        return 0

    with psycopg.connect(dsn, autocommit=True, application_name="halo-cup-admin") as conn:
        if args.command == "add":
            wallet = wallet_of(args.address, args.label, args.account, args.registered_at, args.source)
            print(json.dumps({"address": wallet.address, "evm": wallet.evm, "new": store.add_wallet(conn, wallet)}))
        elif args.command == "import":
            added = updated = 0
            bad: list[int] = []
            with args.file.open(newline="", encoding="utf-8-sig") as handle:
                for line, item in enumerate(csv.DictReader(handle), start=2):
                    try:
                        wallet = wallet_of(item.get("address", ""), item.get("label"), item.get("account"), item.get("registered_at"), args.source)
                    except ValueError:
                        bad.append(line)
                        continue
                    if store.add_wallet(conn, wallet):
                        added += 1
                    else:
                        updated += 1
            print(json.dumps({"added": added, "updated": updated, "refused_lines": bad}))
        elif args.command == "deactivate":
            print(json.dumps({"deactivated": store.set_active(conn, sources.inj_of(args.address), False)}))
        elif args.command == "window":
            window = store.Window(args.name, parse_time(args.start), parse_time(args.end))
            if window.end_ms <= window.start_ms:
                sys.exit("the window must end after it starts")
            store.set_window(conn, window)
            rewound = store.rewind_cursors(conn, window.start_ms)  # a window moved earlier is read from its new start
            print(json.dumps({"window": args.name, "start": iso(window.start_ms), "end": iso(window.end_ms), "rewound": rewound}))
        elif args.command == "scores":
            rules = score.Rules(cp_per_trade=args.cp_per_trade, cp_pool=args.cp_pool, min_trade_usd=args.min_trade_usd,
                                daily_cap=args.daily_cap, since_registration=args.since_registration,
                                kinds=("derivative", "spot") if args.with_spot else ("derivative",))
            rows = compute(conn, args.window, rules)
            to_stdout = args.csv is not None and str(args.csv) == "-"
            if args.csv:
                handle = sys.stdout if to_stdout else args.csv.open("w", newline="", encoding="utf-8")
                writer = csv.writer(handle)
                writer.writerow(CSV_COLUMNS)
                for row in rows:
                    writer.writerow([_cell(row, column) for column in CSV_COLUMNS])
                if not to_stdout:
                    handle.close()
            totals = {
                "window": args.window, "rules": {k: str(v) for k, v in asdict(rules).items()}, "wallets": len(rows),
                "trading_wallets": sum(1 for r in rows if r.fills), "trades": sum(r.trades for r in rows),
                "volume_usd": str(sum((r.volume_usd for r in rows), Decimal(0)).quantize(Decimal("0.01"))), "cp": sum(r.cp for r in rows),
                "self_trade_usd": str(sum((r.self_trade_usd for r in rows), Decimal(0)).quantize(Decimal("0.01"))),
            }
            if args.json:
                totals["rows"] = [{column: _cell(row, column) for column in CSV_COLUMNS} for row in rows]
            print(json.dumps(totals, indent=1), file=sys.stderr if to_stdout else sys.stdout)
        elif args.command == "status":
            status = {
                "wallets": conn.execute("SELECT count(*) FILTER (WHERE active), count(*) FROM cup.wallets").fetchone(),
                "windows": [(w.name, iso(w.start_ms), iso(w.end_ms)) for w in store.windows(conn)],
                "fills": conn.execute("SELECT kind, count(*), max(executed_at) FROM cup.fills GROUP BY kind ORDER BY kind").fetchall(),
                "unmatched": conn.execute("SELECT count(*) FROM cup.fills WHERE counterparties IS NULL").fetchone()[0],
                "funding": conn.execute("SELECT count(*), max(paid_at) FROM cup.funding").fetchone(),
                "values": conn.execute("SELECT count(*), max(seen_at) FROM cup.account_values").fetchone(),
                "heartbeat": conn.execute("SELECT beat_at, detail FROM ops.heartbeat WHERE component = 'cup'").fetchone(),
            }
            print(json.dumps(status, default=str, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
