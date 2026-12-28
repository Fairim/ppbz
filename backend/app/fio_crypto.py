"""Прежний формат AES-GCM и генератор общего ключа для запуска на DGX.

Новый модуль 1С использует встроенный ZIP AES-256 и не запускает этот файл.

CLI: python fio_crypto.py keygen
     python fio_crypto.py encrypt --input request.json --output encrypted.json
Ключ читается только из RAG_FIO_ENCRYPTION_KEY; в аргументы команды он не передаётся.
"""

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOKEN_PREFIX = "v1."
TOKEN_AAD = b"ppbz:chat:fio:v1"
MAX_TOKEN_LENGTH = 4096
MAX_FIO_LENGTH = 300
CLOCK_SKEW_SECONDS = 30


class InvalidFioToken(ValueError):
    """Токен повреждён, просрочен или не относится к этому запросу."""


class InvalidFioKey(ValueError):
    """Ключ не является Base64-представлением 32 случайных байт."""


def _decode_base64(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)


def generate_key() -> str:
    return base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii")


def load_key(value: str) -> bytes:
    try:
        key = _decode_base64(value)
        if len(key) == 32:
            return key
    except (ValueError, binascii.Error):
        pass
    raise InvalidFioKey("RAG_FIO_ENCRYPTION_KEY: требуется Base64-ключ из 32 случайных байт")


def request_hash(messages: list[dict], model: str | None) -> str:
    # Массивы исключают различия порядка ключей JSON между языками.
    data = [model, [[m["role"], m["content"]] for m in messages]]
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class VerifiedFio:
    fio: str = field(repr=False)
    expires_at: int
    fingerprint: str


def encrypt_fio(fio: str, messages: list[dict], model: str | None, key: bytes) -> str:
    if not isinstance(fio, str) or not fio.strip() or len(fio) > MAX_FIO_LENGTH:
        raise ValueError("Необходимо полное ФИО текущего пользователя")
    payload = {"fio": fio, "iat": int(time.time()), "request_hash": request_hash(messages, model)}
    nonce = os.urandom(12)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, TOKEN_AAD)
    return TOKEN_PREFIX + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_fio(token: str, messages: list[dict], model: str | None, key: bytes,
                ttl: int, *, now: int | None = None) -> VerifiedFio:
    now = int(time.time()) if now is None else now
    try:
        if len(token) > MAX_TOKEN_LENGTH or not token.startswith(TOKEN_PREFIX):
            raise InvalidFioToken
        raw = _decode_base64(token[len(TOKEN_PREFIX):])
        if len(raw) < 12 + 16 + 1:
            raise InvalidFioToken
        plaintext = AESGCM(key).decrypt(raw[:12], raw[12:], TOKEN_AAD)
        payload = json.loads(plaintext)
        if not isinstance(payload, dict):
            raise InvalidFioToken
        fio, issued, digest = payload.get("fio"), payload.get("iat"), payload.get("request_hash")
        if not isinstance(fio, str) or not fio.strip() or len(fio) > MAX_FIO_LENGTH:
            raise InvalidFioToken
        if type(issued) is not int or issued > now + CLOCK_SKEW_SECONDS or now >= issued + ttl:
            raise InvalidFioToken
        if not isinstance(digest, str) or not hmac.compare_digest(digest, request_hash(messages, model)):
            raise InvalidFioToken
        return VerifiedFio(fio, issued + ttl, hashlib.sha256(raw).hexdigest())
    except (ValueError, TypeError, InvalidTag, UnicodeError):
        raise InvalidFioToken("Недействительный зашифрованный идентификатор сотрудника") from None


def encrypt_request(body: dict, key: bytes) -> dict:
    """Готовое тело для HTTP-запроса 1С: открытое ФИО удаляется."""
    messages, model = body.get("messages"), body.get("model")
    if (not isinstance(messages, list) or not messages
            or not all(isinstance(m, dict) and m.get("role") in ("user", "assistant")
                       and isinstance(m.get("content"), str) for m in messages)
            or (model is not None and not isinstance(model, str))):
        raise ValueError("Неверный формат messages или model")
    token = encrypt_fio(body.get("fio"), messages, model, key)
    return {"messages": [{"role": m["role"], "content": m["content"]} for m in messages],
            "model": model, "fio_encrypted": token}


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("keygen", help="сгенерировать новый общий ключ")
    encrypt = commands.add_parser("encrypt", help="зашифровать ФИО в JSON-запросе")
    encrypt.add_argument("--input", type=Path, help="UTF-8 JSON; без параметра — stdin")
    encrypt.add_argument("--output", type=Path, help="готовый JSON; без параметра — stdout")
    encrypt.add_argument("--key-file", type=Path, help="защищённый серверный файл с ключом вместо окружения")
    args = parser.parse_args()
    if args.command == "keygen":
        print(generate_key())
        return 0
    try:
        key_text = (args.key_file.read_text(encoding="utf-8-sig").strip() if args.key_file
                    else os.environ.get("RAG_FIO_ENCRYPTION_KEY", ""))
        key = load_key(key_text)
        source = args.input.read_text(encoding="utf-8-sig") if args.input else sys.stdin.read()
        body = json.loads(source)
        if not isinstance(body, dict):
            raise ValueError("JSON-запрос должен быть объектом")
        result = json.dumps(encrypt_request(body, key), ensure_ascii=True, separators=(",", ":"))
        if args.output:
            # Не перезаписываем существующий файл, в том числе подставленную ссылку.
            with args.output.open("x", encoding="utf-8") as output:
                output.write(result)
        else:
            print(result)
        return 0
    except (ValueError, OSError, UnicodeError):
        # Не выводим входной JSON, ФИО, ключ или traceback в журнал 1С.
        print("Не удалось зашифровать ФИО: проверьте ключ, формат запроса и доступ к файлам.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
