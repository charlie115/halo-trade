"""python -m halo_trade.lab worker | submit SPEC | run SPEC | list | show ID [--full] | cancel ID
                          | shadow | shadow-once | shadow-status

  worker   takes queued studies one at a time until stopped
  submit   checks a spec and queues it; prints the study's number
  run      runs a spec here and prints what it found; saves nothing
  list     the newest studies
  show     one study: its state, and its checks (or everything with --full)
  cancel   a queued study at once, a running one at its next progress report
  shadow         the shadow books' service: the 20-day breakout and the 30-day momentum on Bitcoin and Ether, no orders (lab/shadow.py)
  shadow-once    each book's newest due decision and one read of Injective's books, now
  shadow-status  the shadow books so far

A spec is JSON, inline or @file, e.g. {"kind": "robustness", "preset": "trend", "days": 2600}.
Keys: kind, preset, name, tuning, grid, days | from, to, restart, train_months, market, costs,
seeds, paths, equity, trail_r, symbol (BTC or ETH), rule (e.g. {"name": "breakout"})
(src/halo_trade/lab/runner.py, parse_spec).

Environment (never printed): HALO_LAB_DB_URL, the halo_lab role; `run` may use HALO_MARKETDB_READ_URL
instead. HALO_LAB_WORKERS processes (default 10), HALO_LAB_WORKER_NAME (default the host name),
HALO_MARKET_TICKER.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

POLL_S = 2.0
LOAD_TRIES = 4
LOAD_WAIT_S = 30.0


def _spec(text: str) -> Any:
    raw = Path(text[1:]).read_text() if text.startswith("@") else text
    try:
        return json.loads(raw)
    except ValueError:
        sys.exit("the spec is not JSON")


def _url(*names: str) -> str:
    for name in names:
        if os.environ.get(name):
            return os.environ[name]
    sys.exit(f"{names[0]} is not set")


def _now_ms() -> int:
    return int(time.time() * 1000)


def serve(url: str, workers: int, name: str, ticker: str, *, once: bool = False) -> None:
    from ..config import Settings
    from ..marketdb.history import Unavailable
    from .runner import Cancelled, SpecError, load_history, parse_spec, run_study
    from .store import Store, StudySink

    log = logging.getLogger("halo_trade.lab")
    settings = Settings()
    store = Store(url).open()
    if store.requeue(name):
        log.info("put back in the queue what %s was running when it stopped", name)
    while True:
        store.beat(name, None, {"idle": True})
        claimed = store.claim(name)
        if claimed is None:
            if once:
                return
            time.sleep(POLL_S)
            continue
        study_id, raw = claimed
        log.info("study %d started", study_id)
        try:
            spec = parse_spec(raw, settings, _now_ms())
            for attempt in range(LOAD_TRIES):
                try:
                    history = load_history(url, ticker, spec)
                    break
                except Unavailable:
                    if attempt == LOAD_TRIES - 1:
                        raise
                    time.sleep(LOAD_WAIT_S)  # the collector is a minute or two behind the hour
            result = run_study(spec, history, settings=settings, workers=workers, sink=StudySink(store, study_id, spec, name))
            store.open()
            store.finish(study_id, result)
            log.info("study %d done in %ss", study_id, result.get("seconds"))
        except Cancelled:
            store.open()
            store.cancelled(study_id)
            log.info("study %d cancelled", study_id)
        except (SpecError, Unavailable) as exc:
            store.open()
            store.fail(study_id, str(exc))
            log.warning("study %d failed: %s", study_id, exc)
        except Exception as exc:  # the worker goes on to the next study
            log.exception("study %d failed", study_id)
            store.open()
            store.fail(study_id, f"{type(exc).__name__}: {exc}")
        if once:
            return


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="halo_trade.lab")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("worker")
    sub.add_parser("submit").add_argument("spec")
    sub.add_parser("run").add_argument("spec")
    sub.add_parser("list").add_argument("--limit", type=int, default=20)
    show = sub.add_parser("show")
    show.add_argument("id", type=int)
    show.add_argument("--full", action="store_true")
    sub.add_parser("cancel").add_argument("id", type=int)
    sub.add_parser("shadow")
    sub.add_parser("shadow-once")
    sub.add_parser("shadow-status")
    args = parser.parse_args(argv)
    workers = int(os.environ.get("HALO_LAB_WORKERS", "10"))
    ticker = os.environ.get("HALO_MARKET_TICKER", "BTC/USDC PERP")

    if args.command == "worker":
        serve(_url("HALO_LAB_DB_URL"), workers, os.environ.get("HALO_LAB_WORKER_NAME") or socket.gethostname(), ticker)
        return 0
    if args.command.startswith("shadow"):
        return _shadow(args.command)
    from ..config import Settings
    from .runner import SpecError, parse_spec

    if args.command in ("submit", "run"):
        try:
            spec = parse_spec(_spec(args.spec), Settings(), _now_ms())
        except SpecError as exc:
            sys.exit(f"spec: {exc}")
        if args.command == "submit":
            from .store import Store

            print(Store(_url("HALO_LAB_DB_URL")).submit(spec))
            return 0
        from .runner import load_history, run_study

        history = load_history(_url("HALO_LAB_DB_URL", "HALO_MARKETDB_READ_URL"), ticker, spec)
        print(json.dumps(run_study(spec, history, settings=Settings(), workers=workers), default=str, indent=1))
        return 0

    from .store import Store

    store = Store(_url("HALO_LAB_DB_URL"))
    if args.command == "list":
        for row in store.studies(args.limit):
            study_id, kind, name, status, progress, created, finished, verdict = row
            done = f"{progress.get('done', 0)}/{progress.get('total', '?')}" if progress else ""
            print(f"{study_id:>5}  {status:<9} {kind:<10} {name[:40]:<40} {done:>9}  {created:%Y-%m-%d %H:%M}  {json.dumps(verdict) if verdict else ''}")
    elif args.command == "show":
        study = store.study(args.id)
        if study is None:
            sys.exit(f"no study {args.id}")
        if not args.full and study["result"]:
            result = study["result"]
            study["result"] = {key: result.get(key) for key in ("verdict", "seconds", "data_version", "engine")}
            study["result"]["gates"] = [{k: g[k] for k in ("name", "state", "detail")} for g in result.get("gates", [])]
        print(json.dumps(study, default=str, indent=1))
    elif args.command == "cancel":
        print(store.cancel(args.id))
    return 0


def _shadow(command: str) -> int:
    import asyncio

    from . import shadow

    url = _url("HALO_LAB_DB_URL")
    if command == "shadow":
        asyncio.run(shadow.serve(url))
        return 0
    if command == "shadow-once":
        async def once() -> None:
            book, feed = shadow.Book(url), shadow.LiveFeed()
            try:
                now = _now_ms()
                print("books read:", await shadow.read_costs(book, feed, now - now % shadow.COST_EVERY_MS))
                for rule in shadow.BOOKS:
                    print(rule.name, json.dumps(await shadow.decide(book, feed, shadow.decision_due(now), now_ms=now, rule=rule)))
            finally:
                book.close()
                await feed.aclose()

        asyncio.run(once())
        return 0
    book = shadow.Book(url)
    for rule in shadow.BOOKS:
        row = book.db.execute(shadow.SUMMARY_SQL["book"], (rule.name,)).fetchone()
        if row is None:
            print(f"{rule.name}: not started")
            continue
        book_id, _, start_ms, cfg, _ = row
        print(f"{rule.name}: from {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(start_ms / 1000))}, {len(cfg['coins'])} coins at {cfg['sleeve_usd']} USDC each")
        total = 0.0
        for coin, decided, _, net, open_usd, position, trades, signal, _ in book.db.execute(shadow.SUMMARY_SQL["latest"], (book_id,)).fetchall():
            total += float(net) + float(open_usd or 0)
            side = position["side"] if position else "flat"
            print(f"  {coin:<5} {decided:%m-%d %H:%M}  closed {float(net):+8.2f}  open {float(open_usd or 0):+8.2f}  {side:<5} trades {trades}  {signal.get('action', '')}")
        print(f"  basket {total:+.2f} USDC")
    for coin, n, spread, cost_1k, cost_10k, last in book.db.execute(shadow.SUMMARY_SQL["costs"]).fetchall():
        print(f"  {coin:<5} book reads {n:>4}  spread {spread or 0:6.2f} bps  1k {cost_1k if cost_1k is not None else float('nan'):6.2f}  10k {cost_10k if cost_10k is not None else float('nan'):6.2f} bps (assumed {shadow.SPREAD_BPS / 2} a side)")
    book.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
