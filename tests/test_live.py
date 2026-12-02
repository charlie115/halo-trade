"""The chart's live stream: Binance kline messages, the hub, its upstreams, and `/onboard/live`.

Every upstream here is a fake or the mock chain: nothing reaches the network.
"""
from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal as D

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from halo_trade import live, onboarding
from halo_trade.api import create_app
from halo_trade.chain.base import ChainUnavailable, ChartCandle
from halo_trade.chain.mock import MockChain
from halo_trade.chain.reference import ReferenceCandles
from halo_trade.chain.shared import SharedReads
from halo_trade.config import Settings
from halo_trade.context import AppContext
from halo_trade.db import connect
from halo_trade.live import (
    DOWN,
    LIVE,
    BinanceKlines,
    ChainPoll,
    LiveClosed,
    LiveHub,
    binance_stream_url,
    default_upstreams,
    parse_kline,
)

HOUR = 3_600_000
QUARTER = 900_000
PERIODS = {name: period for name, (period, _shown) in onboarding.CANDLE_LENGTHS.items()}
BAR = 1_794_787_200_000  # a UTC day boundary, so on every interval's boundary
CLOCK_MS = BAR + 123_456
SITE = "https://trade.example"


# ------------------------------------------------------------------------------- Binance messages
def kline(interval="1h", *, stream=None, symbol="BTCUSDT", inner_symbol=None, event="kline", **k):
    fields = {"t": BAR, "T": BAR + PERIODS.get(interval, HOUR) - 1, "s": inner_symbol or symbol, "i": interval,
              "o": "64787.00", "c": "64703.80", "h": "64888.00", "l": "64594.20", "v": "4256.487", "x": False}
    fields.update(k)
    fields = {name: value for name, value in fields.items() if value is not ...}
    return json.dumps({"stream": stream or f"btcusdt@kline_{interval}", "data": {"e": event, "E": BAR + 5, "s": symbol, "k": fields}})


def test_a_good_kline_is_the_row_the_candles_endpoint_sends():
    assert parse_kline(kline(), "BTCUSDT", PERIODS) == ("1h", [BAR, "64787.00", "64888.00", "64594.20", "64703.80", "4256.487"])
    assert parse_kline(kline("15m").encode(), "BTCUSDT", PERIODS)[0] == "15m"  # a binary frame reads the same
    row = live.candle_row(ChartCandle(BAR, D("64787.00"), D("64888.00"), D("64594.20"), D("64703.80"), D("4256.487")))
    assert parse_kline(kline(), "BTCUSDT", PERIODS)[1] == row
    assert onboarding.candle_row is live.candle_row  # one row format for both


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        "[]",
        json.dumps({"result": None, "id": 1}),  # a reply to a subscribe, not a bar
        json.dumps({"stream": "btcusdt@kline_1h", "data": "x"}),
        kline(event="24hrTicker"),
        kline(symbol="ETHUSDT", stream="btcusdt@kline_1h"),
        kline(inner_symbol="ETHUSDT"),
        kline(stream="ethusdt@kline_1h"),
        kline(stream="btcusdt@kline_15m"),  # the stream says one interval, the bar another
        kline("3m", stream="btcusdt@kline_3m"),  # not an interval the chart offers
        kline(t=BAR + 1),  # not on the bar's boundary
        kline("4h", t=BAR + HOUR),
        kline(t=True),
        kline(t=str(BAR)),
        kline(t=...),
        kline(o="-1"),
        kline(c="0"),
        kline(h="NaN"),
        kline(l="Infinity"),
        kline(o=64787.0),  # a number, not Binance's string
        kline(o="abc"),
        kline(o="1" * 50),
        kline(h="64700.00"),  # a high under the open
        kline(l="64750.00"),  # a low over the close
        kline(v="-0.5"),
        kline(v="NaN"),
        kline(v=...),
        kline(c=...),
    ],
)
def test_anything_but_a_good_bar_of_this_market_is_dropped(message):
    assert parse_kline(message, "BTCUSDT", PERIODS) is None


