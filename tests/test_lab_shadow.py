"""The shadow book: what a market order costs on a book, what a replay says at its end, and (against a
real TimescaleDB when HALO_TEST_MARKETDB_URL is set) a decision recorded once, its trades kept, and
nothing ever changed."""
from __future__ import annotations

import asyncio
import calendar
from decimal import Decimal as D

import pytest
from psycopg.types.json import Jsonb

from halo_trade.chain.base import Candle
from halo_trade.lab import shadow
from tests import test_lab_db as labdb
from tests.test_marketdb_db import URL

HOUR, DAY, QUARTER = 3_600_000, 86_400_000, 900_000
START = calendar.timegm((2026, 3, 1, 0, 0, 0)) * 1000


def test_a_market_order_walks_the_book_from_the_best_level():
    asks = [(D("100.1"), D("1")), (D("100.3"), D("10"))]
    bids = [(D("99.9"), D("2")), (D("99.5"), D("10"))]
    measured = shadow.costs_of(bids, asks)
    assert measured["mid"] == D(100) and measured["spread_bps"] == 20.0
    assert measured["costs"]["100"] == {"buy": 10.0, "sell": 10.0}  # inside the best level: half the spread
    # 1,000 USD to buy: 100.1 of the first level, the rest at 100.3.
    assert measured["costs"]["1000"]["buy"] == pytest.approx(round(float((D(1000) / (D(1) + (D(1000) - D("100.1")) / D("100.3")) / 100 - 1) * 10_000), 2))
    assert measured["costs"]["10000"] == {"buy": None, "sell": None}  # more than the levels read hold
    assert shadow.costs_of([], asks) is None and shadow.costs_of([(D(101), D(1))], asks) is None  # crossed


