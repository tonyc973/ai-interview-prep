"""The bootstrap path runs real Alembic migrations to provision the schema."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, text

import app.db.models  # noqa: F401  (register every model on Base.metadata)
from app.db import bootstrap
from app.db.base import Base, dispose_engine, session_scope
from app.db.bootstrap import apply_migrations, init_database


def test_ensure_sqlite_dir_preserves_dotted_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative SQLite path is resolved under the project root verbatim.

    Regression: a leading-dot directory (``.var``) must survive. A naive
    ``lstrip("./")`` strips the dot and provisions the wrong directory, so the
    engine later fails to open the DB file.
    """
    monkeypatch.setattr(bootstrap, "PROJECT_ROOT", tmp_path)
    bootstrap._ensure_sqlite_dir("sqlite+aiosqlite:///.var/data/app.db")
    assert (tmp_path / ".var" / "data").is_dir()
    assert not (tmp_path / "var" / "data").exists()


def test_ensure_sqlite_dir_resolves_dot_slash_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default ``./data/app.db`` form still resolves under the project root."""
    monkeypatch.setattr(bootstrap, "PROJECT_ROOT", tmp_path)
    bootstrap._ensure_sqlite_dir("sqlite+aiosqlite:///./data/app.db")
    assert (tmp_path / "data").is_dir()


def test_ensure_sqlite_dir_noop_for_memory_and_non_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-memory and non-SQLite URLs create nothing on disk."""
    monkeypatch.setattr(bootstrap, "PROJECT_ROOT", tmp_path)
    bootstrap._ensure_sqlite_dir("sqlite+aiosqlite:///:memory:")
    bootstrap._ensure_sqlite_dir("postgresql+asyncpg://user:pass@host:5432/db")
    assert list(tmp_path.iterdir()) == []


async def test_init_database_applies_migrations(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
    await init_database(url)
    try:
        async with session_scope() as session:
            result = await session.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            )
            tables = {row[0] for row in result}
        assert {"users", "prep_sessions", "usage_records", "alembic_version"} <= tables
    finally:
        await dispose_engine()


def test_migrations_match_orm_models(tmp_path: Path) -> None:
    """The Alembic-migrated schema must equal the ORM models (no drift).

    Production provisions the schema with ``alembic upgrade head``, but the test
    suite builds it from ``Base.metadata.create_all``. Those two paths can silently
    diverge: a model edited without a matching migration (which CLAUDE.md forbids)
    still passes every metadata-based test, yet leaves production missing the
    column/table and crashing at runtime. This guard upgrades a fresh database to
    head, then asks Alembic — with the same ``compare_type`` setting as
    ``migrations/env.py`` autogenerate — whether the live schema still differs from
    the models. Any diff means a migration is missing for a model change.
    """
    db_path = tmp_path / "app.db"
    apply_migrations(f"sqlite+aiosqlite:///{db_path}")

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        with engine.connect() as connection:
            migration_ctx = MigrationContext.configure(
                connection,
                opts={"compare_type": True, "target_metadata": Base.metadata},
            )
            diffs = compare_metadata(migration_ctx, Base.metadata)
    finally:
        engine.dispose()

    assert not diffs, (
        "ORM models drifted from the Alembic migrations — generate a migration "
        f"(`make migrate m=...`). Detected differences:\n{diffs}"
    )