def test_the_stream_url_is_fixed_and_names_every_interval():
    assert binance_stream_url("BTCUSDT", PERIODS) == (
        "wss://fstream.binance.com/market/stream?streams="
        "btcusdt@kline_1m/btcusdt@kline_5m/btcusdt@kline_15m/btcusdt@kline_1h/btcusdt@kline_4h/btcusdt@kline_1d"
    )
    with pytest.raises(ValueError):
        binance_stream_url("btc/usdt", PERIODS)


# ------------------------------------------------------------------------------- the hub
class Held:
    """An upstream the test drives through its feed. Records each start and stop."""

    def __init__(self, log, streams_all=False):
        self.log = log
        self.streams_all = streams_all
        self.feed = None

    async def run(self, feed):
        self.feed = feed
        self.log.append("start")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.log.append("stop")
            raise


def held_hub(**options):
    log, made = [], []

    def factory():
        made.append(Held(log))
        return made[-1]

    return LiveHub({"": factory, "injective": lambda: Held([])}, PERIODS, clock_ms=lambda: CLOCK_MS, **options), log, made


def bar(open_ms=BAR, close="64703.80"):
    return [open_ms, "64787.00", "64888.00", "64594.20", close, "1"]


async def started(made):
    for _ in range(20):
        if made and made[-1].feed is not None:
            return made[-1].feed
        await asyncio.sleep(0)
    raise AssertionError("the upstream never started")


async def message(viewer, timeout=1.0):
    return await asyncio.wait_for(viewer.next(), timeout)


async def test_every_watcher_of_a_key_gets_its_bars_from_one_upstream():
    hub, _log, made = held_hub()
    first, second, other = hub.viewer(), hub.viewer(), hub.viewer()
    first.watch("", "1h")
    second.watch("", "1h")
    other.watch("", "15m")
    feed = await started(made)
    feed.publish("1h", bar())
    for viewer in (first, second):
        assert await message(viewer) == {"type": "state", "source": "", "interval": "1h", "upstream": DOWN}
        assert await message(viewer) == {"type": "bar", "source": "", "interval": "1h", "period_ms": HOUR, "bar": bar(), "as_of_ms": CLOCK_MS}
    assert (await message(other))["type"] == "state"
    with pytest.raises(TimeoutError):
        await message(other, 0.05)  # no 15m bar is known
    feed.live()
    assert await message(first) == {"type": "state", "source": "", "interval": "1h", "upstream": LIVE}
    assert len(made) == 1
    await hub.close()


async def test_bars_to_one_socket_are_coalesced_and_the_newest_goes_out():
    hub, _log, made = held_hub(bar_min_interval_s=0.2)
    viewer = hub.viewer()
    viewer.watch("", "1h")
    feed = await started(made)
    feed.publish("1h", bar(close="1"))
    assert (await message(viewer))["type"] == "state"
    assert (await message(viewer))["bar"][4] == "1"
    loop = asyncio.get_running_loop()
    began = loop.time()
    for close in range(2, 11):
        feed.publish("1h", bar(close=str(close)))
    pushed = await message(viewer)
    assert pushed["bar"][4] == "10"
    assert loop.time() - began >= 0.15
    with pytest.raises(TimeoutError):
        await message(viewer, 0.05)  # 2 to 9 were never sent
    assert not feed.publish("1h", bar(close="10"))  # the same bar is no change
    assert not feed.publish("1h", bar(open_ms=BAR - HOUR, close="11"))  # nor is an older one
    await hub.close()


async def test_an_upstream_runs_from_the_first_watcher_until_the_linger_after_the_last():
    hub, log, made = held_hub(linger_s=0.1)
    assert not hub.running("")
    viewer = hub.viewer()
    viewer.watch("", "1h")
    feed = await started(made)
    viewer.watch("", "15m")  # another key of the same source: the same upstream
    feed.publish("15m", bar())
    viewer.close()
    await asyncio.sleep(0.03)
    assert hub.running("") and log == ["start"]
    again = hub.viewer()
    again.watch("", "4h")  # back within the linger: nothing restarts
    await asyncio.sleep(0.15)
    assert hub.running("") and log == ["start"] and len(made) == 1
    again.close()
    await asyncio.sleep(0.15)
    assert not hub.running("") and log == ["start", "stop"]
    assert hub.state("") == DOWN and hub.bar("", "15m") is None  # nothing stale is kept
    third = hub.viewer()
    third.watch("", "1h")
    await started(made)
    assert len(made) == 2 and not hub.running("injective")
    await hub.close()
    assert log == ["start", "stop", "start", "stop"]


