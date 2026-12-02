"""Live price bars for the page's chart, pushed to the page over `/onboard/live` (onboarding.py).

The hub keeps the newest bar for each (source, interval) the chart offers, the same row
`/onboard/candles` sends: `[open_ms, "open", "high", "low", "close", "volume"]`. Each source has one
upstream, shared by every socket, which runs only while somebody watches one of its keys and stops
`LINGER_S` after the last watcher leaves:

- `BinanceKlines`, for the server's usual candles when they come from Binance (the factory gave the
  chain reference candles): one combined kline stream of Binance USD-M futures for every interval, on
  a fixed host. Every message is checked like a REST row (chain/reference.py); anything else is dropped.
- `ChainPoll` otherwise, and always for Injective's own chart: the chain's chart read every
  `POLL_S` for the intervals somebody watches. The hub publishes a bar only when it changed.

An upstream is "down" until its first good bar and after a disconnect or a failed read, "live"
otherwise. Nothing here signs, and the agent never reads these bars.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, AsyncContextManager, Awaitable, Callable, Iterable, Mapping, Optional, Protocol

from .chain.base import ChartCandle
from .context import wall_clock_ms

logger = logging.getLogger(__name__)

LIVE = "live"
DOWN = "down"
POLL_S = 3.0  # a chart read per watched interval this often, while somebody watches it
POLL_READ_TIMEOUT_S = 15.0
LINGER_S = 60.0  # an upstream keeps running this long after its last watcher leaves
BAR_MIN_INTERVAL_S = 0.25  # at most 4 bars a second to one socket; the newest always goes out
WATCH_DEADLINE_S = 10.0  # a socket that has not said what it watches by then is closed
MAX_SOCKETS_PER_CLIENT = 4
MAX_SOCKETS = 400
UPSTREAM_RESTART_S = 5.0  # an upstream that crashed (never expected) starts again after this

# Market streams only answer under /market since Binance split its futures WebSocket routes: the
# older wss://fstream.binance.com/stream still accepts a connection but sends nothing (checked 2026-11-16).
BINANCE_STREAM_URL = "wss://fstream.binance.com/market/stream"
BINANCE_MAX_MESSAGE_BYTES = 64 * 1024  # one kline message is well under 1 KB
BINANCE_OPEN_TIMEOUT_S = 10.0
BINANCE_CLOSE_TIMEOUT_S = 2.0
BINANCE_STALL_S = 30.0  # the futures market trades every second: a stream silent this long is dead
BACKOFF_FIRST_S = 1.0
BACKOFF_MAX_S = 30.0
MAX_NUMBER_CHARS = 40  # a price or a volume as Binance writes it is far shorter
_USER_AGENT = "halo-trade/1.0"


class LiveClosed(Exception):
    """The hub has shut down: the socket should close."""


def candle_row(candle: Any) -> list[Any]:
    """[open time, open, high, low, close], and the volume after them when the source gave one.
    The row `/onboard/candles` sends and the live stream pushes."""
    row = [candle.open_ms, str(candle.open), str(candle.high), str(candle.low), str(candle.close)]
    volume = getattr(candle, "volume", None)
    return row if volume is None else [*row, str(volume)]


# ---------------------------------------------------------------------------------------------
# Binance


def binance_stream_url(symbol: str, intervals: Iterable[str]) -> str:
    """The combined stream of every interval, on the fixed host. `symbol` comes from our settings."""
    sym = symbol.lower()
    if not sym.isalnum():
        raise ValueError(f"cannot name a stream for {symbol!r}")
    return f"{BINANCE_STREAM_URL}?streams=" + "/".join(f"{sym}@kline_{interval}" for interval in intervals)


def _number(value: Any, *, positive: bool) -> Optional[Decimal]:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_NUMBER_CHARS:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or (positive and number == 0):
        return None
    return number


def parse_kline(message: Any, symbol: str, periods: Mapping[str, int]) -> Optional[tuple[str, list[Any]]]:
    """(interval, row) from one combined-stream kline message, or None for anything that is not
    exactly a good bar of `symbol` (upper case, e.g. BTCUSDT) on one of `periods`' intervals."""
    try:
        envelope = json.loads(message)
    except (TypeError, ValueError):
        return None
    if not isinstance(envelope, dict):
        return None
    data, stream = envelope.get("data"), envelope.get("stream")
    if not isinstance(data, dict) or not isinstance(stream, str):
        return None
    kline = data.get("k")
    if data.get("e") != "kline" or data.get("s") != symbol or not isinstance(kline, dict) or kline.get("s") != symbol:
        return None
    interval = kline.get("i")
    period = periods.get(interval) if isinstance(interval, str) else None
    if period is None or stream != f"{symbol.lower()}@kline_{interval}":
        return None
    open_ms = kline.get("t")
    if isinstance(open_ms, bool) or not isinstance(open_ms, int) or open_ms <= 0 or open_ms % period:
        return None
    open_, high, low, close = (_number(kline.get(name), positive=True) for name in ("o", "h", "l", "c"))
    volume = _number(kline.get("v"), positive=False)
    if open_ is None or high is None or low is None or close is None or volume is None:
        return None
    if high < max(open_, close) or low > min(open_, close):
        return None
    return interval, candle_row(ChartCandle(open_ms, open_, high, low, close, volume))


