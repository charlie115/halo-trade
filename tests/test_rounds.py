"""Hourly rounds (docs/ROUNDS.md): the schedule, the characters, the round entry, the loop and the routes."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from halo_trade import onboarding, rounds
from halo_trade.api import create_app
from halo_trade.chain.base import Candle, OrderKind
from halo_trade.chain.mock import MockChain, MockClock
from halo_trade.config import Risk, Settings
from halo_trade.context import AppContext
from halo_trade.contracts import ErrorCode as E
from halo_trade.db import connect
from halo_trade.limits import ApiError
from halo_trade.rounds import CLOSE_AT_MS, ENTER_UNTIL_MS, HOUR_MS, PICK_MS, RoundRunner

from tests.conftest import Env, make_service, rising_candles
from halo_trade.watcher import Watcher

HOUR = 2_000_000 * 900_000 // HOUR_MS  # the conftest's start hour
T0 = HOUR * HOUR_MS


def candle(open_ms: int, open_: str, close: str) -> Candle:
    o, c = D(open_), D(close)
    return Candle(open_ms, o, max(o, c) + 10, min(o, c) - 10, c)


def rounds_env(env: Env, **overrides) -> Env:
    """The conftest's environment with the rounds on, its clock at :00:05 of an hour."""
    settings = replace(env.ctx.settings, rounds_on=True, **overrides)
    env.ctx.db.close()
    env.ctx = AppContext(settings=settings, db=connect(env.db_path), chain=env.chain, clock=env.clock)
    env.svc = make_service(env.ctx)
    env.watcher = Watcher(env.svc)
    env.clock.set(T0 + 5_000)
    env.chain.set_candles([candle(T0 - 2 * HOUR_MS, "59000", "59500"), candle(T0 - HOUR_MS, "59500", "60000"), candle(T0, "60000", "60000")])
    return env


def member(env: Env, deposit: str = "100"):
    user, _ = env.add_user(deposit, status="paused")
    rounds.join(env.ctx.db, user.id, env.clock())
    return user


def pick(env: Env, user, side: str, round_id: int = HOUR) -> None:
    rounds.add_pick(env.ctx.db, env.ctx.settings, user.id, side, round_id, env.clock())


def picks(env: Env):
    return {row["user_id"]: row for row in env.ctx.db.execute("SELECT * FROM round_picks")}


# ------------------------------------------------------------------------------------------ schedule
def test_phases_of_the_hour():
    assert rounds.phase(T0) == "picking"
    assert rounds.phase(T0 + PICK_MS - 1) == "picking"
    assert rounds.phase(T0 + PICK_MS) == "running"
    assert rounds.phase(T0 + CLOSE_AT_MS - 1) == "running"
    assert rounds.phase(T0 + CLOSE_AT_MS) == "closing"


def test_first_hour_and_skipped_hours():
    on = Settings(rounds_on=True, rounds_from="2026-12-06T03", rounds_skip="2026-12-09T18, 2026-12-09T19")
    first = rounds.parse_hour("2026-12-06T03")
    assert first * HOUR_MS == 1_796_526_000_000  # 2026-12-06 03:00 UTC
    assert not rounds.round_due(first - 1, on)
    assert rounds.round_due(first, on)
    assert not rounds.round_due(rounds.parse_hour("2026-12-09T18"), on)
    assert rounds.round_due(rounds.parse_hour("2026-12-09T20"), on)
    assert rounds.next_round_hour(rounds.parse_hour("2026-12-09T17") * HOUR_MS + 1, on) == rounds.parse_hour("2026-12-09T20")
    assert not rounds.round_due(first, replace(on, rounds_on=False))


def test_mio_follows_the_hour_that_ended_and_lobi_takes_the_other_side():
    up = [candle(T0 - HOUR_MS, "60000", "60300")]
    assert rounds.mio_side(up, HOUR, T0) == ("long", D("0.50"))
    down = [candle(T0 - HOUR_MS, "60000", "59700")]
    assert rounds.mio_side(down, HOUR, T0) == ("short", D("-0.50"))
    flat = [candle(T0 - HOUR_MS, "60000", "60000")]
    assert rounds.mio_side(flat, HOUR, T0)[0] == "long"
    assert rounds.other("long") == "short"