async def test_close_wakes_every_socket_and_stops_every_upstream():
    hub, log, made = held_hub()
    viewer = hub.viewer()
    viewer.watch("", "1h")
    await started(made)
    assert (await message(viewer))["type"] == "state"
    waiting = asyncio.create_task(viewer.next())
    await asyncio.sleep(0)
    await hub.close()
    with pytest.raises(LiveClosed):
        await waiting
    assert log == ["start", "stop"] and not hub.running("")
    with pytest.raises(LiveClosed):
        hub.viewer()
    assert not hub.admit("someone")


def test_sockets_are_counted_per_client_and_in_total():
    hub = LiveHub({}, PERIODS, max_per_client=2, max_sockets=3)
    assert hub.admit("a") and hub.admit("a") and not hub.admit("a")
    assert hub.admit("b") and not hub.admit("c")
    hub.leave("a")
    assert hub.open_sockets("a") == 1 and hub.admit("c")
    assert hub.open_sockets() == 3


# ------------------------------------------------------------------------------- polling
class Reads:
    def __init__(self):
        self.rows = {period: [ChartCandle(BAR - period, D(1), D(2), D(1), D(2), D(5)), ChartCandle(BAR, D(2), D(3), D(1), D(2), D(7))] for period in PERIODS.values()}
        self.fail = False
        self.calls = []

    async def __call__(self, period_ms, count):
        self.calls.append((period_ms, count))
        if self.fail:
            raise ChainUnavailable("https://chart.example/secret")
        return self.rows[period_ms]


async def until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.01)


async def test_a_poll_publishes_the_newest_bar_only_when_it_changed(caplog):
    reads, now = Reads(), [CLOCK_MS]
    hub = LiveHub({"": lambda: ChainPoll(reads, poll_s=0.02)}, PERIODS, clock_ms=lambda: now[0])
    viewer = hub.viewer()
    viewer.watch("", "1h")
    await until(lambda: hub.state("") == LIVE)
    assert hub.bar("", "1h") == [BAR, "2", "3", "1", "2", "7"]
    key = hub._keys[("", "1h")]
    now[0] += 1000
    await until(lambda: len(reads.calls) >= 4)
    assert key.version == 1 and key.seen_ms == CLOCK_MS + 1000  # read again, confirmed, not published again
    assert {call for call in reads.calls} == {(HOUR, 2)}  # only the interval somebody watches
    reads.rows[HOUR][-1] = ChartCandle(BAR, D(2), D(4), D(1), D(4), D(9))
    await until(lambda: key.version == 2)
    reads.fail = True
    await until(lambda: hub.state("") == DOWN)
    assert hub.bar("", "1h") == [BAR, "2", "4", "1", "4", "9"]  # the last bar is kept while down
    assert "ChainUnavailable" in caplog.text and "secret" not in caplog.text
    reads.fail = False
    await until(lambda: hub.state("") == LIVE)
    await hub.close()


async def test_a_newly_watched_interval_is_read_at_once():
    reads = Reads()
    hub = LiveHub({"": lambda: ChainPoll(reads, poll_s=30)}, PERIODS)
    first = hub.viewer()
    first.watch("", "1h")
    await until(lambda: hub.bar("", "1h") is not None)
    second = hub.viewer()
    second.watch("", "15m")
    await until(lambda: hub.bar("", "15m") is not None, timeout=1.0)
    second.close()
    assert hub.bar("", "15m") is None  # nobody polls it now
    await hub.close()


async def test_an_empty_read_counts_as_down():
    reads = Reads()
    reads.rows[HOUR] = []
    hub = LiveHub({"": lambda: ChainPoll(reads, poll_s=0.02)}, PERIODS)
    viewer = hub.viewer()
    viewer.watch("", "1h")
    await until(lambda: len(reads.calls) >= 2)
    assert hub.state("") == DOWN and hub.bar("", "1h") is None
    await hub.close()


