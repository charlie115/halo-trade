"""The cup tracker's readers and scores, without a database. The indexer rows are real mainnet rows
(tests/fixtures/cup_indexer.json, read 2026-12-03)."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from halo_trade.cup import score, sources
from halo_trade.cup.store import Wallet
from halo_trade.marketdb.sources import Http, SourceError

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cup_indexer.json").read_text())
BTC = FIXTURE["derivative_market"]["marketId"]
INJ_USDC = FIXTURE["spot_market"]["marketId"]
ZERO = "0x" + "0" * 64


def http(handler) -> Http:
    return Http(httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def known() -> dict[str, sources.Market]:
    d, s = FIXTURE["derivative_market"], FIXTURE["spot_market"]
    return {
        BTC: sources.Market(BTC, "derivative", d["ticker"], d["quoteTokenMeta"]["symbol"], d["quoteDenom"], 6, 0),
        INJ_USDC: sources.Market(INJ_USDC, "spot", s["ticker"], s["quoteTokenMeta"]["symbol"], s["quoteDenom"], 6, 18),
    }


def test_an_injective_address_and_its_evm_form_are_the_same_account():
    assert sources.inj_of("0xC989D91CC9FDC0C1C2868BFE6DC2B9413B56515E") == "inj1exyaj8xflhqvrs5x30lxms4egya4v527tzu2xq"
    assert sources.evm_of("inj1exyaj8xflhqvrs5x30lxms4egya4v527tzu2xq") == "0xc989d91cc9fdc0c1c2868bfe6dc2b9413b56515e"
    for bad in ("inj1exyaj8xflhqvrs5x30lxms4egya4v527tzu2xr", "cosmos1abc", "0x1234"):
        with pytest.raises(ValueError):
            sources.evm_of(bad)


def test_a_perpetual_fill_is_read_in_dollars():
    row = FIXTURE["derivative_fills"][1]  # a resting limit order on BTC/USDC PERP
    fill = sources.parse_fill("derivative", row, known())
    delta = row["positionDelta"]
    assert fill.price == Decimal(delta["executionPrice"]) / 10**6 and fill.price > 1000
    assert fill.quantity == Decimal(delta["executionQuantity"])
    assert fill.notional == fill.notional_usd == fill.price * fill.quantity
    assert fill.fee == Decimal(row["fee"]) / 10**6 and fill.pnl == Decimal(row["pnl"]) / 10**6
    assert fill.height == int(row["tradeId"].split("_")[0]) and fill.owner == row["subaccountId"][:42]


def test_a_spot_fill_is_scaled_by_both_assets():
    row = FIXTURE["spot_fills"][0]  # INJ/USDC: 18 and 6 decimals
    fill = sources.parse_fill("spot", row, known())
    assert fill.price == Decimal("6.176") and fill.quantity == Decimal("5.811")
    assert fill.notional_usd == Decimal("6.176") * Decimal("5.811") and fill.pnl is None


def test_a_synthetic_fill_has_no_order_and_still_parses():
    fill = sources.parse_fill("derivative", FIXTURE["derivative_fills"][2], known())
    assert fill.execution_type == "synthetic" and fill.order_hash == ZERO


@pytest.mark.parametrize("change", [
    {"tradeId": "not-an-id"},
    {"marketId": "0x" + "ab" * 32},
    {"executionSide": "both"},
    {"positionDelta": {"tradeDirection": "buy", "executionPrice": "0", "executionQuantity": "1"}},
])
def test_a_fill_that_does_not_read_is_refused(change):
    row = dict(FIXTURE["derivative_fills"][0], **change)
    with pytest.raises(SourceError):
        sources.parse_fill("derivative", row, known())


async def test_a_page_is_refused_whole_when_a_row_is_another_accounts():
    rows = FIXTURE["derivative_fills"][:2]  # two different owners
    owner = rows[0]["subaccountId"][:42]
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json={"trades": rows})

    with pytest.raises(SourceError):
        await sources.wallet_fills(http(handler), "derivative", owner, 0, 2**62, known())
    assert seen["accountAddress"] == sources.inj_of(owner) and seen["limit"] == "1000"
    only_mine = http(lambda request: httpx.Response(200, json={"trades": rows[:1]}))
    fills, count = await sources.wallet_fills(only_mine, "derivative", owner, 0, 2**62, known())
    assert count == 1 and fills[0].owner == owner


async def test_an_empty_answer_is_no_rows():
    fills, count = await sources.wallet_fills(http(lambda r: httpx.Response(200, json={"paging": {}})), "spot", "0x" + "1" * 40, 0, 1, known())
    assert fills == [] and count == 0


async def test_account_value_counts_dollar_coins_and_open_positions():
    usdc = FIXTURE["derivative_market"]["quoteDenom"]
    evm = "0x" + "2" * 40
    address = sources.inj_of(evm)

    def handler(request):
        if "portfolio" in request.url.path:
            return httpx.Response(200, json={"portfolio": {"accountAddress": address,
                "bankBalances": [{"denom": usdc, "amount": "10000000"}, {"denom": "inj", "amount": "5" + "0" * 18}],
                "subaccounts": [{"subaccountId": evm + "0" * 23 + "1", "denom": usdc, "deposit": {"totalBalance": "90000000"}}]}})
        return httpx.Response(200, json={"positions": [{"ticker": "BTC/USDC PERP", "subaccountId": evm + "0" * 23 + "2", "direction": "short",
            "quantity": "0.002", "entryPrice": "50000000000", "markPrice": "49000000000", "margin": "50000000"}]})

    value, detail = await sources.account_value(http(handler), evm, sources.dollar_denoms(known()))
    # 10 in the wallet + 90 deposited + 50 margin + a short from 50,000 to 49,000 on 0.002 BTC (+2); the INJ is not valued
    assert value == Decimal("152") and detail["positions"][0]["unrealized"] == "2.000"
    assert detail["subaccounts"] == [evm + "0" * 23 + "1", evm + "0" * 23 + "2"]


async def test_funding_is_asked_per_subaccount_and_another_subaccounts_row_refuses_the_page():
    mine, theirs = "0x" + "3" * 40 + "0" * 24, "0x" + "4" * 40 + "0" * 24
    market = FIXTURE["derivative_market"]["marketId"]
    asked = {}

    def answer(rows):
        def handler(request):
            asked.update(request.url.params)
            return httpx.Response(200, json={"payments": rows})
        return http(handler)

    good = [{"subaccountId": mine, "marketId": market, "amount": "-250000", "timestamp": 5}]
    payments, count, older = await sources.subaccount_funding(answer(good), mine, 0, 10)
    assert asked["subaccountId"] == mine and "accountAddress" not in asked and payments[0].amount == Decimal("-0.25") and not older
    # It ignores startTime: rows from before the start come back, and are dropped here.
    payments, count, older = await sources.subaccount_funding(answer(good), mine, 6, 10)
    assert payments == [] and count == 1 and older
    # Asked by account address, the indexer answers with everyone's payments; a stray row is refused.
    with pytest.raises(SourceError):
        await sources.subaccount_funding(answer(good + [dict(good[0], subaccountId=theirs)]), mine, 0, 10)


# ---------------------------------------------------------------------- scores
T0 = 1_796_515_200_000  # 2026-12-06 00:00 UTC
HOUR = 3_600_000


def wallet(n: int, registered: int = T0 - HOUR) -> Wallet:
    evm = "0x" + f"{n:040x}"
    return Wallet(sources.inj_of(evm), evm, f"w{n}", None, registered, "test")


def fill(w: Wallet, n: int, at: int, usd: str | None = "100", order: str | None = None, side: str = "taker", pnl: str | None = None,
         fee: str = "0.0001", self_trade: bool | None = None) -> dict:
    return {"kind": "derivative", "trade_id": f"{at}_{n}", "subaccount_id": w.evm + "0" * 24, "address": w.address,
            "order_hash": order or f"0x{n:064x}", "execution_side": side, "notional_usd": None if usd is None else Decimal(usd),
            "fee": Decimal(fee), "quote": "USDC", "notional": Decimal(usd or "1"), "pnl": None if pnl is None else Decimal(pnl),
            "is_liquidation": False, "self_trade": self_trade, "executed_at": at}


def test_the_pieces_of_one_order_are_one_trade_and_a_synthetic_fill_is_its_own():
    w = wallet(1)
    rows = [fill(w, 1, T0, order="0x" + "a" * 64), fill(w, 2, T0 + 5, order="0x" + "a" * 64),
            fill(w, 3, T0 + 9, order=ZERO), fill(w, 4, T0 + 9, order=ZERO)]
    made = score.trades(rows)
    assert len(made) == 3 and made[0].notional_usd == Decimal(200)


def test_cp_goes_in_time_order_until_the_pool_is_used_and_counts_everything_by_default():
    a, b = wallet(1), wallet(2)
    rows = [fill(a, i, T0 + i * 1000, usd="0.5", self_trade=True) for i in range(1, 4)] + [fill(b, 10 + i, T0 + i * 1000 + 1) for i in range(1, 4)]
    made = score.trades(rows)
    registered = {a.address: a.registered_ms, b.address: b.registered_ms}
    cp = score.award_cp(made, [(T0, T0 + 24 * HOUR)], registered, score.Rules(cp_pool=50))
    assert sum(cp.values()) == 50 and len(cp) == 5  # small and self-matched trades earn like any other
    last = max(made, key=lambda t: (t.first_ms, t.key))
    assert last.key not in cp  # the sixth trade came after the pool ran out


def test_the_optional_limits_only_apply_when_set():
    a = wallet(1)
    rows = [fill(a, i, T0 + i * 1000, usd="5") for i in range(1, 6)] + [fill(a, 99, T0 - 10, usd="500")]
    made, registered = score.trades(rows), {a.address: T0}
    spans = [(T0 - HOUR, T0 + HOUR)]
    assert len(score.award_cp(made, spans, registered, score.Rules())) == 6
    assert len(score.award_cp(made, spans, registered, score.Rules(daily_cap=2))) == 3  # one the day before, two on the 6th
    assert len(score.award_cp(made, spans, registered, score.Rules(min_trade_usd=Decimal(10)))) == 1
    assert len(score.award_cp(made, spans, registered, score.Rules(since_registration=True))) == 5


def test_trades_outside_every_window_earn_nothing():
    a = wallet(1)
    made = score.trades([fill(a, 1, T0 - 1), fill(a, 2, T0 + 2 * HOUR)])
    assert score.award_cp(made, [(T0, T0 + HOUR)], {a.address: 0}, score.Rules()) == {}


def test_a_window_scores_volume_result_and_return_and_ties_share_a_place():
    a, b, c = wallet(1), wallet(2), wallet(3)
    spans = [(T0, T0 + 24 * HOUR)]
    rows = [
        fill(a, 1, T0 + 10, usd="1000", side="maker", pnl="0", fee="0.001"),
        fill(a, 2, T0 + 20, usd="1000", pnl="30", fee="0.001", self_trade=True),
        fill(b, 3, T0 + 30, usd="2000", pnl="-10", fee="0.002"),
        fill(c, 4, T0 + 40, usd="500"),
        fill(c, 5, T0 + 50, usd=None),  # quoted in INJ: a trade, not volume
        fill(c, 6, T0 - 50, usd="9999"),  # before the window
    ]
    funding = [{"address": a.address, "amount": Decimal("-0.5"), "paid_at": T0 + HOUR}]
    values = [{"address": a.address, "value_usd": Decimal(100), "seen_at": T0 + 60_000},
              {"address": b.address, "value_usd": Decimal(200), "seen_at": T0 + 60_000},
              {"address": a.address, "value_usd": Decimal(129), "seen_at": T0 + 23 * HOUR}]
    cp = score.award_cp(score.trades(rows), spans, {w.address: w.registered_ms for w in (a, b, c)}, score.Rules())
    out = {r.address: r for r in score.score([a, b, c], spans, rows, funding, values, cp, score.Rules())}
    ra, rb, rc = out[a.address], out[b.address], out[c.address]
    assert (ra.volume_usd, rb.volume_usd, rc.volume_usd) == (Decimal(2000), Decimal(2000), Decimal(500))
    assert ra.rank_volume == rb.rank_volume == 1 and rc.rank_volume == 3
    assert ra.maker_usd == Decimal(1000) and ra.self_trade_usd == Decimal(1000)
    assert ra.result_usd == Decimal("30") - Decimal("0.002") - Decimal("0.5") and ra.return_pct == Decimal("29.4980")
    assert rb.return_pct == Decimal("-5.0010") and ra.rank_return == 1 and rb.rank_return == 2
    assert rc.trades == 2 and rc.unpriced_fills == 1 and rc.return_pct is None and rc.cp == 20
    assert ra.cp == 20 and rb.cp == 10 and ra.end_value_usd == Decimal(129)


def test_only_perpetual_fills_count_unless_spot_is_asked_for():
    a = wallet(1)
    spot = dict(fill(a, 2, T0 + 20, usd="300"), kind="spot")
    rows = [fill(a, 1, T0 + 10, usd="100"), spot]
    spans, registered = [(T0, T0 + HOUR)], {a.address: a.registered_ms}
    futures = score.Rules()
    cp = score.award_cp(score.trades(score.counted(rows, futures)), spans, registered, futures)
    (row,) = score.score([a], spans, rows, [], [], cp, futures)
    assert (row.trades, row.cp, row.volume_usd) == (1, 10, Decimal(100))
    both = score.Rules(kinds=("derivative", "spot"))
    cp = score.award_cp(score.trades(score.counted(rows, both)), spans, registered, both)
    (row,) = score.score([a], spans, rows, [], [], cp, both)
    assert (row.trades, row.cp, row.volume_usd) == (2, 20, Decimal(400))


def test_windows_are_chosen_by_name_or_all():
    from halo_trade.cup.store import Window

    windows = [Window("r1", 1, 2), Window("r2", 3, 4)]
    assert score.spans_of(["r2"], windows) == [(3, 4)] and score.spans_of(["all"], windows) == [(1, 2), (3, 4)]
    with pytest.raises(ValueError):
        score.spans_of(["r3"], windows)
