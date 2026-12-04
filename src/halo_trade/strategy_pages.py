"""Strategies anyone can read and apply: `/strategies` and `/strategies/<id>`.

A strategy here is one preset with its rule settings: direction, stop-loss and take-profit, the
filters and how often it checks. A wallet's risk limits are not part of it. They belong to whoever
applies it, who keeps their own.

Its id is worked out from those settings (`strategy_id`), so the same settings are one strategy and
one page, whoever sends them. Copying a strategy and publishing it again is refused, and the first
wallet to publish it is its author. Publishing needs a signed-in wallet, not a deposit.

What the page shows about results is a replay of the rules on past prices (`onboarding.replay`):
over the last 7, 30 or 90 days, and from the hour after it was published to now. Only prices after
that hour are used, so no one picks the stretch that looks best. It is never trading, and the
model's own judgement is not in it; the page says both.

Its name and description are the author's words. They are shown as plain text on its page, never to
a model, and they hold no links or wallet addresses. The operator can take a page down
(`scripts/ops.py hide-strategy`); its author can retire it, which keeps the page and its record.

No `from __future__ import annotations` here: `_denied` hands FastAPI the onboarding module's names
to read a route's types by, so the request models below must be classes, not strings.
"""
import hashlib
import html
import json
import re
import unicodedata
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import Field

from . import backtest, tuning as tunings
from .context import AppContext
from .contracts import ErrorCode
from .limits import rejected
from .onboarding import (
    NO_STORE,
    SessionIn,
    _client_key,
    _ctx,
    _denied,
    _Deny,
    _limiter,
    _network,
    _require_session,
    _security_headers,
    _sha256,
    _write_tx,
    eth_to_inj,
    page_response,
    replay,
    STATIC_DIR,
)
from .strategies import PRESETS

router = APIRouter()

KIND = "halo-trade/strategy"
VERSION = 1
PER_WALLET = 3  # strategies one wallet may have up at once; a retired one no longer counts
STRATEGIES_MAX = 300  # on this server, every one ever published: each costs a replay when its page is read
NAME_CHARS = (2, 40)
DESCRIPTION_CHARS = (0, 140)
PUBLISH_PER_MIN = 10  # per session
READS_PER_MIN = 60  # per client
LIST_MAX = 200
SINCE_DAYS = 90  # the history the record since publishing is replayed on; older than this, it says so
SINCE_EQUITY = Decimal(100)
TRADES_SHOWN = 10
RECENT_DAYS = 30  # what the result card shows while a strategy is newer than its first whole hour
LINE_POINTS = 120  # the most points one line of the result card carries
TREE_RESULTS_MAX = 20  # the newest strategies the tree replays since they went up; older ones say "open its page"
CACHE = {"Cache-Control": "public, max-age=30"}
# What a link to a strategy shows where it is pasted (a chat, a post): its name, what it changed, and
# one card image for every strategy (share/card.html says how it was drawn).
SHARE_CARD = Path(__file__).resolve().parent / "share" / "card.png"
SHARE_CARD_PATH = "/share/card.png"
SHARE_TEXT_MAX = 200
SHARE_CHANGES_MAX = 3

_ID_RE = re.compile(r"[0-9a-f]{16}")
# Words that make a link or an address, however they are spaced or written (the text is NFKC first).
_LINK_RE = re.compile(r"https?:|://|www\.|\bt\.me\b|@|\.(com|net|org|io|xyz|ai|gg|app|me|co|so|fi|finance|exchange|link|site|ly)\b", re.IGNORECASE)
_ADDRESS_RE = re.compile(r"0x[0-9a-f]{6,}|inj1[0-9a-z]{6,}", re.IGNORECASE)
_HIDDEN_CATEGORIES = ("Cc", "Cf", "Co", "Cs", "Cn")  # control, format (zero-width), private-use, unpaired, unassigned


class StrategyPublishIn(SessionIn):
    preset: str = Field(max_length=32)
    tuning: dict[str, Any]  # checked against the menus like a signed one; its risk limits are not published
    name: str = Field(max_length=200)
    description: str = Field(default="", max_length=1000)
    parent: Optional[str] = Field(default=None, max_length=16)  # the strategy this one was made from


class StrategyRetireIn(SessionIn):
    id: str = Field(max_length=16)


