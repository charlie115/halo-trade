"""Applies the SQL files in `migrations/` in order, once each, and keeps the login roles current.

Run as the database owner. A file is applied in one transaction unless its first line is
`-- no-transaction` (TimescaleDB creates continuous aggregates outside one). Each applied file is
recorded with its hash; a recorded file whose text has since changed stops the run, because a
migration that already ran is never edited, only followed by a new one.

Roles (passwords from the environment, never printed):
  halo_collector  writes market data, its own bookkeeping and the Trading Cup's record; deletes
                  nothing, drops nothing
  halo_reader     reads market data, the quality record and the lab's results; writes nothing
  halo_lab        reads market data; writes the lab's studies and results, and nothing else
  halo_lab_submit the lab's screens on the server: queues a study and asks one to stop; reads only
                  the studies table, cannot touch a result, a run or market data
"""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

import psycopg
from psycopg import sql

logger = logging.getLogger(__name__)

MIGRATIONS = Path(__file__).with_name("migrations")
ROLES = {
    "halo_collector": "HALO_MARKETDB_COLLECTOR_PASSWORD",
    "halo_reader": "HALO_MARKETDB_READER_PASSWORD",
    "halo_lab": "HALO_MARKETDB_LAB_PASSWORD",
    "halo_lab_submit": "HALO_MARKETDB_LAB_SUBMIT_PASSWORD",
}


class MigrationError(RuntimeError):
    pass


def files() -> list[Path]:
    return sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))


def _ensure_table(conn: psycopg.Connection) -> None:
    conn.execute("CREATE SCHEMA IF NOT EXISTS ops")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ops.schema_migrations (version text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())"
    )


def apply(conn: psycopg.Connection) -> list[str]:
    """Applies what is new. Returns the versions applied in this run."""
    conn.autocommit = True
    _ensure_table(conn)
    done = {row[0]: row[1] for row in conn.execute("SELECT version, sha256 FROM ops.schema_migrations")}
    applied = []
    for path in files():
        text = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
        version = path.stem
        if version in done:
            if done[version] != digest:
                raise MigrationError(f"{path.name} changed after it was applied; add a new migration instead")
            continue
        if text.startswith("-- no-transaction"):
            for statement in _statements(text):
                conn.execute(statement)
            conn.execute("INSERT INTO ops.schema_migrations (version, sha256) VALUES (%s, %s)", (version, digest))
        else:
            with conn.transaction():
                conn.execute(text)
                conn.execute("INSERT INTO ops.schema_migrations (version, sha256) VALUES (%s, %s)", (version, digest))
        logger.info("applied %s", path.name)
        applied.append(version)
    return applied


def _statements(text: str) -> list[str]:
    """Splits a file run outside a transaction. Statements end with `;` at the end of a line."""
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    parts, current = [], []
    for line in body.splitlines():
        current.append(line)
        if line.rstrip().endswith(";"):
            statement = "\n".join(current).strip()
            if statement.rstrip(";").strip():
                parts.append(statement)
            current = []
    if "\n".join(current).strip():
        raise MigrationError("a statement in a no-transaction file does not end with ;")
    return parts


def grant(conn: psycopg.Connection, environ: dict[str, str] | None = None) -> list[str]:
    """Creates or updates the login roles whose password is set, and their grants. Returns their names."""
    environ = dict(os.environ) if environ is None else environ
    conn.autocommit = True
    database = conn.info.dbname
    made = []
    for role, variable in ROLES.items():
        password = environ.get(variable, "")
        if not password:
            continue
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        verb = sql.SQL("ALTER ROLE") if exists else sql.SQL("CREATE ROLE")
        conn.execute(sql.SQL("{} {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(verb, sql.Identifier(role), sql.Literal(password)))
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(database), sql.Identifier(role)))
        made.append(role)
    if "halo_collector" in made:
        for statement in (
            "GRANT USAGE ON SCHEMA market, ops TO halo_collector",
            "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA market TO halo_collector",
            "GRANT SELECT, INSERT, UPDATE ON ops.archive_offsets, ops.heartbeat TO halo_collector",
            "GRANT SELECT, INSERT ON ops.quality, ops.alerts TO halo_collector",
            "GRANT USAGE ON ALL SEQUENCES IN SCHEMA ops TO halo_collector",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA market GRANT SELECT, INSERT, UPDATE ON TABLES TO halo_collector",
            # The Trading Cup's record (cup/): its tracker reads and writes it with this role too.
            "GRANT USAGE ON SCHEMA cup TO halo_collector",
            "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA cup TO halo_collector",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA cup GRANT SELECT, INSERT, UPDATE ON TABLES TO halo_collector",
        ):
            conn.execute(statement)
    if "halo_reader" in made:
        for statement in (
            "GRANT USAGE ON SCHEMA market, ops TO halo_reader",
            "GRANT SELECT ON ALL TABLES IN SCHEMA market TO halo_reader",
            "GRANT SELECT ON ops.quality, ops.heartbeat, ops.alerts, ops.schema_migrations TO halo_reader",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA market GRANT SELECT ON TABLES TO halo_reader",
            "GRANT USAGE ON SCHEMA lab TO halo_reader",
            "GRANT SELECT ON ALL TABLES IN SCHEMA lab TO halo_reader",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA lab GRANT SELECT ON TABLES TO halo_reader",
            "GRANT USAGE ON SCHEMA cup TO halo_reader",
            "GRANT SELECT ON ALL TABLES IN SCHEMA cup TO halo_reader",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA cup GRANT SELECT ON TABLES TO halo_reader",
        ):
            conn.execute(statement)
    if "halo_lab" in made:
        for statement in (
            "GRANT USAGE ON SCHEMA market, lab TO halo_lab",
            "GRANT SELECT ON ALL TABLES IN SCHEMA market TO halo_lab",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA lab TO halo_lab",
            "GRANT USAGE ON ALL SEQUENCES IN SCHEMA lab TO halo_lab",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA market GRANT SELECT ON TABLES TO halo_lab",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA lab GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO halo_lab",
            "ALTER DEFAULT PRIVILEGES IN SCHEMA lab GRANT USAGE ON SEQUENCES TO halo_lab",
        ):
            conn.execute(statement)
    if "halo_lab_submit" in made:
        # Column grants: a new study names its kind, name and spec (the worker fills in the rest),
        # and a cancel changes only the status and when it finished.
        for statement in (
            "GRANT USAGE ON SCHEMA lab TO halo_lab_submit",
            "GRANT SELECT ON lab.studies TO halo_lab_submit",
            "GRANT INSERT (kind, name, spec) ON lab.studies TO halo_lab_submit",
            "GRANT UPDATE (status, finished_at) ON lab.studies TO halo_lab_submit",
            "GRANT USAGE ON SEQUENCE lab.studies_id_seq TO halo_lab_submit",
        ):
            conn.execute(statement)
    return made
