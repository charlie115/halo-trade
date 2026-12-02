"""Market history for later backtests: what cannot be fetched again is written down as it is seen.

One JSON line per value, appended to one file per kind and UTC day under HALO_ARCHIVE_DIR, a volume
apart from the live database, so a full archive never stops trading. Every row carries `event_ms`
(the time the value is about) and `seen_ms` (when this server knew it): a backtest deciding at time T
reads only rows with `seen_ms <= T`, or it would decide on what nobody knew yet.

A day that has ended is gzipped once and listed in `manifest.jsonl` with its row count and sha256,
and is never rewritten, so a backtest can name exactly the data it ran on. DuckDB reads the files
as they are: `SELECT * FROM read_json_auto('book-mainnet/*.jsonl.gz')`.

Recorded, because none of it can be asked for again later:
- `book-mainnet`: Injective's book for this ticker on mainnet every few seconds (the mark, best
  prices, the top levels, depth near the mark, the funding rate). Read-only.
- `intel-<kind>`: each change of the market desk's values: funding and open interest by venue,
  long/short, volatility, fear and greed, the overall market, headlines, the analyst's brief and
  the Fed calendar. The desk itself keeps only the newest of each.
- `heartbeat`: once a minute, so a gap in the record shows as a gap.
Candles are not recorded: they can be fetched again for years.
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import alerts
from .context import AppContext

logger = logging.getLogger(__name__)

SCHEMA = 1
MANIFEST = "manifest.jsonl"
HEARTBEAT_MS = 60_000
BOOK_TIMEOUT_S = 8.0
MIN_BOOK_S = 2  # never ask mainnet more often than this, whatever the setting says
RESUME_FACTOR = 1.25  # a paused archive writes again once free space is this much over the floor
SKIPPED_INTEL = frozenset({"analyst_tried"})  # bookkeeping, not market data
_KIND = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")


def utc_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def folder_for(kind: str) -> str:
    """'funding:binance' -> 'funding-binance'. Anything else odd is refused, never cleaned up."""
    name = kind.replace(":", "-").lower()
    if not _KIND.match(name):
        raise ValueError(f"not an archive kind: {kind!r}")
    return name


class Archive:
    """Append-only files. Blocking file calls are small appends; sealing a day runs in a thread."""

    def __init__(self, root: Path, *, min_free_bytes: int) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.min_free_bytes = min_free_bytes
        self.paused = False
        self.rows_written = 0
        self._digests: dict[str, str] = {}  # the last intel payload written per kind, in memory

    def append(self, kind: str, row: dict[str, Any], seen_ms: int) -> bool:
        """One line at the end of today's file for this kind. False when paused for disk space."""
        if self.paused:
            return False
        folder = self.root / folder_for(kind)
        folder.mkdir(exist_ok=True)
        line = json.dumps({"schema": SCHEMA, **row, "seen_ms": seen_ms}, separators=(",", ":"), default=str)
        with open(folder / f"{utc_day(seen_ms)}.jsonl", "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        self.rows_written += 1
        return True

    def record_intel(self, market: str, kind: str, payload: Any, event_ms: int, seen_ms: int) -> bool:
        """A desk value, written only when it differs from the last one written for its kind."""
        if kind in SKIPPED_INTEL:
            return False
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        if self._digests.get(kind) == digest:
            return False
        written = self.append(f"intel-{kind}", {"event_ms": event_ms, "market": market, "payload": payload}, seen_ms)
        if written:
            self._digests[kind] = digest
        return written

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free

    def check_space(self) -> Optional[bool]:
        """Pauses below the floor and resumes with some room over it. Returns the new state on a change."""
        free = self.free_bytes()
        if not self.paused and free < self.min_free_bytes:
            self.paused = True
            return True
        if self.paused and free >= self.min_free_bytes * RESUME_FACTOR:
            self.paused = False
            return False
        return None

    def seal(self, now_ms: int) -> list[dict[str, Any]]:
        """Gzips every day file older than today, lists it in the manifest, and removes the plain file.
        Safe to run again after a crash at any point: a day is listed once."""
        today = utc_day(now_ms)
        listed = self._listed()
        sealed = []
        for folder in sorted(path for path in self.root.iterdir() if path.is_dir()):
            for plain in sorted(folder.glob("*.jsonl")):
                match = _DAY_FILE.match(plain.name)
                if not match or match.group(1) >= today:
                    continue
                day = match.group(1)
                packed = folder / f"{day}.jsonl.gz"
                partial = folder / f"{day}.jsonl.gz.partial"
                rows = 0
                # No name and no time in the gzip header: the same day always packs to the same bytes.
                with open(plain, "rb") as source, open(partial, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6, mtime=0) as target:
                    for line in source:
                        rows += 1
                        target.write(line)
                os.replace(partial, packed)
                entry = {
                    "kind": folder.name,
                    "day": day,
                    "file": f"{folder.name}/{packed.name}",
                    "rows": rows,
                    "bytes": packed.stat().st_size,
                    "sha256": _sha256(packed),
                    "schema": SCHEMA,
                    "sealed_ms": now_ms,
                }
                if (folder.name, day) not in listed:
                    with open(self.root / MANIFEST, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
                    listed.add((folder.name, day))
                    sealed.append(entry)
                plain.unlink()
        return sealed

    def _listed(self) -> set[tuple[str, str]]:
        path = self.root / MANIFEST
        if not path.exists():
            return set()
        listed = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
                listed.add((entry["kind"], entry["day"]))
            except (ValueError, KeyError, TypeError):
                continue
        return listed


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def open_archive(settings: Any) -> Optional[Archive]:
    """The archive the settings ask for, or None. A folder that cannot be used is said, not fatal."""
    if not settings.archive_dir:
        return None
    try:
        return Archive(Path(settings.archive_dir), min_free_bytes=settings.archive_min_free_mb * 1024 * 1024)
    except OSError as exc:
        logger.error("HALO_ARCHIVE_DIR cannot be used, nothing is recorded: %s", type(exc).__name__)
        return None


def note_intel(ctx: AppContext, kind: str, payload: Any, as_of_ms: int) -> None:
    """Called by the desk after it stores a value. Recording can never break the desk."""
    archive = ctx.archive
    if archive is None:
        return
    try:
        archive.record_intel(ctx.settings.market_ticker, kind, payload, as_of_ms, ctx.clock())
    except Exception:
        logger.exception("the archive could not record %s", kind)


class Recorder:
    """Reads the mainnet book on a timer, writes the heartbeat, watches the disk and seals past days."""

    def __init__(self, ctx: AppContext, archive: Archive) -> None:
        self.ctx = ctx
        self.archive = archive
        self.book_every_ms = max(MIN_BOOK_S, ctx.settings.archive_book_s) * 1000
        self.books = 0
        self.book_failures = 0
        self._next_book_ms = 0
        self._next_beat_ms = 0

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("recorder tick failed")
            wait_ms = max(200, min(self._next_book_ms, self._next_beat_ms) - self.ctx.clock())
            try:
                await asyncio.wait_for(stop.wait(), timeout=wait_ms / 1000)
            except TimeoutError:
                pass

    async def tick(self) -> None:
        now = self.ctx.clock()
        if now >= self._next_beat_ms:
            self._next_beat_ms = now + HEARTBEAT_MS
            await self._beat(now)
        if now >= self._next_book_ms:
            self._next_book_ms = now + self.book_every_ms
            await self._book(now)

    async def _book(self, now: int) -> None:
        read = getattr(self.ctx.chain, "native_book", None)
        if read is None or self.archive.paused:
            return
        try:
            row = await asyncio.wait_for(read(), timeout=BOOK_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.book_failures += 1
            logger.warning("mainnet book could not be read: %s", type(exc).__name__)
            return
        network = row.pop("network", "mainnet")
        if self.archive.append(f"book-{network}", row, self.ctx.clock()):
            self.books += 1

    async def _beat(self, now: int) -> None:
        change = self.archive.check_space()
        if change is True:
            await alerts.raise_alert(
                self.ctx, level="warn", kind="archive_disk_low",
                detail=f"free_mb={self.archive.free_bytes() // (1024 * 1024)} floor_mb={self.archive.min_free_bytes // (1024 * 1024)}",
                dedupe_key=f"archive_disk_low:{utc_day(now)}",
            )
        elif change is False:
            logger.warning("archive has room again, recording resumes")
        self.archive.append(
            "heartbeat",
            {"event_ms": now, "books": self.books, "book_failures": self.book_failures, "rows": self.archive.rows_written},
            now,
        )
        sealed = await asyncio.to_thread(self.archive.seal, now)
        for entry in sealed:
            logger.info("archive sealed %s (%s rows)", entry["file"], entry["rows"])
