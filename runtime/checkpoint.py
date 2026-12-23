"""Checkpointer factory: SQLite for dev, Postgres for production.

Switching backend is an env change (``CHECKPOINT_BACKEND``), not a code change
— the graph wiring is identical. The checkpointer is what makes the approval
``interrupt()`` and durable resume work.

Pipeline nodes are async (they shell out to ``claude -p``), so the graph runs
async and needs an async-capable saver. Both backends are exposed as async
context managers via :func:`open_checkpointer`::

    async with open_checkpointer(config) as cp:
        graph = build_graph(config, checkpointer=cp)
        ...
"""

from __future__ import annotations

import asyncio
import fcntl
from contextlib import asynccontextmanager
from typing import AsyncIterator

from .config import Config


@asynccontextmanager
async def open_checkpointer(config: Config) -> AsyncIterator[object]:
    if config.checkpoint_backend == "postgres":
        async with _postgres(config) as cp:
            yield cp
    else:
        async with _sqlite(config) as cp:
            yield cp


@asynccontextmanager
async def _sqlite(config: Config) -> AsyncIterator[object]:
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    config.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(str(config.sqlite_path), timeout=60) as conn:
        saver = AsyncSqliteSaver(conn)
        # WAL initialization and schema migration must be serialized across processes.
        with config.sqlite_path.with_suffix(config.sqlite_path.suffix + ".setup.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            await saver.setup()
        yield saver


@asynccontextmanager
async def _postgres(config: Config) -> AsyncIterator[object]:
    try:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "Postgres backend requires the 'postgres' extra: "
            "pip install 'asdlc-runtime[postgres]'"
        ) from exc

    assert config.db_url  # validated in load_config()
    async with AsyncPostgresSaver.from_conn_string(config.db_url) as saver:
        await saver.setup()
        yield saver