def test_mio_waits_for_the_hour_that_ended_then_takes_the_newest_closed_one():
    older = [candle(T0 - 2 * HOUR_MS, "60000", "59000"), candle(T0, "59000", "59100")]  # the bar still open is never read
    assert rounds.mio_side(older, HOUR, T0 + 5_000) is None
    assert rounds.mio_side(older, HOUR, T0 + rounds.OPEN_FALLBACK_MS) == ("short", D("-1.67"))
    assert rounds.mio_side([candle(T0 - 5 * HOUR_MS, "1", "2")], HOUR, T0 + rounds.OPEN_FALLBACK_MS) is None  # too old


def test_winner_from_the_marks_at_ten_and_fifty():
    assert rounds.winner("long", D("100"), D("101")) == "mio"
    assert rounds.winner("long", D("100"), D("99")) == "lobi"
    assert rounds.winner("short", D("100"), D("99")) == "mio"
    assert rounds.winner("short", D("100"), D("100")) == "draw"
    assert rounds.winner("short", None, D("100")) is None


def test_the_join_statement_states_size_and_stop_and_the_size_never_passes_the_leverage_cap():
    settings = Settings(rounds_size_mult=D("3"), risk=Risk(max_leverage=D("2")))
    assert onboarding.rounds_size_text(settings) == "2"
    assert onboarding.rounds_stop_text(Settings(rounds_stop_pct=D("0.05"))) == "5%"
    assert "{size}" in onboarding._ACTION_TEXT["rounds"] and "{stop}" in onboarding._ACTION_TEXT["rounds"]
    assert onboarding._ACTION_TEXT["rounds"].isascii()


# ------------------------------------------------------------------------------------------ the entry
async def test_a_round_entry_is_twice_the_balance_with_a_five_percent_stop(env):
    env = rounds_env(env)
    user = member(env)
    intent = await env.svc.round_enter(user, "long", HOUR)
    assert intent.stage == "protected"
    assert intent.quantity == D("0.0032")  # 100 x 0.98 x 2 / 60,000, down to the tick
    assert intent.stop_price == D("57000.00")
    assert intent.take_profit_price is None
    stops = env.stop_orders(user)
    assert len(stops) == 1 and stops[0].trigger_price == D("57000.00")
    short_user = member(env)
    short = await env.svc.round_enter(short_user, "short", HOUR)
    assert short.stop_price == D("63000.00")


async def test_a_round_entry_refuses_a_wallet_whose_agent_is_running(env):
    env = rounds_env(env)
    user, _ = env.add_user("100", status="active")
    with pytest.raises(ApiError) as refused:
        await env.svc.round_enter(user, "long", HOUR)
    assert refused.value.out.code is E.AGENT_RUNNING
    assert env.intents(user) == []


async def test_a_round_entry_ignores_the_cooldown_after_a_loss(env):
    env = rounds_env(env)
    user = member(env)
    env.set_risk(user, "100", "100", cooldown=env.window() + 5)
    assert (await env.svc.round_enter(user, "short", HOUR)).stage == "protected"


async def test_the_round_day_limit_is_realized_loss_only(env):
    env = rounds_env(env)
    down_five = member(env, "95")
    env.set_risk(down_five, "100", "100")
    # The agent's rule would refuse this: a 2x position with a 5% stop could lose more than what is left.
    assert (await env.svc.round_enter(down_five, "long", HOUR)).stage == "protected"
    down_ten = member(env, "90")
    env.set_risk(down_ten, "100", "100")
    with pytest.raises(ApiError) as refused:
        await env.svc.round_enter(down_ten, "long", HOUR)
    assert refused.value.out.code is E.DAILY_LOSS_LIMIT


async def test_a_round_entry_needs_a_flat_account(env):
    env = rounds_env(env)
    user = member(env)
    await env.svc.round_enter(user, "long", HOUR)
    with pytest.raises(ApiError) as refused:
        await env.svc.round_enter(user, "short", HOUR)
    assert refused.value.out.code is E.POSITION_OPEN


