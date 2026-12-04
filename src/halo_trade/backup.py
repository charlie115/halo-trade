"""Copies of the app database (wallets, orders, decisions and their receipts), made every hour and
checked before they are kept. Runs as its own small service (`app-backup` in compose.yaml).

The copy uses SQLite's online backup from a read-only connection: it sees one consistent moment, and
it never blocks the server's writes or changes the server's file. A copy is kept only when SQLite
finds it whole (`integrity_check`), and it is kept gzipped (the receipts and snapshots in it are JSON,
which packs several times smaller). `last.json` names the newest copy; the server reads it and raises
`app_backup_stale` when it gets old (watcher.py). The grantee key is not copied: it is a secret and
has its own handling (RUNBOOK section 4). Restoring, and what a restore loses: RUNBOOK section 9l.

    python -m halo_trade.backup            every hour at HALO_APP_BACKUP_MINUTE past
    python -m halo_trade.backup once       one copy now
    python -m halo_trade.backup restore NAME   put copy NAME back (the server must be stopped)
"""
from __future__ import annotations

import gzip
import json
import logging
import shutil
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
LAST = "last.json"
NAME = re.compile(r"^halo-(\d{8}T\d{4}Z)\.sqlite(\.gz)?$")  # .gz from 12-02; plain copies before it still count
STAMP = "%Y%m%dT%H%MZ"
COUNTED = ("users", "intents", "trades", "decision_receipts")  # in last.json, to see at a glance
KEEP_HOURS = 24  # every copy this recent
KEEP_DAYS = 14  # then the newest of each UTC day
KEEP_WEEKS = 8  # then the newest of each ISO week


class BackupError(Exception):
    pass


def _stamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(STAMP)


def _stamp_ms(stamp: str) -> int:
    return int(datetime.strptime(stamp, STAMP).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _check(conn: sqlite3.Connection) -> dict[str, int]:
    """Raises unless SQLite finds the copy whole. Returns row counts of the tables that matter most."""
    problems = [row[0] for row in conn.execute("PRAGMA integrity_check")]
    if problems != ["ok"]:
        raise BackupError(f"integrity_check: {'; '.join(problems[:3])}")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in COUNTED if table in tables}


def _write_json(path: Path, data: dict) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(data, sort_keys=True) + "\n")
    os.replace(partial, path)


def run_once(db_path: str, backup_dir: str, now_ms: int) -> dict:
    """One checked copy into `backup_dir`, then older copies pruned. Returns what `last.json` says."""
    source_path = Path(db_path)
    if not source_path.is_file():  # read-only never creates it, but say so plainly
        raise BackupError(f"no database at {db_path}")
    folder = Path(backup_dir)
    target = folder / f"halo-{_stamp(now_ms)}.sqlite.gz"
    partial = folder / f"halo-{_stamp(now_ms)}.sqlite.partial"
    packed = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    packed.unlink(missing_ok=True)
    source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        copy = sqlite3.connect(partial)
        try:
            source.backup(copy)
            # One self-contained file: no -wal or -shm beside the copy.
            copy.execute("PRAGMA journal_mode=DELETE")
            counts = _check(copy)
        finally:
            copy.close()
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        source.close()
    raw_bytes = partial.stat().st_size
    try:
        with partial.open("rb") as plain, gzip.open(packed, "wb", compresslevel=6) as squeezed:
            shutil.copyfileobj(plain, squeezed, 1 << 20)
    except BaseException:
        packed.unlink(missing_ok=True)
        raise
    finally:
        partial.unlink(missing_ok=True)
    os.replace(packed, target)
    last = {"file": target.name, "bytes": target.stat().st_size, "raw_bytes": raw_bytes, "finished_ms": now_ms, "rows": counts}
    _write_json(folder / LAST, last)
    removed = prune(backup_dir, now_ms)
    logger.info("backup kept: %s (%d bytes, %s)%s", target.name, last["bytes"], counts, f", pruned {len(removed)}" if removed else "")
    return last


