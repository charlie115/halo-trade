"""Hourly rounds (docs/ROUNDS.md): the schedule, the characters, the round entry, the loop and the routes."""
from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

from halo_trade import onboarding, plugin, rounds, voice
from halo_trade.api import create_app
from halo_trade.chain.base import Candle, OrderKind
from halo_trade.chain.mock import MockChain, MockClock
from halo_trade.config import Risk, Settings
from halo_trade.context import AppContext
from halo_trade.contracts import ErrorCode as E
from halo_trade.db import connect
from halo_trade.limits import ApiError
from halo_trade.rounds import CLOSE_AT_MS, ENTER_UNTIL_MS, HOUR_MS, PICK_MS, TALK_AT_MS, RoundRunner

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


async def test_a_round_enters_a_wallet_whose_agent_is_running_and_not_one_already_holding(env):
    env = rounds_env(env)
    user, _ = env.add_user("100", status="active")
    entered = await env.svc.round_enter(user, "long", HOUR)
    assert entered.stop_price == D("57000.00") and len(env.intents(user)) == 1
    with pytest.raises(ApiError) as refused:
        await env.svc.round_enter(user, "short", HOUR + 1)
    assert refused.value.out.code is E.POSITION_OPEN  # one position a wallet: the round's, until it closes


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


