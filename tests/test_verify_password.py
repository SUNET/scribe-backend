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
Unlocking (verify_password) upgrades a private key stored in the old format,
and only once the password has been proved right.
"""

import os

os.environ.setdefault("API_DATABASE_URL", "sqlite://")

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import FastAPI

import db.user
import routers.user as user_router
from auth.oidc import get_current_user
from utils.crypto import generate_rsa_keypair


def legacy_pem(private_key, password: bytes) -> bytes:
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.BestAvailableEncryption(password),
    )


async def verify(monkeypatch, pem: bytes, password: str):
    saved = []

    async def get_key(user_id):
        return pem

    async def upgrade(user_id, old, new):
        saved.append((user_id, old, new))
        return True

    monkeypatch.setattr(user_router, "user_get_private_key", get_key)
    monkeypatch.setattr(db.user, "user_private_key_upgrade", upgrade)

    app = FastAPI()
    app.include_router(user_router.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://scribe"
    ) as client:
        response = await client.put(
            "/api/v1/me",
            json={"verify_password": True, "encryption_password": password},
        )

    return response, saved


@pytest.mark.asyncio
async def test_unlocking_upgrades_a_legacy_key(monkeypatch):
    private_key, _ = generate_rsa_keypair(2048)
    pem = legacy_pem(private_key, b"pw")

    response, saved = await verify(monkeypatch, pem, "pw")

    assert response.status_code == 200
    assert len(saved) == 1
    assert saved[0][0] == "u1"
    assert saved[0][1] == pem.decode()
    assert "BEGIN ENCRYPTED PRIVATE KEY" in saved[0][2]


@pytest.mark.asyncio
async def test_a_wrong_password_upgrades_nothing(monkeypatch):
    private_key, _ = generate_rsa_keypair(2048)

    response, saved = await verify(monkeypatch, legacy_pem(private_key, b"pw"), "bad")

    assert response.status_code == 403
    assert saved == []


@pytest.mark.asyncio
async def test_startup_upgrades_a_legacy_api_user_key(monkeypatch):
    import app as app_module

    private_key, _ = generate_rsa_keypair(2048)
    pem = legacy_pem(private_key, b"apipw")
    saved = []

    async def exists(username):
        return True

    async def get(username=None, user_id=None):
        return {"user_id": "api_user"}

    async def get_key(user_id):
        return pem

    async def get_public(user_id):
        return b"public"

    async def upgrade(user_id, old, new):
        saved.append((user_id, old, new))
        return True

    monkeypatch.setattr(app_module, "user_exists", exists)
    monkeypatch.setattr(app_module, "user_get", get)
    monkeypatch.setattr(app_module, "user_get_private_key", get_key)
    monkeypatch.setattr(app_module, "user_get_public_key", get_public)
    monkeypatch.setattr(db.user, "user_private_key_upgrade", upgrade)
    monkeypatch.setattr(app_module.settings, "API_PRIVATE_KEY_PASSWORD", "apipw")

    await app_module.create_api_user()

    assert [s[0] for s in saved] == ["api_user"]
    assert "BEGIN ENCRYPTED PRIVATE KEY" in saved[0][2]

    # A wrong password saves nothing and does not stop the app from starting.
    saved.clear()
    monkeypatch.setattr(app_module.settings, "API_PRIVATE_KEY_PASSWORD", "wrong")
    await app_module.create_api_user()
    assert saved == []
