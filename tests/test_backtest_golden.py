"""The engine gives what it gave before L1, case for case (R aside), and the research options leave a
plain replay alone."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from halo_trade import backtest
from tests import backtest_cases as bc

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "backtest_golden.json").read_text())
CASES = {name: (preset, tuning, history, costs) for name, preset, tuning, history, costs in bc.cases()}


def test_every_case_is_still_there():
    assert sorted(CASES) == sorted(GOLDEN)


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_a_replay_gives_what_it_gave_before(name):
    preset, tuning, history, costs = CASES[name]
    result = bc.replay(preset, tuning, history, costs)
    assert bc.digest(result) == GOLDEN[name]["digest"], (name, result["summary"], GOLDEN[name])


def test_one_prepared_market_serves_every_replay_on_its_history():
    """A sweep: the features and frames worked out once, the answers the same as fresh ones."""
    names = [name for name in sorted(GOLDEN) if name.startswith("trending/") and name.endswith("/minutes+book")]
    _, _, history, _ = CASES[names[0]]
    market = backtest.prepare(history)
    for name in names:
        preset, tuning, case_history, costs = CASES[name]
        assert case_history is history
        assert bc.digest(bc.replay(preset, tuning, history, costs, market=market)) == GOLDEN[name]["digest"]
    other = CASES[next(name for name in GOLDEN if name.startswith("choppy/") and name.endswith("/minutes+book"))][2]
    with pytest.raises(ValueError):
        bc.replay("trend", bc._tunings("trend")["default"], other, CASES[names[0]][3], market=market)


def test_the_log_records_every_decision_and_changes_nothing():
    preset, tuning, history, costs = CASES["trending/trend/default/minutes+book"]
    logged = bc.replay(preset, tuning, history, costs, log=True)
    assert bc.digest(logged) == GOLDEN["trending/trend/default/minutes+book"]["digest"]
    decisions = logged["decisions"]
    assert len(decisions) == logged["summary"]["decisions"]
    actions = [row["action"] for row in decisions]
    assert actions.count("entered") == logged["summary"]["trades"]
    assert actions.count("exit_rule") == logged["summary"]["by_reason"]["exit_rule"]
    assert actions.count("COOLDOWN") == logged["blocked"].get("COOLDOWN", 0)
    first = decisions[0]
    assert set(first) >= {"t", "position", "ready", "side", "checks", "features", "frame_4h", "funding_bps", "fomc_in_hours", "action"}
    assert "decisions" not in bc.replay(preset, tuning, history, costs)
