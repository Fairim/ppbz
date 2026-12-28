"""AES-256 ZIP, создаваемый встроенным ЗаписьZipФайла платформы 1С."""

import base64
import hashlib
import hmac
import io
import json
import logging
import time
import uuid

import pyzipper

from app.fio_crypto import CLOCK_SKEW_SECONDS, MAX_FIO_LENGTH, MAX_TOKEN_LENGTH, InvalidFioToken, VerifiedFio

log = logging.getLogger(__name__)


def decrypt_zip_fio(token: str, body: bytes, key: bytes, ttl: int, *, now: int | None = None,
                    password: bytes | None = None) -> VerifiedFio:
    now = int(time.time()) if now is None else now
    stage = "token_format"
    try:
        if len(token) > MAX_TOKEN_LENGTH or not token.startswith("z1."):
            raise InvalidFioToken
        stage = "base64"
        raw = base64.b64decode(token[3:].encode("ascii"), validate=True)
        stage = "zip_format"
        with pyzipper.AESZipFile(io.BytesIO(raw)) as archive:
            stage = "zip_entries"
            items = archive.infolist()
            if len(items) != 1:
                raise InvalidFioToken
            info = items[0]
            stage = "zip_encryption"
            if info.is_dir() or not info.flag_bits & 1 or getattr(info, "wz_aes_strength", None) != 3:
                raise InvalidFioToken
            stage = "zip_size"
            if info.file_size > 4096:
                raise InvalidFioToken
            stage = "zip_compression"
            if info.compress_type not in (0, 8):
                raise InvalidFioToken
            stage = "zip_decryption"
            archive.setpassword(password if password is not None else base64.urlsafe_b64encode(key))
            with archive.open(info) as stream:
                content = stream.read(4097)
            stage = "zip_size"
            if len(content) > 4096 or len(content) != info.file_size:
                raise InvalidFioToken
        stage = "payload_json"
        payload = json.loads(content)
        stage = "payload_format"
        if not isinstance(payload, dict):
            raise InvalidFioToken
        fio, issued, digest = payload.get("fio"), payload.get("iat"), payload.get("body_sha256")
        stage = "fio_format"
        if not isinstance(fio, str) or not fio.strip() or len(fio) > MAX_FIO_LENGTH:
            raise InvalidFioToken
        stage = "timestamp_format"
        if type(issued) is not int:
            raise InvalidFioToken
        stage = "clock_ahead"
        if issued > now + CLOCK_SKEW_SECONDS:
            raise InvalidFioToken
        stage = "expired"
        if now >= issued + ttl:
            raise InvalidFioToken
        stage = "body_mismatch"
        if not isinstance(digest, str) or not hmac.compare_digest(digest, hashlib.sha256(body).hexdigest()):
            raise InvalidFioToken
        stage = "request_id"
        if not isinstance(payload.get("jti"), str):
            raise InvalidFioToken
        request_id = uuid.UUID(payload["jti"])
        fingerprint = hashlib.sha256(b"z1:" + request_id.bytes).hexdigest()
        return VerifiedFio(fio, issued + ttl, fingerprint)
    except (ValueError, TypeError, KeyError, UnicodeError, RuntimeError, OSError, EOFError,
            pyzipper.BadZipFile, NotImplementedError):
        # Only a fixed stage code. Never log the key, identity, request body or exception text.
        log.warning("fio identity rejected stage=%s", stage)
        raise InvalidFioToken("Недействительный зашифрованный идентификатор сотрудника") from None
