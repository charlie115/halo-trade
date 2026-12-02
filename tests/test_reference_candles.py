"""The wider market's candles: what is accepted, and what happens when they are not available."""
from __future__ import annotations

import json
from decimal import Decimal as D

import httpx
import pytest

from halo_trade.chain.base import Candle, ChainUnavailable, ChartCandle
from halo_trade.chain.reference import KLINE_URL, MAX_BODY_BYTES, ReferenceCandles, parse_rows, symbol_for
from tests.test_injective_unit import make

HOUR = 3_600_000
START = 1_794_150_000_000 - 1_794_150_000_000 % HOUR


def row(open_ms=START, o="100", h="110", l="90", c="105"):
    return [open_ms, o, h, l, c, "12.5", open_ms + HOUR - 1, "1250", 10]


def body(*rows) -> bytes:
    return json.dumps(list(rows)).encode()


def reader(handler) -> ReferenceCandles:
    return ReferenceCandles("BTCUSDT", http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_symbol_comes_from_the_market_ticker():
    assert symbol_for("BTC/USDC PERP") == "BTCUSDT"
    with pytest.raises(ValueError):
        symbol_for("B&TC/USDC PERP")


def test_rows_are_read_oldest_first():
    candles = parse_rows(body(row(START + HOUR), row(START)), HOUR, START + 3 * HOUR, True)
    assert [candle.open_ms for candle in candles] == [START, START + HOUR]
    assert (candles[0].open, candles[0].high, candles[0].low, candles[0].close) == (D("100"), D("110"), D("90"), D("105"))


def test_the_bar_still_open_is_dropped_unless_asked_for():
    rows = body(row(START), row(START + HOUR))
    assert len(parse_rows(rows, HOUR, START + HOUR + 1, True)) == 1
    assert len(parse_rows(rows, HOUR, START + HOUR + 1, False)) == 2


@pytest.mark.parametrize(
    "bad",
    [
        row(c="-1"),
        row(c="NaN"),
        row(c="Infinity"),
        row(o="abc"),
        row(h="50"),  # a high under the close
        row(l="200"),  # a low over the open
        row(open_ms=START + 1),  # not on a bar boundary
        [True, "1", "2", "1", "2"],
        ["soon", "1", "2", "1", "2"],
        [START, "1"],
        "nope",
    ],
)
def test_one_bad_row_refuses_the_whole_answer(bad):
    with pytest.raises(ChainUnavailable):
        parse_rows(body(row(START - HOUR), bad), HOUR, START + 2 * HOUR, True)


@pytest.mark.parametrize("raw", [b"{", b'{"code":-1121}', b"null"])
def test_an_answer_that_is_not_a_list_is_refused(raw):
    with pytest.raises(ChainUnavailable):
        parse_rows(raw, HOUR, START, True)


async def test_read_asks_the_fixed_url_for_one_extra_row_and_keeps_the_limit():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url.copy_with(query=None)), params=dict(request.url.params))
        return httpx.Response(200, content=body(row(START), row(START + HOUR), row(START + 2 * HOUR)))

    candles = await reader(handler).read(HOUR, 2, closed_only=True, now_ms=START + 2 * HOUR + 5)
    assert seen == {"url": KLINE_URL, "params": {"symbol": "BTCUSDT", "interval": "1h", "limit": "3"}}
    assert [candle.open_ms for candle in candles] == [START, START + HOUR]


async def test_a_refused_request_is_a_chain_failure():
    with pytest.raises(ChainUnavailable):
        await reader(lambda request: httpx.Response(451)).read(HOUR, 2, closed_only=True, now_ms=START)


async def test_a_redirect_is_not_followed():
    with pytest.raises(ChainUnavailable):
        await reader(lambda request: httpx.Response(302, headers={"location": "https://evil.example/"})).read(HOUR, 2, closed_only=True, now_ms=START)


async def test_an_oversized_answer_is_refused():
    with pytest.raises(ChainUnavailable):
        await reader(lambda request: httpx.Response(200, content=b"[" + b" " * (MAX_BODY_BYTES + 1))).read(HOUR, 2, closed_only=True, now_ms=START)


async def test_a_network_failure_is_a_chain_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    with pytest.raises(ChainUnavailable):
        await reader(handler).read(HOUR, 2, closed_only=True, now_ms=START)


