"""Run a single-instance worker loop under a session advisory lock, riding out database outages.

Why (2026-12-01): a 3-minute demo database outage made the cadence worker crash and Docker
restart it 11 times. The per-loop lock check raised (on purpose: a lost lock connection means
the lock is gone), and on each restart taking the lock could not even connect. Now a lost or
unreachable database makes the worker wait in-process with backoff and take the lock again. The
safety rule is unchanged: no tick runs unless this process holds the lock, checked right before
every tick.

Still stops the process on purpose: the lock busy at first start (another worker owns it, LockBusy)
and any error that is not a lost connection. While already waiting after an outage, a busy lock is
waited out like the outage itself: the server may still hold our own dead session's lock until
keepalive notices, and pg_try_advisory_lock is atomic, so retrying never lets two workers dispatch.

The lock connection must be a direct / session Postgres connection, never a transaction-mode
pooler (Supabase port 6543): a session advisory lock does not survive transaction pooling.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import psycopg

DB_WAIT_FIRST_SECONDS = 5.0
DB_WAIT_MAX_SECONDS = 60.0
# Connection-level failures only: the server is gone or the connection is closed/broken.
LOST_DATABASE_ERRORS: tuple[type[BaseException], ...] = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
)
# libpq keepalives for the lock connection: a dead peer is noticed in about a minute, so the
# server frees a dropped session's lock soon and this side's check fails instead of hanging.
LOCK_KEEPALIVES = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
                   "keepalives_count": 3}


class LockBusy(RuntimeError):
    """Another session holds the worker's advisory lock."""


def run_locked_loop(
    lock: Callable[[], AbstractContextManager[Any]],
    tick: Callable[[], None],
    interval: float,
    *,
    service: str,
    logger: logging.Logger,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    """Hold `lock()` (yields the lock's connection) and call `tick()` every `interval` seconds.

    `tick` must handle its own errors; anything it raises is logged and the loop goes on.
    Never returns; KeyboardInterrupt / SystemExit pass straight through.
    """
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    delay = DB_WAIT_FIRST_SECONDS
    waiting = False
    while True:
        try:
            with lock() as lock_conn:
                event = "worker_lock_reacquired" if waiting else "worker_started"
                logger.info(event, extra={"event": event, "details": {"service": service}})
                if waiting:
                    # Pooled connections from before the outage may be dead; the pool checks
                    # each one on checkout (db.get_pool, check=), this just drops them early.
                    _check_pool(logger)
                waiting = False
                delay = DB_WAIT_FIRST_SECONDS
                while True:
                    started = clock()
                    # A lost lock connection releases the lock: this raises, and no tick runs
                    # until the lock is taken again.
                    lock_conn.execute("select 1")
                    try:
                        tick()
                    except Exception:
                        logger.exception(
                            "worker_tick_failed",
                            extra={"event": "worker_tick_failed", "details": {"service": service}},
                        )
                    sleep(max(0, interval - (clock() - started)))
        except (*LOST_DATABASE_ERRORS, LockBusy) as exc:
            if isinstance(exc, LockBusy) and not waiting:
                raise  # first start: another worker owns the lock, stop as before
            if not waiting:
                # Error class only: connection messages can name hosts; never the URL.
                logger.warning(
                    "worker_waiting_for_database",
                    extra={"event": "worker_waiting_for_database", "details": {
                        "service": service, "error": type(exc).__name__}},
                )
                waiting = True
            sleep(delay)
            delay = min(delay * 2, DB_WAIT_MAX_SECONDS)


def _check_pool(logger: logging.Logger) -> None:
    try:
        from .db import get_pool

        get_pool().check()
    except Exception:  # noqa: BLE001 - the pool's own checkout check still guards each tick
        logger.warning("worker_pool_check_failed", extra={"event": "worker_pool_check_failed"})
