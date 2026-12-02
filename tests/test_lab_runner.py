"""Studies on a made-up history: what a spec may ask, what a study gives back, and that processes,
reuse and the order answers come back in change nothing."""
from __future__ import annotations

import calendar
from typing import Any

import pytest

from halo_trade import backtest, strategies
from halo_trade.lab import compute, runner
from tests import backtest_cases as bc

START = calendar.timegm((2026, 9, 1, 0, 0, 0)) * 1000
DAYS = 62  # September, October and two days of November: three monthly periods
END = START + DAYS * bc.DAY
NOW = END + bc.DAY
HISTORY = bc.walk_history(11, vol=0.00025, swing=0.00003, days=DAYS, start_ms=START)
HISTORY = backtest.History(HISTORY.hourly, HISTORY.quarters, HISTORY.funding, HISTORY.fomc, minutes=HISTORY.minutes, book=HISTORY.book,
                           source=HISTORY.source, digest=backtest.content_digest(HISTORY))
GRID = {"stop_atr": [1.5, 2.0], "take_profit_atr": [3.0, 4.0]}


def spec(**changes: Any) -> runner.Spec:
    raw = {"kind": "robustness", "preset": "trend", "start_ms": START, "end_ms": END, "grid": GRID, "seeds": 3, "train_months": 1, "paths": 300}
    raw.update(changes)
    return runner.parse_spec(raw, bc.SETTINGS, NOW)


class Recorder:
    """A sink that keeps what a study saves and knows it the next time, as the database does."""

    def __init__(self) -> None:
        self.saved: dict[str, dict[str, Any]] = {}
        self.roles: list[str] = []
        self.reused: list[bool] = []
        self.reports: list[tuple[int, int, str]] = []

    def known(self, keys):
        return {key: {k: self.saved[key][k] for k in ("summary", "segments", "curve")} for key in keys if key in self.saved}

    def save(self, key, task, answer):
        self.saved[key] = answer
        self.roles.append(task.role)
        self.reused.append(bool(answer.get("reused")))

    def progress(self, done, total, phase):
        self.reports.append((done, total, phase))

    def pause(self):
        pass

    def resume(self):
        pass


def without_times(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: without_times(v) for k, v in value.items() if k != "seconds"}
    if isinstance(value, list):
        return [without_times(v) for v in value]
    return value


@pytest.mark.parametrize(
    "change, message",
    [
        ({"kind": "guess"}, "kind"),
        ({"preset": "moon"}, "preset"),
        ({"wallet": "0xabc"}, "unknown keys"),
        ({"grid": {"stop_atr": [2.5]}}, "grid point"),
        ({"grid": {"leverage": [2]}}, "not one of this preset's settings"),
        ({"grid": {"stop_atr": []}}, "1 to 12"),
        ({"restart": "week"}, "restart"),
        ({"train_months": 0}, "train_months"),
        ({"market": "moon"}, "market"),
        ({"seeds": 500}, "seeds"),
        ({"equity": "5"}, "equity"),
        ({"start_ms": END - 1000}, "under a day"),
        ({"tuning": {"stop_atr": 9}}, "tuning"),
        ({"trail_r": 2.5}, "trail_r"),
    ],
)
def test_a_spec_off_the_menus_is_refused_with_what_to_change(change, message):
    with pytest.raises(runner.SpecError, match=message):
        spec(**change)


def test_a_spec_fills_in_what_it_leaves_out():
    full = runner.parse_spec({"kind": "robustness", "preset": "trend", "days": 30}, bc.SETTINGS, NOW)
    assert full.restart == "month" and full.market == "testnet" and full.costs == "measured" and full.train_months == 6
    assert set(full.grid) == {"stop_atr", "take_profit_atr", "interval_s"} and len(compute.expand(full.grid)) == 36
    assert full.end_ms == NOW - NOW % backtest.HOUR_MS and full.end_ms - full.start_ms == 30 * bc.DAY
    replay = runner.parse_spec({"kind": "replay", "preset": "steady", "from": "2019-01-01", "to": "2019-12-31"}, bc.SETTINGS, NOW)
    assert replay.restart is None and replay.grid == {} and replay.start_ms == runner.FIRST_DAY_MS  # the history starts 2019-09-20
    assert runner.parse_spec(replay.as_json(), bc.SETTINGS, NOW + 10 * bc.DAY) == replay  # a stored spec reads back the same, later too


