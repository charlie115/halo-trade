"""The chain stream as a "nothing changed" signal for account reads.

One subscription to the chain's own stream (Injective `StreamV2`) covers every subaccount we
watch. It delivers one message per block, empty or not, and names every subaccount a block
touched: a deposit, a trade, a position, a new order or a cancelled resting one, a new
conditional order, a conditional order that failed to trigger.

It is never the account itself. The chain does not stream a cancelled conditional order, and
does not stream a position that has closed to nothing (stream/server/handlers.go, v1.20.x). So
the account is still read from state, as before. The stream only says whether a read is still
current: if it saw every block after that read and none of them named the subaccount, the read
still holds, verified through the stream's newest block. Anything it cannot vouch for (a gap, a
quiet stream, a subaccount it is not watching yet) means a fresh read, which is what every read
was before.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# Blocks come about twice a second. A stream this quiet is not watching anything.
STREAM_STALE_MS = 5_000
# A new subaccount waits this long for others before the stream resubscribes, so a server that
# just started and reads every wallet in its first pass resubscribes once, not once per wallet.
RESUBSCRIBE_SETTLE_S = 3.0
# A subaccount no read asked about for this long is dropped at the next resubscribe.
FORGET_AFTER_MS = 3_600_000
RECONNECT_MIN_S = 1.0
RECONNECT_MAX_S = 30.0
HEALTHY_RUN_S = 60.0  # a subscription that lasted this long resets the reconnect backoff

Subscribe = Callable[[list[str], Callable[[dict], None]], Awaitable[None]]


def touched_subaccounts(update: dict) -> set[str]:
    """Every subaccount one stream message names, lower case. The message is the SDK's dict of
    `StreamResponse` (camelCase keys)."""
    found: set[str] = set()
    for key in ("subaccountDeposits", "positions", "derivativeTrades", "conditionalOrderTriggerFailures"):
        for item in update.get(key) or ():
            found.add(str(item.get("subaccountId", "")).lower())
    for item in update.get("derivativeOrders") or ():
        info = ((item.get("order") or {}).get("order") or {}).get("orderInfo") or {}
        found.add(str(info.get("subaccountId", "")).lower())
    found.discard("")
    return found


class AccountStream:
    """Keeps one subscription for the subaccounts reads ask about, and answers `verified_through`."""

    def __init__(self, subscribe: Subscribe, clock_ms: Callable[[], int]) -> None:
        self._subscribe = subscribe
        self._clock_ms = clock_ms
        self._asked: dict[str, int] = {}  # subaccount -> when a read last asked about it
        self._subscribed: frozenset[str] = frozenset()
        self._covered_from: Optional[int] = None  # first block of the unbroken run now being received
        self._last_height: Optional[int] = None
        self._last_block_ms = 0
        self._changed: dict[str, int] = {}  # subaccount -> newest block that named it
        self._new_subaccount = asyncio.Event()
        self.reconnects = 0

    # Reads ------------------------------------------------------------------------------------

    def watch(self, subaccount_id: str) -> None:
        """A read asked about this subaccount. One the stream does not cover yet is added soon."""
        sub = subaccount_id.lower()
        self._asked[sub] = self._clock_ms()
        if sub not in self._subscribed:
            self._new_subaccount.set()

    def verified_through(self, subaccount_id: str, height: int) -> Optional[int]:
        """The stream's newest block if it saw every block after `height` (a read served at that
        height) and none of them named this subaccount. Otherwise None: read it again."""
        sub = subaccount_id.lower()
        if sub not in self._subscribed or self._covered_from is None or self._last_height is None:
            return None
        if self._clock_ms() - self._last_block_ms > STREAM_STALE_MS:
            return None
        if self._covered_from > height + 1 or self._last_height < height:
            return None
        if self._changed.get(sub, -1) > height:
            return None
        return self._last_height

    def status(self) -> dict[str, object]:
        quiet_ms = self._clock_ms() - self._last_block_ms if self._last_height is not None else None
        return {
            "wanted": len(self._asked),
            "watching": len(self._subscribed),
            "height": self._last_height,
            "quiet_ms": quiet_ms,
            "healthy": quiet_ms is not None and quiet_ms <= STREAM_STALE_MS,
            "reconnects": self.reconnects,
        }

    # The subscription -------------------------------------------------------------------------

    def on_message(self, update: dict) -> None:
        height = int(update.get("blockHeight") or 0)
        if height <= 0:
            return
        if self._last_height is None or height != self._last_height + 1:
            if self._last_height is None:
                logger.info("the chain stream is watching %d subaccounts from block %d", len(self._subscribed), height)
            else:
                logger.warning("the chain stream went from block %d to %d: reads before it are read again", self._last_height, height)
            self._covered_from = height  # a gap, a repeat or a first message: nothing before it is vouched for
        self._last_height = height
        self._last_block_ms = self._clock_ms()
        for sub in touched_subaccounts(update):
            self._changed[sub] = height

    def _reset_coverage(self) -> None:
        self._subscribed = frozenset()
        self._covered_from = None
        self._last_height = None

    def _wanted(self) -> list[str]:
        cutoff = self._clock_ms() - FORGET_AFTER_MS
        for sub in [sub for sub, at in self._asked.items() if at < cutoff]:
            del self._asked[sub]
            self._changed.pop(sub, None)
        return sorted(self._asked)

    async def run(self, stop: asyncio.Event) -> None:
        backoff = RECONNECT_MIN_S
        while not stop.is_set():
            wanted = self._wanted()
            if not wanted:  # never subscribe to nothing: an empty filter means every subaccount
                self._new_subaccount.clear()
                await _first_of(stop.wait(), self._new_subaccount.wait())
                continue
            self._new_subaccount.clear()
            self._subscribed = frozenset(wanted)
            started = time.monotonic()
            ended = await self._serve(wanted, stop)
            self._reset_coverage()
            if stop.is_set() or ended == "resubscribe":
                backoff = RECONNECT_MIN_S
                continue
            self.reconnects += 1
            if time.monotonic() - started >= HEALTHY_RUN_S:
                backoff = RECONNECT_MIN_S
            await _first_of(stop.wait(), asyncio.sleep(backoff))
            backoff = min(backoff * 2, RECONNECT_MAX_S)

    async def _serve(self, wanted: list[str], stop: asyncio.Event) -> str:
        """Runs one subscription until it ends, the server stops, or a new subaccount needs adding."""
        subscription = asyncio.ensure_future(self._subscribe(wanted, self.on_message))
        try:
            while True:
                waiter = asyncio.ensure_future(_first_of(stop.wait(), self._new_subaccount.wait()))
                done, _ = await asyncio.wait({subscription, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if subscription in done:
                    waiter.cancel()
                    exc = subscription.exception()
                    if exc is not None:
                        logger.warning("the chain stream stopped: %s", type(exc).__name__)
                    else:
                        logger.info("the chain stream ended; reconnecting")
                    return "ended"
                if stop.is_set():
                    return "stopped"
                # Let others that arrive together join the same resubscribe.
                await _first_of(stop.wait(), asyncio.sleep(RESUBSCRIBE_SETTLE_S))
                if stop.is_set():
                    return "stopped"
                if not set(self._wanted()) <= self._subscribed:
                    return "resubscribe"
                self._new_subaccount.clear()
        finally:
            if not subscription.done():
                subscription.cancel()
                await asyncio.gather(subscription, return_exceptions=True)


async def _first_of(*awaitables: Awaitable[object]) -> None:
    tasks = [asyncio.ensure_future(item) for item in awaitables]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
