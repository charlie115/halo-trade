"""Studies: what a spec asks for, the replays it takes, run in parallel, and what they add up to.

A study is one of
  replay      one run with every decision logged, for the replay screen
  sweep       every combination of a settings grid
  robustness  the grid, then the settings under test shifted in time, at higher costs and against
              random entries, and the nine checks in `compute.gates`

A study is of a preset (the rules the live service trades) or of a research rule (`rule`, the daily
breakout in `trend.py`, which live does not trade), on Bitcoin or Ether (`symbol`).

Preset runs restart every month by default (each month from the same size), so a month is an
independent test and the drawdown limit cannot end a seven-year test in its first year. A rule's runs
do not restart (a breakout trade can last months), and their months are the trades closed in each. The history is read
once, its features worked out once in this process, and the replays forked across `workers`
processes that share it.
"""
from __future__ import annotations

import asyncio
import calendar
import dataclasses
import hashlib
import importlib
import json
import logging
import multiprocessing
import random
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence

from .. import backtest, strategies, tuning as tunings
from ..chain.base import MarketInfo
from ..config import Settings
from . import compute, trend

logger = logging.getLogger(__name__)

KINDS = ("replay", "sweep", "robustness")
FIRST_DAY_MS = 1_568_937_600_000  # 2019-09-20 UTC: the first day with a full warm-up of Binance minutes behind it
SYMBOLS = ("BTC", "ETH")
# The first Binance perpetual minute on record for each (BTCUSDT 2019-09-08, ETHUSDT 2019-11-27).
FIRST_DATA_MS = {"BTC": 1_567_900_800_000, "ETH": 1_574_812_800_000}
MAX_CANDIDATES = 400
MAX_GRID_VALUES = 12
OFFSETS = tuple(range(1, 15))
COST_MULTIPLES = ("1.5", "2")
CURVE_POINTS = 1500
# Read from the Injective indexers on 2026-11-11 for BTC/USDC PERP. Testnet is what the live service
# trades and what the public backtest uses; mainnet's taker fee is 0.0001%.
# ETH/USDC PERP read the same way on 2026-11-12: a 0.1 price tick, 0.0001 ETH, the same fees.
MARKET_INFO = {
    ("testnet", "BTC"): MarketInfo("lab:testnet", "BTC/USDC PERP", "usdc", Decimal("1"), Decimal("0.0001"), Decimal("1"), Decimal("0.0005"), Decimal("0"), Decimal("0.019231")),
    ("mainnet", "BTC"): MarketInfo("lab:mainnet", "BTC/USDC PERP", "usdc", Decimal("1"), Decimal("0.00001"), Decimal("1"), Decimal("0.000001"), Decimal("0.000001"), Decimal("0.019231")),
    ("testnet", "ETH"): MarketInfo("lab:testnet:eth", "ETH/USDC PERP", "usdc", Decimal("0.1"), Decimal("0.0001"), Decimal("1"), Decimal("0.0005"), Decimal("0"), Decimal("0.019231")),
    ("mainnet", "ETH"): MarketInfo("lab:mainnet:eth", "ETH/USDC PERP", "usdc", Decimal("0.1"), Decimal("0.0001"), Decimal("1"), Decimal("0.000001"), Decimal("0.000001"), Decimal("0.019231")),
}
MARKETS = {name: MARKET_INFO[(name, "BTC")] for name in ("testnet", "mainnet")}
SPEC_KEYS = {"kind", "name", "preset", "tuning", "grid", "days", "from", "to", "start_ms", "end_ms", "restart", "train_months", "market", "costs", "seeds", "paths", "equity",
             "trail_r", "symbol", "rule", "funding"}
FUNDINGS = ("binance", "injective")  # what an open position pays: Binance's 8-hour rates, or Injective's hourly ones (marketdb/history.py)
# Research rules: what a study of one sets, its menus and the grid a robustness study sweeps by default.
RULES = {"breakout": {"entry_days": 20, "exit_days": 10, "direction": "long", "stop_atr": trend.MENU_STOP_ATR}}
RULE_MENUS = {"entry_days": [10, 15, 20, 30, 40, 55], "exit_days": [5, 10, 15, 20], "direction": ["long", "both"], "stop_atr": [2.0, 2.5, 3.0]}
RULE_GRID = {"rule.entry_days": [10, 20, 30, 55], "rule.exit_days": [5, 10, 20], "rule.stop_atr": [2.0, 3.0]}
RULE_INTERVAL_S = 4 * 3600  # a rule decides every four hours, as the research and the shadow book did
TRAILS = (1.0, 1.5, 2.0, 3.0)  # a trailing stop at this many times the first stop's distance (research: live does not trail)