def test_a_robustness_study_runs_every_check():
    recorder = Recorder()
    result = runner.run_study(spec(), HISTORY, settings=bc.SETTINGS, workers=1, sink=recorder)
    assert len(result["candidates"]) == 4 and len(result["periods"]) == 3 and len(result["matrix"]) == 3
    assert [gate["id"] for gate in result["gates"]] == list(compute.GATE_RULES)
    assert result["gates"][7]["state"] == "na"  # three months cannot say whether a choice was luck
    assert len(result["timing"]["totals"]) == 15 and set(result["costs"]) == {"1", "1.5", "2"} and len(result["random"]["totals"]) == 3
    assert result["base"]["trades"] == result["base"]["summary"]["trades"] > 0
    # The settings under test (stop 2, take-profit 3) are a grid point: run once, as the base.
    assert recorder.roles.count("candidate") == 3 and recorder.roles.count("base") == 1 and recorder.roles.count("offset") == 14 and recorder.roles.count("random") == 3
    assert recorder.reports[-1][0] == recorder.reports[-1][1] == 3 + 1 + 14 + 2 + 3
    # What the lab's form says a study will take is what it takes.
    assert runner.planned_runs(spec(), bc.SETTINGS) == {"candidate": 3, "base": 1, "offset": 14, "costs": 2, "random": 3}
    assert runner.planned_runs(spec(kind="sweep"), bc.SETTINGS) == {"candidate": 4}
    assert runner.planned_runs(spec(), bc.SETTINGS, minutes=False)["offset"] == 0
    off_grid = runner.planned_runs(spec(grid={"stop_atr": [1.5], "take_profit_atr": [4.0]}), bc.SETTINGS)
    assert off_grid["candidate"] == 1 and off_grid["base"] == 1  # the settings under test are no grid point: one run more
    assert result["candidates"][1]["params"] == {"stop_atr": 1.5, "take_profit_atr": 4.0}
    assert next(c for c in result["candidates"] if c["params"] == {"stop_atr": 2.0, "take_profit_atr": 3.0})["total"] == float(result["base"]["summary"]["net_usd"])
    base = next(a for a in recorder.saved.values() if a.get("trades") and len(a["trades"]) == result["base"]["trades"])
    assert sum(float(t["pnl_usd"]) for t in base["trades"]) == pytest.approx(float(result["base"]["summary"]["net_usd"]), abs=0.05)
    assert result["data_version"] == backtest.data_version(HISTORY, backtest.Costs.measured(runner.MARKETS["testnet"].taker_fee, HISTORY.book))


def test_more_processes_and_reused_runs_give_the_same_answer(monkeypatch):
    one = runner.run_study(spec(), HISTORY, settings=bc.SETTINGS, workers=1)
    monkeypatch.setattr(runner, "WARM_MIN_HOURS", 0)  # the features too are worked out across the processes
    recorder = Recorder()
    many = runner.run_study(spec(), HISTORY, settings=bc.SETTINGS, workers=3, sink=recorder)
    assert without_times(many) == without_times(one)
    recorder.reused.clear()
    again = runner.run_study(spec(), HISTORY, settings=bc.SETTINGS, workers=3, sink=recorder)
    assert without_times(again) == without_times(one)
    # Everything but the run under test, whose trades are kept: it runs again even though the grid
    # point with the same settings was reused.
    assert recorder.reused.count(True) == 3 + 14 + 2 + 3 and recorder.reused.count(False) == 1


def test_a_sweep_and_a_replay():
    sweep = runner.run_study(spec(kind="sweep"), HISTORY, settings=bc.SETTINGS, workers=2)
    assert "gates" not in sweep and len(sweep["candidates"]) == 4 and sweep["walk_forward"]["tested_months"] == 2
    recorder = Recorder()
    replay = runner.run_study(spec(kind="replay", grid=None), HISTORY, settings=bc.SETTINGS, workers=1, sink=recorder)
    (answer,) = recorder.saved.values()
    assert replay["kind"] == "replay" and len(answer["decisions"]) == answer["summary"]["decisions"] and answer["trades"]


