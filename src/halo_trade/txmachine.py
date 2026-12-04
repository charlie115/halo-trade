"""The sign-once transaction machine (hard rule 6).

A tx is signed once, persisted (bytes, hash, sequence, timeout_height) in a committed DB
transaction, and only then broadcast. On a transport error the SAME bytes are re-sent; a new tx
is built only after the previous one is final. "Unknown" is resolved only by `lookup`:
included means final, and latest height past `timeout_height` without the hash means it never
executes. At most one tx per signer is open at any time.

Every user's orders share that one signer, so who signs next matters when many wait at once (a sharp
move wakes many wallets together): a stop, a flatten and a user's own close go before a take-profit
or a cancel, and those before a new entry (`PRIORITY`). Only a few new entries may wait at a time
(`MAX_WAITING_ENTRIES`); one more is refused at once, unsigned, rather than holding up the others.

A process restart resumes from the `txs` table: an open row is rebroadcast (if the policy for
its purpose allows) and resolved exactly as if the process had never died.
"""
from __future__ import annotations

import asyncio
import hashlib
import heapq
import itertools
import logging
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Awaitable, Callable, Iterator, Optional, Sequence, TypeVar

from . import receipts
from .chain.base import ChainBackend, ChainUnavailable, OrderRequest, RestingOrder, SignedTx, TxStatus
from .config import WINDOW_MS
from .context import AppContext
from .contracts import ErrorCode

logger = logging.getLogger(__name__)

T = TypeVar("T")

OPEN_STATUSES = ("signed", "sent")
FINAL_STATUSES = ("ok", "failed", "expired")
RAW_LOG_MAX = 500
KILL_SWITCH_KEY = "kill_switch"

# A call gets at least this long even with the budget spent, so a freshly signed tx still leaves.
MIN_CALL_S = 0.05
# Protective txs per user. A failing stop/flatten otherwise loops until its deadline, tick after
# tick, burning gas and the one signer every user shares.
RETRY_WINDOW_MS = 60_000
RETRY_LIMIT = 6
# With the grant gone every tx fails, so one attempt per window is all it is worth.
GRANT_BAD_WINDOW_MS = 300_000
GRANT_BAD_LIMIT = 1


# Who signs first when several wait: protecting an open position, then the rest of a trade, then new trades.
PRIORITY = {"stop": 0, "flatten": 0, "close": 0, "take": 1, "cancel": 1, "entry": 2}
PRIORITY_DEFAULT = 1
PRIORITY_RESOLVE = 0  # re-sending an open tx after a restart: nothing else may sign until it is final
# New entries waiting for the signer, or holding it, at once. Each entry is followed by its stop and
# take-profit (higher priority), so each one in line delays the next by about three transactions.
MAX_WAITING_ENTRIES = 3


class PrioritySlot:
    """One holder at a time, like `asyncio.Lock`, but the waiter with the lowest number goes next, and
    waiters with the same number go in the order they came. Handing over never leaves it free between."""

    def __init__(self) -> None:
        self._held = False
        self._waiters: list[tuple[int, int, asyncio.Future[bool]]] = []
        self._arrival = itertools.count()

    def locked(self) -> bool:
        return self._held

    def waiting(self) -> int:
        return sum(1 for _, _, future in self._waiters if not future.done())

    def try_acquire(self) -> bool:
        """Takes it at once when it is free and nobody waits. Never waits."""
        if self._held or self.waiting():
            return False
        self._held = True
        return True

    async def acquire(self, priority: int = PRIORITY_DEFAULT) -> bool:
        if not self._held and not self.waiting():
            self._held = True
            return True
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (priority, next(self._arrival), future))
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                self.release()  # it was handed over just as this waiter gave up: pass it on
            else:
                future.cancel()  # left in the heap, skipped when its turn comes
            raise
        return True

    def release(self) -> None:
        if not self._held:
            raise RuntimeError("release of a slot that is not held")
        while self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                future.set_result(True)  # still held: it passes straight to this waiter
                return
        self._held = False

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc: object) -> None:
        self.release()


def grant_bad_key(user_id: int) -> str:
    return f"grant_bad:{user_id}"


