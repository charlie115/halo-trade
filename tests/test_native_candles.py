"""Injective's own candles for the page's chart: a quiet stretch drawn flat, and read from mainnet."""
from __future__ import annotations

from decimal import Decimal as D

import httpx
import pytest

from halo_trade.chain.base import Candle, ChainUnavailable, ChartCandle, fill_quiet_bars
from halo_trade.chain.injective import CHART_BASE_URLS
from tests.test_injective_unit import make

HOUR = 3_600_000
START = 1_794_150_000_000 - 1_794_150_000_000 % HOUR


def bar(open_ms, o, c, volume="2"):
    return ChartCandle(open_ms, D(o), max(D(o), D(c)), min(D(o), D(c)), D(c), D(volume))


def test_a_stretch_with_no_trade_is_drawn_flat_at_the_last_close():
    rows = [bar(START, "100", "101"), bar(START + 3 * HOUR, "105", "104")]
    filled = fill_quiet_bars(rows, HOUR, START + 3 * HOUR + 5, 50)
    assert [candle.open_ms for candle in filled] == [START + i * HOUR for i in range(4)]
    for quiet in filled[1:3]:
        assert (quiet.open, quiet.high, quiet.low, quiet.close, quiet.volume) == (D("101"),) * 4 + (D(0),)
    assert filled[3].close == D("104") and filled[3].volume == D("2")


def test_the_bars_after_the_last_trade_run_to_the_one_now_open():
    filled = fill_quiet_bars([bar(START, "100", "99")], HOUR, START + 2 * HOUR + 1, 50)
    assert [candle.open_ms for candle in filled] == [START, START + HOUR, START + 2 * HOUR]
    assert filled[-1].close == D("99") and filled[-1].volume == D(0)


def test_only_the_newest_are_kept_and_nothing_comes_from_nothing():
    filled = fill_quiet_bars([bar(START, "100", "100")], HOUR, START + 30 * HOUR, 5)
    assert len(filled) == 5 and filled[-1].open_ms == START + 30 * HOUR
    assert fill_quiet_bars([], HOUR, START, 5) == []


def test_the_source_keeps_its_own_alignment():
    odd = START + 7 * 60_000  # bars that start 7 minutes past the hour
    filled = fill_quiet_bars([bar(odd, "1", "1"), bar(odd + 2 * HOUR, "2", "2")], HOUR, odd + 2 * HOUR + 1, 10)
    assert [candle.open_ms for candle in filled] == [odd, odd + HOUR, odd + 2 * HOUR]


def test_a_plain_candle_with_no_volume_keeps_none():
    filled = fill_quiet_bars([Candle(START, D(1), D(2), D(1), D(2))], HOUR, START + 1, 5)
    assert filled == [ChartCandle(START, D(1), D(2), D(1), D(2), None)]


def chart_api(monkeypatch, answer):
    asked = []

    class Http:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params):
            asked.append((url, dict(params)))
            return httpx.Response(200, json=answer, request=httpx.Request("GET", url))

    monkeypatch.setattr("halo_trade.chain.injective.httpx.AsyncClient", Http)
    return asked


async def test_a_testnet_server_reads_the_same_ticker_on_mainnet_and_fills_the_gaps(monkeypatch):
    now = START + 3 * HOUR + 10
    times = [START // 1000, (START + 3 * HOUR) // 1000]
    asked = chart_api(monkeypatch, {"t": times, "o": [100, 105], "h": [102, 106], "l": [99, 103], "c": [101, 104], "v": ["7", "9"]})
    backend = make(now_ms=now)
    backend._candle_market_id = "0xmainnet"  # what the read-only mainnet lookup found
    drawn = await backend.native_candles(HOUR, 10)
    (url, params), = asked
    assert url == f"{CHART_BASE_URLS['mainnet']}/api/chart/v1/derivative/history"
    assert params["marketId"] == "0xmainnet" and params["resolution"] == "60"
    assert [candle.open_ms for candle in drawn] == [START + i * HOUR for i in range(4)]
    assert [candle.volume for candle in drawn] == [D("7"), D(0), D(0), D("9")]
    assert backend.native_candle_network == "mainnet"


async def test_the_agent_and_the_usual_chart_still_read_their_own_network(monkeypatch):
    asked = chart_api(monkeypatch, {"t": [START // 1000], "o": [1], "h": [1], "l": [1], "c": [1]})
    backend = make(now_ms=START + 10)

    async def market():
        return type("Market", (), {"market_id": "0xtestnet"})()

    backend.market = market
    await backend.candles_1h(3)
    await backend.live_candles(HOUR, 3)
    assert {url.split("/api/")[0] for url, _ in asked} == {CHART_BASE_URLS["testnet"]}
    assert {params["marketId"] for _, params in asked} == {"0xtestnet"}


async def test_an_unknown_length_is_not_asked(monkeypatch):
    asked = chart_api(monkeypatch, {"t": []})
    backend = make(now_ms=START)
    backend._candle_market_id = "0xmainnet"
    with pytest.raises(ChainUnavailable):
        await backend.native_candles(7_200_000, 5)
    assert asked == []