class _Socket(Protocol):
    async def recv(self) -> Any: ...


def _connect_binance(url: str) -> AsyncContextManager[_Socket]:
    from websockets.asyncio.client import connect  # Lazy: only a server whose candles come from Binance needs it.

    return connect(
        url,
        max_size=BINANCE_MAX_MESSAGE_BYTES,
        open_timeout=BINANCE_OPEN_TIMEOUT_S,
        close_timeout=BINANCE_CLOSE_TIMEOUT_S,
        user_agent_header=_USER_AGENT,
    )


class BinanceKlines:
    """One combined kline stream for every interval. Binance closes each connection after 24 hours;
    any close, failure or silence reconnects after a backoff of 1 s doubling to 30 s, with jitter,
    back to 1 s once a good bar arrives."""

    streams_all = True  # every interval arrives, watched or not

    def __init__(
        self,
        symbol: str,
        periods: Mapping[str, int],
        *,
        connect: Callable[[str], AsyncContextManager[_Socket]] = _connect_binance,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        stall_s: float = BINANCE_STALL_S,
    ) -> None:
        self.symbol = symbol.upper()
        self.url = binance_stream_url(symbol, periods)
        self._periods = dict(periods)
        self._connect = connect
        self._sleep = sleep
        self._jitter = jitter
        self._stall_s = stall_s
        self.connects = 0
        self.dropped = 0

    async def run(self, feed: "Feed") -> None:
        delay = BACKOFF_FIRST_S
        while True:
            try:
                async with self._connect(self.url) as socket:
                    self.connects += 1
                    while True:
                        message = await asyncio.wait_for(socket.recv(), self._stall_s)
                        parsed = parse_kline(message, self.symbol, self._periods)
                        if parsed is None:
                            self.dropped += 1
                            logger.debug("a Binance kline message was dropped (%d so far)", self.dropped)
                            continue
                        feed.publish(*parsed)
                        feed.live()
                        delay = BACKOFF_FIRST_S
            except Exception as exc:
                if type(exc).__name__ == "ConnectionClosedOK":  # Binance's daily close, or ours
                    logger.info("the live price stream from Binance closed; reconnecting")
                else:
                    logger.warning("the live price stream from Binance stopped: %s", type(exc).__name__)
            feed.down()
            await self._sleep(delay * (1 + 0.25 * self._jitter()))
            delay = min(delay * 2, BACKOFF_MAX_S)


# ---------------------------------------------------------------------------------------------
# Polling the chain's chart