def prune(backup_dir: str, now_ms: int, *, hours: int = KEEP_HOURS, days: int = KEEP_DAYS, weeks: int = KEEP_WEEKS) -> list[str]:
    """Keeps every copy of the last `hours`, then the newest of each UTC day for `days`, then the
    newest of each ISO week for `weeks`. The newest copy is always kept. Returns the names removed."""
    copies = sorted(
        ((_stamp_ms(match.group(1)), path) for path in Path(backup_dir).iterdir() if (match := NAME.match(path.name))),
        reverse=True,
    )
    keep: set[Path] = {copies[0][1]} if copies else set()
    days_seen: set[str] = set()
    weeks_seen: set[tuple[int, int]] = set()
    for at_ms, path in copies:  # newest first, so the first of each day or week is its newest
        age = now_ms - at_ms
        when = datetime.fromtimestamp(at_ms / 1000, tz=timezone.utc)
        day, week = when.strftime("%Y%m%d"), when.isocalendar()[:2]
        if age < hours * HOUR_MS:
            keep.add(path)
        elif age < days * DAY_MS and day not in days_seen:
            keep.add(path)
        elif age < weeks * 7 * DAY_MS and day not in days_seen and week not in weeks_seen:
            keep.add(path)
        days_seen.add(day)
        weeks_seen.add(week)
    removed = []
    for _, path in copies:
        if path not in keep:
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def read_last(backup_dir: str) -> Optional[dict]:
    """What the newest copy is, or None when there is none or the note cannot be read."""
    try:
        data = json.loads((Path(backup_dir) / LAST).read_text())
        return data if isinstance(data, dict) and isinstance(data.get("finished_ms"), int) else None
    except (OSError, ValueError):
        return None


def restore(db_path: str, backup_dir: str, name: str, now_ms: int) -> Path:
    """Puts copy `name` back as the database. The server must be stopped first: this cannot tell.
    The current file and its -wal and -shm are moved aside, never deleted. Returns the moved file."""
    if not NAME.match(name):
        raise BackupError(f"not a backup name: {name}")
    chosen = Path(backup_dir) / name
    live = Path(db_path)
    aside = live.with_name(f"{live.stem}-before-restore-{_stamp(now_ms)}{live.suffix}")
    incoming = live.with_name(live.name + ".restoring")
    if name.endswith(".gz"):
        with gzip.open(chosen, "rb") as squeezed, incoming.open("wb") as plain:
            shutil.copyfileobj(squeezed, plain, 1 << 20)
    else:
        incoming.write_bytes(chosen.read_bytes())
    check = sqlite3.connect(incoming.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        _check(check)  # the bytes that will be put back, after unpacking
    except BaseException:
        check.close()
        incoming.unlink(missing_ok=True)
        raise
    check.close()
    for extra in ("", "-wal", "-shm"):
        current = Path(str(live) + extra)
        if current.exists():
            os.replace(current, Path(str(aside) + extra))
    os.replace(incoming, live)
    return aside


def next_run_ms(now_ms: int, minute: int) -> int:
    """The next time it is `minute` past the hour, strictly after now."""
    at = now_ms - now_ms % HOUR_MS + minute * 60_000
    return at if at > now_ms else at + HOUR_MS


def _now_ms() -> int:
    return int(time.time() * 1000)


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db_path = os.environ.get("HALO_DB_PATH", "halo.sqlite")
    backup_dir = os.environ.get("HALO_APP_BACKUP_DIR", "")
    minute = int(os.environ.get("HALO_APP_BACKUP_MINUTE", "17"))
    if not backup_dir:
        logger.error("HALO_APP_BACKUP_DIR is not set")
        return 2
    if argv[:1] == ["restore"] and len(argv) == 2:
        aside = restore(db_path, backup_dir, argv[1], _now_ms())
        logger.info("restored %s; the file it replaced is %s", argv[1], aside.name)
        return 0
    if argv[:1] == ["once"]:
        run_once(db_path, backup_dir, _now_ms())
        return 0
    if argv:
        logger.error("usage: python -m halo_trade.backup [once | restore NAME]")
        return 2
    logger.info("app database copies every hour at :%02d into %s", minute, backup_dir)
    while True:
        try:
            run_once(db_path, backup_dir, _now_ms())
        except Exception as exc:  # the next hour tries again; the server alerts if it keeps failing
            logger.error("backup failed: %s: %s", type(exc).__name__, exc)
        time.sleep(max(1.0, (next_run_ms(_now_ms(), minute) - _now_ms()) / 1000))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
