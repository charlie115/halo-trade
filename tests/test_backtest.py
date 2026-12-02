"""The rules-only backtest: no look-ahead, the live entry checks, conservative fills, and the endpoint."""
from __future__ import annotations

import json
from decimal import Decimal as D
from typing import Callable

import pytest

from halo_trade import backtest, onboarding, tuning as tunings
from halo_trade.chain.base import Candle, ChainUnavailable, MarketInfo
from halo_trade.config import Settings
from tests.test_onboarding_api import Bench

HOUR = 3_600_000
QUARTER = 900_000
DAY = 86_400_000
T0 = 1_794_009_600_000  # 2026-11-07 00:00 UTC
INFO = MarketInfo("0xm", "BTC/USDC PERP", "usdc", D(1), D("0.0001"), D(1), D("0.0005"), D("0.0002"), D("0.05"))
SETTINGS = Settings(network="testnet")


def path_history(price: Callable[[int], float], start_ms: int, end_ms: int, *, wiggle: float = 0.002, fomc=None, funding=()) -> backtest.History:
    """Hourly and 15-minute candles along `price(t)`, each bar spanning `wiggle` around its path."""

    def bar(open_ms: int, length: int) -> Candle:
        first, last = price(open_ms), price(open_ms + length)
        high, low = max(first, last) * (1 + wiggle), min(first, last) * (1 - wiggle)
        return Candle(open_ms, D(str(round(first, 2))), D(str(round(high, 2))), D(str(round(low, 2))), D(str(round(last, 2))))

    warm = backtest.warmup_start(start_ms)
    hourly = [bar(t, HOUR) for t in range(warm, end_ms, HOUR)]
    quarters = [bar(t, QUARTER) for t in range(start_ms, end_ms, QUARTER)]
    return backtest.History(hourly, quarters, list(funding), fomc)


def rising(t: int) -> float:
    return 60_000 * (1 + (t - T0) / DAY * 0.02)  # 2% a day, steadily


def replay(preset: str, history: backtest.History, *, days: float = 2, tuning: dict | None = None, equity: str = "100", spread: str = "8") -> dict:
    chosen = tuning or tunings.defaults(preset, SETTINGS)
    return backtest.run(
        preset, chosen, history, start_ms=T0, end_ms=T0 + int(days * DAY), equity=D(equity), info=INFO,
        risk=tunings.risk_of(chosen, SETTINGS.risk), costs=backtest.Costs(INFO.taker_fee, spread_bps=D(spread)),
    )


def test_a_steady_rise_is_entered_long_on_the_first_decision():
    result = replay("trend", path_history(rising, T0, T0 + 2 * DAY))
    first = result["trades"][0]
    assert first["side"] == "long" and first["opened_ms"] == T0
    assert result["summary"]["rules_ready"] >= 1 and result["summary"]["decisions"] == 2 * 96


def test_what_comes_after_a_decision_never_changes_it():
    """Two histories that agree up to noon and part after it: every entry before noon is the same."""
    noon = T0 + 12 * HOUR

    def crash_after_noon(t: int) -> float:
        return rising(t) if t <= noon else rising(noon) * (1 - (t - noon) / DAY * 0.3)

    calm = replay("trend", path_history(rising, T0, T0 + 2 * DAY))
    crash = replay("trend", path_history(crash_after_noon, T0, T0 + 2 * DAY))
    before = lambda result: [(t["opened_ms"], t["entry_price"], t["side"]) for t in result["trades"] if t["opened_ms"] < noon]  # noqa: E731
    assert before(calm) and before(calm) == before(crash)


def test_a_bar_that_reaches_both_exits_counts_as_the_stop():
    history = path_history(rising, T0, T0 + DAY)
    quarters = list(history.quarters)
    entry = quarters[0].open
    # The second bar swings far both ways: past any stop and any take-profit.
    quarters[1] = Candle(quarters[1].open_ms, entry, entry * D("1.2"), entry * D("0.8"), entry)
    result = replay("trend", backtest.History(history.hourly, quarters, [], None), days=1)
    first = result["trades"][0]
    assert first["reason"] == "stop" and first["closed_ms"] == T0 + 2 * QUARTER
    assert D(first["exit_price"]) < entry


