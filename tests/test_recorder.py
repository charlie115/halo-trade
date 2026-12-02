"""The market archive: append-only rows with two times each, sealed per day, and never in the way."""
from __future__ import annotations

import dataclasses
import gzip
import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from halo_trade import recorder
from halo_trade.chain.base import ChainUnavailable
from halo_trade.recorder import MANIFEST, Archive, Recorder, folder_for, open_archive, utc_day

DAY = 86_400_000
T0 = 1_794_355_200_000  # 2026-11-11 00:00 UTC


def lines(path: Path) -> list[dict]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def archive(tmp_path: Path, free_floor: int = 0) -> Archive:
    return Archive(tmp_path / "archive", min_free_bytes=free_floor)


def test_each_row_carries_both_times_and_lands_in_its_kind_and_day(tmp_path):
    store = archive(tmp_path)
    store.append("book-mainnet", {"event_ms": T0 - 900, "mark": "73000"}, T0 + 5)
    store.append("book-mainnet", {"event_ms": T0 + DAY, "mark": "74000"}, T0 + DAY + 5)
    first, = lines(store.root / "book-mainnet" / "2026-11-11.jsonl")
    assert first == {"schema": 1, "event_ms": T0 - 900, "mark": "73000", "seen_ms": T0 + 5}
    assert (store.root / "book-mainnet" / "2026-11-12.jsonl").exists()


@pytest.mark.parametrize("kind", ["../etc", "a/b", "", "Ünicode", "x" * 70, "with space"])
def test_an_odd_kind_is_refused_rather_than_cleaned(kind):
    with pytest.raises(ValueError):
        folder_for(kind)


def test_a_desk_kind_with_a_colon_gets_its_own_folder():
    assert folder_for("intel-funding:binance") == "intel-funding-binance"


def test_a_desk_value_is_written_only_when_it_changes(tmp_path):
    store = archive(tmp_path)
    assert store.record_intel("BTC/USDC PERP", "funding:okx", {"rate": 1}, T0, T0 + 1)
    assert not store.record_intel("BTC/USDC PERP", "funding:okx", {"rate": 1}, T0 + 60_000, T0 + 60_001)
    assert store.record_intel("BTC/USDC PERP", "funding:okx", {"rate": 2}, T0 + 120_000, T0 + 120_001)
    assert not store.record_intel("BTC/USDC PERP", "analyst_tried", {"at": 1}, T0, T0)
    rows = lines(store.root / "intel-funding-okx" / "2026-11-11.jsonl")
    assert [row["payload"]["rate"] for row in rows] == [1, 2]
    assert rows[0]["market"] == "BTC/USDC PERP" and rows[0]["event_ms"] == T0 and rows[0]["seen_ms"] == T0 + 1


def test_a_past_day_is_sealed_once_with_its_hash_and_today_is_left_open(tmp_path):
    store = archive(tmp_path)
    for index in range(3):
        store.append("heartbeat", {"event_ms": T0 + index}, T0 + index)
    store.append("heartbeat", {"event_ms": T0 + DAY}, T0 + DAY)
    sealed = store.seal(T0 + DAY + 10)
    assert [(entry["kind"], entry["day"], entry["rows"]) for entry in sealed] == [("heartbeat", "2026-11-11", 3)]
    packed = store.root / "heartbeat" / "2026-11-11.jsonl.gz"
    assert sealed[0]["sha256"] == hashlib.sha256(packed.read_bytes()).hexdigest()
    assert not (store.root / "heartbeat" / "2026-11-11.jsonl").exists()
    assert len(lines(packed)) == 3
    assert (store.root / "heartbeat" / "2026-11-12.jsonl").exists()  # today is still being written
    assert store.seal(T0 + DAY + 20) == []
    assert len((store.root / MANIFEST).read_text().splitlines()) == 1


def test_sealing_again_after_a_crash_lists_a_day_once_and_packs_the_same_bytes(tmp_path):
    store = archive(tmp_path)
    store.append("heartbeat", {"event_ms": T0}, T0)
    plain = store.root / "heartbeat" / "2026-11-11.jsonl"
    keep = plain.read_bytes()
    first, = store.seal(T0 + DAY)
    plain.write_bytes(keep)  # as if the process stopped after listing the day but before removing the file
    assert store.seal(T0 + DAY + 1) == []
    packed = store.root / "heartbeat" / "2026-11-11.jsonl.gz"
    assert hashlib.sha256(packed.read_bytes()).hexdigest() == first["sha256"]
    assert not plain.exists()
    assert len((store.root / MANIFEST).read_text().splitlines()) == 1


def test_low_disk_pauses_writing_and_room_resumes_it(tmp_path, monkeypatch):
    store = archive(tmp_path, free_floor=1000)
    free = {"bytes": 500}
    monkeypatch.setattr(store, "free_bytes", lambda: free["bytes"])
    assert store.check_space() is True and store.paused
    assert not store.append("heartbeat", {"event_ms": T0}, T0)
    free["bytes"] = 1100
    assert store.check_space() is None and store.paused  # not yet: it waits for some room over the floor
    free["bytes"] = 1300
    assert store.check_space() is False and not store.paused
    assert store.append("heartbeat", {"event_ms": T0}, T0)


def test_no_folder_set_means_nothing_is_recorded(env):
    assert open_archive(env.ctx.settings) is None


