"""The auth_sessions kind/scope/label migration (#2495).

It runs on every start, so a second run must be a no-op, and sessions from
before it must come out as legacy sessions, which keep working.
"""
import sqlite3
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import migrate_add_auth_session_kind as migration

OLD_SCHEMA = """
CREATE TABLE auth_sessions (
    id INTEGER PRIMARY KEY,
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    github_user VARCHAR(255) NOT NULL,
    expires_at DATETIME NOT NULL,
    revoked_at DATETIME,
    created_at DATETIME NOT NULL
);
INSERT INTO auth_sessions (token_hash, github_user, expires_at, created_at)
VALUES ('abc', 'legacy', '2999-01-01 00:00:00', '2026-11-01 00:00:00');
"""


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "sessions.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.close()
    return path


def _run(path):
    engine = create_engine(f"sqlite:///{path}")
    with patch.object(migration, "engine", engine), \
            patch.object(migration, "SessionLocal", sessionmaker(bind=engine)):
        migration.migrate()
    engine.dispose()


def _rows(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT github_user, kind, scope, label FROM auth_sessions").fetchall()
    finally:
        conn.close()


def test_existing_sessions_become_legacy_sessions(db_path):
    _run(db_path)

    assert _rows(db_path) == [("legacy", "legacy", None, None)]


def test_a_second_run_changes_nothing(db_path):
    _run(db_path)
    _run(db_path)

    assert _rows(db_path) == [("legacy", "legacy", None, None)]


def test_a_database_without_the_table_is_left_alone(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()

    _run(path)

    conn = sqlite3.connect(path)
    try:
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        conn.close()
    assert tables == []