def test_a_gap_past_the_stop_fills_at_the_open_not_the_stop():
    history = path_history(rising, T0, T0 + DAY)
    quarters = list(history.quarters)
    entry = quarters[0].open
    gap = entry * D("0.9")
    quarters[1] = Candle(quarters[1].open_ms, gap, gap, gap * D("0.99"), gap)
    first = replay("trend", backtest.History(history.hourly, quarters, [], None), days=1)["trades"][0]
    assert first["reason"] == "stop"
    assert D(first["exit_price"]) < gap  # the open, less half the spread and slippage


def test_a_loss_rests_the_account_and_the_daily_limit_stops_it():
    """Every 15-minute bar dips 2%: each entry is stopped at once, and the live limits take over."""
    base = path_history(rising, T0, T0 + DAY)
    quarters = [Candle(bar.open_ms, bar.open, bar.high, bar.open * D("0.98"), bar.close) for bar in base.quarters]
    result = replay("trend", backtest.History(base.hourly, quarters, [], None), days=1)
    assert result["summary"]["by_reason"]["stop"] >= 1
    assert result["blocked"].get("COOLDOWN", 0) >= 1
    # The day's loss budget caps each size, so the last ones round to nothing before the limit check.
    assert result["blocked"].get("DAILY_LOSS_LIMIT", 0) + result["blocked"].get("SIZE_TOO_SMALL", 0) >= 1
    lost = -sum(D(t["pnl_usd"]) for t in result["trades"])
    assert lost <= D(100) * SETTINGS.risk.daily_loss + D("0.5")  # the limit, plus what a gap past a stop can add
    closes = [t["closed_ms"] for t in result["trades"]]
    opens = [t["opened_ms"] for t in result["trades"]]
    # After a stop the next entry waits out the rest of its window and the cooldown windows.
    for closed, reopened in zip(closes, opens[1:]):
        assert reopened >= (closed // QUARTER + 1 + SETTINGS.risk.cooldown_windows) * QUARTER


def test_profit_is_price_move_less_both_fees_plus_funding():
    funding = [(T0 + 8 * HOUR, D("0.0001")), (T0 + 16 * HOUR, D("0.0001"))]
    result = replay("trend", path_history(rising, T0, T0 + DAY, funding=funding), days=1)
    first = result["trades"][0]
    quantity, entry, exit_ = D(first["quantity"]), D(first["entry_price"]), D(first["exit_price"])
    fees, paid = D(first["fees_usd"]), D(first["funding_usd"])
    assert float(fees) == pytest.approx(float(quantity * (entry + exit_) * INFO.taker_fee), rel=1e-3)
    assert float(D(first["pnl_usd"])) == pytest.approx(float((exit_ - entry) * quantity - fees + paid), abs=1e-3)
    if first["closed_ms"] > T0 + 8 * HOUR:
        assert paid < 0  # a long pays a positive rate


def test_no_entry_inside_the_hours_before_a_fed_decision():
    meeting = T0 + 30 * HOUR
    history = path_history(rising, T0, T0 + 2 * DAY, fomc=[meeting])
    tuning = tunings.defaults("steady", SETTINGS)
    result = replay("steady", history, tuning=tuning)
    hours = tuning["checks"]["fomc"]["hours"]
    assert all(not (meeting - hours * HOUR < t["opened_ms"] < meeting) for t in result["trades"])


def test_entries_go_through_the_live_checks_so_costs_can_refuse_them():
    """A spread wide enough that no take-profit clears three round trips of cost: nothing is entered."""
    result = replay("trend", path_history(rising, T0, T0 + DAY), days=1, spread="300")
    assert result["summary"]["trades"] == 0 and result["blocked"].get("TP_TOO_CLOSE", 0) >= 1


def test_a_hole_in_the_history_is_no_decision_never_a_guess():
    history = path_history(rising, T0, T0 + DAY)
    hourly = [candle for candle in history.hourly if not (T0 - 4 * HOUR <= candle.open_ms < T0 + 6 * HOUR)]
    result = replay("trend", backtest.History(hourly, history.quarters, [], None), days=1)
    assert all(t["opened_ms"] >= T0 + 6 * HOUR for t in result["trades"])
    assert result["summary"]["decisions"] < 96


def test_the_report_adds_up():
    result = replay("trend", path_history(rising, T0, T0 + 2 * DAY))
    summary = result["summary"]
    assert summary["trades"] == len(result["trades"]) == sum(summary["by_reason"].values())
    net = sum(D(t["pnl_usd"]) for t in result["trades"])
    assert float(D(summary["net_usd"])) == pytest.approx(float(net), abs=0.02)
    assert float(D(result["end_equity"])) == pytest.approx(float(D(result["start_equity"]) + D(summary["net_usd"])), abs=0.02)
    assert result["curve"][0] == [T0, "100.00"] and result["curve"][-1][0] == T0 + 2 * DAY
    assert summary["hold_btc_pct"] == pytest.approx(4.0, abs=0.3)


# ---------------------------------------------------------------- the endpoint
@pytest.fixture
def bench() -> Bench:
    bench = Bench()
    calls = []

    async def history(ctx, days, start, end):
        calls.append((days, start, end))
        return path_history(lambda t: 60_000 * (1 + (t - start) / DAY * 0.02), start, end)

    bench.app.state.backtest_history = history
    bench.history_calls = calls
    return bench


async def test_a_replay_answers_with_its_assumptions(bench):
    response = await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["preset"] == "trend" and body["days"] == 7
    assert body["tuning"] == tunings.defaults("trend", bench.ctx.settings)
    assert body["to_ms"] - body["from_ms"] == 7 * DAY and body["to_ms"] % HOUR == 0
    assert body["assumptions"]["rules_only"] is True and body["assumptions"]["event_risk"] is False
    assert body["assumptions"]["fomc_calendar"] is False  # the desk has not read the calendar in this test
    assert body["summary"]["trades"] >= 1 and body["trades"][0]["side"] == "long"
    assert response.headers["cache-control"] == "no-store"


async def test_a_replay_brings_the_hourly_bars_it_was_tested_on(bench):
    body = (await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})).json()
    bars = body["bars"]
    assert body["bar_ms"] == HOUR
    # Two days before the period for context, then every hour of it, oldest first, none after its end.
    assert bars[0][0] == body["from_ms"] - 48 * HOUR and bars[-1][0] == body["to_ms"] - HOUR
    assert [row[0] for row in bars] == list(range(bars[0][0], body["to_ms"], HOUR))
    assert all(len(row) in (5, 6) and all(isinstance(value, str) for value in row[1:]) for row in bars)
    for trade in body["trades"]:  # each fill sits inside the hour it happened in
        hour = next(row for row in bars if row[0] <= trade["opened_ms"] < row[0] + HOUR)
        assert float(hour[3]) - 0.01 <= float(trade["entry_price"]) <= float(hour[2]) + 0.01


