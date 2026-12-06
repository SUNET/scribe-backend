# Copyright (c) 2025-2026 Sunet.
# Contributor: Kristofer Hallin
#
# This file is part of Sunet Scribe.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
Leader election for the background jobs (emails, cleanups, quota alerts).

Exactly one worker, across every process and pod sharing the database, should
run them. On PostgreSQL the leader holds a session level advisory lock on a
connection of its own. The server releases the lock the moment that
connection ends, whether the leader exits cleanly, crashes or loses the
network, so there is no lease to tune and nothing to renew. Everyone else
retries on an interval, so a new leader takes over within `retry_seconds`
of the old one going away.

SQLite (development) has no advisory locks and is single host anyway, so it
falls back to a file lock like the one this module replaces. That path never
loses leadership.

Do not put PgBouncer in transaction pooling mode between the backend and the
database: a session lock needs a session that stays put.
"""

import fcntl
import os
import tempfile
import threading

from typing import Callable

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import NullPool

from db.session import make_sync_url
from utils.log import get_logger
from utils.settings import get_settings


log = get_logger()


class LeaderElection:
    """
    Holds (or keeps trying to get) leadership and tells the application when
    it changes.

    `on_acquire` runs after this process becomes leader, `on_release` after it
    stops being one (lost connection or `stop()`). Both run on the election
    thread, except `on_acquire` for the very first attempt, which runs from
    `start()`.
    """

    def __init__(
        self,
        on_acquire: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
        retry_seconds: float | None = None,
        lock_id: int | None = None,
        database_url: str | None = None,
        lock_path: str | None = None,
    ) -> None:
        self._on_acquire = on_acquire
        self._on_release = on_release
        settings = get_settings()

        self._retry_seconds = (
            settings.LEADER_RETRY_SECONDS if retry_seconds is None else retry_seconds
        )
        self._lock_id = settings.LEADER_LOCK_ID if lock_id is None else lock_id
        self._url = database_url or settings.API_DATABASE_URL
        self._sqlite = self._url.startswith("sqlite")
        self._lock_path = lock_path or os.path.join(
            tempfile.gettempdir(), "transcribe_scheduler.lock"
        )

        self._leader = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._engine: Engine | None = None
        self._conn: Connection | None = None
        self._file = None

    def is_leader(self) -> bool:
        return self._leader

    def start(self) -> None:
        """
        Make one attempt now, so a leader is already in place when the other
        startup tasks run their first tick, then keep going in the background.
        """

        if self._thread is not None:
            return

        self._stop.clear()
        self._step()

        self._thread = threading.Thread(
            target=self._run, name="leader-election", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """
        Give leadership up, so a successor does not have to wait for the
        connection to time out.
        """

        self._stop.set()

        if self._thread is not None:
            self._thread.join(timeout=self._retry_seconds + 5)
            self._thread = None

        if self._leader:
            self._demote()

    def _run(self) -> None:
        while not self._stop.wait(self._retry_seconds):
            try:
                self._step()
            except Exception:
                log.error("Leader election step failed", exc_info=True)

    def _step(self) -> None:
        if self._leader:
            if not self._still_held():
                log.warning("Lost the scheduler lock.")
                self._demote()
        elif self._try_acquire():
            self._promote()

    def _promote(self) -> None:
        self._leader = True
        log.info("This worker is the scheduler leader.")

        if self._on_acquire is None:
            return

        try:
            self._on_acquire()
        except Exception:
            # Leading with nothing running is worse than not leading: give
            # the lock back and let someone else, or a later retry, try.
            log.error("Starting the scheduler failed", exc_info=True)
            self._demote()

    def _demote(self) -> None:
        self._leader = False

        try:
            if self._on_release is not None:
                self._on_release()
        except Exception:
            log.error("Stopping the scheduler failed", exc_info=True)
        finally:
            self._release()

    def _try_acquire(self) -> bool:
        return self._try_file() if self._sqlite else self._try_postgres()

    def _still_held(self) -> bool:
        if self._sqlite:
            return True

        try:
            self._conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    def _release(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

        if self._file is not None:
            try:
                self._file.close()
            except Exception:
                pass
            self._file = None

    def _get_engine(self) -> Engine:
        if self._engine is None:
            self._engine = create_engine(
                make_sync_url(self._url),
                poolclass=NullPool,
                # Notice a dead peer in about a minute instead of the
                # system default of hours.
                connect_args={
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 3,
                },
            )

        return self._engine

    def _try_postgres(self) -> bool:
        conn = None

        try:
            conn = self._get_engine().connect().execution_options(
                isolation_level="AUTOCOMMIT"
            )
            got = conn.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": self._lock_id}
            ).scalar()
        except Exception:
            log.warning("Could not try the scheduler lock.", exc_info=True)
            got = False

        if got:
            self._conn = conn
            return True

        # A follower keeps no connection between attempts.
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

        return False

    def _try_file(self) -> bool:
        handle = None

        try:
            handle = open(self._lock_path, "w")
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if handle is not None:
                handle.close()
            return False

        self._file = handle
        return True
