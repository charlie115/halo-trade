"""The lab's checks, from made-up results: each says what its rule says."""
from __future__ import annotations

import copy
import random

from halo_trade.lab import compute as c

HOUR = 3_600_000
DAY = 86_400_000


def test_grids_expand_in_order_and_neighbours_are_one_step_on_one_setting():
    grid = {"stop_atr": [1.5, 2.0, 3.0], "interval_s": [900, 3600]}
    points = c.expand(grid)
    assert len(points) == 6 and points[:3] == [{"stop_atr": 1.5, "interval_s": 900}, {"stop_atr": 1.5, "interval_s": 3600}, {"stop_atr": 2.0, "interval_s": 900}]
    assert c.neighbours(grid, {"stop_atr": 2.0, "interval_s": 900}) == [
        {"stop_atr": 1.5, "interval_s": 900}, {"stop_atr": 3.0, "interval_s": 900}, {"stop_atr": 2.0, "interval_s": 3600}]
    assert c.neighbours(grid, {"stop_atr": 2.5, "interval_s": 900}) == [{"stop_atr": 2.5, "interval_s": 3600}]  # off the list: no step on it


def test_nested_settings_are_reached_by_dotted_paths():
    tuning = {"checks": {"fomc": {"on": True, "hours": 6.0}}}
    c.set_path(tuning, "checks.fomc.on", False)
    assert c.get_path(tuning, "checks.fomc.on") is False and tuning["checks"]["fomc"]["hours"] == 6.0


def test_walk_forward_chooses_on_the_months_before_and_never_sees_the_month_it_tests():
    matrix = [[5, -1], [5, -1], [5, -1], [-3, 4], [-3, 4], [-3, 4]]
    walk = c.walk_forward(matrix, 2)
    assert walk["chosen"] == [0, 0, 1, 1] and walk["results"] == [5, -3, 4, 4]
    assert walk["total"] == 10 and walk["positive_share"] == 0.75 and walk["tested_months"] == 4
    peeked = copy.deepcopy(matrix)
    peeked[3][1] = 100  # what month 3 would have paid the other candidate cannot change who was chosen for it
    assert c.walk_forward(peeked, 2)["chosen"][1] == 0
    assert c.walk_forward([[1, 1]] * 3, 2)["chosen"] == [0]  # a tie goes to the earlier one
    assert c.walk_forward(matrix, 6)["tested_months"] == 0


def test_overfitting_is_likely_for_noise_and_unlikely_for_a_real_edge():
    rnd = random.Random(3)
    noise = [[rnd.gauss(0, 1) for _ in range(20)] for _ in range(48)]
    found = c.overfit_probability(noise)
    assert found is not None and 0.25 < found["probability"] < 0.85 and found["blocks"] == 16 and found["splits"] == 12_870
    edge = [[rnd.gauss(0, 1) + (1.5 if column == 7 else 0) for column in range(20)] for _ in range(48)]
    assert c.overfit_probability(edge)["probability"] < 0.05
    assert c.overfit_probability(noise[:11]) is None  # under a year of months: not judged
    assert c.overfit_probability([[1.0] for _ in range(48)]) is None  # one setting: nothing was chosen


def test_luck_redraws_the_trades_and_counts_the_losing_orders():
    assert c.luck([]) is None
    sure = c.luck([1.0] * 10, paths=200)
    assert sure["losing_share"] == 0 and sure["final_pct"]["0.5"] == 10.0 and sure["max_drawdown_pct"]["0.95"] == 0.0
    doubtful = c.luck([-3.0, 2.0] * 20, paths=2000)
    quantiles = [doubtful["final_pct"][q] for q in ("0.05", "0.25", "0.5", "0.75", "0.95")]
    assert quantiles == sorted(quantiles) and 0.5 < doubtful["losing_share"] < 1
    assert c.luck([-3.0, 2.0] * 20, paths=2000) == doubtful  # the same seed, the same answer