async def test_the_same_question_within_the_hour_is_answered_from_memory(bench):
    first = (await bench.client.post("/onboard/backtest", json={"preset": "steady", "days": 7})).json()
    again = (await bench.client.post("/onboard/backtest", json={"preset": "steady", "days": 7})).json()
    other = (await bench.client.post("/onboard/backtest", json={"preset": "reversal", "days": 7})).json()
    assert first == again and other["preset"] == "reversal"
    assert len(bench.history_calls) == 1  # one read of the market history serves every setting


@pytest.mark.parametrize(
    "payload, code",
    [
        ({"preset": "moon", "days": 7}, "BAD_PRESET"),
        ({"preset": "trend", "days": 14}, "BAD_DAYS"),
        ({"preset": "trend", "days": 7, "equity": "10"}, "BAD_EQUITY"),
        ({"preset": "trend", "days": 7, "equity": "NaN"}, "BAD_EQUITY"),
        ({"preset": "trend", "days": 7, "equity": "1e999"}, "BAD_EQUITY"),
        ({"preset": "trend", "days": 7, "tuning": {"stop_atr": 9}}, "BAD_TUNING"),
    ],
)
async def test_anything_off_the_menus_is_refused_before_any_read(bench, payload, code):
    response = await bench.client.post("/onboard/backtest", json=payload)
    assert response.status_code == 400 and response.json()["code"] == code
    assert bench.history_calls == []