def test_random_entries_come_only_when_flat_and_repeat_by_seed():
    rules = runner.random_rules(5, 0.5, 1.0)
    flat, holding = type("S", (), {"position": None})(), type("S", (), {"position": object()})()
    tuning = {"stop_atr": 2.0, "take_profit_atr": 3.0}
    first = [rules("trend", flat, None, None, tuning) for _ in range(40)]
    again = runner.random_rules(5, 0.5, 1.0)
    assert [s.ready for s in first] == [again("trend", flat, None, None, tuning).ready for _ in range(40)]
    assert 5 < sum(s.ready for s in first) < 35 and all(s.side == "long" and s.stop_atr == 2.0 for s in first if s.ready)
    assert isinstance(first[0], strategies.Setup) and not rules("trend", holding, None, None, tuning).ready


def test_features_worked_out_apart_are_the_ones_worked_out_together():
    costs = backtest.Costs.measured(runner.MARKETS["testnet"].taker_fee, HISTORY.book)
    hours = range(START, END, backtest.HOUR_MS)
    together = backtest.prepare(HISTORY)
    together.warm(hours, costs)
    apart = backtest.prepare(HISTORY)
    runner.STATE.update(market=apart, costs=costs)
    for span in ((START, START + 20 * bc.DAY), (START + 20 * bc.DAY, END)):
        part = backtest.prepare(HISTORY)
        runner.STATE.update(market=part)
        apart.absorb(*runner._warm_part(span))
    assert apart.known(hours, costs) == together.known(hours, costs)


def test_with_no_restart_a_study_takes_its_months_from_the_trades_that_closed_in_them_and_may_trail():
    plain = runner.run_study(spec(kind="sweep", restart=None), HISTORY, settings=bc.SETTINGS, workers=1)
    assert len(plain["periods"]) == 3 and len(plain["matrix"]) == 3 and all(c["periods"] == 3 for c in plain["candidates"])
    assert all(sum(row[i] for row in plain["matrix"]) == pytest.approx(c["total"], abs=0.05) for i, c in enumerate(plain["candidates"]))
    trailed = spec(kind="replay", grid=None, trail_r=1.5)
    assert trailed.trail_r == 1.5 and runner.parse_spec(trailed.as_json(), bc.SETTINGS, NOW) == trailed
    recorder = Recorder()
    runner.run_study(trailed, HISTORY, settings=bc.SETTINGS, workers=1, sink=recorder)
    (answer,) = recorder.saved.values()
    assert answer["trades"] and all("last_stop" in t for t in answer["trades"])
    task = runner.Task("replay", "replay", trailed.tuning)
    assert runner.run_key("e", "d", trailed, task, bc.SETTINGS) != runner.run_key("e", "d", spec(kind="replay", grid=None), task, bc.SETTINGS)


# ---------------------------------------------------------------------- research rules and Ether
RULE_GRID = {"rule.entry_days": [10, 15], "rule.exit_days": [5]}


def rule_spec(**changes: Any) -> runner.Spec:
    raw = {"kind": "robustness", "rule": {"name": "breakout", "entry_days": 10, "exit_days": 5}, "start_ms": START, "end_ms": END, "grid": RULE_GRID,
           "seeds": 3, "train_months": 1, "paths": 300}
    raw.update(changes)
    return runner.parse_spec(raw, bc.SETTINGS, NOW)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"symbol": "DOGE"}, "symbol"),
        ({"rule": {"name": "moon"}}, "rule is null"),
        ({"rule": {"name": "breakout", "entry_days": 7}}, "entry_days is one of"),
        ({"rule": {"name": "breakout", "leverage": 3}}, "unknown keys"),
        ({"preset": "steady"}, "trend preset"),
        ({"grid": {"stop_atr": [2.0, 3.0]}}, "does nothing under a rule"),
        ({"grid": {"rule.entry_days": [10, 7]}}, "takes values from"),
    ],
)
def test_a_rule_spec_off_its_menus_is_refused(change, message):
    with pytest.raises(runner.SpecError, match=message):
        rule_spec(**change)


def test_a_rule_spec_fills_in_the_rule_the_four_hours_no_restart_and_its_own_grid():
    full = runner.parse_spec({"kind": "robustness", "rule": {"name": "breakout"}, "symbol": "ETH", "from": "2019-01-01"}, bc.SETTINGS, NOW)
    assert full.preset == "trend" and full.rule == {"name": "breakout", "entry_days": 20, "exit_days": 10, "direction": "long", "stop_atr": 3.0}
    assert full.tuning["interval_s"] == 4 * 3600 and full.restart is None and full.grid == runner.RULE_GRID and full.name == "breakout ETH robustness"
    assert full.info.ticker == "ETH/USDC PERP" and full.start_ms == runner.first_day_ms("ETH", full.rule) > runner.FIRST_DATA_MS["ETH"] + 30 * bc.DAY
    assert runner.parse_spec(full.as_json(), bc.SETTINGS, NOW) == full
    with pytest.raises(runner.SpecError, match="rule settings"):
        spec(grid={"rule.entry_days": [10]})


