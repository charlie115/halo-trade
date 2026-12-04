"""The app database's hourly copies (backup.py) and the watcher's alert when they stop."""
from __future__ import annotations

import dataclasses
import gzip
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from halo_trade import backup
from halo_trade.watcher import APP_BACKUP_CHECK_MS, APP_BACKUP_STALE_MS

HOUR = backup.HOUR_MS
DAY = backup.DAY_MS
NOW = int(datetime(2026, 11, 30, 15, 17, tzinfo=timezone.utc).timestamp() * 1000)


def _users(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT count(*) FROM users").fetchone()[0]
    finally:
        conn.close()


def test_a_copy_is_one_whole_file_with_the_rows(env, tmp_path):
    env.add_user()
    folder = tmp_path / "copies"
    folder.mkdir()
    last = backup.run_once(env.db_path, str(folder), NOW)
    copy = folder / "halo-20261130T1517Z.sqlite.gz"
    assert last == {"file": copy.name, "bytes": copy.stat().st_size, "raw_bytes": last["raw_bytes"], "finished_ms": NOW, "rows": last["rows"]}
    assert last["rows"]["users"] == 1 and last["rows"]["trades"] == 0
    assert last["bytes"] < last["raw_bytes"]  # kept packed
    assert sorted(path.name for path in folder.iterdir()) == [copy.name, "last.json"]  # no -wal, -shm or .partial
    unpacked = tmp_path / "unpacked.sqlite"
    unpacked.write_bytes(gzip.decompress(copy.read_bytes()))
    assert unpacked.stat().st_size == last["raw_bytes"]
    conn = sqlite3.connect(unpacked)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()
    assert backup.read_last(str(folder)) == last


def test_an_unfinished_write_is_not_copied_and_does_not_block(env, tmp_path):
    env.add_user()
    env.conn().execute("BEGIN IMMEDIATE")
    env.conn().execute(
        "INSERT INTO users (inj_address, eth_address, subaccount_id, status, token_hash, created_ms) VALUES ('inj1x','0xe','0xs','active','h',1)"
    )
    try:
        last = backup.run_once(env.db_path, str(tmp_path), NOW)
    finally:
        env.conn().execute("ROLLBACK")
    assert last["rows"]["users"] == 1


def test_a_copy_that_fails_its_check_is_not_kept(env, tmp_path, monkeypatch):
    backup.run_once(env.db_path, str(tmp_path), NOW - HOUR)
    before = (tmp_path / "last.json").read_text()

    def broken(conn):
        raise backup.BackupError("integrity_check: page 3 is never used")

    monkeypatch.setattr(backup, "_check", broken)
    with pytest.raises(backup.BackupError):
        backup.run_once(env.db_path, str(tmp_path), NOW)
    assert sorted(path.name for path in tmp_path.iterdir() if path.name.startswith("halo-")) == ["halo-20261130T1417Z.sqlite.gz"]
    assert (tmp_path / "last.json").read_text() == before


def test_no_database_means_no_copy_and_nothing_created(tmp_path):
    missing = tmp_path / "halo.sqlite"
    with pytest.raises(backup.BackupError):
        backup.run_once(str(missing), str(tmp_path), NOW)
    assert not missing.exists()
    assert backup.read_last(str(tmp_path)) is None


def test_prune_keeps_hours_then_days_then_weeks(tmp_path):
    made = []
    for hours_ago in range(0, 100 * 24, 1):  # one copy an hour for 100 days
        name = f"halo-{backup._stamp(NOW - hours_ago * HOUR)}.sqlite"
        (tmp_path / name).touch()
        made.append(name)
    (tmp_path / "last.json").touch()
    (tmp_path / "unrelated.txt").touch()
    removed = backup.prune(str(tmp_path), NOW)
    kept = sorted((path.name for path in tmp_path.glob("halo-*.sqlite")), reverse=True)  # the plain copies made before 12-02
    assert set(kept) | set(removed) == set(made) and not set(kept) & set(removed)
    assert (tmp_path / "last.json").exists() and (tmp_path / "unrelated.txt").exists()
    stamps = [backup._stamp_ms(name[5:-7]) for name in kept]
    recent = [at for at in stamps if NOW - at < 24 * HOUR]
    assert len(recent) == 24
    older = [at for at in stamps if NOW - at >= 24 * HOUR]
    # The newest of each UTC day up to 14 days back: all at 23:17, the last copy of its day.
    daily = [at for at in older if NOW - at < 14 * DAY]
    assert daily and all(datetime.fromtimestamp(at / 1000, tz=timezone.utc).hour == 23 for at in daily)
    days = {datetime.fromtimestamp(at / 1000, tz=timezone.utc).date() for at in recent + daily}
    assert len(days) == 15  # today and the 14 days before it, one copy at least each
    weekly = [at for at in older if NOW - at >= 14 * DAY]
    weeks = [datetime.fromtimestamp(at / 1000, tz=timezone.utc).isocalendar()[:2] for at in weekly]
    assert len(weeks) == len(set(weeks)) and all(NOW - at < 8 * 7 * DAY for at in weekly)
    assert len(weekly) >= 5


def test_prune_never_removes_the_newest_copy(tmp_path):
    old = tmp_path / f"halo-{backup._stamp(NOW - 400 * DAY)}.sqlite"
    old.touch()
    assert backup.prune(str(tmp_path), NOW) == []
    assert old.exists()


def test_restore_puts_a_copy_back_and_keeps_what_it_replaced(env, tmp_path):
    folder = tmp_path / "copies"
    folder.mkdir()
    env.add_user()
    last = backup.run_once(env.db_path, str(folder), NOW)
    env.add_user()
    env.conn().close()  # the server is stopped first
    aside = backup.restore(env.db_path, str(folder), last["file"], NOW + HOUR)
    assert _users(Path(env.db_path)) == 1
    assert aside.name == "halo-before-restore-20261130T1617Z.sqlite"
    assert _users(aside) == 2  # what it replaced, with its write-ahead log moved beside it
    assert not Path(env.db_path + "-wal").exists()


def test_restore_refuses_names_that_are_not_copies(env, tmp_path):
    with pytest.raises(backup.BackupError):
        backup.restore(env.db_path, str(tmp_path), "../halo.sqlite", NOW)


def test_next_run_is_the_next_minute_past_an_hour():
    hour = NOW - NOW % HOUR
    assert backup.next_run_ms(hour, 17) == hour + 17 * 60_000
    assert backup.next_run_ms(hour + 17 * 60_000, 17) == hour + HOUR + 17 * 60_000
    assert backup.next_run_ms(hour + 40 * 60_000, 17) == hour + HOUR + 17 * 60_000


# ---------------------------------------------------------------------- the watcher's alert


def _alerts(env) -> list[tuple[str, str, str]]:
    return [tuple(row) for row in env.conn().execute("SELECT level, kind, detail FROM alerts ORDER BY id")]


def _watch(env, folder: Path) -> None:
    env.ctx.settings = dataclasses.replace(env.ctx.settings, app_backup_dir=str(folder))


async def test_no_backup_folder_set_means_nothing_is_checked(env):
    env.clock.advance(APP_BACKUP_STALE_MS * 2)
    await env.tick()
    assert _alerts(env) == []


async def test_a_fresh_copy_raises_nothing(env, tmp_path):
    _watch(env, tmp_path)
    backup.run_once(env.db_path, str(tmp_path), env.clock())
    await env.tick()
    env.clock.advance(APP_BACKUP_STALE_MS - APP_BACKUP_CHECK_MS)
    await env.tick()
    assert _alerts(env) == []


async def test_an_old_copy_raises_one_warning_a_day(env, tmp_path):
    _watch(env, tmp_path)
    backup.run_once(env.db_path, str(tmp_path), env.clock() - APP_BACKUP_STALE_MS)
    await env.tick()
    env.clock.advance(APP_BACKUP_CHECK_MS)
    await env.tick()
    assert _alerts(env) == [("warning", "app_backup_stale", "age_h=3")]


async def test_no_copy_at_all_waits_for_one_to_be_due(env, tmp_path):
    _watch(env, tmp_path)
    await env.tick()
    assert _alerts(env) == []  # a server that just started may predate its first copy
    env.clock.advance(APP_BACKUP_STALE_MS)
    await env.tick()
    assert _alerts(env) == [("warning", "app_backup_stale", "none")]


def test_last_json_that_cannot_be_read_counts_as_none(tmp_path):
    (tmp_path / "last.json").write_text("{not json")
    assert backup.read_last(str(tmp_path)) is None
    (tmp_path / "last.json").write_text(json.dumps({"finished_ms": "soon"}))
    assert backup.read_last(str(tmp_path)) is None



def test_prune_counts_packed_and_plain_copies_alike(tmp_path):
    plain = tmp_path / f"halo-{backup._stamp(NOW - 3 * DAY)}.sqlite"
    packed_old = tmp_path / f"halo-{backup._stamp(NOW - 3 * DAY + HOUR)}.sqlite.gz"
    packed_new = tmp_path / f"halo-{backup._stamp(NOW - HOUR)}.sqlite.gz"
    for path in (plain, packed_old, packed_new):
        path.touch()
    removed = backup.prune(str(tmp_path), NOW)
    assert removed == [plain.name]  # same day as a newer copy, past the hours kept
    assert packed_old.exists() and packed_new.exists()


def test_a_plain_copy_from_before_packing_still_restores(env, tmp_path):
    folder = tmp_path / "copies"
    folder.mkdir()
    env.add_user()
    last = backup.run_once(env.db_path, str(folder), NOW)
    plain = folder / last["file"].removesuffix(".gz")
    plain.write_bytes(gzip.decompress((folder / last["file"]).read_bytes()))
    (folder / last["file"]).unlink()
    env.add_user()
    env.conn().close()
    backup.restore(env.db_path, str(folder), plain.name, NOW + HOUR)
    assert _users(Path(env.db_path)) == 1


def test_a_damaged_packed_copy_is_refused_and_the_live_file_is_untouched(env, tmp_path):
    folder = tmp_path / "copies"
    folder.mkdir()
    env.add_user()
    last = backup.run_once(env.db_path, str(folder), NOW)
    (folder / last["file"]).write_bytes(gzip.compress(b"not a database"))
    env.add_user()
    env.conn().close()
    with pytest.raises((backup.BackupError, sqlite3.DatabaseError)):
        backup.restore(env.db_path, str(folder), last["file"], NOW + HOUR)
    assert _users(Path(env.db_path)) == 2
    assert not Path(env.db_path + ".restoring").exists()