class SpecError(ValueError):
    """A study that cannot be run as asked. The message says what to change."""


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class Spec:
    kind: str
    name: str
    preset: str
    tuning: dict[str, Any]
    grid: dict[str, list[Any]]
    start_ms: int
    end_ms: int
    restart: Optional[str]
    train_months: int
    market: str
    costs: str
    seeds: int
    paths: int
    equity: Decimal
    trail_r: Optional[float] = None
    symbol: str = "BTC"
    rule: Optional[dict[str, Any]] = None
    funding: str = "binance"

    @property
    def ticker(self) -> str:
        return f"{self.symbol}/USDC PERP"

    @property
    def info(self) -> MarketInfo:
        return MARKET_INFO[(self.market, self.symbol)]

    def as_json(self) -> dict[str, Any]:
        out = dataclasses.asdict(self)
        out["equity"] = str(self.equity)
        return out


def _day_ms(text: Any, field: str) -> int:
    try:
        return calendar.timegm(time.strptime(str(text), "%Y-%m-%d")) * 1000
    except ValueError:
        raise SpecError(f"{field} is a date like 2024-01-31") from None


def parse_spec(raw: Any, settings: Settings, now_ms: int) -> Spec:
    """Checks a study's spec and fills in what it leaves out. Every setting goes through the same
    menus the live service accepts, so nothing is studied that a wallet could not then use."""
    if not isinstance(raw, dict):
        raise SpecError("a spec is a JSON object")
    unknown = set(raw) - SPEC_KEYS
    if unknown:
        raise SpecError(f"unknown keys: {sorted(unknown)}")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise SpecError(f"kind is one of {KINDS}")
    symbol = raw.get("symbol", "BTC")
    if symbol not in SYMBOLS:
        raise SpecError(f"symbol is one of {SYMBOLS}")
    rule = _rule(raw.get("rule"))
    preset = raw.get("preset", "trend" if rule else None)
    if preset not in strategies.PRESETS:
        raise SpecError(f"preset is one of {sorted(strategies.PRESETS)}")
    if rule and preset != "trend":
        raise SpecError("a rule is studied with the trend preset's settings (its interval, risk and limits)")
    try:
        if raw.get("tuning") is not None:
            tuning = tunings.normalize(preset, raw["tuning"], settings)
        else:
            tuning = tunings.defaults(preset, settings)
            if rule:
                tuning["interval_s"] = RULE_INTERVAL_S
                tuning = tunings.normalize(preset, tuning, settings)
    except tunings.TuningError as exc:
        raise SpecError(f"tuning: {exc}") from None

    if "start_ms" in raw and "end_ms" in raw:
        start, end = int(raw["start_ms"]), int(raw["end_ms"])
    elif "from" in raw:
        start = _day_ms(raw["from"], "from")
        end = _day_ms(raw["to"], "to") if raw.get("to") else now_ms - now_ms % backtest.HOUR_MS
    else:
        days = raw.get("days", 365)
        if not isinstance(days, int) or not 1 <= days <= 4000:
            raise SpecError("days is a whole number from 1")
        start, end = backtest.window_for(days, now_ms)
    first = first_day_ms(symbol, rule)
    start = max(start, first)
    end = min(end, now_ms - now_ms % backtest.HOUR_MS)
    if end - start < backtest.DAY_MS:
        raise SpecError(f"the period is under a day (this study can start on {time.strftime('%Y-%m-%d', time.gmtime(first // 1000))})")

    restart = raw.get("restart", None if kind == "replay" or rule else "month")
    if restart not in (None, *backtest.RESTARTS):
        raise SpecError(f"restart is null or one of {backtest.RESTARTS}")
    grid = _grid(preset, tuning, raw.get("grid"), settings, rule) if kind != "replay" else {}
    train = raw.get("train_months", 6)
    if not isinstance(train, int) or not 1 <= train <= 36:
        raise SpecError("train_months is 1 to 36")
    market = raw.get("market", "testnet")
    if market not in MARKETS:
        raise SpecError(f"market is one of {sorted(MARKETS)}")
    costs = raw.get("costs", "measured")
    if costs not in ("measured", "assumed"):
        raise SpecError("costs is measured or assumed")
    seeds, paths = raw.get("seeds", 20), raw.get("paths", 5000)
    if not isinstance(seeds, int) or not 0 <= seeds <= 200 or not isinstance(paths, int) or not 100 <= paths <= 100_000:
        raise SpecError("seeds is 0 to 200, paths 100 to 100000")
    try:
        equity = Decimal(str(raw.get("equity", "100")))
    except ArithmeticError:
        raise SpecError("equity is a number") from None
    if not equity.is_finite() or not Decimal(10) <= equity <= Decimal(100_000):
        raise SpecError("equity is 10 to 100000")
    label = f"{rule['name']} {symbol}" if rule else preset if symbol == "BTC" else f"{preset} {symbol}"
    name = str(raw.get("name") or f"{label} {kind}")[:120]
    trail = raw.get("trail_r")
    if trail is not None and trail not in TRAILS:
        raise SpecError(f"trail_r is null or one of {TRAILS}")
    funding = raw.get("funding", "binance")
    if funding not in FUNDINGS:
        raise SpecError(f"funding is one of {FUNDINGS}")
    return Spec(kind, name, preset, tuning, grid, start, end, restart, train, market, costs, seeds, paths, equity, None if trail is None else float(trail), symbol, rule,
                funding)