def rules_of(tuning: dict[str, Any]) -> dict[str, Any]:
    """The part of a wallet's settings that is the strategy: everything but its risk limits."""
    return {key: value for key, value in tuning.items() if key != "risk"}


def strategy_id(preset_id: str, tuning: dict[str, Any]) -> str:
    """Sixteen hex characters of a SHA-256 of the preset and its rule settings, in canonical JSON."""
    text = tunings.dumps({"kind": KIND, "v": VERSION, "preset": preset_id, "rules": rules_of(tuning)})
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def path_of(sid: str) -> str:
    return f"/strategies/{sid}"


def clean_text(value: str, low: int, high: int, field: str) -> str:
    """The author's words as shown: one line, plain text, no link and no address. Refused, never trimmed."""
    text = " ".join(unicodedata.normalize("NFKC", value).split())
    if not low <= len(text) <= high:
        raise _Deny(400, f"BAD_{field}", limit=f"{low}..{high} characters")
    if any(unicodedata.category(char) in _HIDDEN_CATEGORIES for char in text):
        raise _Deny(400, f"BAD_{field}", limit="letters, numbers and punctuation")
    if _LINK_RE.search(text) or _ADDRESS_RE.search(text):
        raise _Deny(400, f"BAD_{field}", limit="no links or addresses")
    return text


def _settings_of(ctx: AppContext, row: Any) -> dict[str, Any]:
    """The published rules with this server's default limits: what its page replays. Never raises."""
    return tunings.resolve(row["preset"], row["rules"], ctx.settings)


def _usage(ctx: AppContext) -> dict[str, dict[int, tuple[int, bool]]]:
    """For each strategy id, the wallets whose agent ran those rules: when each first started them and
    whether it runs them now. From the runs themselves, so a wallet that picked the same settings by
    hand counts too: they are the same strategy."""
    out: dict[str, dict[int, tuple[int, bool]]] = {}
    for run in ctx.db.execute("SELECT user_id, preset, tuning, status, started_ms FROM strategy_runs").fetchall():
        if run["preset"] not in PRESETS:
            continue
        sid = strategy_id(run["preset"], tunings.resolve(run["preset"], run["tuning"], ctx.settings))
        wallets = out.setdefault(sid, {})
        first, running = wallets.get(run["user_id"], (run["started_ms"], False))
        wallets[run["user_id"]] = (min(first, run["started_ms"]), running or run["status"] == "active")
    return out


def _counts(usage: dict[str, dict[int, tuple[int, bool]]], row: Any) -> dict[str, int]:
    """Wallets that started it after it was published, and those of them running it now."""
    wallets = [running for started, running in usage.get(row["id"], {}).values() if started >= row["published_ms"]]
    return {"wallets": len(wallets), "running": sum(1 for running in wallets if running)}


def _card(row: Any, usage: dict[str, dict[int, tuple[int, bool]]], children: dict[str, int]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "path": path_of(row["id"]),
        "name": row["name"],
        "description": row["description"],
        "author": row["author_eth"],
        "preset": row["preset"],
        "preset_name": PRESETS[row["preset"]].name if row["preset"] in PRESETS else row["preset"],
        "parent": row["parent_id"],
        "published_ms": row["published_ms"],
        "retired_ms": row["retired_ms"],
        "children": children.get(row["id"], 0),
        **_counts(usage, row),
    }


def _children(ctx: AppContext) -> dict[str, int]:
    rows = ctx.db.execute("SELECT parent_id, COUNT(*) AS n FROM shared_strategies WHERE parent_id IS NOT NULL AND hidden_ms IS NULL GROUP BY parent_id").fetchall()
    return {row["parent_id"]: row["n"] for row in rows}


def _read_limit(request: Request, ctx: AppContext) -> None:
    _network(ctx)
    if not _limiter(request, "strategy_read_rate_limiter", READS_PER_MIN).allow(_client_key(request, ctx), ctx.clock()):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={READS_PER_MIN}")