# ------------------------------------------------------------------------------- the Binance stream
class Stream:
    """A connection that hands out `script` in order: a message, or an exception to raise. When the
    script runs out, it is silent."""

    def __init__(self, *script):
        self.script = list(script)

    async def __aenter__(self):
        if isinstance(self.script[0] if self.script else None, type) and issubclass(self.script[0], Exception):
            raise self.script.pop(0)("connect failed")
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if not self.script:
            await asyncio.Event().wait()
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def binance(streams, *, sleeps, stop_after, stall_s=0.05, jitter=0.0):
    urls, done = [], asyncio.Event()
    queue = list(streams)

    def connect(url):
        urls.append(url)
        return queue.pop(0) if queue else Stream()

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= stop_after:
            done.set()
            await asyncio.Event().wait()
        await asyncio.sleep(0)

    upstream = BinanceKlines("BTCUSDT", PERIODS, connect=connect, sleep=sleep, jitter=lambda: jitter, stall_s=stall_s)
    return upstream, urls, done


async def test_the_binance_stream_publishes_good_bars_drops_the_rest_and_reconnects_with_backoff():
    sleeps, states = [], []
    upstream, urls, done = binance(
        [
            Stream(kline("1h"), "garbage", kline("15m", c="64800.00", h="64900.00"), OSError("reset")),
            Stream(OSError),  # the next connection fails outright
            Stream(kline("4h")),  # then a good bar, and silence: a stalled stream
        ],
        sleeps=sleeps,
        stop_after=3,
        jitter=1.0,
    )
    hub = LiveHub({"": lambda: upstream}, PERIODS)
    viewer = hub.viewer()
    viewer.watch("", "1d")  # the stream brings every interval, watched or not
    original = hub._set_state
    hub._set_state = lambda source, state: (states.append(state), original(source, state))
    await asyncio.wait_for(done.wait(), 2)
    assert urls == [binance_stream_url("BTCUSDT", PERIODS)] * 3
    assert hub.bar("", "1h") == [BAR, "64787.00", "64888.00", "64594.20", "64703.80", "4256.487"]
    assert hub.bar("", "15m")[4] == "64800.00" and hub.bar("", "4h") is not None
    assert upstream.dropped == 1 and upstream.connects == 2
    # 1 s after a connection that brought a bar, doubled after one that did not, 1 s again after a bar.
    assert sleeps == [1.25, 2.5, 1.25]
    assert [state for index, state in enumerate(states) if index == 0 or states[index - 1] != state] == [LIVE, DOWN, LIVE, DOWN]
    await hub.close()


async def test_the_binance_backoff_doubles_to_thirty_seconds():
    sleeps = []
    upstream, _urls, done = binance([Stream(OSError) for _ in range(8)], sleeps=sleeps, stop_after=8)
    hub = LiveHub({"": lambda: upstream}, PERIODS)
    hub.viewer().watch("", "1h")
    await asyncio.wait_for(done.wait(), 2)
    assert sleeps == [1, 2, 4, 8, 16, 30, 30, 30]
    assert hub.state("") == DOWN
    await hub.close()


# ------------------------------------------------------------------------------- choosing the upstream
def test_the_usual_source_streams_from_binance_only_when_the_chain_reads_binance():
    from tests.test_injective_unit import make

    mock_ctx = AppContext(settings=Settings(network="testnet"), db=None, chain=MockChain())
    made = default_upstreams(mock_ctx, PERIODS, "injective")
    assert set(made) == {"", "injective"}
    assert isinstance(made[""](), ChainPoll) and isinstance(made["injective"](), ChainPoll)

    backend = make()
    chain_ctx = AppContext(settings=Settings(network="testnet", market_ticker="BTC/USDC PERP"), db=None, chain=SharedReads(backend))
    assert isinstance(default_upstreams(chain_ctx, PERIODS, "injective")[""](), ChainPoll)  # the chart API: polled
    backend._reference_candles = ReferenceCandles("BTCUSDT")
    usual = default_upstreams(chain_ctx, PERIODS, "injective")[""]()
    assert isinstance(usual, BinanceKlines) and usual.url == binance_stream_url("BTCUSDT", PERIODS)
    assert isinstance(default_upstreams(chain_ctx, PERIODS, "injective")["injective"](), ChainPoll)


