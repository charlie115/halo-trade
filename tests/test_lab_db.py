"""The lab against a real TimescaleDB: the queue, the worker, what is saved, reuse, cancelling, and
what each role may touch. Skipped unless HALO_TEST_MARKETDB_URL is set (see test_marketdb_db.py)."""
from __future__ import annotations

import calendar
import json
import math
import random
import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

from halo_trade import backtest
from halo_trade.lab import __main__ as lab_main
from halo_trade.lab.runner import Cancelled, parse_spec
from halo_trade.lab.store import Store
from halo_trade.marketdb import migrate, sources, store as market_store
from tests import backtest_cases as bc
from tests.test_marketdb_db import URL, url_for

pytestmark = pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
PASSWORDS = {"HALO_MARKETDB_COLLECTOR_PASSWORD": "collectorpw", "HALO_MARKETDB_READER_PASSWORD": "readerpw", "HALO_MARKETDB_LAB_PASSWORD": "labpw"}
MIN, HOUR, DAY = 60_000, 3_600_000, 86_400_000
START = calendar.timegm((2026, 9, 15, 0, 0, 0)) * 1000
END = START + 40 * DAY  # 2026-10-25: half of September and most of October, two monthly periods
NOW = END + DAY
GRID = {"stop_atr": [1.5, 2.0], "take_profit_atr": [3.0, 4.0]}


@pytest.fixture
def db():
    name = f"halo_lab_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    conn = psycopg.connect(url_for(name), autocommit=True)
    migrate.apply(conn)
    migrate.grant(conn, PASSWORDS)
    yield name, conn
    conn.close()
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def fill(conn: psycopg.Connection) -> None:
    """Binance minutes from the warm-up to the end along a trending random walk, funding every 8 h,
    a Fed meeting, and an hour of book snapshots."""
    rnd = random.Random(5)
    rows, price, drift = [], 60_000.0, 0.0
    for t in range(backtest.warmup_start(START), END, MIN):
        if t % (6 * HOUR) == 0 and rnd.random() < 0.3:
            drift = rnd.choice((-0.00004, 0.0, 0.00004))
        path = [round(price, 1)]
        for _ in range(3):
            price *= math.exp(rnd.gauss(drift, 0.00025))
            path.append(round(price, 1))
        rows.append(sources.Bar(t, path[0], max(path), min(path), path[-1], 1.0))
    market_store.insert_candles(conn, "binance-futures", "BTCUSDT", rows)
    first = backtest.warmup_start(START)
    market_store.insert_funding(conn, [sources.Funding("binance", "BTCUSDT", t, 0.0001) for t in range(first - first % (8 * HOUR) + 8 * HOUR, END, 8 * HOUR)])
    market_store.insert_events(conn, "fomc_decision", [START + 20 * DAY], "fed-calendar")
    for index in range(60):
        seen = market_store.ts(END - 2 * HOUR + index * MIN)
        conn.execute(
            "INSERT INTO market.book_snapshots (network, market_id, seen_at, event_time, mark, best_bid, best_ask, bids, asks) VALUES ('mainnet', '0xm', %s, %s, 100, 99.99, 100.01, %s, %s)",
            (seen, seen, json.dumps([["99.99", "5"], ["99.9", "100"]]), json.dumps([["100.01", "5"], ["100.1", "100"]])),
        )


def lab_url(name: str) -> str:
    return url_for(name, "halo_lab", "labpw")


def study_spec(**changes):
    raw = {"kind": "robustness", "preset": "trend", "start_ms": START, "end_ms": END, "grid": GRID, "seeds": 2, "train_months": 1, "paths": 200}
    raw.update(changes)
    return parse_spec(raw, bc.SETTINGS, NOW)


def serve_once(name: str) -> None:
    lab_main.serve(lab_url(name), 2, "test-worker", "BTC/USDC PERP", once=True)


def without_times(value):
    if isinstance(value, dict):
        return {k: without_times(v) for k, v in value.items() if k != "seconds"}
    if isinstance(value, list):
        return [without_times(v) for v in value]
    return value


