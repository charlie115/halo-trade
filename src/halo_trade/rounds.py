"""Hourly rounds: every hour two characters take opposite sides of BTC, and each joined wallet picks one.

docs/ROUNDS.md is the specification. In short, for the hour starting at :00 (UTC):

- :00  the round opens. Mio takes the side the last closed hour moved (up or flat: long), Lobi the other.
- :00-:10  joined wallets pick long or short. Each pick is queued and entered in the order it came,
  one at a time through the one signer: a market order of the balance times the round's multiple,
  then a reduce-only stop `rounds_stop_pct` away (`Service.round_enter`, the agent's own path).
- :10  picks close. The mark now is what the characters are judged from.
- :50  closing starts, in the order the positions were entered (`Service.close`), so every position is
  shut before the funding settles on the hour. A pick not reached by :20 is `missed`.

Nothing here signs or reads a key. Every order goes through `Service`, so every hard rule of
docs/SPEC.md holds: the stop on chain, the close never blocked, one transaction in flight.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from .chain.base import Candle, ChainUnavailable
from .config import Settings
from .contracts import CloseIn, ErrorCode
from .limits import ApiError
from .service import TERMINAL_STAGES, Service
from .txmachine import transaction

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
PICK_MS = 10 * 60_000  # picks are taken from :00 until :10
ENTER_UNTIL_MS = 20 * 60_000  # a queued pick not entered by :20 is missed
CLOSE_AT_MS = 50 * 60_000  # closing starts at :50
OPEN_FALLBACK_MS = 60_000  # past this, a round opens from the newest closed hour if the last one is not out yet
CLOSE_RETRY_MS = 60_000  # a close still unresolved after this is asked for again
TOKEN_TTL_MS = 24 * HOUR_MS
TICK_S = 1.0
CANDLES = 6
SIDES = ("long", "short")
OPEN_PICKS = ("queued", "entering", "entered", "closing")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------------------------------- schedule
def hour_of(ms: int) -> int:
    return ms // HOUR_MS


def phase(now_ms: int) -> str:
    """Where the current hour's round is: picking, running or closing."""
    offset = now_ms % HOUR_MS
    if offset < PICK_MS:
        return "picking"
    if offset < CLOSE_AT_MS:
        return "running"
    return "closing"


