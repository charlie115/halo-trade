"""What the agent was told in chat (HALO_CHAT_ACTS): the owner's rule for its own trading, and what it
says back in the chat when it trades.

The rule is one short line with an end time, such as "sit out until the CPI release", kept in
`system_state` per wallet. The decision lane reads it as the owner's guidance; it can make the agent
hold, close or prefer a side, never enter where the strategy's setup does not. Setting it wakes the
agent, so the next decision follows it at once.

Events are the agent's own lines about its trades ("I opened a long at ..."), written by the server
from the trade's numbers into `chat_events`, so the chat shows what happened and the model knows it.
Nothing here is written by a model.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .context import AppContext
from .txmachine import transaction

logger = logging.getLogger(__name__)

MAX_CHARS = 200
MAX_HOURS = 168
DEFAULT_HOURS = 24
HOUR_MS = 3_600_000


def key(user_id: int) -> str:
    return f"guidance:{user_id}"


def read(ctx: AppContext, user_id: int) -> Optional[dict[str, Any]]:
    """The rule in force, `{text, until_ms, set_ms}`, or None when there is none or it has ended."""
    row = ctx.db.execute("SELECT value FROM system_state WHERE key=?", (key(user_id),)).fetchone()
    if row is None:
        return None
    try:
        rule = json.loads(row["value"])
    except ValueError:
        return None
    if not isinstance(rule, dict) or not isinstance(rule.get("text"), str) or not isinstance(rule.get("until_ms"), int):
        return None
    return rule if rule["until_ms"] > ctx.clock() else None


async def write(ctx: AppContext, user_id: int, text: str, hours: float) -> dict[str, Any]:
    """Keeps the rule for `hours` and brings the agent's next decision forward. Empty text clears it."""
    now = ctx.clock()
    rule = {"text": text, "until_ms": now + int(hours * HOUR_MS), "set_ms": now}
    async with ctx.db_lock:
        with transaction(ctx.db) as conn:
            if text:
                conn.execute(
                    "INSERT INTO system_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key(user_id), json.dumps(rule)),
                )
            else:
                conn.execute("DELETE FROM system_state WHERE key=?", (key(user_id),))
            conn.execute("UPDATE strategies SET next_run_ms=?, wake_reason='owner', updated_ms=? WHERE user_id=?", (now, now, user_id))
    return rule


async def tell(ctx: AppContext, user_id: int, text: str) -> None:
    """One line from the agent in the owner's chat. Only with HALO_CHAT_ACTS, and never in a trade's way."""
    if not ctx.settings.chat_acts or not text:
        return
    try:
        async with ctx.db_lock:
            with transaction(ctx.db) as conn:
                conn.execute("INSERT INTO chat_events(user_id,content,created_ms) VALUES(?,?,?)", (user_id, text[:500], ctx.clock()))
    except Exception:
        logger.exception("chat event for user %s failed", user_id)


def asked_in_chat(ctx: AppContext, user_id: int, opening: bool, within_ms: int = 5 * 60_000) -> bool:
    """True when the latest open (or close) on record came from the owner's chat: the chat has already
    said what it did, so the same news is not said twice."""
    which = "stop_atr IS NOT NULL" if opening else "stop_atr IS NULL"
    row = ctx.db.execute(
        f"SELECT trigger FROM agent_decisions WHERE user_id=? AND created_ms>=? AND outcome IN ('unknown','entered','closed') AND {which} ORDER BY id DESC LIMIT 1",
        (user_id, ctx.clock() - within_ms),
    ).fetchone()
    return row is not None and row["trigger"] == "owner"