class FakeReference:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def read(self, period_ms, limit, *, closed_only, now_ms):
        self.calls.append((period_ms, limit, closed_only))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def with_chart(backend):
    """Stands in for the chart API, and counts how often it was asked."""
    asked = []

    async def rpc(call, *args):
        call.close()
        asked.append(True)
        return {"t": [(START - HOUR) // 1000], "o": ["1"], "h": ["2"], "l": ["1"], "c": ["2"]}

    async def market():
        return type("Market", (), {"market_id": "0xabc"})()

    backend._rpc = rpc
    backend.market = market
    return asked


async def test_the_reference_feed_comes_first_and_is_named():
    backend = make(now_ms=START + 5)
    asked = with_chart(backend)
    reference = FakeReference(["a candle"])
    backend._reference_candles = reference
    assert await backend.candles_1h(3) == ["a candle"]
    assert reference.calls == [(HOUR, 3, True)]
    assert asked == [] and backend.candle_source == "binance"


async def test_the_open_bar_is_asked_for_only_by_the_page():
    backend = make(now_ms=START + 5)
    with_chart(backend)
    reference = FakeReference([])
    backend._reference_candles = reference
    await backend.live_candles_1h(4)
    assert reference.calls == [(HOUR, 4, False)]


async def test_the_chart_api_takes_over_when_the_reference_feed_fails():
    backend = make(now_ms=START + 5)
    asked = with_chart(backend)
    backend._reference_candles = FakeReference(ChainUnavailable("down"))
    candles = await backend.candles_1h(3)
    assert asked == [True] and len(candles) == 1
    assert backend.candle_source == "injective"


# ---------------------------------------------------------------- the page's chart
def test_volume_is_read_only_when_the_chart_asks():
    rows = body(row(START))
    plain = parse_rows(rows, HOUR, START + 2 * HOUR, True)
    assert type(plain[0]) is Candle and not hasattr(plain[0], "volume")
    drawn = parse_rows(rows, HOUR, START + 2 * HOUR, True, with_volume=True)
    assert type(drawn[0]) is ChartCandle and drawn[0].volume == D("12.5")
    assert (drawn[0].open_ms, drawn[0].open, drawn[0].high, drawn[0].low, drawn[0].close) == (plain[0].open_ms, plain[0].open, plain[0].high, plain[0].low, plain[0].close)


@pytest.mark.parametrize("volume", ["-1", "NaN", "Infinity", "abc", None, [], {}])
def test_an_odd_volume_is_left_out_and_the_candle_stays(volume):
    odd = row(START)
    odd[5] = volume
    candles = parse_rows(body(row(START - HOUR), odd), HOUR, START + 2 * HOUR, True, with_volume=True)
    assert [candle.volume for candle in candles] == [D("12.5"), None]


def test_a_row_with_no_volume_column_is_still_a_candle():
    candles = parse_rows(body([START, "1", "2", "1", "2"]), HOUR, START + 2 * HOUR, True, with_volume=True)
    assert len(candles) == 1 and candles[0].volume is None


def test_a_bad_price_still_refuses_the_chart_read():
    with pytest.raises(ChainUnavailable):
        parse_rows(body(row(START), row(START + HOUR, c="NaN")), HOUR, START + 3 * HOUR, True, with_volume=True)


@pytest.mark.parametrize("period_ms, name", [(900_000, "15m"), (HOUR, "1h"), (4 * HOUR, "4h"), (24 * HOUR, "1d")])
async def test_each_candle_length_is_asked_for_by_name(period_ms, name):
    seen = {}
    start = START - START % period_ms

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.url.params))
        return httpx.Response(200, content=body(row(start - period_ms), row(start)))

    candles = await reader(handler).read(period_ms, 5, closed_only=False, now_ms=start + 5, with_volume=True)
    assert seen == {"symbol": "BTCUSDT", "interval": name, "limit": "6"}
    assert [candle.open_ms for candle in candles] == [start - period_ms, start]
    assert all(candle.volume == D("12.5") for candle in candles)


async def test_a_candle_length_the_feed_has_no_name_for_is_not_asked():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing should be asked")

    with pytest.raises(ChainUnavailable):
        await reader(handler).read(2 * HOUR, 5, closed_only=False, now_ms=START)


class NamedReference:
    """Keeps every argument, so a test can see who asked for volume."""

    def __init__(self):
        self.calls = []

    async def read(self, period_ms, limit, **named):
        named.pop("now_ms")
        self.calls.append((period_ms, limit, named))
        return []


async def test_only_the_chart_read_asks_the_feed_for_volume():
    backend = make(now_ms=START + 5)
    with_chart(backend)
    reference = NamedReference()
    backend._reference_candles = reference
    await backend.candles_1h(80)
    await backend.candles_15m(80)
    await backend.live_candles_1h(4)
    await backend.live_candles(4 * HOUR, 500)
    assert reference.calls == [
        (HOUR, 80, {"closed_only": True}),
        (900_000, 80, {"closed_only": True}),
        (HOUR, 4, {"closed_only": False}),
        (4 * HOUR, 500, {"closed_only": False, "with_volume": True}),
    ]
    assert backend.candle_source == "binance"


# ---------------------------------------------------------------- history for backtests
async def test_history_is_read_page_by_page_and_cut_to_the_period():
    asked = []

    def handler(request):
        params = dict(request.url.params)
        asked.append(params)
        start = int(params["startTime"])
        rows = [row(start + index * HOUR) for index in range(3)] if start < START + 6 * HOUR else []
        return httpx.Response(200, content=body(*rows))

    candles = await reader(handler).history(HOUR, START, START + 5 * HOUR)
    assert [candle.open_ms for candle in candles] == [START + index * HOUR for index in range(5)]
    assert [int(params["startTime"]) for params in asked] == [START, START + 3 * HOUR]
    assert all(params["endTime"] == str(START + 5 * HOUR - 1) for params in asked)


async def test_funding_history_is_read_and_checked():
    def handler(request):
        assert request.url.path.endswith("/fundingRate")
        return httpx.Response(200, json=[{"fundingTime": START + HOUR, "fundingRate": "-0.0001"}, {"fundingTime": START, "fundingRate": "0.0002"}])

    assert await reader(handler).funding(START, START + 2 * HOUR) == [(START, D("0.0002")), (START + HOUR, D("-0.0001"))]


@pytest.mark.parametrize("bad", [{"fundingTime": True, "fundingRate": "0"}, {"fundingTime": START, "fundingRate": "NaN"}, {"fundingTime": START, "fundingRate": "0.5"}, "x"])
async def test_one_bad_funding_row_refuses_the_history(bad):
    with pytest.raises(ChainUnavailable):
        await reader(lambda request: httpx.Response(200, json=[bad])).funding(START, START + HOUR)
