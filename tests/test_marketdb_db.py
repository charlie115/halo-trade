"""The market database against a real TimescaleDB. Skipped unless HALO_TEST_MARKETDB_URL names a server
where its user may create databases and roles (a throwaway container: see docs/RUNBOOK.md 9d)."""
from __future__ import annotations

import gzip
import json
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import psycopg
import pytest

from halo_trade.marketdb import collector, migrate, quality, sources, store

URL = os.environ.get("HALO_TEST_MARKETDB_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
MIN = 60_000
PASSWORDS = {"HALO_MARKETDB_COLLECTOR_PASSWORD": "collectorpw", "HALO_MARKETDB_READER_PASSWORD": "readerpw"}


def url_for(dbname: str, user: str | None = None, password: str | None = None) -> str:
    info = psycopg.conninfo.conninfo_to_dict(URL)
    info["dbname"] = dbname
    if user:
        info["user"], info["password"] = user, password
    return psycopg.conninfo.make_conninfo(**info)


@pytest.fixture
def db():
    name = f"halo_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    conn = psycopg.connect(url_for(name), autocommit=True)
    migrate.apply(conn)
    migrate.grant(conn, PASSWORDS)
    yield name, conn
    conn.close()
    with psycopg.connect(URL, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def minute(dt: datetime) -> int:
    return int(dt.timestamp() * 1000) // MIN * MIN


def bars(start_ms: int, count: int, price: float = 100.0) -> list[sources.Bar]:
    return [sources.Bar(start_ms + i * MIN, price + i, price + i + 2, price + i - 1, price + i + 1, 1.0) for i in range(count)]


def test_migrations_run_once_and_an_edited_one_stops_the_run(db):
    _, conn = db
    assert migrate.apply(conn) == []
    conn.execute("UPDATE ops.schema_migrations SET sha256 = 'x' WHERE version = '0001_market'")
    with pytest.raises(migrate.MigrationError):
        migrate.apply(conn)


def test_the_collector_writes_but_deletes_nothing_and_the_reader_only_reads(db):
    name, _ = db
    with psycopg.connect(url_for(name, "halo_collector", "collectorpw"), autocommit=True) as writer:
        assert store.insert_candles(writer, "binance-futures", "BTCUSDT", bars(1_794_000_000_000, 3)) == 3
        for statement in ("DELETE FROM market.candles_1m", "DROP TABLE market.funding", "TRUNCATE market.candles_1m"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                writer.execute(statement)
    with psycopg.connect(url_for(name, "halo_reader", "readerpw"), autocommit=True) as reader:
        assert reader.execute("SELECT count(*) FROM market.candles_1m").fetchone()[0] == 3
        assert reader.execute("SELECT count(*) FROM market.candles_1h").fetchone()[0] >= 1
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            reader.execute("INSERT INTO market.events VALUES ('x', now(), 'y', now(), now())")


def test_writes_are_idempotent_and_bad_candles_are_refused(db):
    _, conn = db
    rows = bars(1_794_000_000_000, 10)
    assert store.insert_candles(conn, "binance-futures", "BTCUSDT", rows) == 10
    assert store.insert_candles(conn, "binance-futures", "BTCUSDT", rows, seen_ms=1_794_100_000_000) == 0  # the backfilled copy stays
    seen, backfill = conn.execute("SELECT seen_at, backfill FROM market.candles_1m ORDER BY open_time LIMIT 1").fetchone()
    assert backfill is True and seen == store.ts(1_794_000_000_000 + MIN + store.BACKFILL_DELAY_MS)
    with pytest.raises(psycopg.errors.CheckViolation):
        store.insert_candles(conn, "binance-futures", "BTCUSDT", [sources.Bar(1_794_000_600_000, 10, 9, 8, 11, 1)])


def test_longer_bars_are_built_from_the_minutes(db):
    _, conn = db
    start = 1_794_355_200_000 - 4 * 3600_000  # four hours before 11-11 00:00 UTC
    store.insert_candles(conn, "binance-futures", "BTCUSDT", bars(start, 120))
    conn.execute("CALL refresh_continuous_aggregate('market.candles_1h', NULL, NULL)")
    hours = conn.execute("SELECT open_time, open, high, low, close, minutes FROM market.candles_1h WHERE source = 'binance-futures' ORDER BY open_time").fetchall()
    assert len(hours) == 2 and [h[5] for h in hours] == [60, 60]
    assert (hours[0][1], hours[0][2], hours[0][3], hours[0][4]) == (100.0, 161.0, 99.0, 160.0)
    # A minute added after the refresh shows up at once: the newest bars are computed on read.
    store.insert_candles(conn, "binance-futures", "BTCUSDT", bars(start + 120 * MIN, 1, 500.0))
    assert conn.execute("SELECT max(high) FROM market.candles_1h").fetchone()[0] == 502.0


def write(path, rows, gz=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row) + "\n" for row in rows)
    if gz:
        with gzip.open(path, "wt") as handle:
            handle.write(text)
    else:
        path.write_text(text)


def test_the_recorder_files_go_in_once_even_after_a_day_is_sealed(db, tmp_path):
    _, conn = db
    t = 1_794_355_200_000
    book = lambda i: {"seen_ms": t + i * 5000, "event_ms": t + i * 5000 - 2000, "market_id": "0xm", "mark": str(73000 + i), "bids": [], "asks": []}  # noqa: E731
    day = tmp_path / "book-mainnet" / "2026-11-11.jsonl"
    write(day, [book(0), book(1)])
    write(tmp_path / "intel-fomc" / "2026-11-11.jsonl", [{"seen_ms": t, "event_ms": t, "payload": {"events": [t + 86_400_000], "recent": [t - 86_400_000]}}])
    assert store.import_archive(conn, tmp_path)["book"] == 2
    assert store.import_archive(conn, tmp_path)["lines"] == 0
    with open(day, "a") as handle:
        handle.write(json.dumps(book(2)) + "\n")
    assert store.import_archive(conn, tmp_path)["book"] == 1
    # The recorder seals the day: the same lines, now in a gzip. Nothing comes in twice.
    with open(day, "rb") as source, gzip.open(str(day) + ".gz", "wb") as target:
        shutil.copyfileobj(source, target)
    day.unlink()
    assert store.import_archive(conn, tmp_path)["lines"] == 0
    assert conn.execute("SELECT count(*) FROM market.book_snapshots").fetchone()[0] == 3
    assert conn.execute("SELECT count(*) FROM market.events WHERE kind = 'fomc_decision'").fetchone()[0] == 2


def test_quality_finds_a_missing_minute_and_a_silent_book(db):
    name, conn = db
    now = datetime.now(timezone.utc)
    end = minute(now)
    rows = [bar for bar in bars(end - 48 * 3600_000, 48 * 60) if bar.open_ms != end - 3600_000]
    store.insert_candles(conn, "binance-futures", "BTCUSDT", rows, seen_ms=end)
    with psycopg.connect(url_for(name, "halo_collector", "collectorpw"), autocommit=True) as writer:
        result = quality.check(writer, "BTCUSDT")
    assert result["candles_binance"]["missing_minutes_48h"] == 1 and result["candles_binance"]["status"] == "warn"
    assert result["book"]["status"] == "bad"
    assert conn.execute("SELECT count(*) FROM ops.alerts WHERE kind = 'marketdb_quality'").fetchone()[0] >= 1
    assert conn.execute("SELECT count(DISTINCT dataset) FROM ops.quality").fetchone()[0] == len(result)


def fake_sources(now_ms: int, down: set[str] = frozenset(), down_urls: set[str] = frozenset()):
    def handler(request: httpx.Request) -> httpx.Response:
        host, path, params = request.url.host, request.url.path, dict(request.url.params)
        if any(part in host for part in down) or any(part in str(request.url) for part in down_urls):
            return httpx.Response(500)
        if path.endswith("/klines"):
            start = int(params["startTime"])
            rows = [[t, "100", "102", "99", "101", "3"] for t in range(start, min(start + 1500 * MIN, now_ms - now_ms % MIN), MIN)]
            return httpx.Response(200, json=rows)
        if path.endswith("/fundingRate"):
            return httpx.Response(200, json=[{"fundingTime": now_ms - 3600_000, "fundingRate": "0.0001"}])
        if "bybit" in host:
            return httpx.Response(200, json={"retCode": 0, "result": {"list": [{"fundingRateTimestamp": str(now_ms - 3600_000), "fundingRate": "0.0002"}]}})
        if "okx" in host:
            return httpx.Response(200, json={"code": "0", "data": [{"fundingTime": str(now_ms - 3600_000), "realizedRate": "0.0003"}]})
        if path.endswith("/fundingRates"):
            market, skip = params["marketId"], int(params.get("skip", 0))
            newest = now_ms - now_ms % 3600_000
            rows = [{"marketId": market, "rate": "0.00002", "timestamp": newest - k * 3600_000 + 120} for k in range(skip, min(skip + 100, 1000))]
            return httpx.Response(200, json={"fundingRates": rows, "paging": {"total": 1000}})
        if path.endswith("/markets"):
            return httpx.Response(200, json={"markets": [{"ticker": "BTC/USDC PERP", "marketId": "0xmain"}, {"ticker": "ETH/USDC PERP", "marketId": "0xeth"}]})
        if path.endswith("/history"):
            frm = int(params["from"]) * 1000
            times = list(range(frm - frm % MIN, frm - frm % MIN + 10 * MIN, MIN))
            return httpx.Response(200, json={"s": "ok", "t": [t // 1000 for t in times], "o": [1] * 10, "h": [1] * 10, "l": [1] * 10, "c": [1] * 10, "v": [0] * 10})
        if "federalreserve" in host:
            return httpx.Response(200, text='<h4>2026 FOMC Meetings</h4><div class="fomc-meeting__month"><strong>Dec</strong></div><div class="fomc-meeting__date">8-9</div>')
        return httpx.Response(404)
    return sources.Http(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_a_collector_pass_fills_every_dataset_and_one_source_down_stops_nothing(db, tmp_path):
    name, conn = db
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    write(tmp_path / "book-mainnet" / "2026-11-11.jsonl", [{"seen_ms": now, "event_ms": now - 2000, "market_id": "0xmain", "mark": "73000"}])
    worker = collector.Collector(url_for(name, "halo_collector", "collectorpw"), tmp_path, "BTC/USDC PERP", http=fake_sources(now, down={"okx"}))
    worker._next = {}
    await worker.tick()
    assert worker.failures == {"funding": 1}  # OKX is down; binance and bybit were written in the same pass before it
    counts = dict(conn.execute("SELECT source, count(*) FROM market.candles_1m GROUP BY source").fetchall())
    assert counts["binance-futures"] >= 2 * 24 * 60 - 1 and counts["injective-mainnet"] >= 1
    assert conn.execute("SELECT count(*) FROM market.book_snapshots").fetchone()[0] == 1
    assert {row[0] for row in conn.execute("SELECT venue FROM market.funding")} == {"binance", "bybit", "injective"}
    # Injective's hourly settlements: a first pass reaches 30 days back, under the ticker's name.
    hours, symbol = conn.execute("SELECT count(*), min(symbol) FROM market.funding WHERE venue = 'injective'").fetchone()
    assert symbol == "BTC/USDC PERP" and 30 * 24 - 2 <= hours <= 30 * 24
    assert conn.execute("SELECT count(*) FROM ops.heartbeat WHERE component = 'collector'").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM market.events").fetchone()[0] == 1
    worker.http = fake_sources(now)
    worker._next = {}
    await worker.tick()
    assert {row[0] for row in conn.execute("SELECT venue FROM market.funding")} == {"binance", "bybit", "okx", "injective"}
    assert conn.execute("SELECT count(*) FROM market.funding WHERE venue = 'injective'").fetchone()[0] == hours  # caught up: nothing twice



async def test_an_extra_market_is_collected_beside_the_main_one_and_its_failure_is_its_own(db, tmp_path):
    name, conn = db
    now = int(datetime.now(timezone.utc).timestamp() * 1000)
    worker = collector.Collector(url_for(name, "halo_collector", "collectorpw"), tmp_path, "BTC/USDC PERP", http=fake_sources(now), extra=["ETH/USDC PERP", "BTC/USDC PERP"],
                                 clock=lambda: now / 1000)  # a fixed clock: no new minute between the passes
    assert [m["binance"] for m in worker.markets] == ["BTCUSDT", "ETHUSDT"]  # the main ticker named again is not collected twice
    worker._next = {}
    await worker.tick()
    symbols = {row[0] for row in conn.execute("SELECT DISTINCT symbol FROM market.candles_1m WHERE source = 'binance-futures'")}
    assert symbols == {"BTCUSDT", "ETHUSDT"}
    assert {row[0] for row in conn.execute("SELECT DISTINCT symbol FROM market.candles_1m WHERE source = 'injective-mainnet'")} == {"0xmain", "0xeth"}
    assert {row[0] for row in conn.execute("SELECT DISTINCT symbol FROM market.funding")} >= {"BTCUSDT", "ETHUSDT"}
    assert worker.failures == {}

    worker.http = fake_sources(now, down_urls={"ETHUSDT"})
    worker._next = {}
    await worker.tick()
    # The candles are caught up within the minute; funding asks again, and only Ether's fails.
    assert worker.failures == {"funding:ETHUSDT": 1}

# ---------------------------------------------------------------- what the backtest reads
from decimal import Decimal as D  # noqa: E402

from halo_trade import backtest  # noqa: E402
from halo_trade.marketdb import history as stored_history  # noqa: E402

DAY = 86_400_000
END = 1_794_355_200_000  # 2026-11-11 00:00 UTC
START = END - DAY
WARMUP = backtest.warmup_start(START)


def fill_market(conn, *, end: int = END, funding: bool = True) -> None:
    rows = []
    for index, open_ms in enumerate(range(WARMUP, end, MIN)):
        price = round(100 + index * 0.01, 2)
        rows.append(sources.Bar(open_ms, price, price + 1, price - 1, price + 0.5, 1.0))
    store.insert_candles(conn, "binance-futures", "BTCUSDT", rows)
    if funding:
        store.insert_funding(conn, [sources.Funding("binance", "BTCUSDT", START + 8 * 3600_000, 0.0001)])
    store.insert_events(conn, "fomc_decision", [START + 3 * DAY], "fed-calendar")
    for index in range(60):
        seen = store.ts(END - 2 * 3600_000 + index * MIN)
        conn.execute(
            "INSERT INTO market.book_snapshots (network, market_id, seen_at, event_time, mark, best_bid, best_ask, bids, asks) "
            "VALUES ('mainnet', '0xm', %s, %s, 100, 99.99, 100.01, %s, %s) ON CONFLICT DO NOTHING",
            (seen, seen, json.dumps([["99.99", "5"], ["99.9", "100"]]), json.dumps([["100.01", "5"], ["100.1", "100"]])),
        )


async def test_the_backtest_reads_a_complete_history_with_minutes_calendar_and_costs(db):
    name, conn = db
    fill_market(conn)
    history = await stored_history.load(url_for(name, "halo_reader", "readerpw"), "BTCUSDT", START, END, WARMUP)
    assert history.source == "market_database"
    assert len(history.hourly) == (END - WARMUP) // 3600_000 and len(history.quarters) == 96 and len(history.minutes) == 1440
    first = history.hourly[0]
    assert first.open_ms == WARMUP and first.open == D("100")
    assert float(first.high) == pytest.approx(101.59) and float(first.low) == pytest.approx(99.0) and float(first.close) == pytest.approx(101.09)
    quarter = history.quarters[0]
    inside = history.minutes.inside(quarter.open_ms, quarter.open_ms + 15 * MIN)
    assert len(inside) == 15 and inside[0].open == quarter.open and max(m.high for m in inside) == quarter.high and inside[-1].close == quarter.close
    assert history.funding == [(START + 8 * 3600_000, D("0.0001"))]
    assert history.fomc == [START + 3 * DAY]
    assert history.book is not None and history.book.samples == 60 and history.book.spread_bps == D("2.00")
    # The same rows read twice: the same data version.
    again = await stored_history.load(url_for(name, "halo_reader", "readerpw"), "BTCUSDT", START, END, WARMUP)
    assert backtest.content_digest(again) == backtest.content_digest(history)


async def test_with_injective_funding_a_position_pays_its_hourly_rates_and_binances_plus_the_premium_before(db):
    name, conn = db
    fill_market(conn, funding=False)
    first = START + 12 * 3600_000
    store.insert_funding(conn, [sources.Funding("binance", "BTCUSDT", START + k * 8 * 3600_000, 0.0001) for k in range(3)])
    store.insert_funding(conn, [sources.Funding("injective", "BTC/USDC PERP", first + k * 3600_000, 0.00004) for k in range(12)])
    reader = url_for(name, "halo_reader", "readerpw")
    plain = await stored_history.load(reader, "BTCUSDT", START, END, WARMUP)
    paid = await stored_history.load(reader, "BTCUSDT", START, END, WARMUP, funding="injective")
    # Since Injective's begin: its hourly mean times 8 (0.00032) less Binance's (0.0001), a year.
    assert paid.funding_source == "injective" and paid.funding_premium == pytest.approx(D("0.00022") * 1095)
    assert paid.funding == [(START, D("0.0001") + D("0.00022")), (START + 8 * 3600_000, D("0.0001") + D("0.00022"))] + [
        (first + k * 3600_000, D("0.00004")) for k in range(12)]
    assert paid.desk_funding == plain.funding and plain.desk_funding is None and plain.funding_source == "binance"
    assert backtest.content_digest(paid) != backtest.content_digest(plain)
    # The decisions read the desk's (Binance's) funding; the position pays Injective's.
    assert backtest.prepare(paid).funding_bps(START + 9 * 3600_000) == backtest.prepare(plain).funding_bps(START + 9 * 3600_000) == 1.0
    with pytest.raises(stored_history.Unavailable, match="no Injective funding"):
        await stored_history.load(reader, "ETHUSDT", START, END, WARMUP, funding="injective")

async def test_minutes_read_in_stretches_over_several_connections_are_the_same_bits(db, monkeypatch):
    name, conn = db
    fill_market(conn)
    url = url_for(name, "halo_reader", "readerpw")
    whole = await stored_history.load(url, "BTCUSDT", START, END, WARMUP)
    monkeypatch.setattr(stored_history, "MINUTE_PART_DAYS", 0.25)
    assert len(stored_history.minute_parts(START, END)) == 4
    parts = await stored_history.load(url, "BTCUSDT", START, END, WARMUP)
    for column in ("open_ms", "open", "high", "low", "close"):
        assert getattr(parts.minutes, column).tobytes() == getattr(whole.minutes, column).tobytes()
    assert backtest.content_digest(parts) == backtest.content_digest(whole)


async def test_a_gap_a_late_minute_or_no_funding_sends_the_backtest_to_binance(db):
    name, conn = db
    reader = url_for(name, "halo_reader", "readerpw")
    fill_market(conn, end=END - 2 * MIN)
    with pytest.raises(stored_history.Unavailable, match="last minute"):
        await stored_history.load(reader, "BTCUSDT", START, END, WARMUP)
    fill_market(conn)
    # Older than the hourly bars' refresh window (3 days), so no stored copy of those hours hides the gap.
    conn.execute("DELETE FROM market.candles_1m WHERE open_time >= %s AND open_time < %s", (store.ts(START - 100 * 3600_000), store.ts(START - 95 * 3600_000)))
    with pytest.raises(stored_history.Unavailable, match="5 hourly bars missing"):
        await stored_history.load(reader, "BTCUSDT", START, END, WARMUP)
    conn.execute("DELETE FROM market.funding")
    fill_market(conn)
    conn.execute("DELETE FROM market.funding")
    with pytest.raises(stored_history.Unavailable, match="no funding"):
        await stored_history.load(reader, "BTCUSDT", START, END, WARMUP)
    with pytest.raises(stored_history.Unavailable, match="cannot connect"):
        await stored_history.load(url_for(name, "halo_reader", "wrongpw"), "BTCUSDT", START, END, WARMUP)