def kill_switch_on(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM system_state WHERE key=?", (KILL_SWITCH_KEY,)).fetchone()
    return row is not None and row["value"] in ("1", "true", "on")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One BEGIN IMMEDIATE transaction. The caller must hold `ctx.db_lock`."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def make_cid(user_id: int, window_id: int, leg: str) -> str:
    """Deterministic client order id from (user, window, leg). For matching only, never dedupe."""
    return hashlib.sha256(f"{user_id}:{window_id}:{leg}".encode()).hexdigest()[:32]


class SignerBusy(Exception):
    """The signing slot could not be obtained in time. Nothing was signed."""


class EntryHalted(SignerBusy):
    """A stop, a revoke or the kill switch landed while this entry waited to sign. Nothing was signed."""

    def __init__(self, code: ErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class TxRow:
    id: int
    user_id: int
    intent_id: Optional[int]
    purpose: str
    signer: str
    sequence: int
    timeout_height: int
    tx_hash: str
    tx_bytes: bytes
    status: str
    code: Optional[int]
    raw_log: Optional[str]
    height: Optional[int]
    created_ms: int

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "TxRow":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            intent_id=row["intent_id"],
            purpose=row["purpose"],
            signer=row["signer"],
            sequence=row["sequence"],
            timeout_height=row["timeout_height"],
            tx_hash=row["tx_hash"],
            tx_bytes=bytes(row["tx_bytes"]),
            status=row["status"],
            code=row["code"],
            raw_log=row["raw_log"],
            height=row["height"],
            created_ms=row["created_ms"],
        )

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def signed(self) -> SignedTx:
        return SignedTx(self.tx_hash, self.tx_bytes, self.signer, self.sequence, self.timeout_height)


class TxMachine:
    def __init__(self, ctx: AppContext, *, poll_interval_s: float = 0.5) -> None:
        self.ctx = ctx
        self.poll_interval_s = poll_interval_s
        # One signing flow at a time, most urgent first. The DB partial unique index is the hard guarantee.
        self._slot = PrioritySlot()
        self._entries_waiting = 0

    @property
    def chain(self) -> ChainBackend:
        return self.ctx.chain

    def queue(self) -> dict[str, int | bool]:
        """The signer as it stands, for the operations screen: held or free, how many flows wait for
        it, and how many of those are new entries (one past MAX_WAITING_ENTRIES is refused SIGNER_BUSY)."""
        return {"held": self._slot.locked(), "waiting": self._slot.waiting(), "entries_waiting": self._entries_waiting,
                "max_waiting_entries": MAX_WAITING_ENTRIES}

    # ------------------------------------------------------------------ queries
    def get(self, tx_id: int) -> TxRow:
        row = self.ctx.db.execute("SELECT * FROM txs WHERE id=?", (tx_id,)).fetchone()
        return TxRow.from_row(row)

    def open_txs(self) -> list[TxRow]:
        rows = self.ctx.db.execute(
            "SELECT * FROM txs WHERE status IN ('signed','sent') ORDER BY id"
        ).fetchall()
        return [TxRow.from_row(r) for r in rows]

    def open_for_user(self, user_id: int) -> list[TxRow]:
        return [t for t in self.open_txs() if t.user_id == user_id]

    def for_intent(self, intent_id: int, purpose: str) -> list[TxRow]:
        rows = self.ctx.db.execute(
            "SELECT * FROM txs WHERE intent_id=? AND purpose=? ORDER BY id", (intent_id, purpose)
        ).fetchall()
        return [TxRow.from_row(r) for r in rows]

    def latest(self, intent_id: int, purpose: str) -> Optional[TxRow]:
        txs = self.for_intent(intent_id, purpose)
        return txs[-1] if txs else None

    def latest_for_user(self, user_id: int, purpose: str) -> Optional[TxRow]:
        row = self.ctx.db.execute(
            "SELECT * FROM txs WHERE user_id=? AND purpose=? ORDER BY id DESC LIMIT 1", (user_id, purpose)
        ).fetchone()
        return TxRow.from_row(row) if row else None

    def hashes_for_intent(self, intent_id: int) -> list[str]:
        rows = self.ctx.db.execute(
            "SELECT tx_hash FROM txs WHERE intent_id=? ORDER BY id", (intent_id,)
        ).fetchall()
        return [r["tx_hash"] for r in rows]

    # ------------------------------------------------------------------ persistence
    def _insert_row(
        self, conn: sqlite3.Connection, user_id: int, intent_id: Optional[int], purpose: str, signed: SignedTx, now: int, receipt_seq: Optional[int] = None
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO txs (user_id, intent_id, purpose, signer, sequence, timeout_height, tx_hash, tx_bytes, status, created_ms, updated_ms, memo, receipt_seq) "
            "VALUES (?,?,?,?,?,?,?,?,'signed',?,?,?,?)",
            (user_id, intent_id, purpose, signed.signer, signed.sequence, signed.timeout_height, signed.tx_hash, signed.tx_bytes, now, now, signed.memo or None, receipt_seq),
        )
        return int(cursor.lastrowid)

    async def persist(
        self, *, user_id: int, intent_id: Optional[int], purpose: str, signed: SignedTx, stage: Optional[str] = None, receipt_seq: Optional[int] = None
    ) -> TxRow:
        """Commit the signed tx before any broadcast. The intent's stage moves in the same commit."""
        now = self.ctx.clock()
        async with self.ctx.db_lock:
            with transaction(self.ctx.db) as conn:
                tx_id = self._insert_row(conn, user_id, intent_id, purpose, signed, now, receipt_seq)
                if stage is not None and intent_id is not None:
                    conn.execute("UPDATE intents SET stage=?, updated_ms=? WHERE id=?", (stage, now, intent_id))
        return self.get(tx_id)

    async def _update_status(self, tx: TxRow, status: str, *, code: Optional[int] = None, raw_log: Optional[str] = None, height: Optional[int] = None) -> TxRow:
        now = self.ctx.clock()
        async with self.ctx.db_lock:
            with transaction(self.ctx.db) as conn:
                conn.execute(
                    "UPDATE txs SET status=?, code=COALESCE(?,code), raw_log=COALESCE(?,raw_log), height=COALESCE(?,height), updated_ms=? "
                    "WHERE id=? AND status IN ('signed','sent')",
                    (status, code, raw_log[:RAW_LOG_MAX] if raw_log else raw_log, height, now, tx.id),
                )
        return self.get(tx.id)

    # ------------------------------------------------------------------ resolution
    def _may_rebroadcast(self, tx: TxRow) -> bool:
        """Hard rule 5: an entry from a closed window is never re-sent, only resolved. The kill
        switch and a user who is no longer active stop it the same way."""
        if tx.purpose != "entry" or tx.intent_id is None:
            return True
        row = self.ctx.db.execute(
            "SELECT i.window_id, u.status FROM intents i JOIN users u ON u.id=i.user_id WHERE i.id=?", (tx.intent_id,)
        ).fetchone()
        if row is None or not self._entry_allowed(tx.user_id, tx.intent_id, row["status"]) or kill_switch_on(self.ctx.db):
            return False
        return row["window_id"] == self.ctx.clock() // WINDOW_MS

    async def resolve(self, tx: TxRow) -> TxRow:
        """Advance one open row. Re-broadcasts only the same bytes, only when not yet known to
        the chain, and only from `signed` (a `sent` row was accepted by a node already)."""
        if not tx.is_open:
            return tx
        try:
            result = await self.chain.lookup(tx.signed)
        except ChainUnavailable:
            return tx
        if result.status is TxStatus.PENDING:
            if tx.status == "signed" and self._may_rebroadcast(tx):
                try:
                    await self.chain.broadcast(tx.signed)
                except ChainUnavailable:
                    return tx
                return await self._update_status(tx, "sent")
            return tx
        status = {TxStatus.OK: "ok", TxStatus.FAILED: "failed", TxStatus.EXPIRED: "expired"}[result.status]
        return await self._update_status(tx, status, code=result.code, raw_log=result.raw_log, height=result.height)

    async def _within(self, awaitable: Awaitable[T], deadline: float) -> T:
        """A chain call that outlives its flow's budget counts as unavailable, so a hung call
        cannot keep the one signer slot past `deadline`."""
        try:
            return await asyncio.wait_for(awaitable, max(MIN_CALL_S, deadline - time.monotonic()))
        except TimeoutError:
            raise ChainUnavailable("chain call exceeded the budget") from None

    async def _broadcast_first(self, tx: TxRow, deadline: float) -> TxRow:
        """The first send. A transport error leaves it `signed` for `resolve` to retry."""
        try:
            await self._within(self.chain.broadcast(tx.signed), deadline)
        except ChainUnavailable:
            return tx
        return await self._update_status(tx, "sent")

    async def wait_final(self, tx: TxRow, deadline: float) -> TxRow:
        """Poll `resolve` until the row is final or the deadline passes."""
        while True:
            try:
                tx = await self._within(self.resolve(tx), deadline)
            except ChainUnavailable:
                return tx
            if not tx.is_open or time.monotonic() >= deadline:
                return tx
            await asyncio.sleep(self.poll_interval_s)

    async def _drain_open(self, deadline: float) -> None:
        """Hard rule 6: no new tx while any tx is open. Raises SignerBusy past the deadline."""
        while True:
            open_rows = self.open_txs()
            if not open_rows:
                return
            for row in open_rows:
                try:
                    await self._within(self.resolve(row), deadline)
                except ChainUnavailable:
                    raise SignerBusy() from None
            if not self.open_txs():
                return
            if time.monotonic() >= deadline:
                raise SignerBusy()
            await asyncio.sleep(self.poll_interval_s)

    def _retry_budget_spent(self, user_id: int) -> bool:
        grant_bad = self.ctx.db.execute("SELECT 1 FROM system_state WHERE key=?", (grant_bad_key(user_id),)).fetchone()
        window, limit = (GRANT_BAD_WINDOW_MS, GRANT_BAD_LIMIT) if grant_bad else (RETRY_WINDOW_MS, RETRY_LIMIT)
        sent = self.ctx.db.execute(
            "SELECT COUNT(*) FROM txs WHERE user_id=? AND purpose<>'entry' AND created_ms>?",
            (user_id, self.ctx.clock() - window),
        ).fetchone()[0]
        return sent >= limit

    async def _acquire_slot(self, deadline: float, priority: int = PRIORITY_DEFAULT) -> None:
        # A free signer is taken at once, however little of the budget is left: `_within` still gives
        # each call MIN_CALL_S. Only waiting behind another flow is bounded by the deadline.
        if self._slot.try_acquire():
            return
        remaining = max(0.0, deadline - time.monotonic())
        try:
            await asyncio.wait_for(self._slot.acquire(priority), timeout=remaining)
        except TimeoutError:
            raise SignerBusy() from None

    def _entry_allowed(self, user_id: int, intent_id: Optional[int], status: str) -> bool:
        """An entry goes out for a wallet whose agent is on, or, for an hourly round's own entry
        (rounds.py), a wallet with its agent off that is still in the rounds. Stopping the agent, or
        leaving the rounds, stops an entry still waiting for the signer the same way."""
        if status == "active":
            return True
        if status != "paused" or intent_id is None:
            return False
        row = self.ctx.db.execute(
            "SELECT 1 FROM intents i JOIN round_members m ON m.user_id=i.user_id "
            "WHERE i.id=? AND i.user_id=? AND i.ticket_id LIKE 'round:%' AND m.left_ms IS NULL",
            (intent_id, user_id),
        ).fetchone()
        return row is not None

    def _refuse_stopped_entry(self, user_id: int, intent_id: Optional[int] = None) -> None:
        if kill_switch_on(self.ctx.db):
            raise EntryHalted(ErrorCode.PAUSED)
        status = self.ctx.db.execute("SELECT status FROM users WHERE id=?", (user_id,)).fetchone()["status"]
        if not self._entry_allowed(user_id, intent_id, status):
            raise EntryHalted(ErrorCode.PAUSED if status == "paused" else ErrorCode.UNAUTHORIZED)

    async def send(
        self,
        *,
        user_id: int,
        intent_id: Optional[int],
        purpose: str,
        granter: str,
        subaccount_id: str,
        orders: Sequence[OrderRequest],
        cancels: Sequence[RestingOrder] = (),
        stage: Optional[str] = None,
        deadline: float,
        limited: bool = True,
    ) -> TxRow:
        """Sign once, persist, broadcast, resolve within `deadline`.

        Raises `SignerBusy` or `ChainUnavailable` only when nothing was signed, so the caller
        knows the tx definitively does not exist. Returns the row otherwise, possibly still open.
        `limited=False` is for the user's own close, which has its own attempt cap.
        """
        if limited and self._retry_budget_spent(user_id):
            raise SignerBusy()
        entry = purpose == "entry"
        if entry and self._entries_waiting >= MAX_WAITING_ENTRIES:
            raise SignerBusy()  # enough new trades are already in line: this one is not signed
        self._entries_waiting += entry
        try:
            await self._acquire_slot(deadline, PRIORITY.get(purpose, PRIORITY_DEFAULT))
        except BaseException:
            self._entries_waiting -= entry
            raise
        try:
            await self._drain_open(deadline)
            if purpose == "entry":
                self._refuse_stopped_entry(user_id, intent_id)  # the queue for this slot can be long
            # The wallet's newest decision receipt rides in the memo: once this tx lands, that decision
            # and every one before it are fixed in public (receipts.py).
            memo, receipt_seq = receipts.memo_for(self.ctx.db, user_id)
            signed = await self._within(self.chain.build_and_sign(granter, subaccount_id, orders, cancels, memo), deadline)
            row = await self.persist(user_id=user_id, intent_id=intent_id, purpose=purpose, signed=signed, stage=stage, receipt_seq=receipt_seq if signed.memo else None)
            row = await self._broadcast_first(row, deadline)
            return await self.wait_final(row, deadline)
        finally:
            self._entries_waiting -= entry
            self._slot.release()

    @property
    def slot_busy(self) -> bool:
        return self._slot.locked()

    async def resolve_all_open(self) -> None:
        """Watcher entry point: one resolve pass over open rows, unless a flow owns the slot."""
        if self._slot.locked():
            return
        await self._acquire_slot(time.monotonic() + 0.01, PRIORITY_RESOLVE)
        try:
            for row in self.open_txs():
                await self.resolve(row)
        finally:
            self._slot.release()

    def unresolved_older_than(self, cutoff_ms: int) -> list[TxRow]:
        rows = self.ctx.db.execute(
            "SELECT * FROM txs WHERE status IN ('signed','sent') AND created_ms<=? ORDER BY id", (cutoff_ms,)
        ).fetchall()
        return [TxRow.from_row(r) for r in rows]


Clock = Callable[[], int]
