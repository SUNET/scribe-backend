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
Resetting a user's encryption removes their jobs.

On a file-based SQLite database, which has one writer at a time: the reset
used to remove each job in a session of its own while the session that wipes
the keys still held its write lock, and failed with "database is locked".
An in-memory database shares one connection and cannot show that.
"""

import os

os.environ.setdefault("API_DATABASE_URL", "sqlite://")

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from db.models import Job, JobResult, JobStatusEnum, JobType, User
from db.user import user_update


@pytest_asyncio.fixture()
async def factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'scribe.db'}",
        connect_args={"timeout": 1},
    )
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _get_async_sessionmaker():
        return maker

    with patch("db.session.get_async_sessionmaker", _get_async_sessionmaker):
        yield maker

    await engine.dispose()


@pytest.mark.asyncio
async def test_reset_wipes_the_keys_and_removes_the_jobs(factory, tmp_path):
    async with factory() as session:
        session.add(
            User(
                user_id="u1",
                username="alice@example.org",
                realm="example.org",
                transcribed_seconds=0,
                encryption_settings=True,
                private_key="-----BEGIN ENCRYPTED PRIVATE KEY-----x",
                public_key="-----BEGIN PUBLIC KEY-----x",
            )
        )
        for n in range(3):
            session.add(
                Job(
                    uuid=f"job-{n}",
                    user_id="u1",
                    job_type=JobType.TRANSCRIPTION,
                    status=JobStatusEnum.COMPLETED,
                    filename="enc",
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
        await session.commit()

    with patch("db.job.job_files_remove", lambda user_id, uuid: None):
        await user_update("u1", reset_encryption=True)

    async with factory() as session:
        user = (await session.execute(select(User).where(User.user_id == "u1"))).scalars().one()
        jobs = (await session.execute(select(Job).where(Job.user_id == "u1"))).scalars().all()

    assert user.encryption_settings is False
    assert user.private_key is None and user.public_key is None
    assert len(jobs) == 3
    assert all(job.status == JobStatusEnum.DELETED and job.filename == "" for job in jobs)
