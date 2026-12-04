"""Operator alerts. Stored in `alerts`, then sent to whoever is configured to receive them: a webhook
(`HALO_ALERT_WEBHOOK`, the row as JSON) and the operator's Telegram chat through the service's own bot
(`HALO_ALERT_TELEGRAM_CHAT`, the row in plain words with what to do).

Details are codes and numbers only: never chain raw logs or anything a third party wrote. A row is
marked sent once every configured receiver took it; one that refuses stops the round, and the round
is tried again on the next watcher tick. Rows that waited more than a day (a receiver was down, or
none was configured yet) go as one summary, not one message each.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

import httpx

from .context import AppContext
from .txmachine import transaction

logger = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_S = 5.0
HEARTBEAT_KEY = "watcher_heartbeat_ms"
HEARTBEAT_STALE_MS = 60_000
STALE_MS = 24 * 3_600_000  # older than this when first sent: counted in one summary
TELEGRAM_API = "https://api.telegram.org"
KST = timezone(timedelta(hours=9))

# What each kind means and what to do, for the operator's chat. The full table is RUNBOOK section 8.
MEANINGS: dict[str, tuple[str, str]] = {
    "stop_missing": ("손절 주문이 없는 포지션", "감시자가 손절을 다시 걸거나 청산하는 중. 반복되면 ops.py pause 후 체인 접근과 가스 확인"),
    "flatten": ("손절을 못 걸어 포지션을 시장가로 정리함", "txs.raw_log에서 손절이 실패한 이유 확인. 반복되면 pause"),
    "tx_unknown": ("서명한 거래의 결과를 2분 넘게 모름", "그동안 새 거래 서명이 모두 멈춤. 노드와 체인 상태 확인. 손으로 다시 보내지 말 것"),
    "watcher_stale": ("감시자가 60초 넘게 멈춤", "포지션 보호가 멈춘 상태. 서버 로그 확인 후 server 재시작"),
    "grant_lost": ("지갑의 거래 권한이 사라짐", "그 지갑은 새 진입이 막힘. 사용자에게 페이지에서 권한을 다시 주라고 안내"),
    "grantee_low_gas": ("서버 키의 INJ(가스)가 부족함", "새 진입이 막힘. 서버 키에 INJ 충전"),
    "close_failed": ("청산을 세 번 시도했지만 체결되지 않음", "손절은 체인에 남아 있음. 호가 깊이와 txs.raw_log 확인"),
    "take_failed": ("익절 주문을 걸지 못함", "급하지 않음. 손절은 걸려 있음"),
    "archive_disk_low": ("시장 기록용 디스크 공간 부족", "기록만 멈추고 거래는 영향 없음. 공간 확보"),
    "app_backup_stale": ("앱 DB 백업이 3시간 넘게 안 됨", "거래는 영향 없음. app-backup 로그 확인 후 재시작"),
    "agent_no_decision": ("에이전트가 연달아 결정을 내지 못함", "LLM 키와 한도, 시장 데이터 확인"),
    "chain_throttled": ("Injective 노드가 요청을 제한함", "계속되면 HALO_CHAIN_RPS와 노드 상태 확인"),
    "chain_stream_down": ("체인 스트림이 10분 넘게 끊김", "거래·감시는 계속됨(모든 조회를 직접 함). 조회가 늘어 노드 제한에 걸릴 수 있음. HALO_CHAIN_STREAM_GRPC와 노드 상태 확인"),
    "inflow_check": ("다른 체인에서 가져오던 USDC가 확인되지 않음", "돈은 사용자 지갑이나 경로 서비스에 있음(우리가 맡은 적 없음). RUNBOOK의 가져오기 항목대로 양쪽 거래 기록 확인 후 사용자에게 안내"),
    "inflow_unseen": ("가져오기 거래를 출발 체인에서 30분 넘게 못 찾음(교체 거래도 없음)", "지갑이 거래를 취소했으면 돈은 지갑에 그대로임. 출발 체인 탐색기에서 이 지갑이 그 시각 경로 계약으로 보낸 거래가 있는지 확인. 있으면 RUNBOOK의 가져오기 항목대로 처리"),
    "bridge_lifi_limited": ("LI.FI가 너무 자주 물었다며 견적을 거절함(10분 쉼)", "그동안 LI.FI 경로(빠른 길·USDT·ETH)는 '잠시 뒤 다시'로 보임. key=no면 portal.li.fi에서 무료 키를 받아 HALO_BRIDGE_LIFI_KEY에 넣을 것"),
    "telegram_notice_dropped": ("사용자에게 보낼 텔레그램 알림을 버림", "봇과 텔레그램 상태 확인"),
}
MARKS = {"critical": "\U0001F534", "warning": "\U0001F7E1", "warn": "\U0001F7E1"}


async def raise_alert(
    ctx: AppContext,
    *,
    level: str,
    kind: str,
    detail: str = "",
    user_id: Optional[int] = None,
    dedupe_key: Optional[str] = None,
) -> None:
    now = ctx.clock()
    async with ctx.db_lock:
        with transaction(ctx.db) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO alerts (level, kind, user_id, detail, dedupe_key, created_ms) VALUES (?,?,?,?,?,?)",
                (level, kind, user_id, detail, dedupe_key, now),
            )
    logger.warning("alert level=%s kind=%s user=%s %s", level, kind, user_id, detail)


def _when(ms: int) -> str:
    """The operator's clock first, then UTC: "11-30 15:20 KST (06:20 UTC)"."""
    at = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return f"{at.astimezone(KST):%m-%d %H:%M} KST ({at:%H:%M} UTC)"


