"""Making a strategy by talking: `POST /strategies/studio`, and `POST /strategies/studio/try` without a wallet.

A visitor, or a signed-in wallet (no deposit, no agent), says what it wants in its own words, and a model turns that
into choices off the same fixed menus as the settings editor. The model can do two things and
nothing else:

  propose_rules   change rows of the draft, checked here against the menus (tuning.apply). The page
                  shows the result: the draft as chips, its replay, and Publish.
  note_missing    keep, in a few words, a request the menus cannot do, so the next parts to build are
                  chosen from what people asked for. The wallet is not kept with it.

It never sees or sets a limit (they are each applier's own), never reads a wallet, and is told to
state no result: the numbers on the page come from the replay, not from it. The page holds the
conversation and sends it back each time; the server keeps none of it.

Costs are bounded twice: each wallet has `chat_daily_limit` messages a day here, and all of them
together `studio_daily_calls` model calls a day (llm lane "studio"). A visitor with no wallet gets
GUEST_DAILY_PER_CLIENT messages a day per address (kept only as a hash) and GUEST_PER_MIN a minute, and
all visitors together `studio_guest_daily`; past those, "STUDIO_SIGN_IN" asks for a wallet to go on.

No `from __future__ import annotations` here: `_denied` hands FastAPI the onboarding module's names
to read a route's types by, so the request models below must be classes, not strings.
"""
import json
import logging
from typing import Any, Literal, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from . import llm as llm_lane, tuning as tunings
from .account_view import clean_text
from .contracts import ErrorCode
from .context import AppContext
from .limits import rejected
from .llm import SERVICE_USER_ID, LLMError
from .onboarding import NO_STORE, SessionIn, _client_key, _ctx, _denied, _Deny, _limiter, _network, _require_session, _sha256, _Strict, _write_tx, eth_to_inj
from .strategies import PRESETS

logger = logging.getLogger(__name__)
router = APIRouter()

MESSAGES_PER_MIN = 12  # per session
GUEST_PER_MIN = 6  # per address, without a wallet
GUEST_DAILY_PER_CLIENT = 10
GUESTS_KEY = "guests"  # studio_usage's row for every visitor together (its other rows are wallets or "guest:<hash>")
TEXT_CHARS = 600
HISTORY_TURNS = 8
HISTORY_CHARS = 1000
REPLY_CHARS = 700
STEPS = 3  # model calls for one message: a tool call or two, then the words
MAX_CHANGES = 8
REQUEST_CHARS = 200
DAY_MS = 86_400_000
# The rows a strategy is made of. The limits (risk.*) are never here: each applier keeps their own.
RULE_FIELDS = (
    "direction", "stop_atr", "take_profit_atr", "extend_target",
    *(f"checks.{name}" for name in ("stretched", "volatility", "fomc", "funding", "higher_timeframe")),
    "interval_s",
)

FALLBACK_CHANGED = "Done. The card shows it."
FALLBACK_EMPTY = "I could not answer that. Try saying it another way."


class StudioTurn(_Strict):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=HISTORY_CHARS)


class StudioIn(SessionIn):
    text: str = Field(min_length=1, max_length=TEXT_CHARS)
    preset: str = Field(max_length=32)
    tuning: dict[str, Any]  # the draft as the page has it; checked against the menus before anything else
    history: list[StudioTurn] = Field(default_factory=list, max_length=HISTORY_TURNS)


class StudioTryIn(_Strict):
    """The same message from a visitor with no wallet."""

    text: str = Field(min_length=1, max_length=TEXT_CHARS)
    preset: str = Field(max_length=32)
    tuning: dict[str, Any]
    history: list[StudioTurn] = Field(default_factory=list, max_length=HISTORY_TURNS)


def _tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