async def test_an_unknown_field_is_refused(bench):
    response = await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7, "wallet": "0xabc"})
    assert response.status_code in (400, 422)
    assert bench.history_calls == []


async def test_a_wallets_own_settings_are_replayed_as_sent(bench):
    tuning = tunings.defaults("trend", bench.ctx.settings)
    tuning["direction"] = "short"
    body = (await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7, "tuning": tuning})).json()
    assert body["tuning"]["direction"] == "short"
    assert body["summary"]["trades"] == 0  # a steady rise has no short in it


async def test_history_that_cannot_be_read_is_said_plainly(bench):
    async def down(ctx, days, start, end):
        raise ChainUnavailable("binance down")

    bench.app.state.backtest_history = down
    response = await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})
    assert response.status_code == 503 and response.json()["code"] == "BACKTEST_UNAVAILABLE"


async def test_replays_are_rate_limited_per_client(bench):
    for days in (7, 30, 90, 7, 30, 90):
        assert (await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": days})).status_code == 200
    blocked = await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})
    assert blocked.status_code == 429


async def test_past_fed_meetings_from_the_desk_reach_the_replay(bench):
    meeting = bench.clock() - 3 * DAY
    bench.ctx.db.execute(
        "INSERT INTO market_intel(market,kind,payload,as_of_ms) VALUES(?,?,?,?)",
        (bench.ctx.settings.market_ticker, "fomc", json.dumps({"events": [bench.clock() + 9 * DAY], "recent": [meeting]}), bench.clock()),
    )
    assert onboarding._fomc_known(bench.ctx) == [meeting, bench.clock() + 9 * DAY]
    body = (await bench.client.post("/onboard/backtest", json={"preset": "steady", "days": 7})).json()
    assert body["assumptions"]["fomc_calendar"] is True


# ---------------------------------------------------------------- 1-minute exits, measured costs, data version
MINUTE = 60_000


def minutes_for(bar_open: int, rows: list[tuple[float, float, float, float]]) -> backtest.MinuteBars:
    return backtest.MinuteBars.from_rows([(bar_open + i * MINUTE, *row) for i, row in enumerate(rows)])


def swinging(history: backtest.History) -> tuple[list[Candle], float]:
    """The second 15-minute bar reaches far past any stop and any take-profit, as in the stop test."""
    quarters = list(history.quarters)
    entry = quarters[0].open
    quarters[1] = Candle(quarters[1].open_ms, entry, entry * D("1.2"), entry * D("0.8"), entry)
    return quarters, float(entry)


def test_minutes_decide_which_exit_came_first():
    history = path_history(rising, T0, T0 + DAY)
    quarters, e = swinging(history)
    # Up past the take-profit in its third minute; down past the stop only after that.
    rows = [(e, e, e, e)] * 2 + [(e, e * 1.2, e, e * 1.1), (e * 1.1, e * 1.1, e * 0.8, e * 0.8)] + [(e * 0.8,) * 4] * 11
    first = replay("trend", backtest.History(history.hourly, quarters, [], None, minutes=minutes_for(quarters[1].open_ms, rows)), days=1)["trades"][0]
    assert first["reason"] == "take_profit" and first["closed_ms"] == quarters[1].open_ms + 3 * MINUTE
    without = replay("trend", backtest.History(history.hourly, quarters, [], None), days=1)["trades"][0]
    assert without["reason"] == "stop" and without["closed_ms"] == quarters[1].open_ms + QUARTER


def test_one_minute_that_reaches_both_counts_as_the_stop_at_its_close():
    history = path_history(rising, T0, T0 + DAY)
    quarters, e = swinging(history)
    rows = [(e, e * 1.2, e * 0.8, e)] + [(e, e, e, e)] * 14
    first = replay("trend", backtest.History(history.hourly, quarters, [], None, minutes=minutes_for(quarters[1].open_ms, rows)), days=1)["trades"][0]
    assert first["reason"] == "stop" and first["closed_ms"] == quarters[1].open_ms + MINUTE