def first_day_ms(symbol: str, rule: Optional[dict[str, Any]] = None) -> int:
    """The first day a study can start: a full warm-up of minutes behind it, and for a rule the days
    its longest look-back and the daily ATR need too."""
    first = FIRST_DATA_MS[symbol] + (FIRST_DAY_MS - FIRST_DATA_MS["BTC"])
    if rule:
        first = max(first, FIRST_DATA_MS[symbol] + backtest.DAY_MS + rule_warmup_ms(rule))
    return first - first % backtest.DAY_MS


def rule_warmup_ms(rule: dict[str, Any], grid: Optional[dict[str, list[Any]]] = None) -> int:
    days = max(int(rule["entry_days"]), int(rule["exit_days"]), *(int(v) for key in ("rule.entry_days", "rule.exit_days") for v in (grid or {}).get(key, [])))
    return (days + trend.ATR_DAYS + 3) * backtest.DAY_MS


def _rule(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None:
        return None
    if not isinstance(raw, dict) or raw.get("name") not in RULES:
        raise SpecError(f"rule is null or an object with a name, one of {sorted(RULES)}")
    unknown = set(raw) - {"name", *RULES[raw["name"]]}
    if unknown:
        raise SpecError(f"rule: unknown keys {sorted(unknown)}")
    rule = {"name": raw["name"], **RULES[raw["name"]], **{k: v for k, v in raw.items() if k != "name"}}
    for key, menu in RULE_MENUS.items():
        if key in rule and rule[key] not in menu:
            raise SpecError(f"rule: {key} is one of {menu}")
    rule["stop_atr"] = float(rule["stop_atr"])
    return rule


def with_rule(rule: Optional[dict[str, Any]], params: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The rule with a grid point's `rule.` settings in it."""
    if rule is None:
        return None
    out = dict(rule)
    for key, value in params.items():
        if key.startswith("rule."):
            out[key[5:]] = float(value) if key == "rule.stop_atr" else value
    return out


def _grid(preset: str, tuning: dict[str, Any], raw: Any, settings: Settings, rule: Optional[dict[str, Any]] = None) -> dict[str, list[Any]]:
    if raw is None and rule:  # the rule's look-backs and stop
        raw = dict(RULE_GRID)
    elif raw is None:  # the stop, the take-profit and the decision interval, over their whole menus
        options = tunings.options(preset, settings)
        raw = {key: options[key] for key in ("stop_atr", "take_profit_atr", "interval_s") if isinstance(options.get(key), list)}
    if not isinstance(raw, dict) or not raw:
        raise SpecError("grid maps settings (dotted for nested ones, e.g. checks.fomc.on) to lists of values")
    grid: dict[str, list[Any]] = {}
    for key, values in raw.items():
        if key.startswith("rule."):
            menu = RULE_MENUS.get(key[5:])
            if not rule or menu is None:
                raise SpecError(f"grid: {key} is not one of this study's rule settings")
            if isinstance(values, list) and any(v not in menu for v in values):
                raise SpecError(f"grid: {key} takes values from {menu}")
        else:
            if rule and key in ("stop_atr", "take_profit_atr", "extend_target") or rule and key.startswith("checks."):
                raise SpecError(f"grid: {key} does nothing under a rule, which sets its own entries, exits and stop")
            try:
                compute.get_path(tuning, key)
            except (KeyError, TypeError):
                raise SpecError(f"grid: {key} is not one of this preset's settings") from None
        if not isinstance(values, list) or not 1 <= len(values) <= MAX_GRID_VALUES or len(set(map(json.dumps, values))) != len(values):
            raise SpecError(f"grid: {key} takes 1 to {MAX_GRID_VALUES} different values")
        grid[key] = values
    count = 1
    for values in grid.values():
        count *= len(values)
    if count > MAX_CANDIDATES:
        raise SpecError(f"the grid makes {count} settings; at most {MAX_CANDIDATES}")
    for params in compute.expand(grid):
        candidate(preset, tuning, params, settings)  # every one must pass the menus
    return grid


def candidate(preset: str, base: dict[str, Any], params: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """The tuning at a grid point (its `rule.` settings are the rule's: see `with_rule`)."""
    tuning = json.loads(json.dumps(base))
    for key, value in params.items():
        if not key.startswith("rule."):
            compute.set_path(tuning, key, value)
    try:
        return tunings.normalize(preset, tuning, settings)
    except tunings.TuningError as exc:
        raise SpecError(f"grid point {params}: {exc}") from None


# ---------------------------------------------------------------------- one replay
@dataclass(frozen=True, eq=False)  # each task is its own: compared and hashed by identity
class Task:
    role: str  # candidate, base, offset, costs, random, replay
    label: str
    tuning: dict[str, Any]
    offset: int = 0
    cost: str = "1"
    entries: Optional[tuple[int, float, float]] = None  # random entries: seed, chance when flat, share of longs
    log: bool = False
    keep_trades: bool = False
    rule: Optional[dict[str, Any]] = None  # a research rule's settings: its rules replace the preset's
    holds: Optional[tuple[int, ...]] = None  # random entries under a rule: held as long as one of the rule's trades

    def options(self) -> dict[str, Any]:
        out = {"offset_minutes": self.offset, "cost_multiple": self.cost, "random": list(self.entries) if self.entries else None, "log": self.log}
        if self.rule is not None:
            out["rule"] = self.rule
        if self.holds is not None:
            out["holds"] = list(self.holds)
        return out


STATE: dict[str, Any] = {}  # what forked workers share: the history, its market and the study


def _scaled(costs: backtest.Costs, multiple: str) -> backtest.Costs:
    """The costs at `multiple` times: spread, the book's cost of each size, and slippage."""
    if multiple == "1":
        return costs
    m = Decimal(multiple)
    book = None
    if costs.book is not None:
        b = costs.book
        book = backtest.BookCosts(b.spread_bps * m, tuple((size, buy * m, sell * m) for size, buy, sell in b.moves), b.samples, b.from_ms, b.to_ms)
    return backtest.Costs(costs.taker_fee, spread_bps=costs.spread_bps * m, slippage_bps=costs.slippage_bps * m, book=book)


def random_rules(seed: int, chance: float, long_share: float, holds: Optional[Sequence[int]] = None, stop_atr: Optional[float] = None) -> Callable[..., strategies.Setup]:
    """Entries at random moments with the preset's stop and take-profit: everything else (sizes,
    limits, costs, exits) as in a real run. What the exits and limits alone would have made.

    Under a rule (`holds`), which has no take-profit and leaves on its own signal, each random
    position has the rule's stop and is left after as long as one of the rule's own trades, drawn
    at random: the same exposure in time, at random moments."""
    rnd = random.Random(seed)
    # The rules see the position's side only: the hold runs from the decision that asked to enter.
    held: dict[str, Optional[int]] = {"asked": None, "since": None, "for": None}

    def rules(preset_id: str, state: Any, view: Any, pack: Any, tuning: dict[str, Any]) -> strategies.Setup:
        if state.position is not None:
            if not holds:
                return strategies.Setup(None, False, None, None, (), False)
            if held["since"] is None:
                held["since"], held["for"] = held["asked"] if held["asked"] is not None else view["now_ms"], rnd.choice(list(holds))
            return strategies.Setup(None, False, None, None, (), view["now_ms"] - held["since"] >= held["for"])
        held["since"] = held["for"] = held["asked"] = None
        if rnd.random() < chance:
            side = "long" if rnd.random() < long_share else "short"
            if holds:
                held["asked"] = view["now_ms"]
                return strategies.Setup(side, True, float(stop_atr or trend.MENU_STOP_ATR), None, (), None)
            return strategies.Setup(side, True, float(tuning.get("stop_atr", 2.0)), tuning.get("take_profit_atr"), (), None)
        return strategies.Setup(None, False, None, None, (), None)

    return rules


def _rules_for(task: Task) -> Optional[Callable[..., strategies.Setup]]:
    if task.entries:
        return random_rules(*task.entries, holds=task.holds, stop_atr=task.rule["stop_atr"] if task.rule else None)
    if task.rule:
        r = task.rule
        return trend.breakout(STATE["daily"], int(r["entry_days"]), int(r["exit_days"]), r["direction"], float(r["stop_atr"]))
    return None


WARM_MIN_HOURS = 24 * 180  # under half a year, working the features out here beats starting processes


def _warm_part(span: tuple[int, int]) -> tuple[dict[Any, Any], dict[int, Optional[str]]]:
    market, costs = STATE["market"], STATE["costs"]
    hours = range(span[0], span[1], backtest.HOUR_MS)
    market.warm(hours, costs)
    return market.known(hours, costs)


def _warm(market: backtest.Market, costs: backtest.Costs, hours: range, workers: int, sink: Sink) -> None:
    """Every hour's features and 4-hour frame, split across `workers` processes for a long study:
    the live feature code works each hour out from its own window, so the hours can be done apart
    and the answers are the ones one process would give."""
    if workers <= 1 or len(hours) < WARM_MIN_HOURS:
        market.warm(hours, costs)
        return
    count = min(workers, len(hours))
    bounds = [hours.start + (len(hours) * i // count) * hours.step for i in range(count)] + [hours.stop]
    sink.pause()  # no open database connection may be copied into the forked processes
    try:
        with multiprocessing.get_context("fork").Pool(count) as pool:
            for features, frames in pool.imap(_warm_part, list(zip(bounds, bounds[1:]))):
                market.absorb(features, frames)
    finally:
        sink.resume()


def _thin(curve: Sequence[Sequence[Any]], points: int = CURVE_POINTS) -> list[Any]:
    if len(curve) <= points:
        return list(curve)
    step = len(curve) / points
    return [curve[int(i * step)] for i in range(points)] + [curve[-1]]


def _work(job: tuple[int, Task]) -> dict[str, Any]:
    index, task = job
    s = STATE
    spec: Spec = s["spec"]
    started = time.perf_counter()
    result = backtest.run(
        spec.preset, task.tuning, s["history"], start_ms=spec.start_ms, end_ms=spec.end_ms, equity=spec.equity, info=spec.info,
        risk=tunings.risk_of(task.tuning, s["settings"].risk), costs=_scaled(s["costs"], task.cost), market=s["market"],
        offset_minutes=task.offset, restart=spec.restart, log=task.log, rules=_rules_for(task), trail_r=spec.trail_r,
        max_trades=None if task.keep_trades else 0,
    )
    return {
        # With no restart, the months are the trades that closed in each: the same checks read them.
        "index": index, "summary": result["summary"], "segments": result.get("segments") or result.get("by_month"), "curve": _thin(result["curve"]),
        "trades": result["trades"] if task.keep_trades else None, "decisions": result.get("decisions"), "seconds": round(time.perf_counter() - started, 3),
    }


# ---------------------------------------------------------------------- where results go
class Sink(Protocol):
    def known(self, keys: Sequence[str]) -> dict[str, dict[str, Any]]: ...
    def save(self, key: str, task: Task, answer: dict[str, Any]) -> None: ...
    def progress(self, done: int, total: int, phase: str) -> None: ...  # raises Cancelled when asked to stop
    def pause(self) -> None: ...
    def resume(self) -> None: ...


class NoSink:
    def known(self, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        return {}

    def save(self, key: str, task: Task, answer: dict[str, Any]) -> None:
        pass

    def progress(self, done: int, total: int, phase: str) -> None:
        logger.info("%s: %d of %d", phase, done, total)

    def pause(self) -> None:
        pass

    def resume(self) -> None:
        pass


ENGINE_MODULES = ("backtest", "features", "strategies", "sizing", "limits", "tuning", "config", "marketdb.history", "lab.trend")


def engine_digest() -> str:
    """Names the code a replay's answer depends on: a run is reused only under the same engine."""
    digest = hashlib.sha256()
    for name in ENGINE_MODULES:
        digest.update(Path(importlib.import_module(f"halo_trade.{name}").__file__).read_bytes())
    return digest.hexdigest()[:16]


def run_key(engine: str, data: str, spec: Spec, task: Task, settings: Settings) -> str:
    risk = tunings.risk_of(task.tuning, settings.risk)
    payload = {
        "engine": engine, "data": data, "market": spec.market, "preset": spec.preset, "tuning": task.tuning, "from": spec.start_ms, "to": spec.end_ms,
        "equity": str(spec.equity), "restart": spec.restart, **({"trail_r": spec.trail_r} if spec.trail_r is not None else {}),
        **({"symbol": spec.symbol} if spec.symbol != "BTC" else {}), **({"funding": spec.funding} if spec.funding != "binance" else {}), "options": task.options(), "risk": {k: str(v) for k, v in dataclasses.asdict(risk).items()},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _execute(tasks: Sequence[Task], workers: int, sink: Sink, keys: dict[Task, str], phase: str, done: list[int], total: int) -> dict[Task, dict[str, Any]]:
    """The tasks not already known by key, across forked processes; every answer saved as it comes."""
    found: dict[Task, dict[str, Any]] = {}
    known = sink.known([keys[t] for t in tasks if not (t.keep_trades or t.log)])
    todo = []
    for task in tasks:
        # A run whose trades or decisions are kept always runs: a reused one has neither, even when
        # a grid point with the same settings (and so the same key) was found.
        row = None if (task.keep_trades or task.log) else known.get(keys[task])
        if row is not None:
            found[task] = {**row, "trades": None, "decisions": None, "seconds": 0.0, "reused": True}
            sink.save(keys[task], task, found[task])
            done[0] += 1
        else:
            todo.append(task)
    sink.progress(done[0], total, phase)
    if not todo:
        return found
    if workers <= 1 or len(todo) == 1:
        for index, task in enumerate(todo):
            found[task] = _work((index, task))
            sink.save(keys[task], task, found[task])
            done[0] += 1
            sink.progress(done[0], total, phase)
        return found
    sink.pause()  # no open database connection may be copied into the forked processes
    pool = multiprocessing.get_context("fork").Pool(min(workers, len(todo)))
    sink.resume()
    try:
        for answer in pool.imap_unordered(_work, list(enumerate(todo))):
            task = todo[answer["index"]]
            found[task] = answer
            sink.save(keys[task], task, answer)
            done[0] += 1
            sink.progress(done[0], total, phase)
        pool.close()
    except BaseException:
        pool.terminate()
        raise
    finally:
        pool.join()
    return found


def load_history(url: str, ticker: str, spec: Spec) -> backtest.History:
    """The spec's market from the database. `ticker` is the main market, the one whose book the
    recorder keeps: another market is costed at the assumed spread. A rule's hourly bars reach back
    far enough for its longest look-back and the daily ATR."""
    from ..chain.reference import symbol_for
    from ..marketdb import history as stored

    history = asyncio.run(stored.load(url, symbol_for(spec.ticker), spec.start_ms, spec.end_ms, history_warmup(spec), books=spec.ticker == ticker, funding=spec.funding))
    return dataclasses.replace(history, digest=backtest.content_digest(history))


def history_warmup(spec: Spec) -> int:
    """Where the hourly bars start: the live window before the first decision, and for a rule its
    longest look-back over the grid, but not before the first full day on record (BTCUSDT's first
    minute is 2019-09-08 17:57, ETHUSDT's 2019-11-27 07:45)."""
    warmup = backtest.warmup_start(spec.start_ms)
    if spec.rule:
        warmup = min(warmup, spec.start_ms - rule_warmup_ms(spec.rule, spec.grid))
        warmup = max(warmup, FIRST_DATA_MS[spec.symbol] + backtest.DAY_MS)
    return warmup


def funding_of(history: backtest.History) -> dict[str, Any]:
    """What the replays charged for funding, for the report."""
    premium = history.funding_premium
    return {"source": history.funding_source, "premium_per_year": None if premium is None else round(float(premium), 4)}


def planned_runs(spec: Spec, settings: Settings, *, minutes: bool = True) -> dict[str, int]:
    """The replays `run_study` will take for this spec, by role, before any is reused: what the
    lab's form shows while a study is being made. `minutes`: the history has the 1-minute bars
    (the market database always does), which the timing shifts need."""
    if spec.kind == "replay":
        return {"replay": 1}
    points = compute.expand(spec.grid)
    out = {"candidate": len(points)}
    if spec.kind == "robustness":
        in_grid = any(candidate(spec.preset, spec.tuning, p, settings) == spec.tuning and with_rule(spec.rule, p) == spec.rule for p in points)
        out["candidate"] -= 1 if in_grid else 0
        out.update(base=1, offset=len(OFFSETS) if minutes else 0, costs=len(COST_MULTIPLES), random=spec.seeds)
    return out


def run_study(spec: Spec, history: backtest.History, *, settings: Settings, workers: int, sink: Optional[Sink] = None) -> dict[str, Any]:
    """Runs a study on a history already read, and returns what it found."""
    sink = sink or NoSink()
    info = spec.info
    costs = backtest.Costs.measured(info.taker_fee, history.book) if spec.costs == "measured" and history.book is not None else backtest.Costs(info.taker_fee)
    market = backtest.prepare(history)
    STATE.clear()
    STATE.update(spec=spec, history=history, market=market, costs=costs, settings=settings, daily=trend.Daily(history.hourly) if spec.rule else None)
    # Worked out once here, before the replays fork, so every replay process shares them.
    _warm(market, costs, range(spec.start_ms - spec.start_ms % backtest.HOUR_MS, spec.end_ms, backtest.HOUR_MS), workers, sink)
    engine = engine_digest()
    data = backtest.data_version(history, costs)
    started = time.perf_counter()

    if spec.kind == "replay":
        task = Task("replay", "replay", spec.tuning, log=True, keep_trades=True, rule=spec.rule)
        done = [0]
        answer = _execute([task], workers, sink, {task: run_key(engine, data, spec, task, settings)}, "replay", done, 1)[task]
        return {"kind": "replay", "spec": spec.as_json(), "engine": engine, "data_version": data, "funding": funding_of(history), "summary": answer["summary"],
                "segments": answer["segments"], "seconds": round(time.perf_counter() - started, 2)}

    points = compute.expand(spec.grid)
    candidates = [Task("candidate", json.dumps(p, sort_keys=True), candidate(spec.preset, spec.tuning, p, settings), rule=with_rule(spec.rule, p)) for p in points]
    base_params = {key: spec.rule[key[5:]] if key.startswith("rule.") and spec.rule else compute.get_path(spec.tuning, key) for key in spec.grid}
    base = Task("base", "as given", spec.tuning, keep_trades=True, rule=spec.rule)
    # The settings under test are usually a grid point too: one run serves both.
    same = next((task for task in candidates if task.tuning == spec.tuning and task.rule == spec.rule), None) if spec.kind == "robustness" else None
    tasks: list[Task] = [task for task in candidates if task is not same]
    if spec.kind == "robustness":
        tasks.append(base)
        if history.minutes is not None:
            tasks += [Task("offset", f"+{k} min", spec.tuning, offset=k, rule=spec.rule) for k in OFFSETS]
        tasks += [Task("costs", f"costs x{m}", spec.tuning, cost=m, rule=spec.rule) for m in COST_MULTIPLES]
    total = len(tasks) + (spec.seeds if spec.kind == "robustness" else 0)
    keys = {task: run_key(engine, data, spec, task, settings) for task in tasks}
    done = [0]
    answers = _execute(tasks, workers, sink, keys, "replays", done, total)
    if same is not None:
        answers[same] = answers[base]

    cand_rows = []
    for params, task in zip(points, candidates):
        a = answers[task]
        s = a["summary"]
        segs = a["segments"] or []
        cand_rows.append({"params": params, "total": float(s["net_usd"]), "trades": s["trades"],
                          "periods_up": sum(1 for x in segs if float(x["net_usd"]) > 0), "periods": len(segs),
                          "max_drawdown_pct": s["max_drawdown_pct"], "avg_r": s["avg_r"], "stopped_periods": sum(1 for x in a["segments"] or [] if x["stopped_ms"])})
    segments = [answers[task]["segments"] or [] for task in candidates]
    months = min(len(x) for x in segments) if segments else 0
    columns = [compute.period_results(x) for x in segments]
    matrix = [[columns[c][m] for c in range(len(candidates))] for m in range(months)]
    result: dict[str, Any] = {
        "kind": spec.kind, "spec": spec.as_json(), "engine": engine, "data_version": data, "funding": funding_of(history),
        "periods": [[x["from_ms"], x["to_ms"]] for x in (segments[0][:months] if segments else [])],
        "candidates": cand_rows, "matrix": [[round(v, 4) for v in row] for row in matrix],
        "walk_forward": compute.walk_forward(matrix, spec.train_months) if matrix else None,
        "overfit": compute.overfit_probability(matrix) if matrix else None,
    }
    if spec.kind == "sweep":
        result["seconds"] = round(time.perf_counter() - started, 2)
        return result

    b = answers[base]
    bsum, btrades = b["summary"], b["trades"] or []
    period_ms = spec.end_ms - spec.start_ms
    held = sum(t["closed_ms"] - t["opened_ms"] for t in btrades)
    flat_decisions = max(1.0, bsum["decisions"] * max(0.05, 1 - held / period_ms))
    chance = min(1.0, len(btrades) / flat_decisions) if btrades else 0.0
    longs = sum(1 for t in btrades if t["side"] == "long") / len(btrades) if btrades else 0.5
    holds = tuple(sorted(t["closed_ms"] - t["opened_ms"] for t in btrades)) if spec.rule else None
    randoms = [Task("random", f"seed {seed}", spec.tuning, entries=(seed, round(chance, 6), round(longs, 4)), rule=spec.rule, holds=holds)
               for seed in range(1, spec.seeds + 1)] if chance > 0 else []
    keys.update({task: run_key(engine, data, spec, task, settings) for task in randoms})
    answers.update(_execute(randoms, workers, sink, keys, "random entries", done, total))

    closes = {c.open_ms: float(c.close) for c in history.hourly}
    opens = {c.open_ms: float(c.open) for c in history.hourly}
    base_total = float(bsum["net_usd"])
    neighbour_params = compute.neighbours(spec.grid, base_params)
    by_params = {json.dumps(row["params"], sort_keys=True): row for row in cand_rows}
    neighbour_rows = [by_params[json.dumps(p, sort_keys=True)] for p in neighbour_params if json.dumps(p, sort_keys=True) in by_params]
    timing = [base_total] + [float(answers[t]["summary"]["net_usd"]) for t in tasks if t.role == "offset"]
    cost_totals = {"1": base_total, **{t.cost: float(answers[t]["summary"]["net_usd"]) for t in tasks if t.role == "costs"}}
    regime_rows = compute.regimes(btrades, closes)
    luck = compute.luck([float(t["pnl_usd"]) for t in btrades], start=float(spec.equity), paths=spec.paths)
    random_totals = [float(answers[t]["summary"]["net_usd"]) for t in randoms]
    bounds = [(x["from_ms"], x["to_ms"]) for x in (b["segments"] or [])] or [(spec.start_ms, spec.end_ms)]
    hold = compute.hold_by_period(bounds, opens, closes)
    years = period_ms / compute.YEAR_MS
    gate_rows = compute.gates(
        walk=result["walk_forward"], base_total=base_total, neighbour_totals=[row["total"] for row in neighbour_rows], timing_totals=timing if len(timing) > 1 else [],
        cost_totals=cost_totals, regime_rows=regime_rows, luck_row=luck, trades=bsum["trades"], years=years,
        stopped_periods=sum(1 for x in b["segments"] or [] if x["stopped_ms"]), overfit=result["overfit"], random_totals=random_totals,
        hold_total=sum(hold) * float(spec.equity) / 100,
    )
    result.update({
        "base": {"params": base_params, "summary": bsum, "segments": b["segments"], "trades": len(btrades)},
        "timing": {"offsets": [0, *[t.offset for t in tasks if t.role == "offset"]], "totals": [round(x, 4) for x in timing]},
        "costs": {k: round(v, 4) for k, v in cost_totals.items()},
        "random": {"chance": chance, "long_share": longs, "totals": [round(x, 4) for x in random_totals],
                   "trades": [answers[t]["summary"]["trades"] for t in randoms]},
        "hold_bitcoin": {"by_period_pct": hold, "total_usd": round(sum(hold) * float(spec.equity) / 100, 4)},
        "gates": gate_rows, "verdict": compute.verdict(gate_rows), "seconds": round(time.perf_counter() - started, 2),
    })
    return result
