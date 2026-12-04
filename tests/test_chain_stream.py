"""The chain stream as a "nothing changed" signal: what it vouches for, and how it keeps itself up."""
from __future__ import annotations

import asyncio

import pytest

from halo_trade.chain import stream as stream_module
from halo_trade.chain.mock import MockClock
from halo_trade.chain.stream import STREAM_STALE_MS, AccountStream, touched_subaccounts

SUB = "0x" + "aa" * 20 + "0" * 23 + "1"
OTHER = "0x" + "bb" * 20 + "0" * 23 + "1"


def block(height: int, **items) -> dict:
    """One stream message as the SDK hands it over: `StreamResponse` as a camelCase dict, every list present."""
    message = {
        "blockHeight": str(height), "blockTime": "0", "bankBalances": [], "subaccountDeposits": [], "spotTrades": [],
        "derivativeTrades": [], "spotOrders": [], "derivativeOrders": [], "spotOrderbookUpdates": [],
        "derivativeOrderbookUpdates": [], "positions": [], "oraclePrices": [], "gasPrice": "",
        "orderFailures": [], "conditionalOrderTriggerFailures": [], "marketFundingUpdates": [],
    }
    message.update(items)
    return message


def order_update(subaccount: str) -> dict:
    return {"status": "Booked", "orderHash": "0x1", "cid": "c", "order": {"marketId": "0xm", "order": {
        "orderInfo": {"subaccountId": subaccount, "feeRecipient": "", "price": "1", "quantity": "1", "cid": "c"},
        "orderType": "STOP_SELL", "margin": "0", "fillable": "1", "triggerPrice": "1", "orderHash": "", "expirationBlock": "0"}}}


def watching(clock, *subs) -> AccountStream:
    stream = AccountStream(subscribe=None, clock_ms=clock)
    stream._subscribed = frozenset(sub.lower() for sub in subs)
    return stream


# ---------------------------------------------------------------- what one message names

def test_every_kind_of_change_names_its_subaccount_in_lower_case():
    upper = SUB.upper().replace("0X", "0x")
    assert touched_subaccounts(block(1, subaccountDeposits=[{"subaccountId": upper, "deposits": []}])) == {SUB}
    assert touched_subaccounts(block(1, positions=[{"subaccountId": SUB, "marketId": "0xm"}])) == {SUB}
    assert touched_subaccounts(block(1, derivativeTrades=[{"subaccountId": SUB, "isLiquidation": True}])) == {SUB}
    assert touched_subaccounts(block(1, derivativeOrders=[order_update(upper)])) == {SUB}
    assert touched_subaccounts(block(1, conditionalOrderTriggerFailures=[{"subaccountId": SUB}])) == {SUB}
    assert touched_subaccounts(block(1)) == set()


# ---------------------------------------------------------------- what it vouches for

def test_a_read_is_vouched_for_only_when_every_later_block_was_seen_and_none_named_it():
    clock = MockClock(1_000_000)
    stream = watching(clock, SUB)
    assert stream.verified_through(SUB, 100) is None  # nothing received yet
    for height in (100, 101, 102):
        stream.on_message(block(height))
    assert stream.verified_through(SUB, 100) == 102
    assert stream.verified_through(SUB, 99) == 102  # 100 onward is every block after 99
    assert stream.verified_through(SUB, 98) is None  # block 99 was never seen
    assert stream.verified_through(SUB, 103) is None  # a read newer than the stream: nothing to vouch with
    stream.on_message(block(103, derivativeTrades=[{"subaccountId": SUB}]))
    assert stream.verified_through(SUB, 102) is None  # a trade after the read
    assert stream.verified_through(SUB, 103) == 103  # the read already includes it
    assert stream.verified_through(OTHER, 103) is None  # not watched


def test_a_gap_or_a_quiet_stream_vouches_for_nothing_older():
    clock = MockClock(1_000_000)
    stream = watching(clock, SUB)
    stream.on_message(block(100))
    stream.on_message(block(105))  # 101..104 were never seen
    assert stream.verified_through(SUB, 100) is None
    assert stream.verified_through(SUB, 104) == 105
    clock.advance(STREAM_STALE_MS + 1)
    assert stream.verified_through(SUB, 104) is None
    assert stream.status()["healthy"] is False


def test_a_repeated_block_starts_a_new_run_there():
    clock = MockClock(1_000_000)
    stream = watching(clock, SUB)
    for height in (100, 101):
        stream.on_message(block(height))
    assert stream.verified_through(SUB, 99) == 101
    stream.on_message(block(101))
    assert stream.verified_through(SUB, 99) is None  # 100 belongs to the run before
    assert stream.verified_through(SUB, 100) == 101


# ---------------------------------------------------------------- keeping the subscription

class FakeNode:
    """Subscriptions as the server would see them. Each one streams blocks until told to end."""

    def __init__(self) -> None:
        self.subscriptions: list[list[str]] = []
        self.fail_next = 0
        self.height = 1000

    async def subscribe(self, subaccounts, on_message) -> None:
        self.subscriptions.append(list(subaccounts))
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("refused")
        while True:
            self.height += 1
            on_message(block(self.height))
            await asyncio.sleep(0.001)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(stream_module, "RESUBSCRIBE_SETTLE_S", 0.01)
    monkeypatch.setattr(stream_module, "RECONNECT_MIN_S", 0.01)
    monkeypatch.setattr(stream_module, "RECONNECT_MAX_S", 0.02)


async def wait_for(predicate, timeout_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.005)


async def test_nothing_is_subscribed_until_a_read_asks_and_new_subaccounts_join_together(quick):
    node = FakeNode()
    stream = AccountStream(node.subscribe, clock_ms=lambda: 1_000_000)
    stop = asyncio.Event()
    runner = asyncio.create_task(stream.run(stop))
    await asyncio.sleep(0.03)
    assert node.subscriptions == []  # an empty filter would stream every subaccount on the chain
    stream.watch(SUB.upper())
    await wait_for(lambda: node.subscriptions)
    assert node.subscriptions == [[SUB]]
    stream.watch(SUB)  # already covered: no resubscribe
    await asyncio.sleep(0.03)
    assert len(node.subscriptions) == 1
    stream.watch(OTHER)
    await wait_for(lambda: len(node.subscriptions) == 2)
    assert node.subscriptions[1] == sorted([SUB, OTHER])
    await wait_for(lambda: stream.verified_through(OTHER, node.height - 1) is not None)
    stop.set()
    await asyncio.wait_for(runner, 1)


async def test_a_failed_subscription_reconnects_and_vouches_for_nothing_meanwhile(quick):
    node = FakeNode()
    node.fail_next = 2
    stream = AccountStream(node.subscribe, clock_ms=lambda: 1_000_000)
    stream.watch(SUB)
    stop = asyncio.Event()
    runner = asyncio.create_task(stream.run(stop))
    await wait_for(lambda: len(node.subscriptions) == 3)
    assert stream.reconnects == 2
    await wait_for(lambda: stream.verified_through(SUB, node.height - 1) is not None)
    stop.set()
    await asyncio.wait_for(runner, 1)
    assert stream.verified_through(SUB, node.height) is None  # stopped: nothing is vouched for


def test_a_subaccount_no_read_asked_about_for_an_hour_is_dropped():
    clock = MockClock(1_000_000)
    stream = AccountStream(subscribe=None, clock_ms=clock)
    stream.watch(SUB)
    clock.advance(stream_module.FORGET_AFTER_MS + 1)
    stream.watch(OTHER)
    assert stream._wanted() == [OTHER]