def test_regimes_split_trades_by_bitcoins_thirty_days_before_entry():
    closes = {t: 100.0 * (1 + 0.004 * (t // HOUR)) for t in range(0, 70 * DAY, HOUR)}  # rising ~10% a month, then some
    trades = [
        {"opened_ms": 65 * DAY, "pnl_usd": "1.5"},  # 30 days before: up a good deal
        {"opened_ms": 10 * DAY, "pnl_usd": "-1"},  # the history does not reach back 30 days
    ]
    rows = c.regimes(trades, closes)
    assert rows["up"] == {"trades": 1, "pnl_usd": 1.5, "wins": 1} and rows["unknown"]["trades"] == 1
    flat = {t: 100.0 for t in range(0, 70 * DAY, HOUR)}
    assert set(c.regimes(trades[:1], flat)) == {"sideways"}


def test_luck_is_what_the_plain_loop_gave():
    def plain(pnls, start=100.0, paths=300, seed=7):  # the check as first written: one addition at a time
        rnd = random.Random(seed)
        finals, drawdowns = [], []
        for _ in range(paths):
            equity = peak = start
            worst = 0.0
            for pnl in rnd.choices(pnls, k=len(pnls)):
                equity += pnl
                peak = max(peak, equity)
                worst = max(worst, peak - equity)
            finals.append((equity - start) / start * 100)
            drawdowns.append(worst / start * 100)
        return sorted(finals), sorted(drawdowns)

    rnd = random.Random(11)
    pnls = [rnd.gauss(-0.1, 1.3) for _ in range(400)]
    finals, drawdowns = plain(pnls)
    row = c.luck(pnls, paths=300)
    at = lambda values, q: round(values[int(q * (len(values) - 1))], 2)
    assert row["final_pct"] == {str(q): at(finals, q) for q in (0.05, 0.25, 0.5, 0.75, 0.95)}
    assert row["max_drawdown_pct"] == {str(q): at(drawdowns, q) for q in (0.05, 0.5, 0.95)}
    assert row["losing_share"] == round(sum(1 for x in finals if x < 0) / 300, 4)


def passing(**changes):
    inputs = dict(
        walk={"tested_months": 10, "total": 12.0, "positive_share": 0.6}, base_total=20.0, neighbour_totals=[5.0, 8.0], timing_totals=[20.0, 15.0, 9.0],
        cost_totals={"1": 20.0, "1.5": 12.0, "2": 4.0}, regime_rows={"up": {"trades": 9, "pnl_usd": 3.0}, "down": {"trades": 7, "pnl_usd": 1.0}, "sideways": {"trades": 2, "pnl_usd": -5.0}},
        luck_row={"losing_share": 0.1}, trades=150, years=2.0, stopped_periods=0, overfit={"probability": 0.05}, random_totals=[-5.0, 0.0, 5.0, 10.0], hold_total=50.0,
    )
    inputs.update(changes)
    return {gate["id"]: gate for gate in c.gates(**inputs)}


def test_every_gate_passes_by_its_rule_and_fails_on_its_own():
    rows = passing()
    assert list(rows) == list(c.GATE_RULES) and all(row["state"] == "pass" for row in rows.values())
    assert c.verdict(list(rows.values())) == {"robust": True, "passed": 9, "failed": 0, "not_judged": 0}
    for gate, change in {
        "out_of_sample": {"walk": {"tested_months": 10, "total": 12.0, "positive_share": 0.4}},
        "neighbours": {"neighbour_totals": [5.0, -0.1]},
        "timing": {"timing_totals": [20.0, 15.0, -1.0]},
        "costs": {"cost_totals": {"1": 20.0, "1.5": 3.0, "2": -0.5}},
        "regimes": {"regime_rows": {"up": {"trades": 9, "pnl_usd": 3.0}, "down": {"trades": 5, "pnl_usd": -0.1}}},
        "luck": {"luck_row": {"losing_share": 0.2}},
        "sample": {"stopped_periods": 1},
        "overfit": {"overfit": {"probability": 0.1}},
        "baseline": {"random_totals": [-5.0, 0.0, 25.0, 30.0]},
    }.items():
        changed = passing(**change)
        assert changed[gate]["state"] == "fail", gate
        assert all(row["state"] == "pass" for name, row in changed.items() if name != gate), gate
    assert passing(trades=99)["sample"]["state"] == "fail" and passing(trades=100, years=6.0)["sample"]["state"] == "fail"
    unjudged = passing(walk=None, timing_totals=[], overfit=None, random_totals=[], neighbour_totals=[])
    assert {name for name, row in unjudged.items() if row["state"] == "na"} == {"out_of_sample", "timing", "overfit", "baseline", "neighbours"}
    assert c.verdict(list(unjudged.values()))["robust"] is False  # what was not judged did not pass


def test_holding_bitcoin_is_measured_period_by_period():
    opens = {0: 100.0, 10 * HOUR: 110.0}
    closes = {9 * HOUR: 110.0, 19 * HOUR: 99.0}
    assert c.hold_by_period([(0, 10 * HOUR), (10 * HOUR, 20 * HOUR)], opens, closes) == [10.0, -10.0]
