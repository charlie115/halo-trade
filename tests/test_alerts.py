"""Operator alerts reach the operator: as JSON to a webhook, and in plain words to a Telegram chat
through the service's own bot. Nothing is marked sent until every receiver took it, a backlog goes
as one summary, and the bot's token never reaches a log."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging

import httpx
import pytest

from halo_trade import alerts
from halo_trade.config import Settings
from halo_trade.startup import ConfigError, validate_settings
from tests.tg_helpers import TOKEN

HOUR_MS = 3_600_000
CHAT = "424242"


class Receiver:
    """Answers every post with `status`, and keeps what was sent where."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.posts: list[tuple[str, dict]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.posts.append((str(request.url), json.loads(request.content)))
        return httpx.Response(self.status, json={"ok": self.status == 200})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def texts(self) -> list[str]:
        return [body["text"] for url, body in self.posts if url.endswith("/sendMessage")]


def configure(env, **changes) -> None:
    env.ctx.settings = dataclasses.replace(env.ctx.settings, **changes)


def telegram_on(env) -> None:
    configure(env, telegram_bot_token=TOKEN, alert_telegram_chat=CHAT, network="testnet")


def unsent(env) -> int:
    return env.ctx.db.execute("SELECT COUNT(*) FROM alerts WHERE sent_ms IS NULL").fetchone()[0]


async def test_nothing_is_sent_or_marked_without_a_receiver(env):
    await alerts.raise_alert(env.ctx, level="critical", kind="flatten", detail="intent=3", user_id=None, dedupe_key="a")
    receiver = Receiver()
    assert await alerts.flush(env.ctx, client=receiver.client()) == 0
    assert receiver.posts == [] and unsent(env) == 1
    # A chat named without the bot that would send there is no receiver either.
    configure(env, alert_telegram_chat=CHAT, telegram_bot_token="")
    assert await alerts.flush(env.ctx, client=receiver.client()) == 0


async def test_an_alert_reaches_the_operators_chat_in_plain_words(env):
    telegram_on(env)
    await alerts.raise_alert(env.ctx, level="critical", kind="stop_missing", user_id=7, detail="intent=12 stage=protected", dedupe_key="a")
    await alerts.raise_alert(env.ctx, level="warning", kind="take_failed", user_id=7, detail="intent=12 code=5", dedupe_key="b")
    receiver = Receiver()
    assert await alerts.flush(env.ctx, client=receiver.client()) == 2
    (url, ring), (_, quiet) = receiver.posts
    assert url == f"{alerts.TELEGRAM_API}/bot{TOKEN}/sendMessage"
    assert ring["chat_id"] == CHAT and quiet["chat_id"] == CHAT
    lines = ring["text"].split("\n")
    assert lines[0] == "\U0001F534 HaloTrade testnet: 손절 주문이 없는 포지션"
    assert lines[1] == "stop_missing 지갑 #7 intent=12 stage=protected"
    assert lines[2].endswith(" UTC)") and " KST (" in lines[2]
    assert lines[3].startswith("할 일: ")
    # Only a critical one rings; a warning arrives quietly.
    assert ring["disable_notification"] is False and quiet["disable_notification"] is True
    assert quiet["text"].startswith("\U0001F7E1 HaloTrade testnet: 익절 주문을 걸지 못함")
    assert unsent(env) == 0
    assert await alerts.flush(env.ctx, client=receiver.client()) == 0 and len(receiver.posts) == 2


def test_the_time_is_the_operators_clock_then_utc():
    # 2026-11-30 06:20 UTC is 15:20 in Seoul.
    text = alerts.alert_text({"level": "critical", "kind": "watcher_stale", "user_id": None, "detail": "heartbeat_age_ms=61000", "created_ms": 1_796_019_600_000}, "testnet")
    assert text.split("\n")[1:3] == ["watcher_stale heartbeat_age_ms=61000", "11-30 15:20 KST (06:20 UTC)"]
    # A kind with no words of its own still says what it is.
    other = alerts.alert_text({"level": "info", "kind": "something_new", "user_id": None, "detail": "", "created_ms": 0}, "mainnet")
    assert other.split("\n")[0] == "⚪ HaloTrade mainnet: something_new" and other.endswith("RUNBOOK 8장 참고")


def test_every_kind_the_service_raises_has_words():
    import re
    from pathlib import Path

    source = "\n".join(path.read_text() for path in Path(alerts.__file__).parent.rglob("*.py"))
    raised = set()
    for call in re.finditer(r"raise_alert\(", source):
        found = re.search(r'kind="([a-z_]+)"', source[call.end():call.end() + 400])
        if found:
            raised.add(found.group(1))
    assert {"stop_missing", "watcher_stale", "flatten"} <= raised
    assert raised <= set(alerts.MEANINGS), raised - set(alerts.MEANINGS)