def _shown(ctx: AppContext, sid: str) -> Any:
    """A strategy's row unless the operator took it down. Anything else is one and the same refusal."""
    if not _ID_RE.fullmatch(sid):
        raise _Deny(404, "NOT_FOUND")
    row = ctx.db.execute("SELECT * FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (sid,)).fetchone()
    if row is None:
        raise _Deny(404, "NOT_FOUND")
    return row


def _words(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> list[dict[str, str]]:
    """Each rule setting in words, as the settings editor labels it. The limits are the applier's own."""
    out = []
    for row in tunings.rows(preset, tuning, ctx.settings):
        if row["field"].startswith("risk."):
            continue
        shown = next((choice["label"] for choice in row["choices"] if choice["value"] == row["value"]), row["value"])
        out.append({"field": row["field"], "label": row["label"], "value": shown})
    return out


def _changes(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> list[dict[str, Any]]:
    """What it changes from the preset as designed, each row in words."""
    return _difference(ctx, preset, tunings.defaults(preset, ctx.settings), preset, tuning)


def _own_changes(ctx: AppContext, row: Any, parent: Optional[Any]) -> list[dict[str, Any]]:
    """What a strategy changed from where it came from: the strategy it was made from, or its preset."""
    tuning = _settings_of(ctx, row)
    if parent is not None:
        return _difference(ctx, parent["preset"], _settings_of(ctx, parent), row["preset"], tuning)
    return _changes(ctx, row["preset"], tuning)


def _ceil(ms: int, step: int) -> int:
    return -(-ms // step) * step


def _since_window(ctx: AppContext, row: Any) -> tuple[int, int, bool]:
    """From the first 15 minutes after it was published to the last whole hour (to when its author
    retired it, if they did), at most SINCE_DAYS: (start, end, whether the start was cut)."""
    now = ctx.clock()
    stop = now if row["retired_ms"] is None else min(now, row["retired_ms"])
    end = stop - stop % backtest.HOUR_MS
    start = _ceil(row["published_ms"], backtest.QUARTER_MS)
    earliest = end - SINCE_DAYS * backtest.DAY_MS
    return max(start, earliest), end, start < earliest


def _brief(summary: dict[str, Any]) -> dict[str, Any]:
    """What a comparison or the tree shows of a replay: its result and how it got there."""
    return {key: summary.get(key) for key in ("net_pct", "hold_btc_pct", "trades", "wins", "max_drawdown_pct")}


async def _since(request: Request, ctx: AppContext, row: Any, tuning: dict[str, Any]) -> dict[str, Any]:
    """The rules replayed on prices after it was published (`_since_window`): no stretch is chosen."""
    start, end, capped = _since_window(ctx, row)
    out: dict[str, Any] = {"from_ms": start, "capped": capped, "result": None}
    if end - start < backtest.HOUR_MS:
        out["ready_ms"] = _ceil(start + backtest.HOUR_MS, backtest.HOUR_MS)  # the first hour that closes after it
        return out
    try:
        answer = await replay(request, ctx, row["preset"], tuning, days=SINCE_DAYS, start=start, end=end, equity=SINCE_EQUITY)
    except _Deny as deny:
        out["error"] = deny.code
        return out
    out["result"] = {
        "to_ms": answer["to_ms"],
        "start_equity": answer["start_equity"],
        "end_equity": answer["end_equity"],
        "summary": answer["summary"],
        "curve": answer["curve"],
        "trades": answer["trades"][-TRADES_SHOWN:],
    }
    return out


@router.post("/strategies/publish")
@_denied
async def publish(request: Request, body: StrategyPublishIn) -> JSONResponse:
    """A signed-in wallet puts a strategy up under a name. The same settings published before answer
    ALREADY_PUBLISHED with that page, so a copy can never be anyone else's."""
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    _require_session(ctx, eth_to_inj(body.eth_address), body.session, now)
    if not _limiter(request, "strategy_publish_rate_limiter", PUBLISH_PER_MIN).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={PUBLISH_PER_MIN}")
    if body.preset not in PRESETS:
        raise _Deny(400, "BAD_PRESET")
    try:
        chosen = tunings.normalize(body.preset, body.tuning, ctx.settings)
    except tunings.TuningError as error:
        raise _Deny(400, "BAD_TUNING", limit=str(error)) from None
    if rules_of(chosen) == rules_of(tunings.defaults(body.preset, ctx.settings)):
        raise _Deny(400, "SAME_AS_PRESET")  # the preset as designed is everyone's, not a strategy of one wallet
    name = clean_text(body.name, *NAME_CHARS, "NAME")
    description = clean_text(body.description, *DESCRIPTION_CHARS, "DESCRIPTION")
    sid = strategy_id(body.preset, chosen)
    author = body.eth_address.lower()
    async with _write_tx(ctx) as db:
        existing = db.execute("SELECT hidden_ms FROM shared_strategies WHERE id=?", (sid,)).fetchone()
        if existing is not None:
            if existing["hidden_ms"] is not None:
                raise _Deny(409, "TAKEN_DOWN")
            raise _Deny(409, "ALREADY_PUBLISHED", id=sid, path=path_of(sid))
        if body.parent is not None:
            parent = db.execute("SELECT 1 FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (body.parent,)).fetchone() if _ID_RE.fullmatch(body.parent) else None
            if parent is None:
                raise _Deny(400, "BAD_PARENT")
        live = db.execute("SELECT COUNT(*) FROM shared_strategies WHERE author_eth=? AND retired_ms IS NULL", (author,)).fetchone()[0]
        if live >= PER_WALLET:
            raise _Deny(409, "PUBLISH_LIMIT", limit=f"per_wallet={PER_WALLET}")
        if db.execute("SELECT COUNT(*) FROM shared_strategies").fetchone()[0] >= STRATEGIES_MAX:
            raise _Deny(503, "STRATEGIES_FULL", limit=f"max={STRATEGIES_MAX}")
        db.execute(
            "INSERT INTO shared_strategies(id, preset, rules, name, description, author_eth, parent_id, published_ms) VALUES (?,?,?,?,?,?,?,?)",
            (sid, body.preset, tunings.dumps(rules_of(chosen)), name, description, author, body.parent, now),
        )
    return JSONResponse({"ok": True, "id": sid, "path": path_of(sid)}, headers=NO_STORE)


@router.post("/strategies/retire")
@_denied
async def retire(request: Request, body: StrategyRetireIn) -> JSONResponse:
    """Its author takes a strategy down. The page and its record stay; it is no longer offered to apply."""
    ctx = _ctx(request)
    _network(ctx)
    now = ctx.clock()
    _require_session(ctx, eth_to_inj(body.eth_address), body.session, now)
    if not _limiter(request, "strategy_publish_rate_limiter", PUBLISH_PER_MIN).allow(_sha256(body.session), now):
        raise rejected(ErrorCode.RATE_LIMITED, limit=f"per_min={PUBLISH_PER_MIN}")
    async with _write_tx(ctx) as db:
        row = db.execute("SELECT author_eth FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (body.id,)).fetchone()
        if row is None or row["author_eth"] != body.eth_address.lower():
            raise _Deny(404, "NOT_FOUND")
        db.execute("UPDATE shared_strategies SET retired_ms=COALESCE(retired_ms, ?) WHERE id=?", (now, body.id))
        retired = db.execute("SELECT retired_ms FROM shared_strategies WHERE id=?", (body.id,)).fetchone()[0]
    return JSONResponse({"ok": True, "id": body.id, "retired_ms": retired}, headers=NO_STORE)


@router.get("/strategies/list.json")
@_denied
async def listing(request: Request, sort: str = "new", author: Optional[str] = None) -> JSONResponse:
    """Every strategy up on this server, newest first or most used first. With `author`, that wallet's
    own, retired ones included. There is no ordering by result."""
    ctx = _ctx(request)
    _read_limit(request, ctx)
    if sort not in ("new", "used"):
        raise _Deny(400, "BAD_SORT", limit="new|used")
    if author is not None:
        rows = ctx.db.execute(
            "SELECT * FROM shared_strategies WHERE author_eth=? AND hidden_ms IS NULL ORDER BY published_ms DESC LIMIT ?", (author.lower()[:42], LIST_MAX)
        ).fetchall()
    else:
        rows = ctx.db.execute("SELECT * FROM shared_strategies WHERE hidden_ms IS NULL ORDER BY published_ms DESC LIMIT ?", (LIST_MAX,)).fetchall()
    usage, children = _usage(ctx), _children(ctx)
    shown = {row["id"]: row for row in ctx.db.execute("SELECT * FROM shared_strategies WHERE hidden_ms IS NULL").fetchall()}
    cards = [{**_card(row, usage, children), "changes": _own_changes(ctx, row, shown.get(row["parent_id"]))} for row in rows]
    if sort == "used":
        cards.sort(key=lambda card: (card["running"], card["wallets"], card["children"], card["published_ms"]), reverse=True)
    return JSONResponse({"ok": True, "network": ctx.settings.network, "sort": sort, "author": author.lower() if author else None, "strategies": cards}, headers=CACHE)


@router.get("/strategies/{sid}/about.json")
@_denied
async def about(request: Request, sid: str) -> JSONResponse:
    """One strategy: whose it is, its rules in words and as settings, who uses it, where it came from and
    what came of it, and its rules replayed since it was published."""
    ctx = _ctx(request)
    _read_limit(request, ctx)
    row = _shown(ctx, sid)
    tuning = _settings_of(ctx, row)
    usage, children = _usage(ctx), _children(ctx)
    card = _card(row, usage, children)
    parent, above = None, None
    if row["parent_id"] is not None:
        above = ctx.db.execute("SELECT * FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (row["parent_id"],)).fetchone()
        parent = None if above is None else _card(above, usage, children)
    below = ctx.db.execute("SELECT * FROM shared_strategies WHERE parent_id=? AND hidden_ms IS NULL ORDER BY published_ms", (sid,)).fetchall()
    record = ctx.db.execute("SELECT 1 FROM users WHERE eth_address=? AND record_public_ms IS NOT NULL", (row["author_eth"],)).fetchone()
    theirs = _settings_of(ctx, above) if above is not None else None
    body = {
        "ok": True,
        "network": ctx.settings.network,
        **card,
        "rules": json.loads(row["rules"]),
        "tuning": tuning,  # the rules with this server's default limits: what the replays below ran
        "words": _words(ctx, row["preset"], tuning),
        "changes": _changes(ctx, row["preset"], tuning),
        "parent_card": parent,
        "children_cards": [_card(child, usage, children) for child in below],
        "author_record": f"/record/{row['author_eth']}" if record is not None else None,
        "from_parent": None if above is None else _difference(ctx, above["preset"], theirs, row["preset"], tuning),
        "result": await _result(request, ctx, row, tuning, above, theirs),
    }
    return JSONResponse(body, headers=CACHE)


def _difference(ctx: AppContext, before_preset: str, before: dict[str, Any], after_preset: str, after: dict[str, Any]) -> list[dict[str, Any]]:
    """The rule rows that differ, in words and as the editor's own values (for the page's short chips).
    Never the limits: they are not part of a strategy."""
    old = {row["field"]: row["value"] for row in tunings.rows(before_preset, before, ctx.settings)}
    new = {row["field"]: row["value"] for row in tunings.rows(after_preset, after, ctx.settings)}
    return [
        {**row, "from_value": old.get(row["field"]), "to_value": new.get(row["field"])}
        for row in tunings.difference(before_preset, before, after_preset, after, ctx.settings)
        if not row["field"].startswith("risk.")
    ]


def shared_for(ctx: AppContext, preset: str, tuning: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The published strategy with these rules, if one is up: what a wallet's own agent runs, by name."""
    sid = strategy_id(preset, tuning)
    row = ctx.db.execute("SELECT id, name FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (sid,)).fetchone()
    return None if row is None else {"id": row["id"], "name": row["name"], "path": path_of(row["id"])}


def _line(points: list[list[Any]]) -> list[list[float]]:
    """At most LINE_POINTS of a curve, evenly picked, the first and last always kept."""
    rows = [[int(at), round(float(value), 2)] for at, value in points]
    if len(rows) <= LINE_POINTS:
        return rows
    step = (len(rows) - 1) / (LINE_POINTS - 1)
    return [rows[round(index * step)] for index in range(LINE_POINTS)]


def _hold_line(answer: dict[str, Any], start: int) -> list[list[float]]:
    """100 USDC of BTC bought at the replay's first price, valued at each hour's close."""
    bars = [bar for bar in answer["bars"] if bar[0] >= start]
    if not bars:
        return []
    first = float(bars[0][1])
    return _line([[start, 100.0]] + [[bar[0] + backtest.HOUR_MS, 100 * float(bar[4]) / first] for bar in bars])


async def _result(request: Request, ctx: AppContext, row: Any, tuning: dict[str, Any], parent: Optional[Any], theirs: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The one result the page leads with: these rules against the ones they were made from (its parent,
    or its preset as designed) and against holding BTC, all replayed on the same prices with 100 USDC.
    The stretch is the one since it was published. Under an hour old (`recent_because` "new"), or with
    no trade on either side since then ("quiet"), it is the last RECENT_DAYS days instead: a comparison
    of two strategies that have not traded says nothing about the change."""
    start, end, capped = _since_window(ctx, row)
    if parent is not None and theirs is not None:
        base_preset, base, base_name, base_path = parent["preset"], theirs, parent["name"], path_of(parent["id"])
    else:
        base_preset, base, base_path = row["preset"], tunings.defaults(row["preset"], ctx.settings), None
        base_name = f"{PRESETS[row['preset']].name if row['preset'] in PRESETS else row['preset']} as designed"

    async def compare(window: str, start: int, capped: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"window": window, "from_ms": start, "to_ms": end, "capped": capped, "base_kind": "parent" if base_path else "preset", "base_name": base_name, "base_path": base_path}
        try:
            mine = await replay(request, ctx, row["preset"], tuning, days=SINCE_DAYS, start=start, end=end, equity=SINCE_EQUITY)
            theirs_answer = await replay(request, ctx, base_preset, base, days=SINCE_DAYS, start=start, end=end, equity=SINCE_EQUITY)
        except _Deny as deny:
            return {**out, "error": deny.code}
        return {
            **out,
            "this": _brief(mine["summary"]),
            "base": _brief(theirs_answer["summary"]),
            "lines": {"this": _line(mine["curve"]), "base": _line(theirs_answer["curve"]), "hold": _hold_line(mine, start)},
        }

    recent_start = end - RECENT_DAYS * backtest.DAY_MS
    if end - start < backtest.HOUR_MS:
        return {**await compare("recent", recent_start, False), "recent_because": "new"}
    since = await compare("since", start, capped)
    if since.get("error") or since["this"]["trades"] or since["base"]["trades"]:
        return since
    recent = await compare("recent", recent_start, False)
    if recent.get("error"):
        return since
    return {**recent, "recent_because": "quiet", "since_from_ms": start}


@router.get("/strategies/tree.json")
@_denied
async def tree(request: Request) -> JSONResponse:
    """Every strategy up on this server as a tree: the three presets at its roots, each strategy under
    the one it was made from (or its preset), with what it changed from there. The newest
    TREE_RESULTS_MAX carry their result since they went up."""
    ctx = _ctx(request)
    _read_limit(request, ctx)
    rows = ctx.db.execute("SELECT * FROM shared_strategies WHERE hidden_ms IS NULL ORDER BY published_ms, id").fetchall()
    by_id = {row["id"]: row for row in rows}
    usage, children = _usage(ctx), _children(ctx)
    replayed = {row["id"] for row in sorted(rows, key=lambda row: row["published_ms"], reverse=True)[:TREE_RESULTS_MAX]}
    nodes = []
    for row in rows:
        tuning = _settings_of(ctx, row)
        parent = by_id.get(row["parent_id"]) if row["parent_id"] else None
        changes = _own_changes(ctx, row, parent)
        result = None
        if row["id"] in replayed:
            since = await _since(request, ctx, row, tuning)
            result = None if since["result"] is None else _brief(since["result"]["summary"])
        nodes.append({**_card(row, usage, children), "parent": None if parent is None else parent["id"], "changes": changes, "since": result})
    presets = [{"id": preset.id, "name": preset.name} for preset in PRESETS.values()]
    return JSONResponse({"ok": True, "network": ctx.settings.network, "presets": presets, "nodes": nodes}, headers=CACHE)


def _short(text: str, limit: int = SHARE_TEXT_MAX) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def share_text(ctx: AppContext, row: Any) -> tuple[str, str]:
    """(title, description) for a link to one strategy: its name and what it was made from, then what
    it changed from there, in the editor's own words, and its author's line if it has one."""
    parent = None
    if row["parent_id"] is not None:
        parent = ctx.db.execute("SELECT * FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (row["parent_id"],)).fetchone()
    origin = parent["name"] if parent is not None else (PRESETS[row["preset"]].name if row["preset"] in PRESETS else row["preset"])
    changes = _own_changes(ctx, row, parent)
    said = "; ".join(f"{change['label']} {change['from']} → {change['to']}" for change in changes[:SHARE_CHANGES_MAX])
    if len(changes) > SHARE_CHANGES_MAX:
        said += f"; {len(changes) - SHARE_CHANGES_MAX} more"
    parts = [f"Changed from {origin}: {said}." if said else f"The same rules as {origin}."]
    if row["description"]:
        parts.append(str(row["description"]).strip())
    parts.append("Replay it against the original on the same prices.")
    return _short(f"{row['name']}, made from {origin}", 90), _short(" ".join(parts))


def _shared_page(ctx: AppContext, name: str, title: str, description: str, path: str) -> Response:
    """The page with its own title and the tags a pasted link is previewed from. Everything else in it
    is the same file `page_response` serves."""
    target = STATIC_DIR / name
    if not target.is_file():
        return page_response(ctx, name)
    base = ctx.settings.public_base_url.rstrip("/")
    esc = lambda text: html.escape(text, quote=True)  # noqa: E731
    tags = "\n".join(
        (
            f"<title>{esc(title)}</title>",
            f'<meta name="description" content="{esc(description)}">',
            '<meta property="og:type" content="website">',
            '<meta property="og:site_name" content="HaloTrade">',
            f'<meta property="og:title" content="{esc(title)}">',
            f'<meta property="og:description" content="{esc(description)}">',
            f'<meta property="og:url" content="{esc(base + path)}">',
            f'<meta property="og:image" content="{esc(base + SHARE_CARD_PATH)}">',
            '<meta property="og:image:width" content="1200">',
            '<meta property="og:image:height" content="630">',
            '<meta property="og:image:alt" content="HaloTrade: a trading strategy you can change, replay and share.">',
            '<meta name="twitter:card" content="summary_large_image">',
        )
    )
    page = re.sub(r"<title>.*?</title>", lambda _match: tags, target.read_text(encoding="utf-8"), count=1, flags=re.DOTALL)
    return HTMLResponse(page, headers=_security_headers(ctx))


@router.get("/share/card.png", include_in_schema=False)
async def share_card() -> Response:
    return FileResponse(SHARE_CARD, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/strategies", include_in_schema=False)
async def list_page(request: Request) -> Response:
    return _shared_page(
        _ctx(request), "strategy.html", "HaloTrade strategies",
        "Trading strategies people made, changed and shared. Pick one, change a rule, and replay it against the original on the same prices.",
        "/strategies",
    )


@router.get("/strategies/continue/{source}/{draft}", include_in_schema=False)
@router.get("/strategies/continue/{source}/{draft}/test", include_in_schema=False)
@router.get("/strategies/continue/{source}/{draft}/test/{wallet}", include_in_schema=False)
async def continue_draft(request: Request, source: str, draft: str) -> Response:
    """A plain path survives the wallet's app link. Restore the editor on its original page."""
    if (source != "new" and not _ID_RE.fullmatch(source)) or not re.fullmatch(r"[A-Za-z0-9_-]{1,1600}", draft):
        return Response(status_code=404)
    page = "/strategies" if source == "new" else f"/strategies/{source}"
    wallet = request.path_params.get("wallet")
    if wallet and wallet not in {"metamask", "trust", "bitget"}:  # the wallets whose own browser a link can open
        return Response(status_code=404)
    intent = ""
    if wallet:
        intent = f"?intent=test&wallet={wallet}"
    elif request.url.path.endswith("/test"):
        intent = "?intent=test"
    return RedirectResponse(f"{page}{intent}#draft={draft}", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/strategies/{sid}", include_in_schema=False)
async def strategy_page(request: Request, sid: str) -> Response:
    """The page itself, whatever the id: it asks for the strategy and says so when there is none. A
    strategy that is up gets its own title and link preview."""
    ctx = _ctx(request)
    row = None
    if _ID_RE.fullmatch(sid):
        row = ctx.db.execute("SELECT * FROM shared_strategies WHERE id=? AND hidden_ms IS NULL", (sid,)).fetchone()
    if row is None:
        return page_response(ctx, "strategy.html")
    title, description = share_text(ctx, row)
    return _shared_page(ctx, "strategy.html", title, description, path_of(row["id"]))
