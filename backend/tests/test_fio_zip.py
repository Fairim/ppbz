"""Контракт встроенного ZIP AES-256 клиента 1С; без запуска внешних приложений в 1С."""

import base64
import hashlib
import io
import json
import logging
import time
import uuid
import zipfile
from types import SimpleNamespace as NS

import pyzipper
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.chat import router
from app.config import Settings
from app.fio_crypto import InvalidFioToken
from app.fio_identity import FioIdentityVerifier
from app.fio_zip import decrypt_zip_fio

KEY = bytes(range(32))  # Общедоступный тестовый ключ.
PASSWORD = base64.urlsafe_b64encode(KEY)
FIO = "Петров Пётр Петрович"
BODY = json.dumps({"messages": [{"role": "user", "content": "Сколько будет 2 + 2?"}]}, ensure_ascii=False).encode()


def packet(**changes):
    return {"fio": FIO, "iat": int(time.time()), "jti": str(uuid.uuid4()),
            "body_sha256": hashlib.sha256(BODY).hexdigest(), **changes}


def token(payload=None, *, password=PASSWORD, bits=256, version=2):
    stream = io.BytesIO()
    with pyzipper.AESZipFile(stream, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as z:
        z.setpassword(password)
        z.setencryption(pyzipper.WZ_AES, nbits=bits, force_wz_aes_version=version)
        z.writestr("identity.json", json.dumps(payload if payload is not None else packet(), ensure_ascii=False).encode())
    return "z1." + base64.b64encode(stream.getvalue()).decode()


@pytest.mark.parametrize("version", [1, 2])
def test_winzip_aes_variants(version):
    verified = decrypt_zip_fio(token(version=version), BODY, KEY, 300)
    assert verified.fio == FIO


@pytest.mark.parametrize("bad", ["", "z1.invalid", "z1.!", "z1." + "A" * 4096, "v1.AA=="])
def test_malformed_zip_rejected(bad):
    with pytest.raises(InvalidFioToken):
        decrypt_zip_fio(bad, BODY, KEY, 300)


@pytest.mark.parametrize("changes", [{"fio": ""}, {"iat": 0}, {"iat": True}, {"iat": int(time.time()) + 1000},
                                    {"body_sha256": "0" * 64}, {"jti": "bad-id"}, {"jti": 123}, {"fio": "x" * 301}])
def test_invalid_authenticated_claims_rejected(changes):
    with pytest.raises(InvalidFioToken):
        decrypt_zip_fio(token(packet(**changes)), BODY, KEY, 300)


def test_wrong_password_and_weak_aes_rejected():
    for value in [token(password=b"wrong"), token(bits=128), token(bits=192)]:
        with pytest.raises(InvalidFioToken):
            decrypt_zip_fio(value, BODY, KEY, 300)


def test_plain_zip_rejected():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        z.writestr("identity.json", json.dumps(packet()))
    with pytest.raises(InvalidFioToken):
        decrypt_zip_fio("z1." + base64.b64encode(stream.getvalue()).decode(), BODY, KEY, 300)


def test_tampering_and_body_change_rejected():
    value = token()
    raw = bytearray(base64.b64decode(value[3:]))
    raw[raw.index(b"PK\x01\x02") - 1] ^= 1  # Тег аутентификации перед центральным каталогом.
    for auth, body in [("z1." + base64.b64encode(raw).decode(), BODY), (value, BODY + b" ")]:
        with pytest.raises(InvalidFioToken):
            decrypt_zip_fio(auth, body, KEY, 300)


def test_same_claims_reencrypted_cannot_bypass_replay(tmp_path):
    settings = Settings(storage_dir=tmp_path, fio_encryption_key=PASSWORD.decode())
    verifier = FioIdentityVerifier(settings)
    claims = packet()
    assert verifier.verify_zip(token(claims), BODY) == FIO
    with pytest.raises(InvalidFioToken):
        FioIdentityVerifier(settings).verify_zip(token(claims), BODY)


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
def test_zip_password_is_exact_configured_text(tmp_path, encode):
    # Standard Base64 and Base64URL decode to the same AES key but differ as ZIP passwords.
    password = encode(b"\xfb" * 32)
    settings = Settings(_env_file=None, storage_dir=tmp_path, fio_encryption_key=password.decode())
    assert FioIdentityVerifier(settings).verify_zip(token(password=password), BODY) == FIO


@pytest.mark.parametrize("value,body,stage", [
    (lambda: token(password=b"wrong"), BODY, "zip_decryption"),
    (lambda: token(packet(iat=int(time.time()) + 1000)), BODY, "clock_ahead"),
    (lambda: token(packet(iat=0)), BODY, "expired"),
    (lambda: token(), BODY + b" ", "body_mismatch"),
    (lambda: token(bits=128), BODY, "zip_encryption"),
    (lambda: token(packet(iat=True)), BODY, "timestamp_format"),
])
def test_rejection_stage_is_logged_without_sensitive_values(caplog, value, body, stage):
    ciphertext = value()
    with pytest.raises(InvalidFioToken):
        decrypt_zip_fio(ciphertext, body, KEY, 300)
    assert f"fio identity rejected stage={stage}" in caplog.text
    assert FIO not in caplog.text
    assert PASSWORD.decode() not in caplog.text
    assert ciphertext not in caplog.text
    assert "Сколько будет" not in caplog.text


@pytest.mark.parametrize("value,reason", [
    (lambda: token(password=b"wrong"), "invalid_identity"),
    (lambda: token(packet(iat=int(time.time()) + 1000)), "invalid_identity"),
    (lambda: token(packet(iat=0)), "invalid_identity"),
    (lambda: "z1.invalid", "invalid_identity"),
    (lambda: token(), "key_not_configured"),
])
def test_invalid_header_identity_continues_as_guest(tmp_path, caplog, value, reason):
    settings = Settings(_env_file=None, storage_dir=tmp_path, no_borders_fios=[FIO],
                        fio_encryption_key=PASSWORD.decode() if reason == "invalid_identity" else None)
    calls = []

    class Agent:
        async def run(self, history, model=None, *, no_borders=False):
            calls.append(no_borders)
            yield {"type": "token", "text": "Ответ по документам"}
            yield {"type": "done"}

    app = FastAPI()
    app.include_router(router)
    app.state.app = NS(settings=settings, fio_identity=FioIdentityVerifier(settings), agent=Agent())
    ciphertext = value()
    with TestClient(app) as client, caplog.at_level(logging.INFO, logger="app.api.chat"):
        response = client.post("/api/v1/chat", content=BODY, headers={
            "Content-Type": "application/json", "X-Employee-Identity": ciphertext,
        })
    assert response.status_code == 200
    assert response.headers["X-RAG-Mode"] == "documents"
    assert "Ответ по документам" in response.text
    assert calls == [False]
    assert f"chat identity fallback mode=documents reason={reason}" in caplog.text
    assert "chat mode=documents identity_verified=False" in caplog.text
    assert FIO not in caplog.text and PASSWORD.decode() not in caplog.text and ciphertext not in caplog.text


def test_header_authenticates_actual_http_body(tmp_path):
    settings = Settings(storage_dir=tmp_path, fio_encryption_key=PASSWORD.decode(), no_borders_fios=[FIO])
    calls = []

    class Agent:
        async def run(self, history, model=None, *, no_borders=False):
            calls.append(no_borders)
            yield {"type": "done"}

    app = FastAPI()
    app.include_router(router)
    app.state.app = NS(settings=settings, fio_identity=FioIdentityVerifier(settings), agent=Agent())
    with TestClient(app) as client:
        headers = {"Content-Type": "application/json", "X-Employee-Identity": token()}
        authenticated = client.post("/api/v1/chat", content=BODY, headers=headers)
        assert authenticated.status_code == 200
        assert authenticated.headers["X-RAG-Mode"] == "no_borders"
        replay = client.post("/api/v1/chat", content=BODY, headers=headers)
        assert replay.status_code == 200
        assert replay.headers["X-RAG-Mode"] == "documents"
        changed = client.post("/api/v1/chat", content=BODY + b" ", headers={**headers, "X-Employee-Identity": token()})
        assert changed.status_code == 200
        assert changed.headers["X-RAG-Mode"] == "documents"
        ambiguous = json.loads(BODY)
        ambiguous["fio_encrypted"] = "v1.invalid"
        assert client.post("/api/v1/chat", json=ambiguous, headers=headers).status_code == 401
        # The uploaded 1C sender prepared a ZIP token but sent only BODY, losing the header.
        unsigned = client.post("/api/v1/chat", content=BODY, headers={"Content-Type": "application/json"})
        assert unsigned.status_code == 200
        assert unsigned.headers["X-RAG-Mode"] == "documents"
    assert calls == [True, False, False, False]