def test_a_queued_study_is_run_and_saved_and_the_next_one_reuses_its_runs(db):
    name, conn = db
    fill(conn)
    store = Store(lab_url(name))
    first = store.submit(study_spec())
    serve_once(name)
    study = store.study(first)
    assert study["status"] == "done", study["error"]
    result = study["result"]
    assert [gate["id"] for gate in result["gates"]] == ["out_of_sample", "neighbours", "timing", "costs", "regimes", "luck", "sample", "overfit", "baseline"]
    assert study["progress"]["done"] == study["progress"]["total"] == 3 + 1 + 14 + 2 + 2  # the base is a grid point: run once
    assert study["engine"] == result["engine"] and study["data_version"] == result["data_version"]
    roles = dict(conn.execute("SELECT role, count(*) FROM lab.runs WHERE study_id = %s GROUP BY role", (first,)).fetchall())
    assert roles == {"candidate": 3, "base": 1, "offset": 14, "costs": 2, "random": 2}
    kept = conn.execute("SELECT count(*) FROM lab.trades t JOIN lab.runs r ON r.id = t.run_id WHERE r.study_id = %s AND r.role = 'base'", (first,)).fetchone()[0]
    assert kept == result["base"]["trades"] > 0

    second = store.submit(study_spec())
    serve_once(name)
    again = store.study(second)
    assert again["status"] == "done" and without_times(again["result"]) == without_times(result)
    fresh = conn.execute("SELECT count(*) FROM lab.runs WHERE study_id = %s AND seconds > 0", (second,)).fetchone()[0]
    assert fresh == 1  # only the run under test, whose trades are kept, ran again

    replay = store.submit(study_spec(kind="replay", grid=None))
    serve_once(name)
    done = store.study(replay)
    logged = conn.execute("SELECT count(*) FROM lab.decisions d JOIN lab.runs r ON r.id = d.run_id WHERE r.study_id = %s", (replay,)).fetchone()[0]
    assert done["status"] == "done" and logged == done["result"]["summary"]["decisions"] > 0
    beat = conn.execute("SELECT study_id, detail FROM lab.workers WHERE name = 'test-worker'").fetchone()
    assert beat is not None


def test_cancelling_failing_and_picking_up_after_a_stop(db, monkeypatch):
    name, conn = db
    fill(conn)
    store = Store(lab_url(name))
    queued = store.submit(study_spec())
    assert store.cancel(queued) == "cancelled" and store.cancel(queued) == "not running"
    serve_once(name)
    assert store.study(queued)["status"] == "cancelled"

    running = store.submit(study_spec())
    assert store.claim("elsewhere") == (running, store.study(running)["spec"])
    assert store.cancel(running) == "cancel"
    with pytest.raises(Cancelled):
        store.progress(running, {"done": 1, "total": 2})

    stranded = store.submit(study_spec())
    store.claim("crashed")
    assert store.study(stranded)["status"] == "running" and store.requeue("crashed") == 1
    assert store.study(stranded)["status"] == "queued"
    store.cancel(stranded)

    monkeypatch.setattr(lab_main, "LOAD_WAIT_S", 0)
    empty = store.submit(study_spec(start_ms=calendar.timegm((2021, 1, 1, 0, 0, 0)) * 1000, end_ms=calendar.timegm((2021, 2, 1, 0, 0, 0)) * 1000))
    serve_once(name)
    failed = store.study(empty)
    assert failed["status"] == "failed" and "missing" in failed["error"]


def test_each_role_touches_only_its_own(db):
    name, conn = db
    with psycopg.connect(lab_url(name), autocommit=True) as lab:
        assert lab.execute("SELECT count(*) FROM market.candles_1m").fetchone()[0] == 0
        lab.execute("INSERT INTO lab.studies (kind, spec) VALUES ('sweep', %s)", (Jsonb({}),))
        for statement in ("INSERT INTO market.events VALUES ('x', now(), 'y', now(), now())", "DELETE FROM market.funding", "DROP TABLE lab.trades"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                lab.execute(statement)
    with psycopg.connect(url_for(name, "halo_reader", "readerpw"), autocommit=True) as reader:
        assert reader.execute("SELECT count(*) FROM lab.studies").fetchone()[0] == 1
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("UPDATE lab.studies SET name = 'x'")
    with psycopg.connect(url_for(name, "halo_collector", "collectorpw"), autocommit=True) as collector:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            collector.execute("SELECT count(*) FROM lab.studies")
