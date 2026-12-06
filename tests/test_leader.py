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

import os
import time

import pytest

from utils.leader import LeaderElection

POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL")
SQLITE_URL = "sqlite:///unused.db"


def make(url, calls=None, **kwargs):
    calls = calls if calls is not None else []
    return LeaderElection(
        on_acquire=lambda: calls.append("acquire"),
        on_release=lambda: calls.append("release"),
        retry_seconds=0.05,
        database_url=url,
        **kwargs,
    ), calls


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_only_one_of_two_gets_the_file_lock(tmp_path):
    path = str(tmp_path / "lock")
    first, _ = make(SQLITE_URL, lock_path=path)
    second, _ = make(SQLITE_URL, lock_path=path)

    first.start()
    second.start()

    try:
        assert first.is_leader()
        assert not second.is_leader()
    finally:
        first.stop()
        second.stop()


def test_follower_takes_over_when_the_leader_stops(tmp_path):
    path = str(tmp_path / "lock")
    first, _ = make(SQLITE_URL, lock_path=path)
    second, calls = make(SQLITE_URL, lock_path=path)

    first.start()
    second.start()

    try:
        first.stop()
        assert not first.is_leader()
        assert wait_for(second.is_leader)
        assert calls == ["acquire"]
    finally:
        second.stop()

    assert calls == ["acquire", "release"]


def test_first_attempt_is_made_before_start_returns(tmp_path):
    election, calls = make(SQLITE_URL, lock_path=str(tmp_path / "lock"))
    election.start()

    try:
        assert election.is_leader()
        assert calls == ["acquire"]
    finally:
        election.stop()


def test_failing_on_acquire_gives_leadership_back(tmp_path):
    path = str(tmp_path / "lock")

    def boom():
        raise RuntimeError("no scheduler for you")

    broken = LeaderElection(
        on_acquire=boom, retry_seconds=60, database_url=SQLITE_URL, lock_path=path
    )
    other, _ = make(SQLITE_URL, lock_path=path)

    broken.start()

    try:
        assert not broken.is_leader()
        other.start()
        assert other.is_leader()
    finally:
        broken.stop()
        other.stop()


postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="set TEST_POSTGRES_URL to run against PostgreSQL"
)


@postgres
def test_only_one_of_two_gets_the_advisory_lock():
    first, _ = make(POSTGRES_URL, lock_id=424242)
    second, _ = make(POSTGRES_URL, lock_id=424242)

    first.start()
    second.start()

    try:
        assert first.is_leader()
        assert not second.is_leader()
    finally:
        first.stop()
        second.stop()


@postgres
def test_follower_takes_over_after_a_clean_stop():
    first, _ = make(POSTGRES_URL, lock_id=424243)
    second, _ = make(POSTGRES_URL, lock_id=424243)

    first.start()
    second.start()

    try:
        first.stop()
        assert wait_for(second.is_leader)
    finally:
        second.stop()


@postgres
def test_follower_takes_over_when_the_leaders_connection_is_killed():
    from sqlalchemy import create_engine, text

    first, first_calls = make(POSTGRES_URL, lock_id=424244)
    second, _ = make(POSTGRES_URL, lock_id=424244)

    first.start()
    second.start()

    try:
        assert first.is_leader() and not second.is_leader()

        # What a crashed pod or a cut cable looks like to the server.
        admin = create_engine(POSTGRES_URL.replace("+asyncpg", ""))
        with admin.connect() as conn:
            conn.execute(
                text(
                    "SELECT pg_terminate_backend(l.pid) FROM pg_locks l "
                    "WHERE l.locktype = 'advisory' AND l.objid = 424244 "
                    "AND l.pid <> pg_backend_pid()"
                )
            )
            conn.commit()

        assert wait_for(second.is_leader)
        assert wait_for(lambda: not first.is_leader())
        assert first_calls == ["acquire", "release"]
    finally:
        first.stop()
        second.stop()