class ChainPoll:
    """The newest bar of each watched interval, read every `poll_s` (and at once when a new interval
    is watched). `read(period_ms, count)` is the chain's `live_candles` or `native_candles`."""

    streams_all = False

    def __init__(
        self, read: Callable[[int, int], Awaitable[list[Any]]], *, poll_s: float = POLL_S, timeout_s: float = POLL_READ_TIMEOUT_S
    ) -> None:
        self._read = read
        self._poll_s = poll_s
        self._timeout_s = timeout_s
        self._failing: set[str] = set()

    async def run(self, feed: "Feed") -> None:
        while True:
            watched = feed.watched()
            if watched:
                results = await asyncio.gather(*(self._read_one(feed, interval) for interval in watched))
                if all(results):
                    feed.live()
                else:
                    feed.down()
            await feed.idle(self._poll_s)

    async def _read_one(self, feed: "Feed", interval: str) -> bool:
        try:
            rows = await asyncio.wait_for(self._read(feed.period_ms(interval), 2), self._timeout_s)
            row = candle_row(rows[-1]) if rows else None
        except Exception as exc:
            # The type only, like the page's candle read: a message can carry a URL.
            log = logger.debug if interval in self._failing else logger.warning
            log("live bars could not be read: %s", type(exc).__name__)
            self._failing.add(interval)
            return False
        self._failing.discard(interval)
        if row is None:
            return False
        feed.publish(interval, row)
        return True


# ---------------------------------------------------------------------------------------------
# The hub


class Upstream(Protocol):
    streams_all: bool

    async def run(self, feed: "Feed") -> None: ...


@dataclass(eq=False)
class _Key:
    source: str
    interval: str
    period_ms: int
    bar: Optional[list[Any]] = None
    version: int = 0  # moves on every change of `bar`
    seen_ms: int = 0  # server clock when the upstream last gave or confirmed `bar`
    viewers: set["Viewer"] = field(default_factory=set)


@dataclass(eq=False)
class _Source:
    name: str
    factory: Callable[[], Upstream]
    state: str = DOWN
    version: int = 0  # moves on every change of `state`
    watchers: int = 0
    streams_all: bool = False
    task: Optional["asyncio.Task[None]"] = None
    stop_handle: Optional[asyncio.TimerHandle] = None
    kick: asyncio.Event = field(default_factory=asyncio.Event)


class Feed:
    """What an upstream sees of the hub: its own source only."""

    def __init__(self, hub: "LiveHub", source: _Source) -> None:
        self._hub = hub
        self._source = source

    def watched(self) -> list[str]:
        return [key.interval for key in self._hub._keys_of(self._source.name) if key.viewers]

    def period_ms(self, interval: str) -> int:
        return self._hub.periods[interval]

    def publish(self, interval: str, row: list[Any]) -> bool:
        return self._hub._publish(self._source.name, interval, row)

    def live(self) -> None:
        self._hub._set_state(self._source, LIVE)

    def down(self) -> None:
        self._hub._set_state(self._source, DOWN)

    async def idle(self, seconds: float) -> None:
        """Waits `seconds`, or less when somebody starts watching an interval nobody watched."""
        try:
            await asyncio.wait_for(self._source.kick.wait(), seconds)
        except TimeoutError:
            pass
        self._source.kick.clear()