async def test_a_pick_still_enters_when_the_agent_started_since(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    user = member(env)
    pick(env, user, "short")
    env.ctx.db.execute("UPDATE users SET status='active' WHERE id=?", (user.id,))
    await runner.tick()
    assert picks(env)[user.id]["status"] == "entered"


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
        settings.setdefault("rounds_talk", False)  # these tests are about the round itself; the debate has its own below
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


async def test_the_agent_and_the_rounds_share_a_wallet(bench):
    wallet = await bench.onboarded()
    assert (await bench.join(wallet)).status_code == 200
    proof = await bench.proof(wallet, "resume", preset="trend")
    proof.pop("_message")
    started = await bench.client.post("/onboard/resume", json={**proof, "preset": "trend"})
    assert started.status_code == 200, started.text  # a member may start the agent (2026-12-04)
    left = await bench.client.post("/rounds/leave", json={"eth_address": wallet.address, "token": "x" * 40})
    assert left.status_code == 401  # leaving needs the wallet's own token

    other = await bench.onboarded()
    bench.ctx.db.execute("UPDATE users SET status='active' WHERE inj_address=?", (onboarding.eth_to_inj(other.address.lower()),))
    assert (await bench.join(other)).status_code == 200  # and a wallet whose agent runs may join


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


# ------------------------------------------------------------------------------------------ the debate
def said(env: Env, slot: str) -> list:
    return [dict(r) for r in env.ctx.db.execute("SELECT * FROM round_lines WHERE round_id=? AND slot=? ORDER BY seq", (HOUR, slot))]


def two(first: str = "mio", mio: str = "Six hours up, I stay with it: SHORT is wrong today!", lobi: str = "…It ran far. I think it cools off.") -> list:
    lines = [
        {"speaker": "mio", "en": mio, "ko": "여섯 시간 연속 상승이야!", "emotion": "happy"},
        {"speaker": "lobi", "en": lobi, "ko": "…많이 올랐어. 식을 것 같아.", "emotion": "explaining"},
    ]
    return lines if first == "mio" else lines[::-1]


class FakeTalk:
    """Stands in for the engine's debate calls: records what the round told it and answers as set."""

    def __init__(self, opening=None, talk=None, *, hold: bool = False, fail: bool = False) -> None:
        self.opening, self.talk, self.fail = opening, talk, fail
        self.hold = asyncio.Event() if hold else None
        self.asked: list = []
        self.cancelled = False

    async def round_open(self, ctx, facts):
        self.asked.append(("open", facts))
        if self.fail:
            raise RuntimeError("provider down")
        if self.hold is not None:
            try:
                await self.hold.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return self.opening

    async def round_talk(self, ctx, slot, facts):
        self.asked.append((slot, facts))
        return self.talk(slot, facts) if callable(self.talk) else self.talk


def talking(env: Env, monkeypatch, fake: FakeTalk) -> FakeTalk:
    monkeypatch.setattr(plugin, "engine", lambda: fake)
    env.ctx.llm = object()  # a model is configured; the fake answers for it
    return fake


async def answered() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_without_a_model_the_characters_say_fixed_lines_all_round(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    opened = rounds.get_round(env.ctx.db, HOUR)
    assert opened.call_source == "rule" and opened.confidence is None and opened.mio_side == "long"
    first = said(env, "open")
    assert [line["speaker"] for line in first] == ["mio", "lobi"] and {line["source"] for line in first} == {"fixed"}
    assert first[0]["text_en"] == "Last hour +0.84%. I'm going LONG. Fade me if you dare!" and first[0]["text_ko"] == "지난 1시간 +0.84%. 난 롱! 반대로 갈 자신 있으면 덤벼!"
    assert first[1]["text_en"] == "…Mio calls LONG. Ride with her or fade her: picks close at :10."  # Lobi takes no side

    env.clock.set(T0 + PICK_MS + 1_000)
    await runner.tick()  # the :10 mark
    env.chain.advance_block(mark=D("60300"))
    env.clock.set(T0 + TALK_AT_MS["m20"] + 1_000)
    await runner.tick()
    m20 = said(env, "m20")
    assert [line["speaker"] for line in m20] == ["mio", "lobi"]  # Mio speaks first; Lobi calls it
    assert m20[0]["text_en"] == "+0.50% since :10. Faders, feeling it yet?" and m20[1]["text_en"] == "…Mio's side is ahead. 30 minutes left."

    env.chain.advance_block(mark=D("59700"))
    env.clock.set(T0 + TALK_AT_MS["m40"] + 1_000)
    await runner.tick()
    assert said(env, "m30") == []  # :30 was never ticked through: not said late
    m40 = said(env, "m40")
    assert [line["speaker"] for line in m40] == ["mio", "lobi"] and m40[1]["text_en"] == "…The faders are ahead. 10 minutes left."

    env.clock.set(T0 + CLOSE_AT_MS + 1_000)
    await runner.tick()
    assert rounds.get_round(env.ctx.db, HOUR).winner == "lobi"
    end = said(env, "close")
    assert [line["speaker"] for line in end] == ["mio", "lobi"] and end[1]["text_en"] == "…The faders beat Mio! -0.50% from :10 to :50."
    await runner.tick()
    assert len(said(env, "close")) == 2  # said once


async def test_a_word_comes_only_in_its_own_minutes(env):
    env = rounds_env(env)
    runner = RoundRunner(env.svc)
    await runner.tick()
    env.clock.set(T0 + TALK_AT_MS["m20"] + rounds.TALK_LATE_MS + 1)
    await runner.tick()
    assert said(env, "m20") == []


async def test_the_model_makes_mios_call_and_lobi_argues_the_other_side(env, monkeypatch):
    env = rounds_env(env)
    fake = talking(env, monkeypatch, FakeTalk(opening={"side": "short", "confidence": 3, "lines": two(first="lobi")}))
    runner = RoundRunner(env.svc)
    await runner.tick()
    await answered()
    assert rounds.get_round(env.ctx.db, HOUR) is None  # Mio has answered, and the next tick opens on it: no picks yet
    with pytest.raises(rounds.PickRefused):
        pick(env, member(env), "long")
    slot, facts = fake.asked[0]
    assert slot == "open" and facts["last_hour_move_pct"] == 0.84 and facts["mark_now"] == 60000.0
    assert facts["hourly_moves_pct_oldest_first"] == [0.85, 0.84] and facts["mio_record_before_this_round"]["wins"] == 0
    assert set(facts) == {"round_utc", "market", "mark_now", "last_hour_move_pct", "hourly_moves_pct_oldest_first", "hourly_closes_oldest_first", "six_hour_high", "six_hour_low", "mio_record_before_this_round"}
    await runner.tick()
    opened = rounds.get_round(env.ctx.db, HOUR)
    assert opened.mio_side == "short" and opened.lobi_side == "long"  # her own call, not the last hour's move
    assert opened.call_source == "ai" and opened.confidence == 3 and opened.basis_pct == D("0.84")
    lines = said(env, "open")
    assert [line["speaker"] for line in lines] == ["mio", "lobi"] and {line["source"] for line in lines} == {"ai"}
    assert lines[1]["text_en"] == "…It ran far. I think it cools off." and lines[1]["emotion"] == "explaining"
    assert len(fake.asked) == 1  # one call for the round, however many wallets watch


@pytest.mark.parametrize("case", ["refused", "slow", "failed", "nothing"])
async def test_a_refused_slow_failed_or_empty_answer_opens_on_the_rule_and_the_fixed_lines(env, monkeypatch, case):
    env = rounds_env(env)
    fake = {
        "refused": FakeTalk(opening={"side": "short", "confidence": 3, "lines": two(mio="Short it, guaranteed!")}),
        "slow": FakeTalk(opening={"side": "short", "confidence": 3, "lines": two()}, hold=True),
        "failed": FakeTalk(fail=True),
        "nothing": FakeTalk(opening=None),
    }[case]
    talking(env, monkeypatch, fake)
    runner = RoundRunner(env.svc)
    await runner.tick()
    await answered()
    if case == "slow":
        await runner.tick()
        assert rounds.get_round(env.ctx.db, HOUR) is None  # still waiting
        env.clock.set(T0 + 5_000 + rounds.TALK_WAIT_MS)
    await runner.tick()
    await answered()
    opened = rounds.get_round(env.ctx.db, HOUR)
    assert opened.mio_side == "long" and opened.call_source == "rule"
    assert said(env, "open")[0]["text_en"] == "Last hour +0.84%. I'm going LONG. Fade me if you dare!"
    assert fake.cancelled is (case == "slow")


async def test_the_model_talks_through_the_round_and_the_one_ahead_speaks_first(env, monkeypatch):
    env = rounds_env(env)
    fake = talking(env, monkeypatch, FakeTalk(opening=None, talk=lambda slot, facts: {"lines": two(first="lobi", mio=f"{slot}: still mine!")}))
    runner = RoundRunner(env.svc)
    await runner.tick()
    await answered()
    await runner.tick()  # opens on the rule: the model had nothing
    member_ = member(env)
    pick(env, member_, "short")
    env.clock.set(T0 + PICK_MS + 1_000)
    await runner.tick()
    env.chain.advance_block(mark=D("60300"))
    env.clock.set(T0 + TALK_AT_MS["m20"] + 1_000)
    await runner.tick()
    await answered()
    await runner.tick()
    slot, facts = fake.asked[-1]
    assert slot == "m20" and facts["leader"] == "mio" and facts["move_since_10_pct"] == 0.5 and facts["minutes_to_close"] == 30
    assert facts["picks"] == {"long": 0, "short": 1} and facts["said_at_open"]["mio"].startswith("Last hour")
    lines = said(env, "m20")
    assert [line["speaker"] for line in lines] == ["mio", "lobi"] and lines[0]["text_en"] == "m20: still mine!" and lines[0]["source"] == "ai"

    env.clock.set(T0 + CLOSE_AT_MS + 1_000)
    await runner.tick()
    await answered()
    await runner.tick()
    slot, facts = fake.asked[-1]
    assert slot == "close" and facts["winner"] == "mio" and facts["move_pct"] == 0.5 and facts["mio_record_with_this_round"]["wins"] == 1
    assert [line["speaker"] for line in said(env, "close")] == ["mio", "lobi"]


def test_only_plain_honest_lines_get_through():
    clean = rounds.clean_line
    assert clean("  Up   0.4% since :10,\tstill mine! ", 220) == "Up 0.4% since :10, still mine!"
    assert clean("line\u0007bell", 220) == "linebell"
    for bad in ("see halotrade.io", "https://x.example", "send to 0xAbCdEf123456", "inj1qqqqqqqqqqqqqqqqqqqqqqqqqqq", "ask @someone",
                "This one is guaranteed!", "risk-free money", "go all-in", "borrow and buy", "무조건 롱이야", "확실해!", "올인 가자", "", "x" * 221, None, 3):
        assert clean(bad, 220) is None, bad
    good = two()
    assert rounds.accept_lines(good) == good
    assert rounds.accept_lines(two(first="lobi"), first="mio") == good
    assert rounds.accept_lines([good[0], good[0]]) is None  # one each
    assert rounds.accept_lines(good[:1]) is None
    assert rounds.accept_lines([{**good[0], "voice": "x"}, good[1]]) is None
    assert rounds.accept_lines([{**good[0], "emotion": "furious"}, good[1]])[0]["emotion"] == "neutral"
    assert rounds.accept_lines([{**good[0], "ko": "가" * 151}, good[1]]) is None
    assert rounds.accept_open({"side": "long", "confidence": 4, "lines": good}) == ("long", 4, good)
    for side, confidence in (("flat", 3), ("long", 0), ("long", 6), ("long", True), ("long", "3"), ("long", 2.5)):
        assert rounds.accept_open({"side": side, "confidence": confidence, "lines": good}) is None
    assert rounds.accept_open({"side": "long", "confidence": 3, "lines": good, "note": "x"}) is None


def test_a_line_tells_a_run_only_as_the_record_has_it():
    fits = rounds.run_fits
    # What the model said at :50 on TEST with one win after a loss, and what replays of it said.
    for told in ("-0.20%! Small drop, but it still counts — and that's two in a row for me.", "-0.20%! 작은 하락이지만 어쨌든 하락이야. 나 연속 두 번 맞혔어!",
                 "Sellers kept the wheel — 50690 down to 50589, that's -0.20%! Streak is at two now.", "숏 맞았어! -0.20%야! 두 번 연속이네 😄",
                 "Short again, and -0.20% from :10 to :50! Streak's at 1 😄", "One in a row now.", "my streak keeps going"):
        assert not fits(told, 1), told
    for told, run in (("Two in a row now 🎉", 2), ("2연승!", 2), ("벌써 3연패…", -3), ("third straight win", 3), ("내리 세 판 이겼어", 3),
                      ("back-to-back wins!", 2), ("my streak keeps going", 3), ("Mio's won 2 in a row", 2)):
        assert fits(told, run), told
    for told, run in (("Three in a row!", 2), ("3연승이야", 2), ("second win in a row", 3), ("back-to-back wins!", 3)):
        assert not fits(told, run), told
    # The market's own runs and plain words are not a record.
    for told in ("Six hours up in a row, I stay with it!", "여섯 시간 연속 상승이야!", "Five red hours in a row — sellers rule.",
                 "It went straight down", "가격이 내리막이야", "Down 0.20% — sellers kept the wheel, just like I said! Nicely read."):
        assert fits(told, 0), told
    good = two()
    assert rounds.accept_lines(good, run=0) == good
    assert rounds.accept_lines(two(mio="That's two in a row for me!"), run=1) is None
    assert rounds.accept_lines(two(mio="That's two in a row for me!"), run=2) is not None
    assert rounds.accept_lines(two(mio="That's two in a row for me!")) is not None  # the opening is not held to it


@pytest.mark.parametrize("before, close_line, source", [
    (None, "That's two in a row for me!", "fixed"),  # one win, told as two: the record already had this round
    ("mio", "That's two in a row for me!", "ai"),
    ("mio", "Three in a row!", "fixed"),
    (None, "Up 0.50%, that one's mine!", "ai"),
])
async def test_a_run_the_record_does_not_have_is_never_said(env, monkeypatch, before, close_line, source):
    env = rounds_env(env)
    lines = {"m20": "Two in a row coming, Lobi!", "close": close_line}
    fake = talking(env, monkeypatch, FakeTalk(opening=None, talk=lambda slot, facts: {"lines": two(mio=lines.get(slot, f"{slot}: still mine!"))}))
    runner = RoundRunner(env.svc)
    await runner.tick()
    await answered()
    await runner.tick()  # opens on the rule: Mio long
    env.clock.set(T0 + PICK_MS + 1_000)
    await runner.tick()
    env.chain.advance_block(mark=D("60300"))
    env.clock.set(T0 + TALK_AT_MS["m20"] + 1_000)
    await runner.tick()
    await answered()
    await runner.tick()
    assert [line["source"] for line in said(env, "m20")] == ["fixed", "fixed"]  # no record at :20, so no run
    if before is not None:
        env.ctx.db.execute("INSERT INTO rounds(id,opened_ms,mio_side,basis_pct,winner) VALUES(?,?,?,?,?)", (HOUR - 1, (HOUR - 1) * HOUR_MS, "long", "0", before))
    env.clock.set(T0 + CLOSE_AT_MS + 1_000)
    await runner.tick()
    await answered()
    await runner.tick()
    slot, facts = fake.asked[-1]
    assert slot == "close" and facts["mio_record_with_this_round"]["streak"] == (2 if before == "mio" else 1)
    assert set(facts["mio_record_with_this_round"]) == {"wins", "losses", "draws", "results_newest_first", "streak"}
    closing = said(env, "close")
    assert {line["source"] for line in closing} == {source}
    if source == "fixed":
        assert closing[0]["text_en"] == "+0.50% from :10 to :50. That one's mine!" and closing[1]["text_en"] == "…Mio wins this one. The riders take it."


def test_mios_record_counts_her_calls_and_her_run(env):
    db = env.ctx.db
    for hour, won in enumerate(("lobi", "mio", "draw", "mio", "mio"), start=1):
        db.execute("INSERT INTO rounds(id,opened_ms,mio_side,basis_pct,winner) VALUES(?,?,?,?,?)", (hour, hour * HOUR_MS, "long", "0", won))
    record = rounds.mio_record(db)
    assert record == {"wins": 3, "losses": 1, "draws": 1, "recent": ["win", "win", "draw", "win", "loss"], "streak": 2}
    assert rounds.mio_record(db, before=5)["streak"] == 1
    db.execute("INSERT INTO rounds(id,opened_ms,mio_side,basis_pct,winner) VALUES(6,0,'long','0','lobi')")
    assert rounds.mio_record(db)["streak"] == -1


async def test_the_debate_has_its_own_daily_budget(env):
    from halo_trade import llm

    env.ctx.settings = replace(env.ctx.settings, rounds_talk_daily_calls=2)
    assert await llm.take_call(env.ctx, llm.SERVICE_USER_ID, "rounds")
    assert await llm.take_call(env.ctx, llm.SERVICE_USER_ID, "rounds")
    assert not await llm.take_call(env.ctx, llm.SERVICE_USER_ID, "rounds")
    assert await llm.take_call(env.ctx, llm.SERVICE_USER_ID, "analyst")  # no other lane pays for it


def test_a_usage_table_from_before_the_rounds_lane_is_rebuilt_with_its_rows(tmp_path):
    path = str(tmp_path / "old.sqlite")
    conn = connect(path)
    conn.execute("DROP TABLE llm_usage")
    conn.execute(
        """CREATE TABLE llm_usage (day_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  lane TEXT NOT NULL CHECK (lane IN ('decision','chat','research','reflect','analyst','studio')), calls INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day_id, user_id, lane))"""
    )
    conn.execute("INSERT INTO llm_usage(day_id,user_id,lane,calls) VALUES(1,0,'studio',7)")
    conn.close()
    reopened = connect(path)
    assert reopened.execute("SELECT calls FROM llm_usage WHERE lane='studio'").fetchone()["calls"] == 7
    reopened.execute("INSERT INTO llm_usage(day_id,user_id,lane,calls) VALUES(1,0,'rounds',1)")
    reopened.close()
    connect(path).close()


async def test_the_round_view_carries_the_lines_the_call_and_mios_record(bench):
    await RoundRunner(bench.app.state.service).tick()
    body = (await bench.client.get("/rounds/now")).json()
    current = body["round"]
    assert current["call"] == {"source": "rule", "confidence": None}
    assert [(line["slot"], line["seq"], line["speaker"], line["source"]) for line in current["lines"]] == [("open", 0, "mio", "fixed"), ("open", 1, "lobi", "fixed")]
    assert current["lines"][0]["en"].startswith("Last hour") and current["lines"][0]["ko"].startswith("지난 1시간")
    assert body["record"] == {"wins": 0, "losses": 0, "draws": 0, "recent": [], "streak": 0}
    assert body["voice"] is False


MIO_VOICE = "MioVoice000000000000001"


def two_packs(tmp_path) -> str:
    """Mio's and Lobi's packs as the server reads them, so these tests need no art."""
    for cid in ("mio", "lobi"):
        folder = tmp_path / cid
        (folder / "art").mkdir(parents=True)
        body = {"id": cid, "name": {"en": cid.title(), "ko": cid}, "renderer": "portrait", "voice_env": f"HALO_VOICE_ID_{cid.upper()}"}
        (folder / "character.json").write_text(json.dumps(body))
    return str(tmp_path)


class FakeVoiceService:
    """The speech service: answers every line with a fake recording and its timing, and counts calls."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        chars = list(json.loads(request.content)["text"])
        return httpx.Response(200, json={
            "audio_base64": base64.b64encode(b"ID3fake-mp3").decode(),
            "alignment": {"characters": chars, "character_start_times_seconds": [i * 0.08 for i in range(len(chars))],
                          "character_end_times_seconds": [(i + 1) * 0.08 for i in range(len(chars))]},
        })


async def test_a_rounds_line_is_spoken_from_its_own_budget_and_once_for_every_viewer(monkeypatch, tmp_path):
    monkeypatch.setenv("HALO_VOICE_ID_MIO", MIO_VOICE)
    bench = Bench(voice_on=True, elevenlabs_api_key="test-key", rounds_voice_daily_chars=200, characters_dir=two_packs(tmp_path))
    service = FakeVoiceService()
    bench.app.state.voice = voice.Voice(bench.ctx, transport=httpx.MockTransport(service))
    await RoundRunner(bench.app.state.service).tick()
    assert (await bench.client.get("/rounds/now")).json()["voice"] is True
    line = rounds.line_of(bench.ctx.db, HOUR, "open", 0)
    spoken = (await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 0, "lang": "en"})).json()
    assert spoken["voice_reason"] is None and spoken["audio"]["mime"] == "audio/mpeg"
    assert json.loads(service.calls[0].content)["text"] == line.en
    again = (await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 0, "lang": "en"})).json()
    assert again["audio"] == spoken["audio"] and len(service.calls) == 1  # every viewer shares one recording
    voice_ = bench.app.state.voice
    assert voice_.used_today(voice.ROUNDS_CHARS_PREFIX) == len(line.en) and voice_.used_today() == 0  # not the owners' cap
    korean = (await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 0, "lang": "ko"})).json()
    assert korean["voice_reason"] is None and json.loads(service.calls[1].content)["text"] == line.ko
    lobi = (await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 1})).json()
    assert lobi["audio"] is None and lobi["voice_reason"] == "NO_VOICE"  # no HALO_VOICE_ID_LOBI here
    missing = await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "m20", "seq": 0})
    assert missing.status_code == 404 and missing.json()["code"] == "LINE_NOT_FOUND"
    bad = await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 0, "text": "say this"})
    assert bad.status_code == 422  # nobody sends words to be spoken


async def test_past_the_rounds_voice_budget_a_line_stays_text(monkeypatch, tmp_path):
    monkeypatch.setenv("HALO_VOICE_ID_MIO", MIO_VOICE)
    bench = Bench(voice_on=True, elevenlabs_api_key="test-key", rounds_voice_daily_chars=5, characters_dir=two_packs(tmp_path))
    bench.app.state.voice = voice.Voice(bench.ctx, transport=httpx.MockTransport(FakeVoiceService()))
    await RoundRunner(bench.app.state.service).tick()
    spoken = (await bench.client.post("/rounds/voice", json={"round_id": HOUR, "slot": "open", "seq": 0})).json()
    assert spoken["audio"] is None and spoken["voice_reason"] == "VOICE_BUDGET"


async def test_with_a_team_list_the_rounds_lines_are_said_only_to_a_listed_wallet(monkeypatch, tmp_path):
    from dataclasses import replace
    monkeypatch.setenv("HALO_VOICE_ID_MIO", MIO_VOICE)
    bench = Bench(voice_on=True, elevenlabs_api_key="test-key", characters_dir=two_packs(tmp_path))
    service = FakeVoiceService()
    bench.app.state.voice = voice.Voice(bench.ctx, transport=httpx.MockTransport(service))
    await RoundRunner(bench.app.state.service).tick()
    wallet = Account.create()
    eth = wallet.address.lower()
    bench.chain.register_account(onboarding.eth_to_inj(eth), onboarding.subaccount_id(eth), D("100"), granted=True)
    proof = await bench.proof(wallet, "onboard")
    proof.pop("_message")
    session = (await bench.client.post("/onboard/verify", json=proof)).json()["session"]
    bench.ctx.settings = replace(bench.ctx.settings, voice_wallets=wallet.address)
    now = (await bench.client.get("/rounds/now")).json()
    assert now["voice"] is True and now["voice_open"] is False  # the page offers Listen to the listed wallet only
    line = {"round_id": HOUR, "slot": "open", "seq": 0, "lang": "en"}
    anyone = (await bench.client.post("/rounds/voice", json=line)).json()
    assert anyone["audio"] is None and anyone["voice_reason"] == "VOICE_OFF" and service.calls == []
    listed = (await bench.client.post("/rounds/voice", json={**line, "eth_address": wallet.address, "session": session})).json()
    assert listed["audio"] is not None
    status = (await bench.client.post("/onboard/status", json={"eth_address": wallet.address, "session": session})).json()
    assert status["voice"] is True


async def test_each_wallet_has_a_record_against_mio_and_the_boards_rank_them(env):
    db = env.ctx.db
    hunter, _ = env.add_user("100", status="paused")
    rider, _ = env.add_user("100", status="active")
    for hour, mio, winner in ((1, "long", "lobi"), (2, "short", "mio"), (3, "long", "lobi"), (4, "long", None)):
        db.execute("INSERT INTO rounds(id, opened_ms, mio_side, basis_pct, winner) VALUES(?,?,?,?,?)", (hour, hour, mio, "0.5", winner))
    def picked(user, hour, side, status="closed"):
        db.execute("INSERT INTO round_picks(round_id, user_id, side, status, picked_ms) VALUES(?,?,?,?,?)", (hour, user.id, side, status, hour))
    picked(hunter, 1, "short")  # faded Mio and the faders won: beat her
    picked(hunter, 2, "long")  # faded and lost
    picked(hunter, 3, "short")  # beat her again
    picked(hunter, 4, "short", status="entered")  # not judged yet
    picked(rider, 2, "short")  # rode with Mio and she won
    picked(rider, 3, "long")  # rode and lost
    assert rounds.battle_record(db, hunter.id) == {"played": 3, "beat_mio": 2, "won_with_mio": 0, "volume_usd": "0.00"}
    assert rounds.battle_record(db, rider.id) == {"played": 2, "beat_mio": 0, "won_with_mio": 1, "volume_usd": "0.00"}
    board = rounds.leaderboard(db)
    assert board["hunters"] == [{"wallet": "0xeth1…eth1", "wins": 2}]
    assert board["crew"] == [{"wallet": "0xeth2…eth2", "wins": 1}]
    views = {p.round_id: p.battle() for p in rounds.picks_of(db, hunter.id)}
    assert views == {4: None, 3: "beat", 2: "lost", 1: "beat"}