def parse_hour(text: str) -> int:
    """'2026-12-06T03' (UTC) -> its hour id."""
    moment = datetime.strptime(text.strip(), "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000) // HOUR_MS


def skipped_hours(text: str) -> frozenset[int]:
    return frozenset(parse_hour(part) for part in text.split(",") if part.strip())


def first_hour(settings: Settings) -> Optional[int]:
    return parse_hour(settings.rounds_from) if settings.rounds_from.strip() else None


def round_due(hour: int, settings: Settings) -> bool:
    """Whether the hour has a round at all."""
    if not settings.rounds_on:
        return False
    first = first_hour(settings)
    if first is not None and hour < first:
        return False
    return hour not in skipped_hours(settings.rounds_skip)


def next_round_hour(now_ms: int, settings: Settings, *, look_ahead: int = 24 * 14) -> Optional[int]:
    """The next hour after this one that has a round, within two weeks."""
    hour = hour_of(now_ms) + 1
    for candidate in range(hour, hour + look_ahead):
        if round_due(candidate, settings):
            return candidate
    return None


# ---------------------------------------------------------------------------------------- the characters
def mio_side(candles: list[Candle], hour: int, now_ms: int) -> Optional[tuple[str, Decimal]]:
    """Mio's side and the move behind it: the hour that ended when the round opened, up or flat ->
    long, down -> short. Until `OPEN_FALLBACK_MS` into the round only that hour will do; after it, the
    newest hour closed by then (a chart can be slow to close its bar)."""
    start = hour * HOUR_MS
    closed = [c for c in candles if c.open_ms + HOUR_MS <= start and c.open > 0]
    exact = [c for c in closed if c.open_ms == start - HOUR_MS]
    if exact:
        chosen = exact[-1]
    elif closed and now_ms - start >= OPEN_FALLBACK_MS and closed[-1].open_ms >= start - 3 * HOUR_MS:
        chosen = max(closed, key=lambda c: c.open_ms)
    else:
        return None
    move = (chosen.close - chosen.open) / chosen.open * 100
    return ("long" if move >= 0 else "short"), move.quantize(Decimal("0.01"))


def other(side: str) -> str:
    return "short" if side == "long" else "long"


def winner(mio: str, pick_mark: Optional[Decimal], close_mark: Optional[Decimal]) -> Optional[str]:
    """Who called it from :10 to :50: 'mio', 'lobi', 'draw', or None while a mark is missing."""
    if pick_mark is None or close_mark is None:
        return None
    if close_mark == pick_mark:
        return "draw"
    went = "long" if close_mark > pick_mark else "short"
    return "mio" if went == mio else "lobi"


# ---------------------------------------------------------------------------------------- store
@dataclass(frozen=True)
class Round:
    id: int
    opened_ms: int
    mio_side: str
    basis_pct: Decimal
    open_mark: Optional[Decimal]
    pick_mark: Optional[Decimal]
    close_mark: Optional[Decimal]
    winner: Optional[str]

    @property
    def lobi_side(self) -> str:
        return other(self.mio_side)

    @property
    def starts_ms(self) -> int:
        return self.id * HOUR_MS

    @classmethod
    def from_row(cls, row: Any) -> "Round":
        dec = lambda v: None if v is None else Decimal(v)  # noqa: E731
        return cls(row["id"], row["opened_ms"], row["mio_side"], Decimal(row["basis_pct"]), dec(row["open_mark"]), dec(row["pick_mark"]), dec(row["close_mark"]), row["winner"])


def get_round(db: Any, round_id: int) -> Optional[Round]:
    row = db.execute("SELECT * FROM rounds WHERE id=?", (round_id,)).fetchone()
    return None if row is None else Round.from_row(row)


def recent_rounds(db: Any, before: int, limit: int = 12) -> list[Round]:
    rows = db.execute("SELECT * FROM rounds WHERE id<? ORDER BY id DESC LIMIT ?", (before, limit)).fetchall()
    return [Round.from_row(row) for row in rows]


def tally(db: Any) -> dict[str, int]:
    counts = {"mio": 0, "lobi": 0, "draw": 0}
    for row in db.execute("SELECT winner, COUNT(*) AS n FROM rounds WHERE winner IS NOT NULL GROUP BY winner"):
        counts[row["winner"]] = row["n"]
    return counts


def pick_counts(db: Any, round_id: int) -> dict[str, int]:
    counts = {side: 0 for side in SIDES}
    for row in db.execute("SELECT side, COUNT(*) AS n FROM round_picks WHERE round_id=? GROUP BY side", (round_id,)):
        counts[row["side"]] = row["n"]
    return counts


@dataclass(frozen=True)
class Member:
    user_id: int
    joined_ms: int
    token_expires_ms: int
    left_ms: Optional[int]

    @property
    def active(self) -> bool:
        return self.left_ms is None


def member(db: Any, user_id: int) -> Optional[Member]:
    row = db.execute("SELECT * FROM round_members WHERE user_id=?", (user_id,)).fetchone()
    return None if row is None else Member(row["user_id"], row["joined_ms"], row["token_expires_ms"], row["left_ms"])


def member_by_token(db: Any, user_id: int, token: str, now_ms: int) -> Optional[Member]:
    """The wallet's membership if `token` is its current one and still good."""
    row = db.execute("SELECT * FROM round_members WHERE user_id=?", (user_id,)).fetchone()
    if row is None or row["token_expires_ms"] <= now_ms or not secrets.compare_digest(row["token_hash"], _sha256(token)):
        return None
    return Member(row["user_id"], row["joined_ms"], row["token_expires_ms"], row["left_ms"])


def active_members(db: Any) -> int:
    return db.execute("SELECT COUNT(*) FROM round_members WHERE left_ms IS NULL").fetchone()[0]


def join(db: Any, user_id: int, now_ms: int) -> tuple[str, int]:
    """Inside the caller's write: a fresh token, good for a day, and the wallet in. Returns (token, expiry)."""
    token = secrets.token_urlsafe(32)
    expires = now_ms + TOKEN_TTL_MS
    db.execute(
        "INSERT INTO round_members(user_id,joined_ms,token_hash,token_expires_ms,left_ms) VALUES(?,?,?,?,NULL) "
        "ON CONFLICT(user_id) DO UPDATE SET token_hash=excluded.token_hash, token_expires_ms=excluded.token_expires_ms, "
        "joined_ms=CASE WHEN round_members.left_ms IS NULL THEN round_members.joined_ms ELSE excluded.joined_ms END, left_ms=NULL",
        (user_id, now_ms, _sha256(token), expires),
    )
    return token, expires


def leave(db: Any, user_id: int, now_ms: int) -> None:
    """No more picks. A queued pick is dropped; an open position still closes at :50."""
    db.execute("UPDATE round_members SET left_ms=? WHERE user_id=? AND left_ms IS NULL", (now_ms, user_id))
    db.execute("UPDATE round_picks SET status='missed', code='LEFT' WHERE user_id=? AND status='queued'", (user_id,))


@dataclass(frozen=True)
class PickView:
    round_id: int
    side: str
    status: str
    code: Optional[str]
    picked_ms: int
    entered_ms: Optional[int]
    closed_ms: Optional[int]
    quantity: Optional[str]
    entry_price: Optional[str]
    stop_price: Optional[str]
    exit_price: Optional[str]
    pnl_usd: Optional[str]
    close_reason: Optional[str]

    def out(self) -> dict[str, Any]:
        return dict(self.__dict__)


def picks_of(db: Any, user_id: int, limit: int = 12) -> list[PickView]:
    """A wallet's latest picks, newest first, with what its trade did."""
    rows = db.execute(
        "SELECT p.*, i.stop_price AS i_stop, t.quantity AS t_qty, t.entry_price AS t_entry, t.exit_price AS t_exit, "
        "t.pnl_usd AS t_pnl, t.close_reason AS t_reason, t.closed_ms AS t_closed "
        "FROM round_picks p LEFT JOIN intents i ON i.id=p.intent_id LEFT JOIN trades t ON t.intent_id=p.intent_id "
        "WHERE p.user_id=? ORDER BY p.round_id DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()
    return [
        PickView(
            round_id=row["round_id"], side=row["side"], status=row["status"], code=row["code"], picked_ms=row["picked_ms"],
            entered_ms=row["entered_ms"], closed_ms=row["closed_ms"] or row["t_closed"], quantity=row["t_qty"],
            entry_price=row["t_entry"], stop_price=row["i_stop"], exit_price=row["t_exit"], pnl_usd=row["t_pnl"],
            close_reason=row["t_reason"],
        )
        for row in rows
    ]


class PickRefused(Exception):
    def __init__(self, code: str, limit: Optional[str] = None) -> None:
        super().__init__(code)
        self.code = code
        self.limit = limit


def add_pick(db: Any, settings: Settings, user_id: int, side: str, round_id: int, now_ms: int) -> None:
    """Inside the caller's write. The checks that need no chain read; the rest come at entry."""
    if side not in SIDES:
        raise PickRefused("BAD_SIDE")
    if not settings.rounds_on:
        raise PickRefused("ROUNDS_OFF")
    if hour_of(now_ms) != round_id or phase(now_ms) != "picking" or get_round(db, round_id) is None:
        raise PickRefused("PICKS_CLOSED")
    status = db.execute("SELECT status FROM users WHERE id=?", (user_id,)).fetchone()
    if status is None or status["status"] == "revoked":
        raise PickRefused("USER_NOT_FOUND")
    if status["status"] == "active":
        raise PickRefused("AGENT_RUNNING")
    marks = ",".join("?" for _ in TERMINAL_STAGES)
    if db.execute(f"SELECT 1 FROM intents WHERE user_id=? AND stage NOT IN ({marks}) LIMIT 1", (user_id, *TERMINAL_STAGES)).fetchone():
        raise PickRefused("POSITION_OPEN")
    if db.execute("SELECT 1 FROM round_picks WHERE round_id=? AND user_id=?", (round_id, user_id)).fetchone():
        raise PickRefused("ALREADY_PICKED")
    taken = db.execute("SELECT COUNT(*) FROM round_picks WHERE round_id=?", (round_id,)).fetchone()[0]
    if taken >= settings.rounds_seats:
        raise PickRefused("ROUND_FULL", f"seats={settings.rounds_seats}")
    db.execute("INSERT INTO round_picks(round_id,user_id,side,picked_ms) VALUES(?,?,?,?)", (round_id, user_id, side, now_ms))


# ---------------------------------------------------------------------------------------- the loop
class RoundRunner:
    """One loop. Opens each round, enters picks one at a time, closes at :50 and records results.
    Every step reads its state from the database, so a restart carries on where it stopped."""

    def __init__(self, service: Service, *, tick_s: float = TICK_S) -> None:
        self.service = service
        self.ctx = service.ctx
        self.tick_s = tick_s

    @property
    def db(self) -> Any:
        return self.ctx.db

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:  # one bad tick must not end the rounds; the next one reads afresh
                logger.exception("round tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.tick_s)
            except TimeoutError:
                pass

    async def tick(self) -> None:
        now = self.ctx.clock()
        hour = hour_of(now)
        await self._open(hour, now)
        await self._marks(hour, now)
        await self._settle()
        await self._enter(hour, now)
        await self._close(hour, now)
        await self._settle()

    async def _write(self, sql: str, params: tuple[Any, ...]) -> int:
        async with self.ctx.db_lock:
            with transaction(self.db) as conn:
                return conn.execute(sql, params).rowcount

    # ---------------------------------------------------------------- opening and marks
    async def _open(self, hour: int, now: int) -> None:
        if not round_due(hour, self.ctx.settings) or now - hour * HOUR_MS >= PICK_MS or get_round(self.db, hour) is not None:
            return
        try:
            candles = await self.service.chain.candles_1h(CANDLES)
            snapshot = await self.service.chain.snapshot()
        except ChainUnavailable:
            return  # the next tick tries again
        chosen = mio_side(candles, hour, now)
        if chosen is None:
            return
        side, move = chosen
        await self._write(
            "INSERT OR IGNORE INTO rounds(id,opened_ms,mio_side,basis_pct,open_mark) VALUES(?,?,?,?,?)",
            (hour, now, side, str(move), str(snapshot.mark_price)),
        )

    async def _marks(self, hour: int, now: int) -> None:
        current = get_round(self.db, hour)
        if current is None:
            return
        offset = now - hour * HOUR_MS
        column = "close_mark" if offset >= CLOSE_AT_MS and current.close_mark is None else "pick_mark" if offset >= PICK_MS and current.pick_mark is None else None
        if column is None:
            return
        try:
            mark = (await self.service.chain.snapshot()).mark_price
        except ChainUnavailable:
            return
        await self._write(f"UPDATE rounds SET {column}=? WHERE id=? AND {column} IS NULL", (str(mark), hour))
        done = get_round(self.db, hour)
        if done is not None and done.winner is None:
            called = winner(done.mio_side, done.pick_mark, done.close_mark)
            if called is not None:
                await self._write("UPDATE rounds SET winner=? WHERE id=?", (called, hour))

    # ---------------------------------------------------------------- entering
    async def _enter(self, hour: int, now: int) -> None:
        # Picks left queued from an earlier hour, or past :20 in this one, are not entered.
        late = hour if now - hour * HOUR_MS >= ENTER_UNTIL_MS else hour - 1
        await self._write("UPDATE round_picks SET status='missed', code='TOO_LATE' WHERE status='queued' AND round_id<=?", (late,))
        while True:
            now = self.ctx.clock()
            if now - hour * HOUR_MS >= ENTER_UNTIL_MS:
                return
            await self._marks(hour, now)  # the :10 mark is taken on time however long the queue is
            row = self.db.execute(
                "SELECT p.id, p.user_id, p.side, p.round_id FROM round_picks p WHERE p.round_id=? AND p.status='queued' ORDER BY p.id LIMIT 1",
                (hour,),
            ).fetchone()
            if row is None:
                return
            if await self._write("UPDATE round_picks SET status='entering' WHERE id=? AND status='queued'", (row["id"],)) == 0:
                continue
            await self._enter_one(row["id"], row["user_id"], row["side"], row["round_id"])

    async def _enter_one(self, pick_id: int, user_id: int, side: str, round_id: int) -> None:
        user = self.service.user(user_id)
        try:
            intent = await self.service.round_enter(user, side, round_id)
        except ApiError as error:
            await self._write("UPDATE round_picks SET status='refused', code=? WHERE id=?", (error.out.code.value, pick_id))
            return
        except Exception:
            # Whatever reached the database is found again by its ticket in `_settle`.
            logger.exception("round entry failed for pick %s", pick_id)
            return
        if intent.stage == "protected":
            await self._write("UPDATE round_picks SET intent_id=?, status='entered', entered_ms=? WHERE id=?", (intent.id, self.ctx.clock(), pick_id))
        else:
            await self._write("UPDATE round_picks SET intent_id=? WHERE id=?", (intent.id, pick_id))

    # ---------------------------------------------------------------- closing
    async def _close(self, hour: int, now: int) -> None:
        """At :50, close each entered position in the order it was entered. A position from an earlier
        hour that is somehow still open is closed at once."""
        due = hour if now - hour * HOUR_MS >= CLOSE_AT_MS else hour - 1
        rows = self.db.execute(
            "SELECT id, user_id, status, close_sent_ms FROM round_picks WHERE round_id<=? AND status IN ('entered','closing') "
            "ORDER BY round_id, entered_ms, id",
            (due,),
        ).fetchall()
        for row in rows:
            clock = self.ctx.clock()
            if row["status"] == "closing" and row["close_sent_ms"] is not None and clock - row["close_sent_ms"] < CLOSE_RETRY_MS:
                continue
            await self._write("UPDATE round_picks SET status='closing', close_sent_ms=? WHERE id=?", (clock, row["id"]))
            user = self.service.user(row["user_id"])
            try:
                await self.service.close(user, CloseIn(reason="round_end"))
            except ApiError as error:
                if error.out.code is not ErrorCode.NO_POSITION:
                    logger.warning("round close for pick %s: %s", row["id"], error.out.code.value)
            except Exception:
                logger.exception("round close failed for pick %s", row["id"])

    # ---------------------------------------------------------------- results
    async def _settle(self) -> None:
        """Move each open pick on from its intent's stage."""
        for row in self.db.execute(
            "SELECT p.id, p.user_id, p.round_id, p.status, p.intent_id FROM round_picks p WHERE p.status IN ('entering','entered','closing')"
        ).fetchall():
            intent_id = row["intent_id"]
            if intent_id is None:
                found = self.db.execute("SELECT id FROM intents WHERE ticket_id=?", (f"round:{row['round_id']}:{row['user_id']}",)).fetchone()
                if found is None:
                    continue  # still being entered, or a crash before the intent was written: `_stuck` below
                intent_id = found["id"]
                await self._write("UPDATE round_picks SET intent_id=? WHERE id=?", (intent_id, row["id"]))
            intent = self.service.intent(intent_id)
            now = self.ctx.clock()
            if intent.stage == "protected" and row["status"] == "entering":
                await self._write("UPDATE round_picks SET status='entered', entered_ms=? WHERE id=? AND status='entering'", (now, row["id"]))
            elif intent.stage in TERMINAL_STAGES:
                traded = self.db.execute("SELECT closed_ms FROM trades WHERE intent_id=?", (intent_id,)).fetchone()
                if traded is not None:
                    await self._write(
                        "UPDATE round_picks SET status='closed', closed_ms=?, entered_ms=COALESCE(entered_ms, ?) WHERE id=?",
                        (traded["closed_ms"] or now, now, row["id"]),
                    )
                else:
                    await self._write("UPDATE round_picks SET status='not_filled', code=? WHERE id=?", (intent.error_code or intent.stage.upper(), row["id"]))
        await self._stuck()

    async def _stuck(self) -> None:
        """A pick left 'entering' with no intent never traded: entries run one at a time inside the
        tick, so none is under way here. A crash before the intent was written, or an error raised
        before it, leaves one."""
        await self._write(
            "UPDATE round_picks SET status='not_filled', code='INTERNAL' WHERE status='entering' AND intent_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM intents i WHERE i.ticket_id='round:' || round_picks.round_id || ':' || round_picks.user_id)",
            (),
        )