class Viewer:
    """One socket's view: the key it watches and what it has been sent. `next()` gives the next
    message to send: the upstream's state after each watch and on each change, and the newest bar
    after each watch and on each change, at most one bar per `bar_min_interval_s`."""

    def __init__(self, hub: "LiveHub") -> None:
        self._hub = hub
        self._key: Optional[_Key] = None
        self._wake = asyncio.Event()
        self._sent_state = -1
        self._sent_bar = -1
        self._last_bar_at: Optional[float] = None
        self._closed = False

    def watch(self, source: str, interval: str) -> None:
        """Replaces what this socket watches. The state and the newest bar are sent again."""
        if self._closed or self._hub.closed:
            raise LiveClosed()
        key = self._hub._keys[(source, interval)]
        previous, self._key = self._key, key
        if previous is not key:
            self._hub._acquire(key, self)  # before the release, so a source kept watched never lingers
            if previous is not None:
                self._hub._release(previous, self)
        self._sent_state = self._sent_bar = -1
        self._wake.set()

    def close(self) -> None:
        if self._key is not None and not self._closed:
            self._hub._release(self._key, self)
        self._closed = True
        self._wake.set()

    def _poke(self) -> None:
        self._wake.set()

    async def next(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        while True:
            self._wake.clear()
            if self._closed or self._hub.closed:
                raise LiveClosed()
            timeout: Optional[float] = None
            key = self._key
            if key is not None:
                source = self._hub._sources[key.source]
                if self._sent_state != source.version:
                    self._sent_state = source.version
                    return {"type": "state", "source": key.source, "interval": key.interval, "upstream": source.state}
                if key.bar is not None and self._sent_bar != key.version:
                    now = loop.time()
                    wait = 0.0 if self._last_bar_at is None else self._last_bar_at + self._hub.bar_min_interval_s - now
                    if wait <= 0:
                        self._sent_bar, self._last_bar_at = key.version, now
                        return {
                            "type": "bar",
                            "source": key.source,
                            "interval": key.interval,
                            "period_ms": key.period_ms,
                            "bar": list(key.bar),
                            "as_of_ms": key.seen_ms,
                        }
                    timeout = wait
            try:
                await asyncio.wait_for(self._wake.wait(), timeout)
            except TimeoutError:
                pass


class LiveHub:
    """The newest bar per (source, interval), one upstream per source, and the socket limits.

    `upstreams` maps each source to a factory for its upstream; `periods` maps each interval to its
    length in ms. Tests pass fakes for both and need no network."""

    def __init__(
        self,
        upstreams: Mapping[str, Callable[[], Upstream]],
        periods: Mapping[str, int],
        *,
        clock_ms: Callable[[], int] = wall_clock_ms,
        linger_s: float = LINGER_S,
        bar_min_interval_s: float = BAR_MIN_INTERVAL_S,
        watch_deadline_s: float = WATCH_DEADLINE_S,
        max_per_client: int = MAX_SOCKETS_PER_CLIENT,
        max_sockets: int = MAX_SOCKETS,
    ) -> None:
        self.periods = dict(periods)
        self.clock_ms = clock_ms
        self.linger_s = linger_s
        self.bar_min_interval_s = bar_min_interval_s
        self.watch_deadline_s = watch_deadline_s
        self.max_per_client = max_per_client
        self.max_sockets = max_sockets
        self._sources = {name: _Source(name, factory) for name, factory in upstreams.items()}
        self._keys = {
            (source, interval): _Key(source, interval, period) for source in self._sources for interval, period in self.periods.items()
        }
        self._clients: dict[str, int] = {}
        self._open = 0
        self._ending: set[asyncio.Task[None]] = set()
        self.closed = False

    # Sockets -----------------------------------------------------------------------------------

    def admit(self, client: str) -> bool:
        """Counts one more open socket for `client`, or refuses it over either limit."""
        if self.closed or self._open >= self.max_sockets or self._clients.get(client, 0) >= self.max_per_client:
            return False
        self._clients[client] = self._clients.get(client, 0) + 1
        self._open += 1
        return True

    def leave(self, client: str) -> None:
        held = self._clients.get(client, 0)
        if held <= 1:
            self._clients.pop(client, None)
        else:
            self._clients[client] = held - 1
        self._open = max(0, self._open - 1)

    def open_sockets(self, client: Optional[str] = None) -> int:
        return self._open if client is None else self._clients.get(client, 0)

    def viewer(self) -> Viewer:
        if self.closed:
            raise LiveClosed()
        return Viewer(self)

    # What tests and operators can read ---------------------------------------------------------

    def state(self, source: str) -> str:
        return self._sources[source].state

    def running(self, source: str) -> bool:
        task = self._sources[source].task
        return task is not None and not task.done()

    def bar(self, source: str, interval: str) -> Optional[list[Any]]:
        bar = self._keys[(source, interval)].bar
        return None if bar is None else list(bar)

    # Inside ------------------------------------------------------------------------------------

    def _keys_of(self, source: str) -> list[_Key]:
        return [self._keys[(source, interval)] for interval in self.periods]

    def _acquire(self, key: _Key, viewer: Viewer) -> None:
        source = self._sources[key.source]
        newly = not key.viewers
        key.viewers.add(viewer)
        source.watchers += 1
        if source.stop_handle is not None:
            source.stop_handle.cancel()
            source.stop_handle = None
        if source.task is None:
            self._start(source)
        elif newly and not source.streams_all:
            source.kick.set()

    def _release(self, key: _Key, viewer: Viewer) -> None:
        if viewer not in key.viewers:
            return
        source = self._sources[key.source]
        key.viewers.discard(viewer)
        source.watchers -= 1
        if not key.viewers and not source.streams_all:
            key.bar = None  # nobody polls it now, so it would only grow stale
        if source.watchers == 0 and source.task is not None and source.stop_handle is None and not self.closed:
            source.stop_handle = asyncio.get_running_loop().call_later(self.linger_s, self._stop, source)

    def _start(self, source: _Source) -> None:
        upstream = source.factory()
        source.streams_all = bool(getattr(upstream, "streams_all", False))
        source.kick.clear()
        source.task = asyncio.create_task(self._run(source, upstream), name=f"live upstream {source.name or 'usual'}")

    async def _run(self, source: _Source, upstream: Upstream) -> None:
        feed = Feed(self, source)
        while True:
            try:
                await upstream.run(feed)
                logger.error("a live upstream returned; starting it again")
            except Exception as exc:
                logger.error("a live upstream failed: %s", type(exc).__name__)
            feed.down()
            await asyncio.sleep(UPSTREAM_RESTART_S)

    def _stop(self, source: _Source) -> None:
        source.stop_handle = None
        if source.watchers > 0 or source.task is None:
            return
        task, source.task = source.task, None
        task.cancel()
        self._ending.add(task)
        task.add_done_callback(self._ending.discard)
        for key in self._keys_of(source.name):
            key.bar = None
        self._set_state(source, DOWN)

    def _publish(self, source: str, interval: str, row: list[Any]) -> bool:
        key = self._keys.get((source, interval))
        if key is None or (not key.viewers and not self._sources[source].streams_all):
            return False  # a poll that finished after its last watcher left
        if key.bar is not None and row[0] < key.bar[0]:
            return False  # an older bar, out of order
        key.seen_ms = self.clock_ms()
        if row == key.bar:
            return False
        key.bar = list(row)
        key.version += 1
        for viewer in key.viewers:
            viewer._poke()
        return True

    def _set_state(self, source: _Source, state: str) -> None:
        if source.state == state:
            return
        source.state = state
        source.version += 1
        for key in self._keys_of(source.name):
            for viewer in key.viewers:
                viewer._poke()

    async def close(self) -> None:
        """Stops every upstream and wakes every socket, which then closes."""
        self.closed = True
        tasks = list(self._ending)
        for source in self._sources.values():
            if source.stop_handle is not None:
                source.stop_handle.cancel()
                source.stop_handle = None
            if source.task is not None:
                tasks.append(source.task)
                source.task.cancel()
                source.task = None
        for key in self._keys.values():
            for viewer in list(key.viewers):
                viewer._poke()
        await asyncio.gather(*tasks, return_exceptions=True)


def default_upstreams(ctx: Any, periods: Mapping[str, int], native_source: str) -> dict[str, Callable[[], Upstream]]:
    """The usual source streams from Binance when the chain's usual candles come from there (the
    factory gave it reference candles; the mock never has them), and polls the chain otherwise.
    `native_source` always polls Injective's own chart. The chain is looked up on every read."""
    from .chain.reference import symbol_for  # Lazy, like every other use of the reference market.

    def usual() -> Upstream:
        if getattr(ctx.chain, "uses_reference_candles", False) is True:
            return BinanceKlines(symbol_for(ctx.settings.market_ticker), periods)
        return ChainPoll(lambda period_ms, count: ctx.chain.live_candles(period_ms, count))

    def native() -> Upstream:
        return ChainPoll(lambda period_ms, count: ctx.chain.native_candles(period_ms, count))

    return {"": usual, native_source: native}