def test_minutes_that_never_reach_the_level_leave_the_15_minute_rule():
    """The bar's extreme was in a minute the record lacks: the 15-minute rule decides, stop first."""
    history = path_history(rising, T0, T0 + DAY)
    quarters, e = swinging(history)
    rows = [(e, e, e, e)] * 14
    first = replay("trend", backtest.History(history.hourly, quarters, [], None, minutes=minutes_for(quarters[1].open_ms, rows)), days=1)["trades"][0]
    assert first["reason"] == "stop" and first["closed_ms"] == quarters[1].open_ms + QUARTER


def book_samples(count: int = 60, *, bid: str = "99.99", ask: str = "100.01") -> list[backtest.BookSample]:
    asks = [(D(ask), D(5)), (D("100.10"), D(100))]
    bids = [(D(bid), D(5)), (D("99.90"), D(100))]
    return [(T0 + i * MINUTE, D(bid), D(ask), list(reversed(bids)), list(reversed(asks))) for i in range(count)]


def test_the_book_measures_spread_and_what_each_size_costs():
    book = backtest.measure_book(book_samples())
    assert book is not None and book.samples == 60 and book.from_ms == T0 and book.to_ms == T0 + 59 * MINUTE
    assert book.spread_bps == D("2.00")
    sizes = [size for size, _, _ in book.moves]
    assert sizes == [D(100), D(1_000), D(10_000)]  # 100,000 USD is past the recorded levels: not measured
    assert book.moves[0][1:] == (D("1.00"), D("1.00"))  # within the best level: half the spread
    assert book.moves[1][1] > D(5)  # 1,000 USD walks into the second level
    halfway = book.move_bps(D(550), True)
    assert book.moves[0][1] < halfway < book.moves[1][1]
    assert book.move_bps(D(10**9), True) == book.moves[-1][1]
    assert backtest.measure_book(book_samples(59)) is None  # under an hour of snapshots: the assumed costs stay


def test_measured_costs_charge_by_size():
    book = backtest.measure_book(book_samples())
    costs = backtest.Costs.measured(INFO.taker_fee, book)
    assert costs.spread_bps == D("2.00")
    small = costs.fill(D(100), True, notional=D(100))
    large = costs.fill(D(100), True, notional=D(5_000))
    assert small == D(100) * (1 + (D(1) + costs.slippage_bps) / 10_000)
    assert large > small and costs.fill(D(100), False, notional=D(5_000)) < D(100)
    assert costs.fill(D(100), True) == D(100) * (1 + (D(1) + costs.slippage_bps) / 10_000)  # no size: half the spread


def test_the_data_version_names_the_data_not_where_it_came_from():
    history = path_history(rising, T0, T0 + DAY)
    padded = backtest.History([Candle(c.open_ms, D(f"{c.open:.4f}"), c.high, c.low, c.close) for c in history.hourly], history.quarters, [], None, source="market_database")
    assert backtest.content_digest(history) == backtest.content_digest(padded)  # 60000.0000 is 60000
    moved = list(history.quarters)
    moved[3] = Candle(moved[3].open_ms, moved[3].open, moved[3].high, moved[3].low, moved[3].close + D("0.1"))
    assert backtest.content_digest(backtest.History(history.hourly, moved, [], None)) != backtest.content_digest(history)
    with_minutes = backtest.History(history.hourly, history.quarters, [], None, minutes=minutes_for(T0, [(1.0, 1.0, 1.0, 1.0)]))
    assert backtest.content_digest(with_minutes) != backtest.content_digest(history)
    stamped = backtest.History(history.hourly, history.quarters, [], [T0], digest=backtest.content_digest(history))
    costs = backtest.Costs(INFO.taker_fee)
    version = backtest.data_version(stamped, costs)
    assert len(version) == 16 and version == backtest.data_version(stamped, costs)
    assert version != backtest.data_version(backtest.History(history.hourly, history.quarters, [], [T0 + 1], digest=stamped.digest), costs)
    assert version != backtest.data_version(stamped, backtest.Costs(INFO.taker_fee, spread_bps=D(9)))