async def test_a_refused_alert_stays_unsent_and_the_next_round_tries_again(env, caplog):
    telegram_on(env)
    for key in ("a", "b"):
        await alerts.raise_alert(env.ctx, level="critical", kind="flatten", detail=f"intent={key}", dedupe_key=key)
    down = Receiver(status=500)
    with caplog.at_level(logging.WARNING, logger="halo_trade.alerts"):
        assert await alerts.flush(env.ctx, client=down.client()) == 0
    assert len(down.posts) == 1 and unsent(env) == 2  # the round stops at the first refusal, in order
    assert "refused: http 500" in caplog.text
    up = Receiver()
    assert await alerts.flush(env.ctx, client=up.client()) == 2
    assert [text.split("\n")[1] for text in up.texts()] == ["flatten intent=a", "flatten intent=b"]


async def test_the_bots_token_never_reaches_the_log(env, caplog):
    telegram_on(env)
    await alerts.raise_alert(env.ctx, level="critical", kind="flatten", detail="intent=1", dedupe_key="a")

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not reach {request.url}", request=request)

    with caplog.at_level(logging.DEBUG):
        assert await alerts.flush(env.ctx, client=httpx.AsyncClient(transport=httpx.MockTransport(broken))) == 0
    assert "failed: ConnectError" in caplog.text and TOKEN not in caplog.text and unsent(env) == 1


async def test_a_backlog_goes_as_one_summary_then_the_fresh_ones_one_by_one(env):
    telegram_on(env)
    for index in range(3):
        await alerts.raise_alert(env.ctx, level="critical", kind="grantee_low_gas", detail=f"inj=0.0{index}", dedupe_key=f"old{index}")
        env.clock.advance(HOUR_MS)
    await alerts.raise_alert(env.ctx, level="warning", kind="take_failed", detail="intent=1", dedupe_key="older-kind")
    env.clock.advance(2 * 24 * HOUR_MS)
    await alerts.raise_alert(env.ctx, level="critical", kind="flatten", detail="intent=9", dedupe_key="new")
    receiver = Receiver()
    assert await alerts.flush(env.ctx, client=receiver.client()) == 5
    summary, fresh = receiver.texts()
    assert summary.split("\n")[:2] == ["⚪ HaloTrade testnet: 보내지 못한 지난 경보 4건", "grantee_low_gas 3건, take_failed 1건"]
    assert "가장 오래된 것" in summary and receiver.posts[0][1]["disable_notification"] is True
    assert fresh.split("\n")[1] == "flatten intent=9"
    assert unsent(env) == 0


async def test_the_webhook_still_gets_each_row_as_json_and_both_receivers_must_take_it(env):
    hook = "https://hooks.example.org/halo"
    configure(env, alert_webhook=hook, telegram_bot_token=TOKEN, alert_telegram_chat=CHAT)
    await alerts.raise_alert(env.ctx, level="critical", kind="tx_unknown", user_id=2, detail="purpose=entry", dedupe_key="a")
    receiver = Receiver()
    assert await alerts.flush(env.ctx, client=receiver.client()) == 1
    (first_url, first), (second_url, _) = receiver.posts
    assert first_url == hook and first == {"level": "critical", "kind": "tx_unknown", "user_id": 2, "detail": "purpose=entry", "created_ms": first["created_ms"]}
    assert second_url.endswith("/sendMessage")

    await alerts.raise_alert(env.ctx, level="critical", kind="tx_unknown", user_id=2, detail="purpose=close", dedupe_key="b")

    def telegram_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if str(request.url) == hook else 502, json={})

    assert await alerts.flush(env.ctx, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram_down))) == 0
    assert unsent(env) == 1  # the webhook took it, Telegram did not: it goes again next round


async def test_the_watchdog_sends_its_own_alert_when_the_watcher_is_stuck(env, monkeypatch):
    telegram_on(env)
    receiver = Receiver()
    real = httpx.AsyncClient
    monkeypatch.setattr(alerts.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.MockTransport(receiver.handle)))
    configure(env, watch_interval_s=1)
    env.ctx.db.execute("INSERT OR REPLACE INTO system_state(key,value) VALUES(?,?)", (alerts.HEARTBEAT_KEY, str(env.clock() - 5 * 60_000)))
    stop = asyncio.Event()
    task = asyncio.create_task(env.watcher.watchdog(stop))
    for _ in range(40):
        if receiver.posts:
            break
        await asyncio.sleep(0.1)
    stop.set()
    await task
    assert receiver.texts() and receiver.texts()[0].startswith("\U0001F534 HaloTrade testnet: 감시자가 60초 넘게 멈춤")


def test_the_chat_setting_is_checked_at_startup(caplog):
    with pytest.raises(ConfigError, match="send /chatid to the bot"):
        validate_settings(Settings(alert_telegram_chat="@operator", telegram_bot_token=TOKEN, telegram_webhook_secret="s" * 40))
    with pytest.raises(ConfigError, match="needs HALO_TELEGRAM_BOT_TOKEN"):
        validate_settings(Settings(alert_telegram_chat=CHAT, telegram_bot_token=""))
    with caplog.at_level(logging.WARNING, logger="halo_trade.startup"):
        validate_settings(Settings(alert_telegram_chat=CHAT, telegram_bot_token=TOKEN, telegram_webhook_secret="s" * 40))
    assert "nobody is notified" not in caplog.text
    with caplog.at_level(logging.WARNING, logger="halo_trade.startup"):
        validate_settings(Settings(alert_telegram_chat="-1001234", telegram_bot_token=TOKEN, telegram_webhook_secret="s" * 40))