# ------------------------------------------------------------------------------------------ the loop
async def test_a_round_from_open_to_close(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    opened = rounds.get_round(env.ctx.db, HOUR)
    assert opened.mio_side == "long" and opened.lobi_side == "short" and opened.basis_pct == D("0.84")
    a, b_ = member(env), member(env)
    pick(env, a, "long")
    pick(env, b_, "short")
    await runner.tick()
    entered = picks(env)
    assert entered[a.id]["status"] == "entered" and entered[b_.id]["status"] == "entered"
    assert entered[a.id]["entered_ms"] <= entered[b_.id]["entered_ms"]
    assert env.position(a).side.value == "long" and env.position(b_).side.value == "short"

    env.clock.set(T0 + PICK_MS + 1_000)
    await runner.tick()
    assert rounds.get_round(env.ctx.db, HOUR).pick_mark == D("60000")

    env.chain.advance_block(mark=D("60600"))
    env.clock.set(T0 + CLOSE_AT_MS + 1_000)
    await runner.tick()
    assert env.position(a) is None and env.position(b_) is None
    await env.settle()
    await runner.tick()
    done = picks(env)
    assert done[a.id]["status"] == "closed" and done[b_.id]["status"] == "closed"
    closes = [row["user_id"] for row in env.txs(purpose="close")]
    assert closes == [a.id, b_.id]  # in the order they were entered
    finished = rounds.get_round(env.ctx.db, HOUR)
    assert finished.close_mark == D("60600") and finished.winner == "mio"
    mine = {p.round_id: p for p in rounds.picks_of(env.ctx.db, a.id)}
    assert D(mine[HOUR].pnl_usd) > 0 and mine[HOUR].close_reason == "close"
    theirs = rounds.picks_of(env.ctx.db, b_.id)[0]
    assert D(theirs.pnl_usd) < 0
    assert rounds.tally(env.ctx.db)["mio"] == 1


async def test_picks_close_at_ten_and_queued_picks_are_missed_at_twenty(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    late = member(env)
    env.clock.set(T0 + PICK_MS)
    with pytest.raises(rounds.PickRefused) as refused:
        pick(env, late, "long")
    assert refused.value.code == "PICKS_CLOSED"
    env.clock.set(T0 + 5_000)
    pick(env, late, "long")
    env.clock.set(T0 + ENTER_UNTIL_MS)
    await runner.tick()
    assert picks(env)[late.id]["status"] == "missed"
    assert env.intents(late) == []


async def test_a_pick_is_refused_with_its_code_when_the_agent_started_since(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    user = member(env)
    pick(env, user, "short")
    env.ctx.db.execute("UPDATE users SET status='active' WHERE id=?", (user.id,))
    await runner.tick()
    row = picks(env)[user.id]
    assert row["status"] == "refused" and row["code"] == "AGENT_RUNNING"


async def test_a_stop_before_fifty_finishes_the_pick_and_nothing_is_closed_twice(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    user = member(env)
    pick(env, user, "long")
    await runner.tick()
    env.chain.advance_block(mark=D("56900"))  # through the 57,000 stop, inside its worst price
    env.chain.advance_block()
    await env.settle()
    await runner.tick()
    row = picks(env)[user.id]
    assert row["status"] == "closed"
    env.clock.set(T0 + CLOSE_AT_MS + 1_000)
    await runner.tick()
    assert env.txs(purpose="close") == []
    assert rounds.picks_of(env.ctx.db, user.id)[0].close_reason == "stop"


async def test_no_round_in_a_skipped_hour_or_before_the_first(env):
    skipped = rounds_env(env, rounds_skip=f"{_hour_text(HOUR)}")
    await RoundRunner(skipped.svc).tick()
    assert rounds.get_round(skipped.ctx.db, HOUR) is None


def _hour_text(hour: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(hour * HOUR_MS / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H")


async def test_a_round_seat_limit_and_one_pick_per_round(env):
    env = rounds_env(env, rounds_seats=1)
    await RoundRunner(env.svc).tick()
    first, second = member(env), member(env)
    pick(env, first, "long")
    with pytest.raises(rounds.PickRefused) as twice:
        pick(env, first, "short")
    assert twice.value.code == "ALREADY_PICKED"
    with pytest.raises(rounds.PickRefused) as full:
        pick(env, second, "long")
    assert full.value.code == "ROUND_FULL"


async def test_after_a_restart_an_entry_cut_off_mid_way_is_found_by_its_ticket(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    user = member(env)
    pick(env, user, "long")
    env.ctx.db.execute("UPDATE round_picks SET status='entering'")
    intent = await env.svc.round_enter(user, "long", HOUR)  # done, but the pick never heard
    await runner.tick()
    row = picks(env)[user.id]
    assert row["intent_id"] == intent.id and row["status"] == "entered"


async def test_a_pick_left_entering_with_no_intent_never_traded(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    user = member(env)
    pick(env, user, "long")
    env.ctx.db.execute("UPDATE round_picks SET status='entering'")
    await runner.tick()
    row = picks(env)[user.id]
    assert row["status"] == "not_filled" and row["code"] == "INTERNAL"


# ------------------------------------------------------------------------------------------ the routes
class _AnyLLM:
    """Only so the agent counts as available: these tests never ask it anything."""


class Bench:
    def __init__(self, **settings) -> None:
        self.clock = MockClock(T0 + 5_000)
        self.chain = MockChain(clock=self.clock, auto_mine=True)
        self.chain.set_candles(rising_candles(T0))
        self.ctx = AppContext(settings=Settings(network="testnet", rounds_on=True, **settings), db=connect(":memory:"), chain=self.chain, clock=self.clock, llm=_AnyLLM())
        self.app = create_app(self.ctx)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False), base_url="http://test")

    async def proof(self, wallet, action: str, **extra) -> dict:
        start = (await self.client.post("/onboard/start", json={"eth_address": wallet.address, "action": action, **extra})).json()
        signature = "0x" + wallet.sign_message(encode_defunct(text=start["message"])).signature.hex().removeprefix("0x")
        return {"eth_address": wallet.address, "signature": signature, "_message": start["message"]}

    async def onboarded(self, amount: str = "100"):
        wallet = Account.create()
        eth = wallet.address.lower()
        self.chain.register_account(onboarding.eth_to_inj(eth), onboarding.subaccount_id(eth), D(amount), granted=True)
        proof = await self.proof(wallet, "onboard")
        proof.pop("_message")
        session = (await self.client.post("/onboard/verify", json=proof)).json()["session"]
        done = await self.client.post("/onboard/complete", json={"eth_address": wallet.address, "session": session})
        assert done.status_code == 200, done.text
        return wallet

    async def join(self, wallet) -> httpx.Response:
        proof = await self.proof(wallet, "rounds")
        proof.pop("_message")
        return await self.client.post("/rounds/join", json=proof)


@pytest.fixture
def bench() -> Bench:
    return Bench()


async def test_rounds_off_says_so():
    off = Bench()
    off.ctx.settings = replace(off.ctx.settings, rounds_on=False)
    body = (await off.client.get("/rounds/now")).json()
    assert body["ok"] is True and body["on"] is False


async def test_join_pick_read_and_leave(bench):
    await RoundRunner(bench.app.state.service).tick()
    now = (await bench.client.get("/rounds/now")).json()
    assert now["round"]["id"] == HOUR and now["round"]["phase"] == "picking"
    assert now["round"]["mio_side"] in ("long", "short") and now["round"]["lobi_side"] != now["round"]["mio_side"]

    wallet = await bench.onboarded()
    message = (await bench.proof(wallet, "rounds"))["_message"]
    assert "2 times your balance with a stop 5% away" in message
    joined = await bench.join(wallet)
    assert joined.status_code == 200, joined.text
    token = joined.json()["token"]
    mine = {"eth_address": wallet.address, "token": token}

    picked = await bench.client.post("/rounds/pick", json={**mine, "round_id": HOUR, "side": "short"})
    assert picked.status_code == 200, picked.text
    again = await bench.client.post("/rounds/pick", json={**mine, "round_id": HOUR, "side": "long"})
    assert again.status_code == 409 and again.json()["code"] == "ALREADY_PICKED"
    assert (await bench.client.get("/rounds/now")).json()["round"]["picks"] == {"long": 0, "short": 1}

    await RoundRunner(bench.app.state.service).tick()
    me = (await bench.client.post("/rounds/me", json=mine)).json()
    assert me["member"]["active"] is True
    assert me["picks"][0]["status"] == "entered" and me["picks"][0]["side"] == "short"
    assert me["picks"][0]["stop_price"] is not None

    left = await bench.client.post("/rounds/leave", json=mine)
    assert left.status_code == 200
    bench.clock.set(T0 + HOUR_MS + 5_000)
    await RoundRunner(bench.app.state.service).tick()
    refused = await bench.client.post("/rounds/pick", json={**mine, "round_id": HOUR + 1, "side": "long"})
    assert refused.status_code == 409 and refused.json()["code"] == "NOT_JOINED"


async def test_a_bad_token_reads_nothing(bench):
    wallet = await bench.onboarded()
    assert (await bench.join(wallet)).status_code == 200
    wrong = await bench.client.post("/rounds/me", json={"eth_address": wallet.address, "token": "x" * 40})
    assert wrong.status_code == 401 and wrong.json()["code"] == "ROUNDS_TOKEN_REQUIRED"


async def test_the_agent_and_the_rounds_never_share_a_wallet(bench):
    wallet = await bench.onboarded()
    assert (await bench.join(wallet)).status_code == 200
    proof = await bench.proof(wallet, "resume", preset="trend")
    proof.pop("_message")
    started = await bench.client.post("/onboard/resume", json={**proof, "preset": "trend"})
    assert started.status_code == 409 and started.json()["code"] == "IN_ROUNDS"
    left = await bench.client.post("/rounds/leave", json={"eth_address": wallet.address, "token": "x" * 40})
    assert left.status_code == 401  # leaving needs the wallet's own token

    other = await bench.onboarded()
    bench.ctx.db.execute("UPDATE users SET status='active' WHERE inj_address=?", (onboarding.eth_to_inj(other.address.lower()),))
    refused = await bench.join(other)
    assert refused.status_code == 409 and refused.json()["code"] == "AGENT_RUNNING"


async def test_join_needs_a_finished_onboarding_and_the_signature(bench):
    stranger = Account.create()
    refused = await bench.join(stranger)
    assert refused.status_code == 404 and refused.json()["code"] == "USER_NOT_FOUND"
    wallet = await bench.onboarded()
    proof = await bench.proof(wallet, "rounds")
    proof.pop("_message")
    forged = await bench.client.post("/rounds/join", json={**proof, "signature": "0x" + "11" * 65})
    assert forged.status_code == 401 and forged.json()["code"] == "BAD_SIGNATURE"


async def test_config_tells_the_page_about_the_rounds(bench):
    body = (await bench.client.get("/onboard/config")).json()
    assert body["rounds"] == {"on": True, "size_mult": "2", "stop_pct": "0.05", "daily_loss": "0.10"}


async def test_an_active_round_member_holds_a_slot(bench):
    bench.ctx.settings = replace(bench.ctx.settings, max_users=1)
    wallet = await bench.onboarded()
    assert (await bench.join(wallet)).status_code == 200
    bench.clock.set(T0 + 25 * HOUR_MS)  # past the 24 h a never-started wallet holds one
    bench.ctx.db.execute("INSERT INTO equity_snapshots(user_id,ts_ms,equity,flat) SELECT id, ?, '100', 1 FROM users", (bench.clock(),))
    assert onboarding._slots_used(bench.ctx, bench.ctx.db, bench.clock()) == 1



async def test_the_signer_takes_a_paused_wallets_entry_only_for_its_own_round_while_it_is_in(env):
    env = rounds_env(env)
    user = member(env)
    intent = await env.svc.round_enter(user, "long", HOUR)
    allowed = env.svc.tx._entry_allowed
    assert allowed(user.id, intent.id, "paused") is True
    assert allowed(user.id, None, "paused") is False
    env.ctx.db.execute("UPDATE intents SET ticket_id='agent-ticket' WHERE id=?", (intent.id,))
    assert allowed(user.id, intent.id, "paused") is False  # not a round's entry
    env.ctx.db.execute("UPDATE intents SET ticket_id=? WHERE id=?", (f"round:{HOUR}:{user.id}", intent.id))
    rounds.leave(env.ctx.db, user.id, env.clock())
    assert allowed(user.id, intent.id, "paused") is False  # left the rounds
    assert allowed(user.id, intent.id, "revoked") is False
    assert allowed(user.id, intent.id, "active") is True


async def test_an_agents_wallet_is_still_refused_by_the_signer_when_paused(env):
    user, _ = env.add_user()
    await env.enter(user)
    env.ctx.db.execute("UPDATE users SET status='paused' WHERE id=?", (user.id,))
    assert env.svc.tx._entry_allowed(user.id, env.intent(user)["id"], "paused") is False


def test_bad_round_settings_are_refused_at_start():
    from halo_trade.startup import ConfigError, validate_settings

    validate_settings(Settings(rounds_on=True, rounds_from="2026-12-06T03", rounds_skip="2026-12-09T18,2026-12-09T19"))
    for bad in (
        Settings(rounds_on=True, rounds_from="2026-12-06 03:00"),
        Settings(rounds_on=True, rounds_skip="2026-12-09T18,tomorrow"),
        Settings(rounds_on=True, rounds_stop_pct=D("0.5")),
        Settings(rounds_on=True, rounds_size_mult=D("0")),
    ):
        with pytest.raises(ConfigError):
            validate_settings(bad)