async def test_an_answer_says_how_exits_and_costs_were_read_and_names_its_data(bench):
    body = (await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})).json()
    assert body["assumptions"]["exits"] == "15-minute bars" and body["assumptions"]["costs"] == "assumed"
    assert body["assumptions"]["book"] is None
    assert body["data"]["source"] == "binance_api" and len(body["data"]["version"]) == 16

    async def stored(ctx, days, start, end):
        base = path_history(lambda t: 60_000 * (1 + (t - start) / DAY * 0.02), start, end)
        minutes = backtest.MinuteBars.from_rows([(start, 60_000.0, 60_001.0, 59_999.0, 60_000.5)])
        return backtest.History(base.hourly, base.quarters, [], [start + DAY], minutes=minutes, book=backtest.measure_book(book_samples()), source="market_database")

    bench.app.state.backtest_history = stored
    body = (await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 30})).json()
    a = body["assumptions"]
    assert a["exits"] == "1-minute bars" and a["costs"] == "measured" and a["spread_bps"] == 2.0
    assert a["book"]["samples"] == 60 and a["book"]["venue"] == "Injective mainnet" and a["book"]["largest_size_usd"] == 10_000
    assert a["fomc_calendar"] is True  # the database's calendar, not the desk's
    assert body["data"]["source"] == "market_database"
    again = (await bench.client.post("/onboard/backtest", json={"preset": "steady", "days": 30})).json()
    assert again["data"]["version"] == body["data"]["version"]  # one read, one version, whatever the settings


async def test_the_database_is_used_when_set_and_binance_when_it_cannot_answer(monkeypatch):
    from types import SimpleNamespace

    from halo_trade.marketdb import history as stored

    calls = []

    class Binance:
        def __init__(self, symbol):
            calls.append(symbol)

        async def history(self, period, start, end):
            return path_history(rising, T0, T0 + DAY).hourly if period == HOUR else path_history(rising, T0, T0 + DAY).quarters

        async def funding(self, start, end):
            return []

    monkeypatch.setattr("halo_trade.chain.reference.ReferenceCandles", Binance)
    ctx = SimpleNamespace(settings=Settings(network="testnet", marketdb_read_url="postgresql://reader@nowhere/db"))
    from_db = path_history(rising, T0, T0 + DAY)

    async def good(url, symbol, start, end, warmup):
        assert url == "postgresql://reader@nowhere/db" and symbol == "BTCUSDT" and warmup == backtest.warmup_start(start)
        return backtest.History(from_db.hourly, from_db.quarters, [], None, source="market_database")

    monkeypatch.setattr(stored, "load", good)
    assert (await onboarding._backtest_history(ctx, 1, T0, T0 + DAY)).source == "market_database" and calls == []

    async def gap(url, symbol, start, end, warmup):
        raise stored.Unavailable("5 hourly bars missing")

    monkeypatch.setattr(stored, "load", gap)
    history = await onboarding._backtest_history(ctx, 1, T0, T0 + DAY)
    assert history.source == "binance_api" and calls == ["BTCUSDT"]
    unset = SimpleNamespace(settings=Settings(network="testnet", marketdb_read_url=""))
    assert (await onboarding._backtest_history(unset, 1, T0, T0 + DAY)).source == "binance_api"
    assert "nowhere" not in repr(ctx.settings)  # the address and its password stay out of any printed settings



async def test_only_the_current_hours_history_is_kept(bench):
    await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})
    await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 30})
    held = lambda: sorted(key[1:] for key in bench.app.state.backtest_cache if key[0] == "history")  # noqa: E731
    before = held()
    assert [days for days, _ in before] == [7, 30]
    bench.clock.advance(HOUR)
    await bench.client.post("/onboard/backtest", json={"preset": "trend", "days": 7})
    (only,) = held()  # the passed hour's histories, with their minutes, are gone
    assert only[0] == 7 and only[1] == before[0][1] + HOUR


# ---------------------------------------------------------------- L1: halts, restarts, shifted decisions, R
def dipping(days: int) -> backtest.History:
    """Every 15-minute bar dips 2%: each entry is stopped at once, day after day."""
    base = path_history(rising, T0, T0 + days * DAY)
    return backtest.History(base.hourly, [Candle(b.open_ms, b.open, b.high, b.open * D("0.98"), b.close) for b in base.quarters], [], None)


