"""The lab's tables (migration 0003): studies as the work queue, their runs, trades and decisions.
Connected as the halo_lab role, which can read market data and write only here."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

import psycopg
from psycopg.types.json import Jsonb

from .runner import Cancelled, Spec

logger = logging.getLogger(__name__)


def _ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


class Store:
    def __init__(self, url: str) -> None:
        self.url = url
        self.conn: Optional[psycopg.Connection] = None

    def open(self) -> "Store":
        if self.conn is None or self.conn.closed:
            self.conn = psycopg.connect(self.url, autocommit=True, application_name="halo-lab", connect_timeout=10)
        return self

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    @property
    def db(self) -> psycopg.Connection:
        return self.open().conn  # type: ignore[return-value]

    # ------------------------------------------------------------------ the queue
    def submit(self, spec: Spec) -> int:
        row = self.db.execute("INSERT INTO lab.studies (kind, name, spec) VALUES (%s, %s, %s) RETURNING id", (spec.kind, spec.name, Jsonb(spec.as_json()))).fetchone()
        return int(row[0])

    def requeue(self, worker: str) -> int:
        """Studies this worker was running when it stopped go back in the queue."""
        cursor = self.db.execute("UPDATE lab.studies SET status = 'queued', started_at = NULL, progress = '{}' WHERE status = 'running' AND worker = %s", (worker,))
        return cursor.rowcount

    def claim(self, worker: str) -> Optional[tuple[int, dict[str, Any]]]:
        with self.db.transaction():
            row = self.db.execute("SELECT id, spec FROM lab.studies WHERE status = 'queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE lab.studies SET status = 'running', worker = %s, started_at = now(), progress = '{}', error = NULL WHERE id = %s", (worker, row[0]))
        return int(row[0]), row[1]

    def beat(self, worker: str, study_id: Optional[int], detail: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO lab.workers (name, beat_at, study_id, detail) VALUES (%s, now(), %s, %s) "
            "ON CONFLICT (name) DO UPDATE SET beat_at = excluded.beat_at, study_id = excluded.study_id, detail = excluded.detail",
            (worker, study_id, Jsonb(detail)),
        )

    def progress(self, study_id: int, progress: dict[str, Any]) -> None:
        row = self.db.execute("UPDATE lab.studies SET progress = %s WHERE id = %s RETURNING status", (Jsonb(progress), study_id)).fetchone()
        if row is None or row[0] == "cancel":
            raise Cancelled()

    def finish(self, study_id: int, result: dict[str, Any]) -> None:
        self.db.execute(
            "UPDATE lab.studies SET status = 'done', result = %s, engine = %s, data_version = %s, finished_at = now() WHERE id = %s",
            (Jsonb(result), result.get("engine"), result.get("data_version"), study_id),
        )

    def fail(self, study_id: int, error: str) -> None:
        self.db.execute("UPDATE lab.studies SET status = 'failed', error = %s, finished_at = now() WHERE id = %s", (error[:1000], study_id))

    def cancelled(self, study_id: int) -> None:
        self.db.execute("UPDATE lab.studies SET status = 'cancelled', finished_at = now() WHERE id = %s", (study_id,))

    def cancel(self, study_id: int) -> str:
        """A queued study is cancelled at once; a running one when its worker next reports progress."""
        row = self.db.execute(
            "UPDATE lab.studies SET status = CASE status WHEN 'queued' THEN 'cancelled' ELSE 'cancel' END, "
            "finished_at = CASE status WHEN 'queued' THEN now() ELSE finished_at END "
            "WHERE id = %s AND status IN ('queued', 'running') RETURNING status",
            (study_id,),
        ).fetchone()
        return "not running" if row is None else row[0]

    # ------------------------------------------------------------------ runs
    def known(self, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not keys:
            return {}
        rows = self.db.execute(
            "SELECT DISTINCT ON (run_key) run_key, summary, segments, curve FROM lab.runs WHERE run_key = ANY(%s) ORDER BY run_key, id DESC", (list(keys),)
        ).fetchall()
        return {row[0]: {"summary": row[1], "segments": row[2], "curve": row[3]} for row in rows}

    def save_run(self, study_id: int, spec: Spec, key: str, task: Any, answer: dict[str, Any]) -> int:
        with self.db.transaction():
            row = self.db.execute(
                "INSERT INTO lab.runs (study_id, run_key, role, label, preset, tuning, options, from_time, to_time, summary, segments, curve, seconds) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (study_id, run_key) DO UPDATE SET role = excluded.role RETURNING id",
                (study_id, key, task.role, task.label, spec.preset, Jsonb(task.tuning), Jsonb(task.options()), _ts(spec.start_ms), _ts(spec.end_ms),
                 Jsonb(answer["summary"]), Jsonb(answer.get("segments")), Jsonb(answer.get("curve")), answer.get("seconds", 0.0)),
            ).fetchone()
            run_id = int(row[0])
            trades = answer.get("trades")
            if trades:
                with self.db.cursor() as cursor:
                    cursor.execute("DELETE FROM lab.trades WHERE run_id = %s", (run_id,))
                    with cursor.copy("COPY lab.trades (run_id, n, trade) FROM STDIN") as copy:
                        for n, trade in enumerate(trades):
                            copy.write_row((run_id, n, json.dumps(trade)))
            decisions = answer.get("decisions")
            if decisions:
                with self.db.cursor() as cursor:
                    cursor.execute("DELETE FROM lab.decisions WHERE run_id = %s", (run_id,))
                    with cursor.copy("COPY lab.decisions (run_id, t, decision) FROM STDIN") as copy:
                        for decision in decisions:
                            copy.write_row((run_id, _ts(decision["t"]), json.dumps(decision)))
        return run_id

    # ------------------------------------------------------------------ reading
    def studies(self, limit: int = 20) -> list[tuple]:
        return self.db.execute(
            "SELECT id, kind, name, status, progress, created_at, finished_at, result -> 'verdict' FROM lab.studies ORDER BY id DESC LIMIT %s", (limit,)
        ).fetchall()

    def study(self, study_id: int) -> Optional[dict[str, Any]]:
        row = self.db.execute(
            "SELECT id, kind, name, status, spec, progress, result, error, engine, data_version, worker, created_at, started_at, finished_at FROM lab.studies WHERE id = %s",
            (study_id,),
        ).fetchone()
        if row is None:
            return None
        names = ("id", "kind", "name", "status", "spec", "progress", "result", "error", "engine", "data_version", "worker", "created_at", "started_at", "finished_at")
        return dict(zip(names, row))


class StudySink:
    """Where one study's answers go while it runs: saved runs, progress, and the cancel check."""

    def __init__(self, store: Store, study_id: int, spec: Spec, worker: str) -> None:
        self.store, self.study_id, self.spec, self.worker = store, study_id, spec, worker
        self.last = 0.0

    def known(self, keys: Sequence[str]) -> dict[str, dict[str, Any]]:
        return self.store.known(keys)

    def save(self, key: str, task: Any, answer: dict[str, Any]) -> None:
        self.store.save_run(self.study_id, self.spec, key, task, answer)

    def progress(self, done: int, total: int, phase: str) -> None:
        now = time.monotonic()
        if now - self.last >= 2 or done >= total:
            self.last = now
            self.store.progress(self.study_id, {"done": done, "total": total, "phase": phase})
            self.store.beat(self.worker, self.study_id, {"done": done, "total": total})

    def pause(self) -> None:
        self.store.close()

    def resume(self) -> None:
        self.store.open()
