"""Проверки подмены, срока действия, привязки запроса и межпроцессной защиты от повтора."""

import base64
import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app import fio_crypto
from app.config import Settings
from app.fio_crypto import (CLOCK_SKEW_SECONDS, TOKEN_AAD, InvalidFioKey, InvalidFioToken,
                            decrypt_fio, encrypt_fio, encrypt_request, generate_key, load_key, request_hash)
from app.fio_identity import FioIdentityVerifier

# Общедоступный тестовый ключ, не использовать при развёртывании.
KEY = bytes(range(32))
KEY_TEXT = base64.urlsafe_b64encode(KEY).decode("ascii")
FIO = "Петров Пётр Петрович"
MESSAGES = [{"role": "user", "content": "Привет!\nПуть /docs: «тест» 😀"}]
NOW = 1_800_000_000
REAL_TIME = time.time


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(fio_crypto.time, "time", lambda: NOW)


def _token_with_payload(payload, *, key=KEY, aad=TOKEN_AAD):
    nonce = os.urandom(12)
    plaintext = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return "v1." + base64.urlsafe_b64encode(nonce + AESGCM(key).encrypt(nonce, plaintext, aad)).decode("ascii")


def _payload(**changes):
    return {"fio": FIO, "iat": NOW, "request_hash": request_hash(MESSAGES, None), **changes}


def test_random_encryption_preserves_unicode_and_hides_fio():
    first, second = [encrypt_fio(FIO, MESSAGES, None, KEY) for _ in range(2)]
    assert first != second and FIO not in first
    verified = decrypt_fio(first, MESSAGES, None, KEY, 300, now=NOW)
    assert verified.fio == FIO and verified.expires_at == NOW + 300
    assert FIO not in repr(verified)


def test_encrypt_request_removes_plain_identity_and_preserves_model():
    body = encrypt_request({"messages": MESSAGES, "model": "other:3b", "fio": FIO, "no_borders": True}, KEY)
    assert set(body) == {"messages", "model", "fio_encrypted"}
    assert decrypt_fio(body["fio_encrypted"], MESSAGES, "other:3b", KEY, 300, now=NOW).fio == FIO


def test_decrypts_independent_node_crypto_vector():
    # Сформирован node:crypto.createCipheriv('aes-256-gcm', KEY, bytes(range(12))).
    # Фиксированные ключ и nonce допустимы только в этом общедоступном тестовом векторе.
    token = ("v1.AAECAwQFBgcICQoLPCCwcqrH-Dld3kc-YGup7VNoV4bQq8CtqbZnVJ1J0C3RpX9-fkHCJqQWr1VZAAoUzDAB-XjskuIPpxopKNPF3twetB-ipEMSaAvCD5znLNIavv1QEloyW8jJpq0eldi5qslt05Qg_Symeg-CKkcZGooBVcmF_Baofsk1qOCFXz6OZjXxhOf6amnYeMRf6S2gAtaeDXwMtlKEjs19JS9rMCbiEw==")
    assert decrypt_fio(token, MESSAGES, None, KEY, 300, now=NOW).fio == FIO


@pytest.mark.parametrize("token", ["", "v0.abc", "v1.!!!", "v1.ё", "v1.AA==", "v1." + "A" * 4096])
def test_malformed_token_is_rejected(token):
    with pytest.raises(InvalidFioToken):
        decrypt_fio(token, MESSAGES, None, KEY, 300, now=NOW)


@pytest.mark.parametrize("part", [0, 12, -1])
def test_modified_nonce_ciphertext_or_tag_is_rejected(part):
    token = encrypt_fio(FIO, MESSAGES, None, KEY)
    raw = bytearray(base64.urlsafe_b64decode(token[3:]))
    raw[part] ^= 1
    with pytest.raises(InvalidFioToken):
        decrypt_fio("v1." + base64.urlsafe_b64encode(raw).decode("ascii"), MESSAGES, None, KEY, 300, now=NOW)


def test_wrong_key_and_different_protocol_are_rejected():
    for token in [encrypt_fio(FIO, MESSAGES, None, bytes(reversed(KEY))),
                  _token_with_payload(_payload(), aad=b"another-service")]:
        with pytest.raises(InvalidFioToken):
            decrypt_fio(token, MESSAGES, None, KEY, 300, now=NOW)


@pytest.mark.parametrize("issued, allowed", [(NOW - 299, True), (NOW - 300, False),
                                          (NOW + CLOCK_SKEW_SECONDS, True),
                                          (NOW + CLOCK_SKEW_SECONDS + 1, False)])
def test_expiration_and_clock_skew(issued, allowed):
    token = _token_with_payload(_payload(iat=issued))
    if allowed:
        assert decrypt_fio(token, MESSAGES, None, KEY, 300, now=NOW).fio == FIO
    else:
        with pytest.raises(InvalidFioToken):
            decrypt_fio(token, MESSAGES, None, KEY, 300, now=NOW)


@pytest.mark.parametrize("payload", [[], None, "name", {}, _payload(fio=""), _payload(fio=None),
                                   _payload(fio="x" * 301), _payload(iat=True), _payload(iat=str(NOW)),
                                   _payload(request_hash=None), _payload(request_hash="ё")])
def test_invalid_claims_are_rejected(payload):
    with pytest.raises(InvalidFioToken):
        decrypt_fio(_token_with_payload(payload), MESSAGES, None, KEY, 300, now=NOW)