# ------------------------------------------------------------------------------- /onboard/live
def site_app(settings=None, hub=None):
    ctx = AppContext(settings=settings or Settings(network="testnet", public_base_url=SITE), db=connect(":memory:"), chain=MockChain())
    app = FastAPI()  # like the browser test's server: the router alone, no lifespan
    app.include_router(onboarding.router)
    app.state.ctx = ctx
    if hub is not None:
        app.state.live_hub = hub
    return app


@pytest.fixture
def site():
    apps = []

    def make_site(**options):
        app = site_app(**options)
        client = TestClient(app)
        client.__enter__()
        apps.append((app, client))
        return app, client

    yield make_site
    for app, client in apps:
        hub = getattr(app.state, "live_hub", None)
        if hub is not None:
            client.portal.call(hub.close)
        client.__exit__(None, None, None)


def watch(ws, source="", interval="1h"):
    ws.send_text(json.dumps({"watch": {"source": source, "interval": interval}}))


def until_bar(ws):
    """Messages until a bar and a live state have both come, in whatever order the hub sent them."""
    seen = []
    while len(seen) < 6:
        seen.append(ws.receive_json())
        if any(item["type"] == "bar" for item in seen) and any(item["type"] == "state" and item["upstream"] == LIVE for item in seen):
            return seen
    raise AssertionError(seen)


def bars(seen):
    return [item for item in seen if item["type"] == "bar"]


def closed_with(ws) -> int:
    with pytest.raises(WebSocketDisconnect) as closed:
        for _ in range(6):
            ws.receive_text()
    return closed.value.code


def test_a_watch_gets_the_upstream_state_and_the_newest_bar(site):
    app, client = site()
    with client.websocket_connect("/onboard/live", headers={"Origin": SITE}) as ws:
        watch(ws)
        seen = until_bar(ws)
        assert seen[0] == {"type": "state", "source": "", "interval": "1h", "upstream": seen[0]["upstream"]}
        pushed = bars(seen)[-1]
        assert set(pushed) == {"type", "source", "interval", "period_ms", "bar", "as_of_ms"}
        assert (pushed["source"], pushed["interval"], pushed["period_ms"]) == ("", "1h", HOUR)
        open_ms, *values = pushed["bar"]
        assert open_ms % HOUR == 0 and values == ["60000", "60150", "59850", "60000", "4"]  # the mock's flat bar, with volume
        assert abs(pushed["as_of_ms"] - time.time() * 1000) < 60_000
        watch(ws, "injective", "15m")  # a new watch replaces the old one
        seen = until_bar(ws)
        assert {(item["source"], item["interval"]) for item in seen} == {("injective", "15m")}
        assert bars(seen)[-1]["period_ms"] == QUARTER
    assert isinstance(app.state.live_hub, LiveHub)  # made on first use, without a lifespan


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"watch": {"source": "", "interval": "3m"}}),
        json.dumps({"watch": {"source": "binance", "interval": "1h"}}),
        json.dumps({"watch": {"source": None, "interval": "1h"}}),
        json.dumps({"watch": {"source": "", "interval": "1h", "extra": 1}}),
        json.dumps({"watch": {"source": ""}}),
        json.dumps({"watch": {"source": "", "interval": "1h"}, "also": True}),
        json.dumps({"watch": ["", "1h"]}),
        json.dumps({"watch": {"source": "", "interval": "1h"}}) + " " * 300,  # too long
    ],
)
def test_anything_but_a_watch_closes_the_socket(site, text):
    _app, client = site()
    with client.websocket_connect("/onboard/live") as ws:
        ws.send_text(text)
        assert closed_with(ws) == onboarding.CLOSE_POLICY


