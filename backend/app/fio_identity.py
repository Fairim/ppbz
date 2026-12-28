"""Проверка токена 1С и защита от повторного использования между процессами backend."""

import sqlite3
import logging
import time
from contextlib import closing

from app.config import Settings
from app.fio_crypto import InvalidFioToken, decrypt_fio, load_key
from app.fio_zip import decrypt_zip_fio

log = logging.getLogger(__name__)

class FioEncryptionNotConfigured(ValueError):
    pass


class FioIdentityVerifier:
    def __init__(self, settings: Settings):
        secret = settings.fio_encryption_key
        self._key = load_key(secret.get_secret_value()) if secret else None
        # ZIP uses the exact configured password text, as does the 1C client.
        self._zip_password = secret.get_secret_value().encode("ascii") if secret else None
        self._ttl = settings.fio_token_ttl_seconds
        self._database = settings.storage_dir / "security" / "fio_tokens.sqlite3"

    def verify(self, token: str, messages: list[dict], model: str | None) -> str:
        if self._key is None:
            raise FioEncryptionNotConfigured
        now = int(time.time())
        verified = decrypt_fio(token, messages, model, self._key, self._ttl, now=now)
        self._consume(verified, now)
        return verified.fio

    def verify_zip(self, token: str, body: bytes) -> str:
        if self._key is None:
            raise FioEncryptionNotConfigured
        now = int(time.time())
        verified = decrypt_zip_fio(token, body, self._key, self._ttl, now=now, password=self._zip_password)
        self._consume(verified, now)
        return verified.fio

    def _consume(self, verified, now: int) -> None:
        self._database.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self._database, timeout=5)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS used_tokens (fingerprint TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)")
            try:
                with db:
                    db.execute("DELETE FROM used_tokens WHERE expires_at <= ?", (now,))
                    db.execute("INSERT INTO used_tokens VALUES (?, ?)", (verified.fingerprint, verified.expires_at))
            except sqlite3.IntegrityError:
                log.warning("fio identity rejected stage=replay")
                raise InvalidFioToken("Недействительный зашифрованный идентификатор сотрудника") from None