def test_the_day_the_drawdown_limit_stops_the_account_is_said():
    result = replay("trend", dipping(12), days=12)
    stopped = result["summary"]["stopped_ms"]
    assert stopped is not None and result["blocked"]["DRAWDOWN_LIMIT"] >= 1
    assert all(t["opened_ms"] < stopped for t in result["trades"])  # nothing after it was tested
    assert result["summary"]["max_drawdown_pct"] >= float(SETTINGS.risk.max_drawdown) * 100 - 6
    assert replay("trend", path_history(rising, T0, T0 + 2 * DAY))["summary"]["stopped_ms"] is None


def test_restarts_test_every_period_from_the_same_start():
    days = 40  # 2026-11-07 to 12-17: one restart, on 12-01
    chosen = tunings.defaults("trend", SETTINGS)
    run = lambda history, **o: backtest.run("trend", chosen, history, start_ms=T0, end_ms=T0 + days * DAY, equity=D(100), info=INFO,  # noqa: E731
                                            risk=tunings.risk_of(chosen, SETTINGS.risk), costs=backtest.Costs(INFO.taker_fee), **o)
    plain, monthly = run(dipping(days)), run(dipping(days), restart="month")
    december = 1_796_083_200_000  # 2026-12-01 00:00 UTC
    assert plain["summary"]["stopped_ms"] < december  # without restarts, December is never tested
    first, second = monthly["segments"]
    assert (first["from_ms"], first["to_ms"], second["from_ms"], second["to_ms"]) == (T0, december, december, T0 + days * DAY)
    assert first["stopped_ms"] is not None and second["stopped_ms"] is not None and second["stopped_ms"] > december
    assert any(t["opened_ms"] >= december for t in monthly["trades"])  # December traded again from 100
    total = sum(D(s["net_usd"]) for s in monthly["segments"])
    assert abs(total - D(monthly["summary"]["net_usd"])) <= D("0.02")
    assert monthly["restart"] == "month" and "period_end" in monthly["summary"]["by_reason"] and "period_end" not in plain["summary"]["by_reason"]
    assert monthly["summary"]["periods"] == 2 and monthly["summary"]["periods_up"] == 0
    assert monthly["summary"]["max_drawdown_pct"] == max(first["max_drawdown_pct"], second["max_drawdown_pct"]) <= 100
    with pytest.raises(ValueError):
        run(dipping(days), restart="week")


def test_shifted_decisions_are_priced_from_their_minute_and_need_the_minutes():
    from tests import backtest_cases as bc

    preset, tuning, history, costs = next((p, t, h, c) for name, p, t, h, c in bc.cases() if name == "trending/trend/default/minutes+book")
    base = bc.replay(preset, tuning, history, costs)
    shifted = bc.replay(preset, tuning, history, costs, offset_minutes=7)
    assert base["trades"] and shifted["trades"]
    assert all(t["opened_ms"] % QUARTER == 7 * 60_000 for t in shifted["trades"])
    assert shifted["summary"]["decisions"] == base["summary"]["decisions"]
    assert bc.digest(bc.replay(preset, tuning, history, costs, offset_minutes=0)) == bc.digest(base)
    bare = backtest.History(history.hourly, history.quarters, history.funding, history.fomc)
    with pytest.raises(ValueError):
        bc.replay(preset, tuning, bare, costs, offset_minutes=7)
    with pytest.raises(ValueError):
        bc.replay(preset, tuning, history, costs, offset_minutes=15)


def test_r_is_measured_against_what_the_stop_loses():
    result = replay("trend", dipping(1), days=1)
    stopped = [t for t in result["trades"] if t["reason"] == "stop"]
    assert stopped
    for trade in stopped:
        assert D(trade["risk_usd"]) > 0
        assert -1.6 <= trade["r"] <= -0.9  # a stop is about one R: a little more for the gap and the fill
        assert float(D(trade["pnl_usd"]) / D(trade["risk_usd"])) == pytest.approx(trade["r"], abs=0.01)
    assert result["summary"]["worst_r"] <= -0.9