def alert_text(alert: dict[str, Any], network: str) -> str:
    """One alert in plain words, for the operator's chat."""
    meaning, todo = MEANINGS.get(alert["kind"], (alert["kind"], "RUNBOOK 8장 참고"))
    facts = " ".join(part for part in (alert["kind"], "" if alert["user_id"] is None else f"지갑 #{alert['user_id']}", alert["detail"]) if part)
    return "\n".join((
        f"{MARKS.get(alert['level'], '⚪')} HaloTrade {network}: {meaning}",
        facts,
        _when(alert["created_ms"]),
        f"할 일: {todo}",
    ))


def backlog_text(alerts: Sequence[dict[str, Any]], network: str) -> str:
    counts = Counter(alert["kind"] for alert in alerts)
    kinds = ", ".join(f"{kind} {count}건" for kind, count in counts.most_common())
    oldest = min(alert["created_ms"] for alert in alerts)
    return "\n".join((
        f"⚪ HaloTrade {network}: 보내지 못한 지난 경보 {len(alerts)}건",
        kinds,
        f"가장 오래된 것 {_when(oldest)}. 모두 서버의 alerts 표에 있음.",
    ))


def _as_json(alert: dict[str, Any]) -> dict[str, Any]:
    return {key: alert[key] for key in ("level", "kind", "user_id", "detail", "created_ms")}


def _backlog_json(alerts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(alert["kind"] for alert in alerts)
    detail = "count={} {}".format(len(alerts), " ".join(f"{kind}={count}" for kind, count in counts.most_common()))
    return {"level": "info", "kind": "backlog", "user_id": None, "detail": detail, "created_ms": min(alert["created_ms"] for alert in alerts)}


def configured(ctx: AppContext) -> bool:
    settings = ctx.settings
    return bool(settings.alert_webhook) or bool(settings.alert_telegram_chat and settings.telegram_bot_token)


async def _post(http: httpx.AsyncClient, receiver: str, url: str, body: dict[str, Any]) -> bool:
    try:
        response = await http.post(url, json=body)
    except httpx.HTTPError as exc:
        # The type only: the Telegram URL carries the bot's token.
        logger.warning("alert delivery to the %s failed: %s", receiver, type(exc).__name__)
        return False
    if not 200 <= response.status_code < 300:
        logger.warning("alert delivery to the %s was refused: http %s", receiver, response.status_code)
        return False
    return True


async def _deliver(ctx: AppContext, http: httpx.AsyncClient, alert: dict[str, Any], backlog: Optional[Sequence[dict[str, Any]]] = None) -> bool:
    """Sends one alert, or one summary of `backlog`, to every receiver. False when any refused."""
    settings = ctx.settings
    if settings.alert_webhook:
        body = _backlog_json(backlog) if backlog else _as_json(alert)
        if not await _post(http, "webhook", settings.alert_webhook, body):
            return False
    if settings.alert_telegram_chat and settings.telegram_bot_token:
        text = backlog_text(backlog, settings.network) if backlog else alert_text(alert, settings.network)
        body = {
            "chat_id": settings.alert_telegram_chat,
            "text": text,
            "disable_web_page_preview": True,
            "disable_notification": bool(backlog) or alert["level"] != "critical",  # only a critical one rings
        }
        if not await _post(http, "telegram", f"{TELEGRAM_API}/bot{settings.telegram_bot_token}/sendMessage", body):
            return False
    return True


async def _mark_sent(ctx: AppContext, ids: Sequence[int]) -> None:
    async with ctx.db_lock:
        with transaction(ctx.db) as conn:
            conn.executemany("UPDATE alerts SET sent_ms=? WHERE id=?", [(ctx.clock(), alert_id) for alert_id in ids])


def _lock(ctx: AppContext) -> asyncio.Lock:
    """One send at a time, so the watcher and its watchdog never post the same row twice."""
    lock = getattr(ctx, "alerts_lock", None)
    if lock is None:
        lock = ctx.alerts_lock = asyncio.Lock()
    return lock


async def flush(ctx: AppContext, *, client: Optional[httpx.AsyncClient] = None) -> int:
    """Sends unsent alerts to every configured receiver. Returns how many rows went out."""
    if not configured(ctx):
        return 0
    async with _lock(ctx):
        rows = [dict(row) for row in ctx.db.execute("SELECT * FROM alerts WHERE sent_ms IS NULL ORDER BY id").fetchall()]
        if not rows:
            return 0
        now = ctx.clock()
        old = [row for row in rows if now - row["created_ms"] > STALE_MS]
        fresh = [row for row in rows if now - row["created_ms"] <= STALE_MS]
        owned = client is None
        http = client or httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_S)
        sent = 0
        try:
            if old:
                if not await _deliver(ctx, http, old[0], backlog=old):
                    return 0
                await _mark_sent(ctx, [row["id"] for row in old])
                sent += len(old)
            for row in fresh:
                if not await _deliver(ctx, http, row):
                    break
                await _mark_sent(ctx, [row["id"]])
                sent += 1
        finally:
            if owned:
                await http.aclose()
        return sent


def heartbeat_age_ms(ctx: AppContext) -> Optional[int]:
    row = ctx.db.execute("SELECT value FROM system_state WHERE key=?", (HEARTBEAT_KEY,)).fetchone()
    return None if row is None else ctx.clock() - int(row["value"])


async def check_watcher_heartbeat(ctx: AppContext, *, stale_ms: int = HEARTBEAT_STALE_MS) -> bool:
    """Raise a critical alert if the watcher heartbeat is stale. Returns True when stale."""
    age = heartbeat_age_ms(ctx)
    if age is None or age < stale_ms:
        return False
    bucket = ctx.clock() // stale_ms
    await raise_alert(
        ctx,
        level="critical",
        kind="watcher_stale",
        detail=f"heartbeat_age_ms={age}",
        dedupe_key=f"watcher_stale:{bucket}",
    )
    return True