TOOLS = [
    _tool(
        "propose_rules",
        "Change the draft strategy on the person's screen. Give only the rows to change, with a field id "
        "and one of its choice values from the menus. Give `strategy` to switch to another preset first.",
        {
            "type": "object",
            "properties": {
                "strategy": {"type": "string", "enum": list(PRESETS)},
                "changes": {
                    "type": "array",
                    "maxItems": MAX_CHANGES,
                    "items": {
                        "type": "object",
                        "properties": {"field": {"type": "string", "enum": list(RULE_FIELDS)}, "value": {"type": "string", "maxLength": 40}},
                        "required": ["field", "value"],
                        "additionalProperties": False,
                    },
                },
            },
            "additionalProperties": False,
        },
    ),
    _tool(
        "note_missing",
        "Keep a request the menus cannot do, in a few plain words, so the team can build it later.",
        {"type": "object", "properties": {"request": {"type": "string", "maxLength": REQUEST_CHARS}}, "required": ["request"], "additionalProperties": False},
    ),
]


def _rule_rows(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> list[dict[str, Any]]:
    """The editor's rows for the rules, each with its id, label, value now and every choice."""
    return [row for row in tunings.rows(preset, tuning, ctx.settings) if row["field"] in RULE_FIELDS]


def _system(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> dict[str, str]:
    presets = "\n".join(f"- {item.id}: {item.name}. {item.summary}" for item in PRESETS.values())
    rows = llm_lane.dumps([{"field": row["field"], "label": row["label"], "now": row["value"], "choices": row["choices"]} for row in _rule_rows(ctx, preset, tuning)])
    content = (
        "You help someone make a trading strategy for HaloTrade's AI agent, which trades the BTC/USDC perpetual on Injective. "
        "A strategy is one of three presets with its rule settings, picked only from fixed menus. You cannot invent rules, "
        "numbers or choices.\n\n"
        f"The presets:\n{presets}\n\n"
        f"The draft now is the {PRESETS[preset].name} preset with these rows:\n<rows>\n{rows}\n</rows>\n\n"
        "How to work:\n"
        "- When they ask for a change, call propose_rules with only the rows to change, using the field ids and choice values above. "
        "To move to another preset, give `strategy` in the same call.\n"
        "- If what they ask cannot be done with these menus (another coin, an indicator not listed, a number between two choices, "
        "position size, leverage, a profit target in money), call note_missing with their request in a few words, say plainly it is "
        "not available yet, and offer the nearest choice on the menus if one fits.\n"
        "- Never state results, returns, win rates or any figure about how it did or will do, and never promise profit. The page "
        "shows a replay of the rules next to the card.\n"
        "- Limits (max loss per trade, daily loss limit, leverage) are not part of a strategy: whoever applies it keeps their own.\n"
        "- Answer in the language they write in, in at most three short sentences of plain words. No markdown, no lists."
    )
    return {"role": "system", "content": content}


def _parse(arguments: str) -> Optional[dict[str, Any]]:
    parsed = llm_lane.strict_json(arguments or "{}")
    return parsed if isinstance(parsed, dict) else None


class _Draft:
    def __init__(self, preset: str, tuning: dict[str, Any]) -> None:
        self.preset = preset
        self.tuning = tuning
        self.changed = False
        self.noted = False


def _propose(ctx: AppContext, draft: _Draft, args: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A change to the draft, checked against the menus. What the model is told back, in our words only."""
    if args is None:
        return {"ok": False, "error": "BAD_ARGUMENTS"}
    preset = args.get("strategy") or draft.preset
    if not isinstance(preset, str) or preset not in PRESETS:
        return {"ok": False, "error": "BAD_STRATEGY", "allowed": list(PRESETS)}
    wanted = args.get("changes") or []
    if not isinstance(wanted, list) or len(wanted) > MAX_CHANGES:
        return {"ok": False, "error": "BAD_CHANGES"}
    changes: list[tuple[str, Any]] = []
    for item in wanted:
        if not isinstance(item, dict) or item.get("field") not in RULE_FIELDS or item.get("value") is None:
            return {"ok": False, "error": "NOT_ON_THE_MENU", "detail": "only the rule rows listed can change"}
        changes.append((item["field"], item["value"]))
    base = draft.tuning if preset == draft.preset else tunings.switched(preset, draft.tuning, ctx.settings)
    try:
        proposed = tunings.apply(preset, base, changes, ctx.settings)
    except tunings.TuningError as error:
        return {"ok": False, "error": "NOT_ON_THE_MENU", "detail": str(error), "rows": _rule_rows(ctx, preset, base)}
    changed = [row for row in tunings.difference(draft.preset, draft.tuning, preset, proposed, ctx.settings) if row["field"] in RULE_FIELDS]
    if preset == draft.preset and not changed:
        return {"ok": False, "error": "NO_CHANGE", "detail": "The draft already has these choices."}
    draft.preset, draft.tuning, draft.changed = preset, proposed, True
    return {"ok": True, "card_shown": True, "strategy": preset, "changes": changed}


async def _note(ctx: AppContext, draft: _Draft, args: Optional[dict[str, Any]]) -> dict[str, Any]:
    request = " ".join(clean_text((args or {}).get("request")).split())[:REQUEST_CHARS]
    if not request:
        return {"ok": False, "error": "BAD_ARGUMENTS"}
    if not draft.noted:  # one a message: a model in a loop cannot fill the table
        async with _write_tx(ctx) as db:
            db.execute("INSERT INTO studio_requests(request, preset, created_ms) VALUES (?,?,?)", (request, draft.preset, ctx.clock()))
        draft.noted = True
    return {"ok": True, "noted": True}


async def _take_message(ctx: AppContext, eth: str) -> Optional[int]:
    """Count one message for this wallet today. None when its day is used up; else how many are left."""
    day = ctx.clock() // DAY_MS
    async with _write_tx(ctx) as db:
        row = db.execute("SELECT messages FROM studio_usage WHERE day_id=? AND eth_address=?", (day, eth)).fetchone()
        used = row["messages"] if row else 0
        if used >= ctx.settings.chat_daily_limit:
            return None
        db.execute(
            "INSERT INTO studio_usage(day_id, eth_address, messages) VALUES (?,?,1) ON CONFLICT(day_id, eth_address) DO UPDATE SET messages=messages+1",
            (day, eth),
        )
        db.execute("DELETE FROM studio_usage WHERE day_id<?", (day - 2,))
    return ctx.settings.chat_daily_limit - used - 1


async def _take_guest_message(ctx: AppContext, client: str) -> Optional[int]:
    """Count one visitor message for this address and for all visitors today. None when either day is
    used up; else how many this address has left."""
    day = ctx.clock() // DAY_MS
    key = "guest:" + _sha256(client)[:24]
    async with _write_tx(ctx) as db:
        def used(who: str) -> int:
            row = db.execute("SELECT messages FROM studio_usage WHERE day_id=? AND eth_address=?", (day, who)).fetchone()
            return row["messages"] if row else 0

        mine, everyone = used(key), used(GUESTS_KEY)
        if mine >= GUEST_DAILY_PER_CLIENT or everyone >= ctx.settings.studio_guest_daily:
            return None
        for who in (key, GUESTS_KEY):
            db.execute(
                "INSERT INTO studio_usage(day_id, eth_address, messages) VALUES (?,?,1) ON CONFLICT(day_id, eth_address) DO UPDATE SET messages=messages+1",
                (day, who),
            )
        db.execute("DELETE FROM studio_usage WHERE day_id<?", (day - 2,))
    return GUEST_DAILY_PER_CLIENT - mine - 1


def _answer(draft: _Draft, text: Optional[str], left: int) -> JSONResponse:
    said = clean_text(text)[:REPLY_CHARS] or (FALLBACK_CHANGED if draft.changed else FALLBACK_EMPTY)
    body = {"ok": True, "reply": said, "preset": draft.preset, "tuning": draft.tuning, "changed": draft.changed, "noted": draft.noted, "left_today": left}
    return JSONResponse(body, headers=NO_STORE)


def _draft(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> _Draft:
    if preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    try:
        draft = _Draft(preset, tunings.normalize(preset, tuning, ctx.settings))
    except tunings.TuningError as error:
        raise _Deny(400, "BAD_TUNING", limit=str(error)) from None
    if ctx.llm is None:
        raise _Deny(503, "STUDIO_UNAVAILABLE")
    return draft


@router.post("/strategies/studio")
@_denied
async def studio(request: Request, body: StudioIn) -> JSONResponse:
    """One message about the draft strategy, answered with words and, when asked for, a changed draft."""
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    _require_session(ctx, eth_to_inj(body.eth_address), body.session, now)
    if not _limiter(request, "studio_rate_limiter", MESSAGES_PER_MIN).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={MESSAGES_PER_MIN}")
    draft = _draft(ctx, body.preset, body.tuning)
    left = await _take_message(ctx, body.eth_address)
    if left is None:
        raise _Deny(429, "STUDIO_DAILY_LIMIT", limit=f"per_day={ctx.settings.chat_daily_limit}")
    return await _converse(ctx, draft, body.text, body.history, left)


@router.post("/strategies/studio/try")
@_denied
async def studio_try(request: Request, body: StudioTryIn) -> JSONResponse:
    """The same, for a visitor who has not connected a wallet: a first rule changed and replayed before
    any signature. Few a day per address and in all; past that, a wallet goes on (STUDIO_SIGN_IN)."""
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    client = _client_key(request, ctx)
    if not _limiter(request, "studio_guest_limiter", GUEST_PER_MIN).allow(client, now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={GUEST_PER_MIN}")
    draft = _draft(ctx, body.preset, body.tuning)
    left = await _take_guest_message(ctx, client)
    if left is None:
        raise _Deny(429, "STUDIO_SIGN_IN", limit=f"per_day={GUEST_DAILY_PER_CLIENT}")
    return await _converse(ctx, draft, body.text, body.history, left)


async def _converse(ctx: AppContext, draft: _Draft, text: str, history: list[StudioTurn], left: int) -> JSONResponse:
    messages: list[dict[str, Any]] = [
        _system(ctx, draft.preset, draft.tuning),
        *({"role": turn.role, "content": clean_text(turn.content)} for turn in history),
        {"role": "user", "content": clean_text(text)},
    ]
    for _ in range(STEPS):
        if not await llm_lane.take_call(ctx, SERVICE_USER_ID, "studio"):
            raise _Deny(503, "STUDIO_BUSY")
        try:
            reply = await ctx.llm.chat(messages, tools=TOOLS)
        except LLMError as error:
            logger.warning("studio llm call failed: %s", error.code)
            if draft.changed:
                return _answer(draft, None, left)
            raise _Deny(503, "STUDIO_UNAVAILABLE") from None
        await llm_lane.record_tokens(ctx, SERVICE_USER_ID, "studio", reply)
        if not reply.tool_calls:
            return _answer(draft, reply.content, left)
        calls = reply.tool_calls[:2]
        parsed = [_parse(call.arguments) for call in calls]
        ids = [call.id or f"call_{index}" for index, call in enumerate(calls)]
        messages.append({
            "role": "assistant",
            "content": reply.content,
            "tool_calls": [{"id": ids[i], "type": "function", "function": {"name": call.name, "arguments": llm_lane.dumps(parsed[i] or {})}} for i, call in enumerate(calls)],
        })
        for i, call in enumerate(calls):
            if call.name == "propose_rules":
                result = _propose(ctx, draft, parsed[i])
            elif call.name == "note_missing":
                result = await _note(ctx, draft, parsed[i])
            else:
                result = {"ok": False, "error": "UNKNOWN_TOOL"}
            messages.append({"role": "tool", "tool_call_id": ids[i], "content": json.dumps(result, separators=(",", ":"))})
    return _answer(draft, None, left)  # the steps ran out: the draft as it stands, in our words
