"""The market database's readers and file handling, without a database."""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import httpx
import pytest

from halo_trade import backtest, fomc
from halo_trade.marketdb import collector, history, migrate, sources, store

T = 1_794_355_200_000  # 2026-11-11 00:00 UTC
MIN = 60_000


def http(handler) -> sources.Http:
    return sources.Http(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_each_venue_names_the_same_perpetual():
    assert collector.symbols("BTC/USDC PERP") == {"binance": "BTCUSDT", "bybit": "BTCUSDT", "okx": "BTC-USDT-SWAP", "ticker": "BTC/USDC PERP"}
    with pytest.raises(ValueError):
        collector.symbols("B&TC/USDC PERP")


def test_migrations_are_numbered_and_the_aggregates_run_outside_a_transaction():
    names = [path.name for path in migrate.files()]
    assert names == sorted(names) and names[:2] == ["0001_market.sql", "0002_bars.sql"]
    bars = migrate.files()[1].read_text()
    assert bars.startswith("-- no-transaction")
    statements = migrate._statements(bars)
    assert len(statements) == 8 and all(statement.endswith(";") for statement in statements)


def test_a_statement_without_its_end_is_refused():
    with pytest.raises(migrate.MigrationError):
        migrate._statements("-- no-transaction\nSELECT 1;\nSELECT 2")


async def test_binance_funding_is_read_oldest_first_and_checked():
    reader = http(lambda request: httpx.Response(200, json=[{"fundingTime": T + 8 * 3600_000, "fundingRate": "-0.0001"}, {"fundingTime": T, "fundingRate": "0.0002"}]))
    items = await sources.binance_funding(reader, "BTCUSDT", T, T + 9 * 3600_000)
    assert [(item.settle_ms, item.rate) for item in items] == [(T, 0.0002), (T + 8 * 3600_000, -0.0001)]
    bad = http(lambda request: httpx.Response(200, json=[{"fundingTime": T, "fundingRate": "0.9"}]))
    with pytest.raises(sources.SourceError):
        await sources.binance_funding(bad, "BTCUSDT", T, T + 1)


async def test_bybit_and_okx_funding_are_read_and_a_refusal_is_said():
    bybit = http(lambda request: httpx.Response(200, json={"retCode": 0, "result": {"list": [{"fundingRateTimestamp": str(T), "fundingRate": "0.0001"}]}}))
    assert [(i.venue, i.settle_ms) for i in await sources.bybit_funding(bybit, "BTCUSDT", T + 1)] == [("bybit", T)]
    okx = http(lambda request: httpx.Response(200, json={"code": "0", "data": [{"fundingTime": str(T + 1), "realizedRate": "0.0003", "fundingRate": "0.0009"}]}))
    assert [(i.venue, i.rate) for i in await sources.okx_funding(okx, "BTC-USDT-SWAP")] == [("okx", 0.0003)]
    refused = http(lambda request: httpx.Response(200, json={"retCode": 10001, "retMsg": "no"}))
    with pytest.raises(sources.SourceError):
        await sources.bybit_funding(refused, "BTCUSDT", T)


async def test_injective_bars_skip_the_open_minute_and_refuse_a_bad_one():
    times = [(T - 3 * MIN) // 1000, (T - 2 * MIN) // 1000, (T - MIN) // 1000]
    good = {"s": "ok", "t": times, "o": [1, 2, 3], "h": [1, 2, 3], "l": [1, 2, 3], "c": [1, 2, 3], "v": ["5", "x", 7]}
    bars = await sources.injective_minutes(http(lambda r: httpx.Response(200, json=good)), "0xm", T - 3 * MIN, T - MIN + 30_000)
    assert [bar.open_ms for bar in bars] == [T - 3 * MIN, T - 2 * MIN]  # the last one has not closed by the end asked for
    assert [bar.volume for bar in bars] == [5.0, None]
    assert await sources.injective_minutes(http(lambda r: httpx.Response(200, json={"s": "no_data"})), "0xm", T - MIN, T) == []
    for broken in ({**good, "o": [1, 2]}, {**good, "h": [0.5, 2, 3]}, {**good, "t": [times[0] + 7, *times[1:]]}):
        with pytest.raises(sources.SourceError):
            await sources.injective_minutes(http(lambda r, b=broken: httpx.Response(200, json=b)), "0xm", T - 3 * MIN, T)


async def test_the_injective_market_must_be_found_exactly_once():
    one = {"markets": [{"ticker": "BTC/USDC PERP", "marketId": "0xabc"}, {"ticker": "ETH/USDC PERP", "marketId": "0xdef"}]}
    assert await sources.injective_market_id(http(lambda r: httpx.Response(200, json=one)), "BTC/USDC PERP") == "0xabc"
    two = {"markets": one["markets"] + [{"ticker": "BTC/USDC PERP", "marketId": "0x123"}]}
    with pytest.raises(sources.SourceError):
        await sources.injective_market_id(http(lambda r: httpx.Response(200, json=two)), "BTC/USDC PERP")


def test_the_fed_page_is_read_for_every_year_on_it():
    page = b"""<h4>2025 FOMC Meetings</h4><div class="fomc-meeting__month"><strong>Dec</strong></div><div class="fomc-meeting__date">9-10</div>
               <h4>2026 FOMC Meetings</h4><div class="fomc-meeting__month"><strong>Jan</strong></div><div class="fomc-meeting__date">27-28</div>"""
    assert fomc.meetings(page) == [fomc.decision_ms(2025, "Dec", "9-10"), fomc.decision_ms(2026, "Jan", "27-28")]
    with pytest.raises(fomc.NoCalendar):
        fomc.meetings(b"<html></html>")


def write(path: Path, rows: list[dict], *, gz: bool = False, tail: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row) + "\n" for row in rows) + tail
    if gz:
        with gzip.open(path, "wt") as handle:
            handle.write(text)
    else:
        path.write_text(text)


def test_a_sealed_day_is_read_from_its_gzip_and_a_half_line_waits(tmp_path):
    write(tmp_path / "heartbeat" / "2026-11-10.jsonl", [{"seen_ms": 1}])
    write(tmp_path / "heartbeat" / "2026-11-10.jsonl.gz", [{"seen_ms": 1}], gz=True)
    write(tmp_path / "book-mainnet" / "2026-11-11.jsonl", [{"seen_ms": 1}, {"seen_ms": 2}], tail='{"seen_ms": 3')
    files = {item.key: item.path.name for item in store.archive_files(tmp_path)}
    assert files == {"book-mainnet/2026-11-11": "2026-11-11.jsonl", "heartbeat/2026-11-10": "2026-11-10.jsonl.gz"}
    assert len(store.read_lines(tmp_path / "book-mainnet" / "2026-11-11.jsonl", 0)) == 2
    assert len(store.read_lines(tmp_path / "book-mainnet" / "2026-11-11.jsonl", 1)) == 1


def test_recorder_lines_become_rows_and_junk_is_skipped():
    book = {"seen_ms": T, "event_ms": T - 2000, "height": 5, "market_id": "0xm", "mark": "73000.5", "best_bid": "72999", "best_ask": "73010",
            "funding_rate": "0.00001", "depth_usd": {"10bps": {"bid": "100", "ask": "x"}}, "bids": [["72999", "1"]], "asks": []}
    rows = store.rows_from_archive("book-mainnet", [json.dumps(book), "not json", json.dumps({"seen_ms": T, "mark": "0", "event_ms": T})])
    (row,) = rows["book"]
    assert row[0] == "mainnet" and row[1] == "0xm" and row[5] == 73000.5 and row[6] == 72999.0
    assert row[9] == 100.0 and row[10] is None  # an odd depth value is left out, the row stays
    funding = {"seen_ms": T, "event_ms": T - 1000, "market": "BTC/USDC PERP", "payload": {"funding_bps": 0.8, "oi": 1234.5}}
    rows = store.rows_from_archive("intel-funding-binance", [json.dumps(funding)])
    assert rows["intel"][0][0] == "funding:binance"
    flash = {"seen_ms": T, "event_ms": T, "market": "BTC/USDC PERP", "payload": {"headlines": [{"title": "Oil jumps"}]}}
    assert store.rows_from_archive("intel-flash-mktnews", [json.dumps(flash)])["intel"][0][0] == "flash:mktnews"
    assert sorted((r[0], r[1], r[3]) for r in rows["metrics"]) == [("binance", "funding_bps", 0.8), ("binance", "open_interest", 1234.5)]
    fear = store.rows_from_archive("intel-fear_greed", [json.dumps({"seen_ms": T, "event_ms": T, "payload": {"value": 40}})])
    assert fear["metrics"][0][:2] == ("desk", "fear_greed")
    calendar = store.rows_from_archive("intel-fomc", [json.dumps({"seen_ms": T, "event_ms": T, "payload": {"events": [T + 10], "recent": [T - 10, True]}})])
    assert [event[0] for event in calendar["events"]] == ["fomc_decision", "fomc_decision"]


def test_minute_bars_take_whole_batches_only_oldest_first():
    bars = backtest.MinuteBars.empty()
    bars.extend([(1, 1.0, 2.0, 0.5, 1.5), (2, 1.5, 2.5, 1.0, 2.0)])
    bars.extend([])
    for wrong in ([(2, 1.0, 1.0, 1.0, 1.0)], [(5, 1.0, 1.0, 1.0, 1.0), (4, 1.0, 1.0, 1.0, 1.0)], [(6, 1.0, 1.0, 1.0, 1.0), (6, 1.0, 1.0, 1.0, 1.0)]):
        with pytest.raises(ValueError, match="oldest first"):
            bars.extend(wrong)
    assert list(bars.open_ms) == [1, 2] and list(bars.close) == [1.5, 2.0]  # a refused batch adds nothing
    later = backtest.MinuteBars.empty()
    later.extend([(3, 2.0, 2.0, 2.0, 2.0)])
    bars.join(later)
    assert list(bars.open_ms) == [1, 2, 3] and bars.inside(2, 4)[1].close == 2
    with pytest.raises(ValueError, match="oldest first"):
        bars.join(later)


def test_minutes_are_read_whole_or_in_up_to_four_stretches_end_to_end():
    day = backtest.DAY_MS
    assert history.minute_parts(0, 90 * day) == [(0, 90 * day)]
    for days, count in ((365, 1), (2 * 365, 2), (7 * 365, 4)):
        parts = history.minute_parts(17, 17 + days * day)
        assert len(parts) == count and parts[0][0] == 17 and parts[-1][1] == 17 + days * day
        assert all(a[1] == b[0] and a[0] < a[1] for a, b in zip(parts, parts[1:]))
