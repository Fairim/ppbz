"""Одноразовый код из письма и отзывные серверные сессии веб-чата."""

import hashlib
import hmac
import secrets
import smtplib
import sqlite3
import ssl
import time
from contextlib import closing, contextmanager
from email.message import EmailMessage

from app.config import Settings

SESSION_COOKIE = "rag_session"
SESSION_TTL = 12 * 60 * 60
CODE_TTL = 10 * 60
MAX_ATTEMPTS = 5


class LoginRateLimited(Exception):
    pass


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class EmailAuth:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = settings.storage_dir / "security" / "email_auth.sqlite3"
        secret = settings.auth_code_secret
        self.key = secret.get_secret_value().encode() if secret else b""
        self.enabled = bool(settings.smtp_host and settings.smtp_from and len(self.key) >= 32)

    @contextmanager
    def _connect(self):
        self.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS challenges (
                id TEXT PRIMARY KEY, email TEXT NOT NULL, digest TEXT NOT NULL,
                sent_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                digest TEXT PRIMARY KEY, email TEXT NOT NULL, expires INTEGER NOT NULL
            )""")
            yield db

    def _code_hash(self, challenge: str, code: str) -> str:
        return hmac.digest(self.key, f"{challenge}:{code}".encode(), "sha256").hex()

    def start(self, email: str) -> str:
        now = int(time.time())
        challenge = secrets.token_urlsafe(32)
        code = f"{secrets.randbelow(1_000_000):06d}"
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM challenges WHERE sent_at <= ?", (now - 3600,))
            if (db.execute("SELECT count(*) FROM challenges").fetchone()[0] >= 60
                    or db.execute("SELECT 1 FROM challenges WHERE email=? AND sent_at>?", (email, now - 60)).fetchone()):
                raise LoginRateLimited
            # Отправка нового кода сразу отзывает предыдущий код этого адреса.
            db.execute("UPDATE challenges SET attempts=? WHERE email=?", (MAX_ATTEMPTS, email))
            db.execute("INSERT INTO challenges VALUES (?, ?, ?, ?, 0)",
                       (challenge, email, self._code_hash(challenge, code), now))
        try:
            self._send(email, code)
        except (OSError, smtplib.SMTPException):
            with self._connect() as db:
                db.execute("UPDATE challenges SET attempts=? WHERE id=?", (MAX_ATTEMPTS, challenge))
            raise
        return challenge

    def _send(self, email: str, code: str) -> None:
        settings = self.settings
        message = EmailMessage()
        message["From"] = settings.smtp_from
        message["To"] = email
        message["Subject"] = "Код входа в чат документов"
        message.set_content(f"Код для входа: {code}\n\nКод действует 10 минут.")
        tls = ssl.create_default_context()
        server = (smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=10, context=tls)
                  if settings.smtp_implicit_tls else smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10))
        with server:
            if not settings.smtp_implicit_tls:
                server.starttls(context=tls)
            if settings.smtp_username:
                password = settings.smtp_password
                server.login(settings.smtp_username, password.get_secret_value() if password else "")
            server.send_message(message)

    def verify(self, challenge: str, code: str, previous: str | None) -> tuple[str, str] | None:
        now = int(time.time())
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT email, digest FROM challenges WHERE id=? AND attempts<? AND sent_at>?",
                (challenge, MAX_ATTEMPTS, now - CODE_TTL),
            ).fetchone()
            if row is None:
                return None
            email, digest = row
            if not hmac.compare_digest(digest, self._code_hash(challenge, code)):
                db.execute("UPDATE challenges SET attempts=attempts+1 WHERE id=?", (challenge,))
                return None
            db.execute("UPDATE challenges SET attempts=? WHERE id=?", (MAX_ATTEMPTS, challenge))
            db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
            if previous:
                db.execute("DELETE FROM sessions WHERE digest=?", (_token_hash(previous),))
            token = secrets.token_urlsafe(32)
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)", (_token_hash(token), email, now + SESSION_TTL))
            return email, token

    def session_email(self, token: str | None) -> str | None:
        if not token or not self.enabled:
            return None
        with self._connect() as db:
            row = db.execute("SELECT email FROM sessions WHERE digest=? AND expires>?",
                             (_token_hash(token), int(time.time()))).fetchone()
        return row[0] if row else None

    def logout(self, token: str | None) -> None:
        if token and self.enabled:
            with self._connect() as db:
                db.execute("DELETE FROM sessions WHERE digest=?", (_token_hash(token),))