@pytest.mark.parametrize("model, messages", [("other:3b", MESSAGES), (None, list(reversed(MESSAGES)) + MESSAGES),
                                           (None, [{"role": "assistant", "content": MESSAGES[0]["content"]}]),
                                           (None, [{"role": "user", "content": "другой вопрос"}])])
def test_history_role_content_and_model_are_authenticated(model, messages):
    with pytest.raises(InvalidFioToken):
        decrypt_fio(encrypt_fio(FIO, MESSAGES, None, KEY), messages, model, KEY, 300, now=NOW)


@pytest.mark.parametrize("value", ["", "password", "!" * 44, "ё" * 44,
                                 base64.urlsafe_b64encode(b"a" * 16).decode("ascii")])
def test_keys_must_be_256_bit_base64(value):
    with pytest.raises(InvalidFioKey) as error:
        load_key(value)
    assert value == "" or value not in str(error.value)


def test_generated_keys_are_random_and_secret_in_settings():
    first, second = generate_key(), generate_key()
    assert len(load_key(first)) == 32 and first != second
    assert first not in repr(Settings(fio_encryption_key=first))


def _settings(tmp_path):
    return Settings(storage_dir=tmp_path, fio_encryption_key=KEY_TEXT, fio_token_ttl_seconds=300)


def test_replay_is_rejected_after_verifier_restart_and_for_alternate_base64(tmp_path):
    settings = _settings(tmp_path)
    token = encrypt_fio(FIO, MESSAGES, None, KEY)
    assert FioIdentityVerifier(settings).verify(token, MESSAGES, None) == FIO
    raw = base64.urlsafe_b64decode(token[3:])
    alternate_token = "v1." + base64.b64encode(raw).decode("ascii")
    with pytest.raises(InvalidFioToken):
        FioIdentityVerifier(settings).verify(alternate_token, MESSAGES, None)
    with sqlite3.connect(tmp_path / "security" / "fio_tokens.sqlite3") as db:
        rows = db.execute("SELECT * FROM used_tokens").fetchall()
    assert len(rows) == 1 and FIO not in str(rows) and token not in str(rows)


def test_concurrent_replay_has_exactly_one_success(tmp_path):
    settings = _settings(tmp_path)
    token = encrypt_fio(FIO, MESSAGES, None, KEY)

    def verify(_):
        try:
            FioIdentityVerifier(settings).verify(token, MESSAGES, None)
            return True
        except InvalidFioToken:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(verify, range(8))) == 1


def test_expired_replay_records_are_cleaned(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    verifier = FioIdentityVerifier(settings)
    verifier.verify(encrypt_fio(FIO, MESSAGES, None, KEY), MESSAGES, None)
    monkeypatch.setattr(fio_crypto.time, "time", lambda: NOW + 301)
    verifier.verify(encrypt_fio(FIO, MESSAGES, None, KEY), MESSAGES, None)
    with sqlite3.connect(tmp_path / "security" / "fio_tokens.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM used_tokens").fetchone() == (1,)


def test_cli_can_be_copied_to_1c_server_and_accepts_bom(tmp_path):
    helper = tmp_path / "fio_crypto.py"
    helper.write_bytes(Path(fio_crypto.__file__).read_bytes())
    source, target = tmp_path / "in.json", tmp_path / "out.json"
    source.write_text(json.dumps({"fio": FIO, "messages": MESSAGES}, ensure_ascii=False), encoding="utf-8-sig")
    env = {**os.environ, "RAG_FIO_ENCRYPTION_KEY": KEY_TEXT}
    run = subprocess.run([sys.executable, str(helper), "encrypt", "--input", str(source), "--output", str(target)],
                         env=env, capture_output=True, text=True)
    assert run.returncode == 0 and not run.stdout and not run.stderr
    body = json.loads(target.read_text("utf-8"))
    assert "fio" not in body and FIO not in target.read_text("utf-8")
    assert decrypt_fio(body["fio_encrypted"], MESSAGES, None, KEY, 300,
                       now=int(REAL_TIME())).fio == FIO


def test_cli_errors_do_not_expose_key_or_name(tmp_path):
    helper = Path(fio_crypto.__file__)
    run = subprocess.run([sys.executable, str(helper), "encrypt"], input=json.dumps({"fio": FIO}),
                         env={**os.environ, "RAG_FIO_ENCRYPTION_KEY": KEY_TEXT}, capture_output=True, text=True)
    assert run.returncode == 1 and not run.stdout
    assert FIO not in run.stderr and KEY_TEXT not in run.stderr and "Traceback" not in run.stderr


def test_cli_reads_server_key_file_without_environment(tmp_path):
    key_file = tmp_path / "fio.key"
    key_file.write_text(KEY_TEXT + "\n", encoding="utf-8-sig")
    env = {k: v for k, v in os.environ.items() if k != "RAG_FIO_ENCRYPTION_KEY"}
    run = subprocess.run([sys.executable, fio_crypto.__file__, "encrypt", "--key-file", str(key_file)],
                         input=json.dumps({"fio": FIO, "messages": MESSAGES}),
                         env=env, capture_output=True, text=True)
    assert run.returncode == 0 and not run.stderr
    body = json.loads(run.stdout)
    assert decrypt_fio(body["fio_encrypted"], MESSAGES, None, KEY, 300, now=int(REAL_TIME())).fio == FIO
    assert FIO not in run.stdout and KEY_TEXT not in run.stdout
