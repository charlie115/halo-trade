"""Writes to the market database. Every write is an insert that ignores a row already there, so
running anything twice, or a backfill over live data, leaves one copy of each row.

`seen_at` rules: a row this service read live keeps the time it was read. A backfilled candle is
seen at its close plus BACKFILL_DELAY; backfilled funding at its settlement plus the same.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

import psycopg

from .sources import Bar, Funding

logger = logging.getLogger(__name__)

BACKFILL_DELAY_MS = 2_000
MINUTE_MS = 60_000
CHUNK = 5_000


def ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def _batches(rows: Sequence[tuple], size: int = CHUNK) -> Iterator[Sequence[tuple]]:
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def insert_candles(conn: psycopg.Connection, source: str, symbol: str, bars: Sequence[Bar], *, seen_ms: Optional[int] = None) -> int:
    """`seen_ms` None marks the rows as backfilled."""
    rows = [
        (source, symbol, ts(bar.open_ms), bar.open, bar.high, bar.low, bar.close, bar.volume,
         ts(seen_ms if seen_ms is not None else bar.open_ms + MINUTE_MS + BACKFILL_DELAY_MS), seen_ms is None)
        for bar in bars
    ]
    return _insert(conn, "market.candles_1m", ("source", "symbol", "open_time", "open", "high", "low", "close", "volume", "seen_at", "backfill"), rows)


def insert_funding(conn: psycopg.Connection, items: Sequence[Funding], *, seen_ms: Optional[int] = None) -> int:
    rows = [
        (item.venue, item.symbol, ts(item.settle_ms), item.rate, ts(seen_ms if seen_ms is not None else item.settle_ms + BACKFILL_DELAY_MS), seen_ms is None)
        for item in items
    ]
    return _insert(conn, "market.funding", ("venue", "symbol", "settle_time", "rate", "seen_at", "backfill"), rows)


def _insert(conn: psycopg.Connection, table: str, columns: Sequence[str], rows: Sequence[tuple]) -> int:
    """Stages rows with COPY, then inserts the new ones. Returns how many were new."""
    if not rows:
        return 0
    added = 0
    names = ", ".join(columns)
    with conn.transaction():
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS staging_{table.replace('.', '_')} (LIKE {table} INCLUDING DEFAULTS) ON COMMIT DELETE ROWS")
        stage = f"staging_{table.replace('.', '_')}"
        with conn.cursor() as cursor:
            for batch in _batches(rows):
                with cursor.copy(f"COPY {stage} ({names}) FROM STDIN") as copy:
                    for row in batch:
                        copy.write_row(row)
            cursor.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM {stage} ON CONFLICT DO NOTHING")
            added = cursor.rowcount
            cursor.execute(f"DELETE FROM {stage}")
    return added


def latest(conn: psycopg.Connection, sql: str, params: Sequence[Any]) -> Optional[int]:
    """A max(...) time as ms, or None for an empty table."""
    row = conn.execute(sql, params).fetchone()
    return None if row is None or row[0] is None else int(row[0].timestamp() * 1000)


def heartbeat(conn: psycopg.Connection, component: str, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO ops.heartbeat (component, beat_at, detail) VALUES (%s, now(), %s) "
        "ON CONFLICT (component) DO UPDATE SET beat_at = excluded.beat_at, detail = excluded.detail",
        (component, json.dumps(detail)),
    )


def alert(conn: psycopg.Connection, level: str, kind: str, detail: str, dedupe_key: str) -> None:
    conn.execute("INSERT INTO ops.alerts (level, kind, detail, dedupe_key) VALUES (%s, %s, %s, %s) ON CONFLICT (dedupe_key) DO NOTHING", (level, kind, detail, dedupe_key))


# ---------------------------------------------------------------------- the recorder's files
@dataclass(frozen=True)
class ArchiveFile:
    key: str  # '<folder>/<day>'
    folder: str
    path: Path


def archive_files(root: Path) -> list[ArchiveFile]:
    """Every day file in the archive, open (.jsonl) or sealed (.jsonl.gz). A day in both forms is read
    from the sealed one: the plain one is about to go."""
    found: dict[str, ArchiveFile] = {}
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        for path in sorted(folder.iterdir()):
            name = path.name
            if name.endswith(".jsonl.gz"):
                day = name[: -len(".jsonl.gz")]
            elif name.endswith(".jsonl"):
                day = name[: -len(".jsonl")]
                if f"{folder.name}/{day}" in found:
                    continue
            else:
                continue
            found[f"{folder.name}/{day}"] = ArchiveFile(f"{folder.name}/{day}", folder.name, path)
    return [found[key] for key in sorted(found)]


def read_lines(path: Path, skip: int) -> list[str]:
    """Complete lines after the first `skip`. A last line without its newline is still being written."""
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as handle:
        lines = handle.readlines()
    if lines and not lines[-1].endswith("\n"):
        lines = lines[:-1]
    return lines[skip:]


METRICS = {  # desk kind -> [(payload key, metric name)]
    "long_short": [("ratio", "long_short_ratio")],
    "dvol": [("dvol", "dvol")],
    "fear_greed": [("value", "fear_greed")],
    "global": [("market_cap_change_pct", "market_cap_change_pct"), ("btc_dominance_pct", "btc_dominance_pct")],
}


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if number == number and abs(number) != float("inf") else None


def _number(value: Any) -> Optional[float]:
    """A number written as text or as a number, or None for anything else or anything not finite."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    return _finite(value)