def test_a_binary_frame_closes_the_socket_even_after_a_good_watch(site):
    _app, client = site()
    with client.websocket_connect("/onboard/live") as ws:
        watch(ws)
        until_bar(ws)
        ws.send_bytes(json.dumps({"watch": {"source": "", "interval": "1h"}}).encode())
        assert closed_with(ws) == onboarding.CLOSE_POLICY


@pytest.mark.parametrize("origin", ["https://evil.example", "http://trade.example", "https://trade.example:8443", "null", "https://trade.example.evil"])
def test_a_page_from_another_origin_is_refused_before_the_handshake(site, origin):
    _app, client = site()
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/onboard/live", headers={"Origin": origin}):
            pass
    assert refused.value.code == onboarding.CLOSE_POLICY


def test_the_site_origin_is_matched_as_a_browser_writes_it(site):
    _app, client = site(settings=Settings(network="testnet", public_base_url="https://Trade.Example:443"))
    with client.websocket_connect("/onboard/live", headers={"Origin": SITE}) as ws:
        watch(ws)
        until_bar(ws)


def test_a_client_holds_at_most_four_sockets(site):
    app, client = site()
    with (
        client.websocket_connect("/onboard/live") as one,
        client.websocket_connect("/onboard/live"),
        client.websocket_connect("/onboard/live"),
        client.websocket_connect("/onboard/live"),
    ):
        with client.websocket_connect("/onboard/live") as fifth:
            assert closed_with(fifth) == onboarding.CLOSE_TRY_LATER
        watch(one)
        until_bar(one)  # the four still work
        assert app.state.live_hub.open_sockets("testclient") == 4
    hub = app.state.live_hub
    deadline = time.time() + 2
    while hub.open_sockets() and time.time() < deadline:
        time.sleep(0.01)
    assert hub.open_sockets() == 0


def test_the_total_limit_refuses_with_try_later(site):
    _app, client = site(hub=LiveHub({}, PERIODS, max_sockets=1))
    with client.websocket_connect("/onboard/live"):
        with client.websocket_connect("/onboard/live") as second:
            assert closed_with(second) == onboarding.CLOSE_TRY_LATER


def test_a_socket_that_watches_nothing_is_closed(site):
    app, client = site()
    app.state.live_hub = LiveHub(default_upstreams(app.state.ctx, PERIODS, "injective"), PERIODS, watch_deadline_s=0.2)
    with client.websocket_connect("/onboard/live") as ws:
        assert closed_with(ws) == onboarding.CLOSE_POLICY


def test_a_disabled_network_closes_the_socket(site):
    _app, client = site(settings=Settings(network="mainnet", public_base_url=SITE))
    with client.websocket_connect("/onboard/live") as ws:
        assert closed_with(ws) == onboarding.CLOSE_POLICY


def test_a_hub_shutting_down_closes_its_sockets_as_going_away(site):
    app, client = site()
    with client.websocket_connect("/onboard/live") as ws:
        watch(ws)
        until_bar(ws)
        client.portal.call(app.state.live_hub.close)
        assert closed_with(ws) == onboarding.CLOSE_GOING_AWAY


def test_the_page_may_connect_to_its_own_websocket_origin():
    for base, expected in ((SITE, "wss://trade.example"), ("http://127.0.0.1:18080", "ws://127.0.0.1:18080")):
        ctx = AppContext(settings=Settings(network="testnet", public_base_url=base), db=None, chain=MockChain())
        csp = onboarding._security_headers(ctx)["Content-Security-Policy"]
        connect_src = csp.split("connect-src ", 1)[1].split(";")[0].split()
        assert connect_src[:2] == ["'self'", expected]
        assert "https://testnet.sentry.lcd.injective.network" in connect_src
        assert "https://testnet.sentry.exchange.grpc-web.injective.network" in connect_src  # receipts: the explorer's API


async def test_the_app_closes_the_hub_on_shutdown(env):
    app = create_app(env.ctx)
    log, made = [], []
    hub = LiveHub({"": lambda: made.append(Held(log)) or made[-1]}, PERIODS)
    async with app.router.lifespan_context(app):
        app.state.live_hub = hub
        hub.viewer().watch("", "1h")
        await started(made)
    assert hub.closed and log == ["start", "stop"]