async def test_the_live_feed_reads_injectives_hourly_funding_back_to_the_start():
    import httpx

    newest = START + 3 * DAY

    def handler(request):
        params = dict(request.url.params)
        if request.url.path.endswith("/markets"):
            return httpx.Response(200, json={"markets": [{"ticker": "BTC/USDC PERP", "marketId": "0xbtc"}, {"ticker": "ETH/USDC PERP", "marketId": "0xeth"}]})
        assert request.url.path.endswith("/fundingRates") and params["marketId"] == "0xbtc"
        skip = int(params["skip"])
        rows = [{"marketId": "0xbtc", "rate": "0.00001", "timestamp": newest - k * HOUR + 100} for k in range(skip, min(skip + 100, 500))]
        return httpx.Response(200, json={"fundingRates": rows, "paging": {"total": 500}})

    feed = shadow.LiveFeed(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    rates = await feed.funding("BTC", START + DAY, START + 2 * DAY)
    assert [t for t, _ in rates] == [START + DAY + k * HOUR + 100 for k in range(24)] and {r for _, r in rates} == {D("0.00001")}
    assert shadow.config()["funding"].startswith("Injective mainnet hourly")

def test_decisions_come_due_a_quarter_hour_after_each_fourth_hour():
    assert shadow.decision_due(START + 16 * 60_000) == START
    assert shadow.decision_due(START + 15 * 60_000) == START - 4 * HOUR
    assert shadow.decision_due(START + 4 * HOUR + 30 * 60_000) == START + 4 * HOUR


def test_the_book_follows_bitcoin_and_ether_and_is_not_held_back_by_the_hosting_cap(monkeypatch):
    assert shadow.COINS == ("BTC", "ETH") and shadow.config()["coins"] == ["BTC", "ETH"]
    seen = {}
    real = shadow.backtest.run

    def run(*args, **kwargs):
        seen["risk"] = kwargs["risk"]
        return real(*args, **kwargs)

    monkeypatch.setattr(shadow.backtest, "run", run)
    candles = [Candle(START - 40 * DAY + h * HOUR, D(100), D("100.1"), D("99.9"), D(100)) for h in range(45 * 24)]
    quarters = [Candle(c.open_ms + q * QUARTER, c.open, c.high, c.low, c.close) for c in candles for q in range(4)]
    shadow.replay("BTC", candles, quarters, [], START, START + DAY)
    assert seen["risk"].max_equity_usd == shadow.EQUITY_CAP_USD and seen["risk"].risk_per_trade == D("0.01")


def test_the_open_position_is_the_trade_the_replay_closed_at_its_end():
    trades = [
        {"opened_ms": 1, "closed_ms": 5, "reason": "stop", "pnl_usd": "-1.5"},
        {"opened_ms": 6, "closed_ms": 10, "reason": "end", "pnl_usd": "2.25"},
    ]
    state = shadow.state_of({"trades": trades, "decisions": [{"t": 9, "action": "held", "position": "long", "checks": []}]}, 10)
    assert state["net_usd"] == D("-1.5") and state["open"]["opened_ms"] == 6 and state["signal"]["action"] == "held"
    assert shadow.state_of({"trades": trades}, 11)["open"] is None  # the end was earlier: that trade really ended


# ---------------------------------------------------------------------- against the database
def path(day: float, fall: float = 90.0) -> float:
    """Flat at 100 until two days after the start, up 1% a day for eight days, then down to `fall`."""
    if day < 2:
        return 100.0
    if day < 10:
        return 100.0 * 1.01 ** (day - 2)
    return fall


class FakeFeed:
    def __init__(self, fall: float = 90.0) -> None:
        self.quarters = {}
        for t in range(START - 45 * DAY, START + 20 * DAY, QUARTER):
            p = D(str(round(path((t - START) / DAY, fall), 4)))
            self.quarters[t] = Candle(t, p, p * D("1.001"), p * D("0.999"), p)

    async def bars(self, coin, period_ms, start_ms, end_ms):
        out = []
        for t in range(start_ms - start_ms % period_ms, end_ms, period_ms):
            group = [self.quarters[q] for q in range(t, t + period_ms, QUARTER) if q in self.quarters]
            if t >= start_ms and len(group) == period_ms // QUARTER and t + period_ms <= end_ms:
                out.append(Candle(t, group[0].open, max(c.high for c in group), min(c.low for c in group), group[-1].close))
        return out

    async def funding(self, coin, start_ms, end_ms):
        return [(t, D("0.0001")) for t in range(start_ms - start_ms % (8 * HOUR) + 8 * HOUR, end_ms, 8 * HOUR)]

    async def book(self, coin):
        return "0xmarket-" + coin, [(D("99.9"), D(50))], [(D("100.1"), D(50))]


db = labdb.db


def started(name):
    book = shadow.Book(labdb.lab_url(name))
    book.db.execute("INSERT INTO lab.shadow_books (name, start_ms, config) VALUES (%s, %s, %s)", (shadow.BOOK_NAME, START, Jsonb(shadow.config())))
    return book


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
def test_a_decision_is_recorded_once_and_its_trades_are_kept(db):
    name, conn = db
    book, feed = started(name), FakeFeed()
    coins = ("ETH", "BCH")
    entry = START + 3 * DAY  # day 2 closed above the twenty days before it
    assert asyncio.run(shadow.decide(book, feed, entry, coins)) == {"ETH": "done", "BCH": "done"}
    rows = conn.execute("SELECT coin, trades, position->>'side', signal->>'action' FROM lab.shadow_ticks ORDER BY coin").fetchall()
    assert rows == [("BCH", 0, "long", "entered"), ("ETH", 0, "long", "entered")]
    assert asyncio.run(shadow.decide(book, feed, entry, coins)) == {"ETH": "done", "BCH": "done"}  # already there
    assert conn.execute("SELECT count(*) FROM lab.shadow_ticks").fetchone()[0] == 2

    later = START + 12 * DAY  # the fall to 90 stopped it out
    assert asyncio.run(shadow.decide(book, feed, later, coins))["ETH"] == "done"
    # Stopped by the fall, then in again while day 9's breakout still stood, and out by the rule once day 10 closed at 90.
    trade, again = conn.execute("SELECT opened_ms, reason, pnl_usd FROM lab.shadow_trades WHERE coin = 'ETH' ORDER BY opened_ms").fetchall()
    assert trade[0] == entry and trade[1] == "stop" and again[1] == "exit_rule"
    tick = conn.execute("SELECT trades, net_usd, position FROM lab.shadow_ticks WHERE coin = 'ETH' AND decided_at = to_timestamp(%s / 1000.0)", (later,)).fetchone()
    assert tick[0] == 2 and tick[1] == trade[2] + again[2] and tick[2] is None

    # Bars that come back different later: the kept trade stands, and the tick says so.
    asyncio.run(shadow.decide(book, FakeFeed(fall=85.0), later + 4 * HOUR, ("ETH",)))
    assert conn.execute("SELECT pnl_usd FROM lab.shadow_trades WHERE coin = 'ETH'").fetchone()[0] == trade[2]
    data = conn.execute("SELECT data FROM lab.shadow_ticks WHERE coin = 'ETH' AND decided_at = to_timestamp(%s / 1000.0)", (later + 4 * HOUR,)).fetchone()[0]
    assert str(entry) in data["differs_from_kept"]

    beyond = START + 20 * DAY  # its first bar is not in the feed yet
    assert asyncio.run(shadow.decide(book, feed, beyond, ("ETH",))) == {"ETH": "bars not in yet"}
    assert asyncio.run(shadow.decide(book, feed, START - 4 * HOUR, coins)) == {}  # before the start: nothing

    assert asyncio.run(shadow.read_costs(book, feed, START, coins)) == 2
    spread = conn.execute("SELECT spread_bps, costs->'100'->>'buy' FROM lab.shadow_costs WHERE coin = 'ETH'").fetchone()
    assert spread == (20.0, "10.0")
    for key in ("book", "latest", "trades", "curve", "costs"):  # what the lab and the command read
        args = (shadow.BOOK_NAME,) if key == "book" else () if key == "costs" else (1,)
        conn.execute(shadow.SUMMARY_SQL[key], args).fetchall()
    book.close()


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
def test_the_momentum_book_runs_beside_the_breakout_from_its_own_start(db):
    name, conn = db
    book, feed = started(name), FakeFeed()
    assert shadow.BOOK_NAMES == ("breakout20-long-btc-eth", "momentum30-long-btc-eth")
    assert shadow.MOMENTUM.config()["rule"] == "momentum" and shadow.MOMENTUM.config()["coins"] == ["BTC", "ETH"]
    later = START + 3 * DAY
    momentum_id, momentum_start = book.open(later - HOUR, shadow.MOMENTUM)
    assert momentum_start == later and momentum_id != book.open(later, shadow.BREAKOUT)[0]
    assert asyncio.run(shadow.decide(book, feed, later, ("ETH",), rule=shadow.MOMENTUM)) == {"ETH": "done"}
    assert asyncio.run(shadow.decide(book, feed, later, ("ETH",))) == {"ETH": "done"}
    rows = conn.execute("SELECT b.name, t.signal::text FROM lab.shadow_ticks t JOIN lab.shadow_books b ON b.id = t.book_id ORDER BY b.name").fetchall()
    assert [r[0] for r in rows] == ["breakout20-long-btc-eth", "momentum30-long-btc-eth"]
    assert '"breakout"' in rows[0][1] and '"momentum"' in rows[1][1] and '"momentum"' not in rows[0][1]  # each book's own rule saw the decision
    book.close()


@pytest.mark.skipif(not URL, reason="HALO_TEST_MARKETDB_URL is not set")
def test_a_new_book_starts_at_the_next_decision(db):
    name, conn = db
    book = shadow.Book(labdb.lab_url(name))
    book_id, start = book.open(START + HOUR)
    assert start == START + 4 * HOUR and book.open(START + 9 * HOUR) == (book_id, start)
    book.close()