def test_a_rule_study_runs_the_rule_and_its_random_entries_hold_as_long_as_its_trades():
    s = rule_spec()
    recorder = Recorder()
    result = runner.run_study(s, HISTORY, settings=bc.SETTINGS, workers=1, sink=recorder)
    assert len(result["gates"]) == 9 and result["base"]["params"] == {"rule.entry_days": 10, "rule.exit_days": 5}
    assert result["base"]["trades"] > 0 and len(result["random"]["totals"]) == 3
    # The base is the rule run straight through the engine, with the same costs.
    costs = backtest.Costs.measured(s.info.taker_fee, HISTORY.book)
    direct = backtest.run("trend", s.tuning, HISTORY, start_ms=START, end_ms=END, equity=s.equity, info=s.info, risk=runner.tunings.risk_of(s.tuning, bc.SETTINGS.risk),
                          costs=costs, rules=runner.trend.breakout(runner.trend.Daily(HISTORY.hourly), 10, 5), max_trades=None)
    assert result["base"]["summary"]["net_usd"] == direct["summary"]["net_usd"]
    assert all(t["side"] == "long" and t["take_price"] is None for t in direct["trades"])
    plain = spec()
    task = runner.Task("base", "as given", s.tuning, rule=s.rule)
    assert runner.run_key("e", "d", s, task, bc.SETTINGS) != runner.run_key("e", "d", s, runner.Task("base", "as given", s.tuning), bc.SETTINGS) != runner.run_key("e", "d", plain, task, bc.SETTINGS)


def test_random_entries_under_a_rule_take_its_stop_and_leave_after_a_drawn_hold():
    rules = runner.random_rules(3, 1.0, 1.0, holds=(5 * bc.DAY,), stop_atr=2.5)
    flat = type("S", (), {"position": None})()
    entry = rules("trend", flat, {"now_ms": START}, None, {})
    assert entry.ready and entry.side == "long" and entry.stop_atr == 2.5 and entry.take_profit_atr is None
    holding = type("S", (), {"position": type("P", (), {"side": "long"})()})()
    assert rules("trend", holding, {"now_ms": START + 4 * bc.HOUR}, None, {}).exit_signal is False  # held from the decision that asked
    assert rules("trend", holding, {"now_ms": START + 5 * bc.DAY - bc.HOUR}, None, {}).exit_signal is False
    assert rules("trend", holding, {"now_ms": START + 5 * bc.DAY}, None, {}).exit_signal is True
    assert rules("trend", flat, {"now_ms": START + 6 * bc.DAY}, None, {}).ready  # flat again: the next hold starts afresh


def test_an_ether_study_is_keyed_apart_from_bitcoin():
    btc, eth = spec(kind="replay", grid=None), spec(kind="replay", grid=None, symbol="ETH")
    task = runner.Task("replay", "replay", btc.tuning)
    assert runner.run_key("e", "d", btc, task, bc.SETTINGS) != runner.run_key("e", "d", eth, task, bc.SETTINGS)
    assert eth.info.price_tick == runner.MARKET_INFO[("testnet", "ETH")].price_tick and btc.info is runner.MARKETS["testnet"]


def test_a_rule_reads_hours_back_to_its_longest_look_back_but_not_before_the_first_full_day():
    late = rule_spec(start_ms=START, end_ms=END, grid={"rule.entry_days": [10, 55]})
    assert runner.history_warmup(late) == START - (55 + runner.trend.ATR_DAYS + 3) * bc.DAY
    for symbol in runner.SYMBOLS:
        early = runner.parse_spec({"kind": "robustness", "rule": {"name": "breakout"}, "symbol": symbol, "from": "2019-01-01", "to": "2021-01-01"}, bc.SETTINGS, NOW)
        assert runner.history_warmup(early) == runner.FIRST_DATA_MS[symbol] + bc.DAY  # the day after the first, part-day on record
        assert early.start_ms - runner.history_warmup(early) >= (20 + runner.trend.ATR_DAYS) * bc.DAY
    assert runner.history_warmup(spec()) == backtest.warmup_start(START)
