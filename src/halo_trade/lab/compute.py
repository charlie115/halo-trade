"""The robustness checks, worked out from what replays gave. No database and no engine here: each
function takes results and says what they mean, and `gates` says pass or fail by rules written
down in GATE_RULES.

Results are in USDC per period on the study's starting size (100 by default), so 3.0 is +3%. A
study's runs restart every month (`backtest.run(restart="month")`), which makes each month an
independent test of the rules from the same start: the months are what walk-forward chooses on and
what the overfitting estimate splits.
"""
from __future__ import annotations

import itertools
import math
import operator
import random
import statistics
from typing import Any, Optional, Sequence

UP_DOWN_PCT = 10.0  # a 30-day Bitcoin move beyond this is an up or a down market; inside it, sideways
REGIME_LOOKBACK_MS = 30 * 86_400_000
MIN_TRADES_PER_REGIME = 5
MIN_TRADES = 100
MIN_TRADES_PER_YEAR = 20
MAX_LOSING_PATHS = 0.20
MAX_OVERFIT = 0.10
MIN_MONTHS_FOR_OVERFIT = 12  # fewer, and the split-half estimate has too few splits to mean anything
RANDOM_PERCENTILE = 0.75
YEAR_MS = 365.25 * 86_400_000

GATE_RULES = {
    "out_of_sample": "Settings chosen on the months before, tested on the next month only: the tested months add up above zero, and at least half of them are above zero.",
    "neighbours": "The settings and each one a step away on one setting end above zero.",
    "timing": "Decisions 0 to 14 minutes later: the middle result and the worst both above zero.",
    "costs": "Still above zero with spread and slippage at twice what was measured.",
    "regimes": f"No market (Bitcoin up, down or within {UP_DOWN_PCT:g}% over 30 days) with {MIN_TRADES_PER_REGIME} or more trades loses money in it.",
    "luck": f"The trades in 5,000 random orders: under {MAX_LOSING_PATHS:.0%} of the orders end below the start.",
    "sample": f"{MIN_TRADES} trades or more, {MIN_TRADES_PER_YEAR} or more a year, and no month the drawdown limit stopped.",
    "overfit": f"The chance that the settings that looked best only looked best by luck (probability of backtest overfitting) under {MAX_OVERFIT:.0%}.",
    "baseline": f"Better than {RANDOM_PERCENTILE:.0%} of runs that enter at random with the same exits, sizes and limits.",
}
GATE_NAMES = {
    "out_of_sample": "Out of sample", "neighbours": "Neighbour stability", "timing": "Timing shift", "costs": "Higher costs",
    "regimes": "Market regimes", "luck": "Luck of the order", "sample": "Enough trades", "overfit": "Too many tries", "baseline": "Better than random",
}


# ---------------------------------------------------------------------- settings grids
def get_path(tuning: dict[str, Any], path: str) -> Any:
    value: Any = tuning
    for part in path.split("."):
        value = value[part]
    return value


