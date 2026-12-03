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

import utils.crypto


def test_keypair_generation():
    private_key, public_key = utils.crypto.generate_rsa_keypair()
    assert private_key is not None
    assert public_key is not None


def test_private_key_serialization_deserialization():
    private_key, _ = utils.crypto.generate_rsa_keypair()

    password = b"testpassword"

    pem = utils.crypto.serialize_private_key_to_pem(private_key, password)
    loaded_private_key = utils.crypto.deserialize_private_key_from_pem(pem, password)

    assert private_key.private_numbers() == loaded_private_key.private_numbers()


def test_public_key_serialization_deserialization():
    _, public_key = utils.crypto.generate_rsa_keypair()

    pem = utils.crypto.serialize_public_key_to_pem(public_key)
    loaded_public_key = utils.crypto.deserialize_public_key_from_pem(pem)

    assert public_key.public_numbers() == loaded_public_key.public_numbers()


def test_validate_private_key_password():
    private_key, _ = utils.crypto.generate_rsa_keypair()
    password = b"securepassword"

    pem = utils.crypto.serialize_private_key_to_pem(private_key, password)

    assert utils.crypto.validate_private_key_password(pem, password) is True

    # Catch valuerror for wrong password
    try:
        utils.crypto.validate_private_key_password(pem, b"wrongpassword")
        assert False, "Expected ValueError for wrong password"
    except ValueError:
        pass


def test_string_encryption_decryption_str():
    private_key, public_key = utils.crypto.generate_rsa_keypair()

    original_message = "This is a secret message."

    encrypted_message = utils.crypto.encrypt_string(public_key, original_message)
    decrypted_message = utils.crypto.decrypt_string(private_key, encrypted_message)

    assert original_message == decrypted_message


def test_string_encryption_decryption_bytes():
    private_key, public_key = utils.crypto.generate_rsa_keypair()

    original_message = b"This is a secret message."

    encrypted_message = utils.crypto.encrypt_string(public_key, original_message)
    decrypted_message = utils.crypto.decrypt_string(private_key, encrypted_message)

    assert original_message == bytes(decrypted_message, "utf-8")


def _legacy_pem(private_key, password: bytes) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.BestAvailableEncryption(password),
    )


def test_private_key_is_written_as_pkcs8():
    private_key, _ = utils.crypto.generate_rsa_keypair(2048)
    pem = utils.crypto.serialize_private_key_to_pem(private_key, b"pw")

    assert b"BEGIN ENCRYPTED PRIVATE KEY" in pem
    assert not utils.crypto.is_legacy_private_key_pem(pem)


def test_load_private_key_upgrades_legacy_key(monkeypatch):
    import asyncio
    import db.user

    private_key, _ = utils.crypto.generate_rsa_keypair(2048)
    old = _legacy_pem(private_key, b"pw")
    assert utils.crypto.is_legacy_private_key_pem(old)

    saved = {}

    async def fake_upgrade(user_id, old_pem, new_pem):
        saved.update(user_id=user_id, old=old_pem, new=new_pem)
        return True

    monkeypatch.setattr(db.user, "user_private_key_upgrade", fake_upgrade)

    # Without a user_id nothing is saved.
    asyncio.run(utils.crypto.load_private_key(old, b"pw"))
    assert not saved

    # A wrong password saves nothing.
    try:
        asyncio.run(utils.crypto.load_private_key(old, b"bad", user_id="u1"))
    except ValueError:
        pass
    assert not saved

    key = asyncio.run(utils.crypto.load_private_key(old, b"pw", user_id="u1"))
    assert key.private_numbers() == private_key.private_numbers()
    assert saved["user_id"] == "u1"
    assert saved["old"] == old.decode()
    assert "BEGIN ENCRYPTED PRIVATE KEY" in saved["new"]
    reopened = utils.crypto.deserialize_private_key_from_pem(saved["new"], b"pw")
    assert reopened.private_numbers() == private_key.private_numbers()

    # A key already in PKCS#8 is left alone.
    saved.clear()
    current = utils.crypto.serialize_private_key_to_pem(private_key, b"pw")
    asyncio.run(utils.crypto.load_private_key(current, b"pw", user_id="u1"))
    assert not saved