def rows_from_archive(folder: str, lines: Iterable[str]) -> dict[str, list[tuple]]:
    """What the recorder's lines become, by table. A line that is not a JSON object is skipped."""
    out: dict[str, list[tuple]] = {"book": [], "intel": [], "metrics": [], "events": []}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or not isinstance(row.get("seen_ms"), int):
            continue
        seen = ts(row["seen_ms"])
        if folder.startswith("book-"):
            depth = row.get("depth_usd") if isinstance(row.get("depth_usd"), dict) else {}
            pick = lambda band, side: _number((depth.get(band) or {}).get(side)) if isinstance(depth.get(band), dict) else None  # noqa: E731
            mark = _number(row.get("mark"))
            if mark is None or mark <= 0 or not isinstance(row.get("event_ms"), int):
                continue
            height = row.get("height") if isinstance(row.get("height"), int) and not isinstance(row.get("height"), bool) else None
            out["book"].append((
                folder.split("-", 1)[1], str(row.get("market_id") or ""), seen, ts(row["event_ms"]), height, mark,
                _number(row.get("best_bid")), _number(row.get("best_ask")), _number(row.get("funding_rate")),
                pick("10bps", "bid"), pick("10bps", "ask"), pick("50bps", "bid"), pick("50bps", "ask"), pick("100bps", "bid"), pick("100bps", "ask"),
                json.dumps(row.get("bids") or []), json.dumps(row.get("asks") or []),
            ))
        elif folder.startswith("intel-"):
            kind = folder[len("intel-"):].replace("-", ":", 1) if folder.startswith(("intel-funding-", "intel-headlines-", "intel-flash-")) else folder[len("intel-"):]
            payload = row.get("payload")
            if not isinstance(payload, dict) or not isinstance(row.get("event_ms"), int):
                continue
            event = ts(row["event_ms"])
            out["intel"].append((kind, seen, event, row.get("market"), json.dumps(payload)))
            if kind.startswith("funding:"):
                venue = kind.split(":", 1)[1]
                for key, metric in (("funding_bps", "funding_bps"), ("oi", "open_interest")):
                    value = _finite(payload.get(key))
                    if value is not None:
                        out["metrics"].append((venue, metric, event, value, seen))
            for key, metric in METRICS.get(kind, []):
                value = _finite(payload.get(key))
                if value is not None:
                    out["metrics"].append(("desk", metric, event, value, seen))
            if kind == "fomc":
                for when in [*payload.get("recent", []), *payload.get("events", [])]:
                    if isinstance(when, int) and not isinstance(when, bool):
                        out["events"].append(("fomc_decision", ts(when), "desk", seen, seen))
    return out


BOOK_COLUMNS = ("network", "market_id", "seen_at", "event_time", "height", "mark", "best_bid", "best_ask", "funding_rate",
                "depth_10bps_bid", "depth_10bps_ask", "depth_50bps_bid", "depth_50bps_ask", "depth_100bps_bid", "depth_100bps_ask", "bids", "asks")


def import_archive(conn: psycopg.Connection, root: Path) -> dict[str, int]:
    """Reads what is new in each day file and writes it with its offset in one transaction."""
    counts = {"files": 0, "lines": 0, "book": 0, "intel": 0, "metrics": 0, "events": 0}
    offsets = {row[0]: row[1] for row in conn.execute("SELECT file, lines FROM ops.archive_offsets")}
    for item in archive_files(root):
        if not item.folder.startswith(("book-", "intel-")):
            continue
        done = offsets.get(item.key, 0)
        try:
            lines = read_lines(item.path, done)
        except FileNotFoundError:  # sealed between listing and reading: the next pass reads the .gz
            continue
        if not lines:
            continue
        rows = rows_from_archive(item.folder, lines)
        with conn.transaction():
            counts["book"] += _insert(conn, "market.book_snapshots", BOOK_COLUMNS, rows["book"])
            counts["intel"] += _insert(conn, "market.intel", ("kind", "seen_at", "event_time", "market", "payload"), rows["intel"])
            counts["metrics"] += _insert(conn, "market.metrics", ("source", "metric", "ts", "value", "seen_at"), rows["metrics"])
            for kind, at, source, first, last in rows["events"]:
                conn.execute(
                    "INSERT INTO market.events (kind, scheduled_at, source, first_seen_at, last_seen_at) VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (kind, scheduled_at) DO UPDATE SET last_seen_at = greatest(market.events.last_seen_at, excluded.last_seen_at)",
                    (kind, at, source, first, last),
                )
                counts["events"] += 1
            conn.execute(
                "INSERT INTO ops.archive_offsets (file, lines, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (file) DO UPDATE SET lines = excluded.lines, updated_at = excluded.updated_at",
                (item.key, done + len(lines)),
            )
        counts["files"] += 1
        counts["lines"] += len(lines)
    return counts


def insert_events(conn: psycopg.Connection, kind: str, times_ms: Sequence[int], source: str) -> int:
    added = 0
    for when in times_ms:
        cursor = conn.execute(
            "INSERT INTO market.events (kind, scheduled_at, source, first_seen_at, last_seen_at) VALUES (%s, %s, %s, now(), now()) "
            "ON CONFLICT (kind, scheduled_at) DO UPDATE SET last_seen_at = now()",
            (kind, ts(when), source),
        )
        added += cursor.rowcount
    return added


def digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