def set_path(tuning: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        tuning = tuning[part]
    tuning[parts[-1]] = value


def expand(grid: dict[str, Sequence[Any]]) -> list[dict[str, Any]]:
    """Every combination of the grid's values, the first key slowest."""
    keys = list(grid)
    return [dict(zip(keys, values)) for values in itertools.product(*(grid[key] for key in keys))]


def neighbours(grid: dict[str, Sequence[Any]], base: dict[str, Any]) -> list[dict[str, Any]]:
    """The grid points one step from `base` on exactly one of its lists (each list in the order given)."""
    out = []
    for key, values in grid.items():
        values = list(values)
        if base.get(key) not in values:
            continue
        index = values.index(base[key])
        for step in (index - 1, index + 1):
            if 0 <= step < len(values):
                out.append({**base, key: values[step]})
    return out


# ---------------------------------------------------------------------- months
def period_results(segments: Sequence[dict[str, Any]]) -> list[float]:
    return [float(segment["net_usd"]) for segment in segments]


def walk_forward(matrix: Sequence[Sequence[float]], train: int) -> dict[str, Any]:
    """matrix[month][candidate]. For every month after the first `train`, the candidate with the best
    sum over the `train` months just before it is chosen, and only its result in that month counts.
    Nothing from a tested month is seen before it is tested. Ties go to the earlier candidate."""
    tested, chosen = [], []
    for month in range(train, len(matrix)):
        scores = [sum(matrix[m][c] for m in range(month - train, month)) for c in range(len(matrix[month]))]
        best = max(range(len(scores)), key=lambda c: (scores[c], -c))
        chosen.append(best)
        tested.append(matrix[month][best])
    return {
        "train_months": train, "tested_months": len(tested), "results": [round(x, 4) for x in tested], "chosen": chosen,
        "total": round(sum(tested), 4), "positive_share": None if not tested else round(sum(1 for x in tested if x > 0) / len(tested), 4),
        "times_chosen": {str(c): chosen.count(c) for c in sorted(set(chosen))},
    }


def overfit_probability(matrix: Sequence[Sequence[float]], blocks: int = 16) -> Optional[dict[str, Any]]:
    """Probability of backtest overfitting by combinatorially symmetric cross-validation (Bailey,
    Borwein, Lopez de Prado and Zhu, 2015). The months are cut into `blocks` runs of months; for every
    way of taking half of them as the sample, the candidate best on the sample is ranked among all
    candidates on the other half. The share of splits where it lands in the lower half is the
    estimate. With one candidate, or under MIN_MONTHS_FOR_OVERFIT months, there is nothing to
    estimate (None)."""
    months = len(matrix)
    candidates = len(matrix[0]) if months else 0
    if candidates < 2 or months < MIN_MONTHS_FOR_OVERFIT:
        return None
    count = min(blocks, months)
    count -= count % 2
    edges = [round(i * months / count) for i in range(count + 1)]
    sums = [[sum(matrix[m][c] for m in range(edges[b], edges[b + 1])) for c in range(candidates)] for b in range(count)]
    totals = [sum(sums[b][c] for b in range(count)) for c in range(candidates)]
    below, logits, splits = 0, [], 0
    for half in itertools.combinations(range(count), count // 2):
        sample = [sum(sums[b][c] for b in half) for c in range(candidates)]
        best = max(range(candidates), key=lambda c: (sample[c], -c))
        other = [totals[c] - sample[c] for c in range(candidates)]
        rank = 1 + sum(1 for c in range(candidates) if other[c] < other[best])
        share = rank / (candidates + 1)
        logits.append(math.log(share / (1 - share)))
        below += share <= 0.5
        splits += 1
    return {"probability": round(below / splits, 4), "splits": splits, "blocks": count, "candidates": candidates, "median_logit": round(statistics.median(logits), 4)}


# ---------------------------------------------------------------------- one run's trades
def luck(pnls: Sequence[float], *, start: float = 100.0, paths: int = 5000, seed: int = 7) -> Optional[dict[str, Any]]:
    """The trades redrawn in random order (with replacement), `paths` times: how much of a result
    the order of wins and losses made. Drawdowns are the deepest fall from a high, as % of the
    starting size: a study's months each start again, so their sum can go below zero, and a fall
    measured from such a high would mean nothing."""
    if not pnls:
        return None
    rnd = random.Random(seed)
    finals, drawdowns = [], []
    for _ in range(paths):
        # The running sums, highs and falls in C: the same additions in the same order, so the same floats.
        curve = list(itertools.accumulate(rnd.choices(pnls, k=len(pnls)), initial=start))
        worst = max(map(operator.sub, itertools.accumulate(curve, max), curve))
        finals.append((curve[-1] - start) / start * 100)
        drawdowns.append(worst / start * 100)
    finals.sort()
    drawdowns.sort()

    def at(values: list[float], share: float) -> float:
        return round(values[int(share * (len(values) - 1))], 2)

    return {
        "paths": paths, "final_pct": {str(q): at(finals, q) for q in (0.05, 0.25, 0.5, 0.75, 0.95)},
        "max_drawdown_pct": {str(q): at(drawdowns, q) for q in (0.05, 0.5, 0.95)},
        "losing_share": round(sum(1 for x in finals if x < 0) / paths, 4),
    }


def regimes(trades: Sequence[dict[str, Any]], closes: dict[int, float]) -> dict[str, dict[str, Any]]:
    """Trades by Bitcoin's move over the 30 days before each entry: up, down or sideways (or
    unknown when the history does not reach back 30 days). `closes` maps hourly open time to close."""
    out: dict[str, dict[str, Any]] = {}
    for trade in trades:
        hour = trade["opened_ms"] - trade["opened_ms"] % 3_600_000
        now, then = closes.get(hour - 3_600_000), closes.get(hour - REGIME_LOOKBACK_MS)
        if now is None or then is None or then <= 0:
            name = "unknown"
        else:
            move = (now / then - 1) * 100
            name = "up" if move > UP_DOWN_PCT else "down" if move < -UP_DOWN_PCT else "sideways"
        row = out.setdefault(name, {"trades": 0, "pnl_usd": 0.0, "wins": 0})
        row["trades"] += 1
        row["pnl_usd"] = round(row["pnl_usd"] + float(trade["pnl_usd"]), 4)
        row["wins"] += float(trade["pnl_usd"]) > 0
    return out


def hold_by_period(bounds: Sequence[tuple[int, int]], opens: dict[int, float], closes: dict[int, float]) -> list[float]:
    """Holding Bitcoin, period by period, as % of each period's start (hourly opens and closes)."""
    out = []
    for start, end in bounds:
        first = opens.get(start - start % 3_600_000)
        last = closes.get(end - 3_600_000 - (end - 3_600_000) % 3_600_000)
        out.append(round((last / first - 1) * 100, 4) if first and last else 0.0)
    return out


def percentile(values: Sequence[float], share: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(math.ceil(share * len(ordered))) - 1)]


# ---------------------------------------------------------------------- the verdict
def _gate(gate_id: str, passed: Optional[bool], detail: dict[str, Any]) -> dict[str, Any]:
    state = "na" if passed is None else "pass" if passed else "fail"
    return {"id": gate_id, "name": GATE_NAMES[gate_id], "state": state, "rule": GATE_RULES[gate_id], "detail": detail}


def gates(
    *,
    walk: Optional[dict[str, Any]],
    base_total: float,
    neighbour_totals: Sequence[float],
    timing_totals: Sequence[float],
    cost_totals: dict[str, float],
    regime_rows: dict[str, dict[str, Any]],
    luck_row: Optional[dict[str, Any]],
    trades: int,
    years: float,
    stopped_periods: int,
    overfit: Optional[dict[str, Any]],
    random_totals: Sequence[float],
    hold_total: Optional[float],
) -> list[dict[str, Any]]:
    out = []
    if walk is None or not walk["tested_months"]:
        out.append(_gate("out_of_sample", None, {"why": "not enough months to choose on and then test"}))
    else:
        out.append(_gate("out_of_sample", walk["total"] > 0 and walk["positive_share"] >= 0.5, {"total": walk["total"], "positive_share": walk["positive_share"], "tested_months": walk["tested_months"]}))
    out.append(_gate("neighbours", None if not neighbour_totals else base_total > 0 and all(x > 0 for x in neighbour_totals),
                     {"base": round(base_total, 4), "neighbours": [round(x, 4) for x in neighbour_totals]}))
    if timing_totals:
        middle = statistics.median(timing_totals)
        out.append(_gate("timing", middle > 0 and min(timing_totals) > 0, {"median": round(middle, 4), "worst": round(min(timing_totals), 4), "best": round(max(timing_totals), 4), "runs": len(timing_totals)}))
    else:
        out.append(_gate("timing", None, {"why": "needs the 1-minute bars"}))
    doubled = cost_totals.get("2")
    out.append(_gate("costs", None if doubled is None else doubled > 0, {"by_multiple": {k: round(v, 4) for k, v in cost_totals.items()}}))
    counted = {name: row for name, row in regime_rows.items() if name != "unknown" and row["trades"] >= MIN_TRADES_PER_REGIME}
    out.append(_gate("regimes", None if not counted else all(row["pnl_usd"] > 0 for row in counted.values()), {"regimes": regime_rows}))
    out.append(_gate("luck", None if luck_row is None else luck_row["losing_share"] < MAX_LOSING_PATHS, luck_row or {}))
    per_year = trades / years if years > 0 else 0.0
    out.append(_gate("sample", trades >= MIN_TRADES and per_year >= MIN_TRADES_PER_YEAR and stopped_periods == 0,
                     {"trades": trades, "per_year": round(per_year, 1), "stopped_periods": stopped_periods}))
    out.append(_gate("overfit", None if overfit is None else overfit["probability"] < MAX_OVERFIT, overfit or {"why": f"needs two or more settings and {MIN_MONTHS_FOR_OVERFIT} months"}))
    bar = percentile(random_totals, RANDOM_PERCENTILE)
    out.append(_gate("baseline", None if bar is None else base_total > bar,
                     {"base": round(base_total, 4), "random_p75": None if bar is None else round(bar, 4), "random_median": None if not random_totals else round(statistics.median(random_totals), 4),
                      "random_runs": len(random_totals), "hold_bitcoin": None if hold_total is None else round(hold_total, 4)}))
    return out


def verdict(gate_rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    states = [gate["state"] for gate in gate_rows]
    return {"robust": all(state == "pass" for state in states), "passed": states.count("pass"), "failed": states.count("fail"), "not_judged": states.count("na")}