async def test_the_recorder_writes_the_book_and_a_heartbeat(env, tmp_path):
    env.ctx.archive = archive(tmp_path)
    loop = Recorder(env.ctx, env.ctx.archive)
    await loop.tick()
    day = utc_day(env.clock())
    book, = lines(env.ctx.archive.root / "book-mainnet" / f"{day}.jsonl")
    assert book["mark"] == str(env.chain.mark) and "network" not in book and book["seen_ms"] == env.clock()
    assert set(book["depth_usd"]) == {"10bps", "50bps", "100bps"}
    beat, = lines(env.ctx.archive.root / "heartbeat" / f"{day}.jsonl")
    assert beat["books"] == 0 and beat["book_failures"] == 0  # the heartbeat comes first, then the book
    env.clock.advance(5_000)
    await loop.tick()
    assert len(lines(env.ctx.archive.root / "book-mainnet" / f"{day}.jsonl")) == 2
    assert len(lines(env.ctx.archive.root / "heartbeat" / f"{day}.jsonl")) == 1  # once a minute


async def test_a_failed_book_read_is_counted_and_shows_in_the_heartbeat(env, tmp_path):
    env.ctx.archive = archive(tmp_path)
    loop = Recorder(env.ctx, env.ctx.archive)
    env.chain.fail_calls("native_book", count=1)
    await loop.tick()
    assert loop.book_failures == 1
    env.clock.advance(60_000)
    await loop.tick()
    day = utc_day(env.clock())
    beats = lines(env.ctx.archive.root / "heartbeat" / f"{day}.jsonl")
    assert beats[-1]["book_failures"] == 1 and beats[-1]["books"] == 0


async def test_low_disk_raises_one_alert_a_day(env, tmp_path, monkeypatch):
    env.ctx.archive = archive(tmp_path, free_floor=1 << 40)
    loop = Recorder(env.ctx, env.ctx.archive)
    await loop.tick()
    env.clock.advance(60_000)
    await loop.tick()
    rows = env.ctx.db.execute("SELECT kind, level FROM alerts WHERE kind='archive_disk_low'").fetchall()
    assert [tuple(row) for row in rows] == [("archive_disk_low", "warn")]
    assert not (env.ctx.archive.root / "book-mainnet").exists()


async def test_the_recorder_never_asks_mainnet_faster_than_every_two_seconds(env, tmp_path):
    env.ctx.settings = dataclasses.replace(env.ctx.settings, archive_book_s=0)
    loop = Recorder(env.ctx, archive(tmp_path))
    assert loop.book_every_ms == 2_000


# ---------------------------------------------------------------- the mainnet book reader
class MainnetClient:
    def __init__(self):
        self.asked = []

    async def fetch_chain_derivative_market(self, market_id):
        self.asked.append(("market", market_id))
        e18 = 10**18
        return {"market": {"markPrice": str(73_000 * e18), "market": {}, "perpetualInfo": {}}}

    async def fetch_chain_derivative_orderbook(self, market_id, pagination):
        self.asked.append(("book", market_id))
        level = lambda price, quantity: {"p": str(price * 10**18), "q": str(int(quantity * 10**18))}  # noqa: E731
        return {
            "buysPriceLevel": [level(72_990, 0.5), level(72_900, 1), level(72_000, 2)],
            "sellsPriceLevel": [level(73_010, 0.4), level(73_200, 1)],
        }

    async def fetch_latest_block(self):
        return {"block": {"header": {"height": "123", "time": "2026-11-11T00:00:05Z"}}}


async def test_a_testnet_server_reads_the_book_on_mainnet(monkeypatch):
    from tests.test_injective_unit import make

    backend = make()
    backend._candle_market_id = "0xmainnet"
    backend._candle_client = MainnetClient()
    book = await backend.native_book()
    assert backend._candle_client.asked == [("market", "0xmainnet"), ("book", "0xmainnet")]
    assert book["network"] == "mainnet" and book["market_id"] == "0xmainnet" and book["height"] == 123
    assert book["event_ms"] == T0 + 5_000
    assert Decimal(book["mark"]) == 73_000 and Decimal(book["best_bid"]) == 72_990 and Decimal(book["best_ask"]) == 73_010
    assert [Decimal(price) for price, _ in book["bids"]] == [72_990, 72_900, 72_000]
    assert [Decimal(price) for price, _ in book["asks"]] == [73_010, 73_200]
    # Within 0.1% of the mark only the best level on each side counts; within 1% the next ones too.
    assert Decimal(book["depth_usd"]["10bps"]["bid"]) == Decimal("36495")
    assert Decimal(book["depth_usd"]["100bps"]["bid"]) == Decimal(72_990 * 0.5) + 72_900
    assert Decimal(book["depth_usd"]["10bps"]["ask"]) == Decimal("29204")


async def test_a_book_that_cannot_be_read_says_so():
    from tests.test_injective_unit import make

    class Down(MainnetClient):
        async def fetch_chain_derivative_orderbook(self, market_id, pagination):
            raise ConnectionError("down")

    backend = make()
    backend._candle_market_id = "0xmainnet"
    backend._candle_client = Down()
    with pytest.raises(ChainUnavailable):
        await backend.native_book()


def test_the_module_says_what_it_records():
    assert "Candles are not recorded" in (recorder.__doc__ or "")
