"""Programmatic Alembic migration entry points."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

_REQUIRED_MIGRATION_FILES = (
    Path("alembic.ini"),
    Path("env.py"),
    Path("script.py.mako"),
    Path("versions/0001_foundation.py"),
    Path("versions/0002_model_usage.py"),
)


def _resolve_migration_root(source_root: Path, installed_root: Path) -> Path:
    for candidate in (source_root, installed_root):
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if all((resolved / relative).is_file() for relative in _REQUIRED_MIGRATION_FILES):
            return resolved
    raise RuntimeError("Alembic migration resources are unavailable")


def migration_root() -> Path:
    """Resolve source-tree or wheel-installed Alembic resources."""

    source_root = Path(__file__).resolve().parents[3] / "migrations"
    installed_root = Path(sys.prefix) / "share" / "bh-dic" / "migrations"
    return _resolve_migration_root(source_root, installed_root)


def migration_config(database_url: str) -> Config:
    root = migration_root()
    config_path = root / "alembic.ini"
    config = Config(str(config_path))
    config.set_main_option("script_location", str(root))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    config.attributes["database_url_override"] = database_url
    return config


def run_migrations(database_url: str, revision: str = "head") -> None:
    """Apply migrations synchronously; invoke before the async application starts."""

    command.upgrade(migration_config(database_url), revision)


async def run_migrations_async(database_url: str, revision: str = "head") -> None:
    """Apply migrations from an async CLI without nesting event loops."""

    await asyncio.to_thread(run_migrations, database_url, revision)
