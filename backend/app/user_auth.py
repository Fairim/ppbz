"""Локальные учётные записи, хеши паролей и отзывные серверные сессии."""

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager

from app.config import Settings
from app.email_auth import SESSION_TTL, _token_hash

ACCOUNT_COOKIE = "rag_account_session"
ITERATIONS = 600_000
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,63}")


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


def validate_username(username: str) -> str:
    username = username.strip().lower()
    if not USERNAME.fullmatch(username):
        raise AuthError(400, "Логин: 3–64 символа, латинские буквы, цифры, точка, дефис или подчёркивание.")
    return username


def validate_password(password: str) -> str:
    if not 12 <= len(password) <= 128 or not password.strip():
        raise AuthError(400, "Пароль должен содержать от 12 до 128 символов.")
    return password


def password_hash(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def check_password(password: str, encoded: str) -> bool:
    _, rounds, salt, digest = encoded.split("$")
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds)).hex()
    return hmac.compare_digest(actual, digest)


class UserAuth:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = settings.storage_dir / "security" / "users.sqlite3"
        # Та же стоимость проверки для несуществующего логина.
        self.dummy_hash = password_hash(secrets.token_urlsafe(32))

    @contextmanager
    def _connect(self):
        self.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
                created_at INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS account_sessions (
                digest TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS sessions_user ON account_sessions(user_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS login_attempts (
                bucket TEXT NOT NULL, sent_at INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS attempts_bucket ON login_attempts(bucket, sent_at)")
            yield db

    @staticmethod
    def _public(row) -> dict:
        return {key: row[key] for key in ("id", "username", "role", "created_at")}

    def bootstrap_admin(self, username: str, password: str) -> bool:
        username = validate_username(username)
        encoded = password_hash(validate_password(password))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
                return False
            db.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,'admin',?)",
                       (username, encoded, int(time.time())))
            return True

    def _attempt(self, identity: str, ip: str):
        now = int(time.time())
        buckets = [("identity:" + identity, 10), ("ip:" + _token_hash(ip), 50)]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM login_attempts WHERE sent_at<=?", (now - 900,))
            for bucket, limit in buckets:
                if db.execute("SELECT count(*) FROM login_attempts WHERE bucket=?", (bucket,)).fetchone()[0] >= limit:
                    raise AuthError(429, "Слишком много попыток. Повторите через 15 минут.")
            db.executemany("INSERT INTO login_attempts VALUES (?,?)", [(b, now) for b, _ in buckets])

    @staticmethod
    def _issue(db, user_id: int) -> str:
        now = int(time.time())
        db.execute("DELETE FROM account_sessions WHERE expires<=?", (now,))
        token = secrets.token_urlsafe(32)
        db.execute("INSERT INTO account_sessions VALUES (?,?,?)", (_token_hash(token), user_id, now + SESSION_TTL))
        return token

    def login(self, username: str, password: str, ip: str, previous: str | None = None):
        username = username.strip().lower()
        self._attempt("login:" + username, ip)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            valid = check_password(password, row["password_hash"] if row else self.dummy_hash)
            if not row or not valid:
                raise AuthError(401, "Неверный логин или пароль.")
            if previous:
                db.execute("DELETE FROM account_sessions WHERE digest=?", (_token_hash(previous),))
            return self._public(row), self._issue(db, row["id"])

    def _require(self, db, token: str | None, *, admin=False):
        row = db.execute("""SELECT users.* FROM users JOIN account_sessions ON users.id=account_sessions.user_id
            WHERE digest=? AND expires>?""", (_token_hash(token or ""), int(time.time()))).fetchone()
        if row is None:
            raise AuthError(401, "Войдите по логину и паролю.")
        if admin and row["role"] != "admin":
            raise AuthError(403, "Доступно только администратору.")
        return row

    def session_user(self, token: str | None) -> dict | None:
        if not token or len(token) > 128:
            return None
        with self._connect() as db:
            try:
                return self._public(self._require(db, token))
            except AuthError:
                return None

    def logout(self, token: str | None):
        if token:
            with self._connect() as db:
                db.execute("DELETE FROM account_sessions WHERE digest=?", (_token_hash(token),))

    def list_users(self, token: str):
        with self._connect() as db:
            self._require(db, token, admin=True)
            return [self._public(row) for row in db.execute("SELECT * FROM users ORDER BY id")]

    def create_user(self, token: str, username: str, password: str | None = None):
        username = validate_username(username)
        password = validate_password(password if password is not None else secrets.token_urlsafe(18))
        encoded = password_hash(password)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require(db, token, admin=True)
            try:
                cursor = db.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES (?,?,'user',?)",
                                    (username, encoded, int(time.time())))
            except sqlite3.IntegrityError:
                raise AuthError(409, "Этот логин уже занят.") from None
            row = db.execute("SELECT * FROM users WHERE id=?", (cursor.lastrowid,)).fetchone()
            return {"user": self._public(row), "password": password}

    def delete_user(self, token: str, user_id: int):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require(db, token, admin=True)
            self._target(db, user_id)
            db.execute("DELETE FROM users WHERE id=?", (user_id,))

    @staticmethod
    def _target(db, user_id: int):
        row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            raise AuthError(404, "Пользователь не найден.")
        if row["role"] == "admin":
            raise AuthError(400, "Пароль администратора меняется в его личном кабинете. Удаление администратора запрещено.")
        return row

    def reset_password(self, token: str, user_id: int):
        password = secrets.token_urlsafe(18)
        encoded = password_hash(password)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require(db, token, admin=True)
            row = self._target(db, user_id)
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (encoded, user_id))
            db.execute("DELETE FROM account_sessions WHERE user_id=?", (user_id,))
            return {"user": self._public(row), "password": password}

    def change_password(self, token: str, current: str, new: str, ip: str):
        validate_password(new)
        if hmac.compare_digest(current.encode(), new.encode()):
            raise AuthError(400, "Новый пароль должен отличаться от текущего.")
        user = self.session_user(token)
        if not user:
            raise AuthError(401, "Сессия завершена. Войдите снова.")
        self._attempt("change:" + str(user["id"]), ip)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._require(db, token)
            if not check_password(current, row["password_hash"]):
                raise AuthError(401, "Текущий пароль неверен.")
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash(new), row["id"]))
            db.execute("DELETE FROM account_sessions WHERE user_id=?", (row["id"],))
            return self._public(row), self._issue(db, row["id"])


def main():
    import argparse
    from app.config import get_settings

    parser = argparse.ArgumentParser(description="Создать первого администратора веб-чата")
    parser.add_argument("command", choices=["create-admin"])
    parser.add_argument("--username", default="admin")
    args = parser.parse_args()
    password = secrets.token_urlsafe(18)
    auth = UserAuth(get_settings())
    if not auth.bootstrap_admin(args.username, password):
        parser.exit(1, "Администратор уже существует; его пароль не изменён.\n")
    print(f"Логин: {validate_username(args.username)}\nПароль: {password}\nСохраните пароль: повторно он не показывается.")


if __name__ == "__main__":
    main()
