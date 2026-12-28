"""Собрать переносимый комплект; Git, Docker, npm и сеть не используются."""

import argparse
import gzip
import hashlib
import io
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTRUCTIONS = """ОФЛАЙН-АКТИВАТОР ПАНЕЛИ АДМИНИСТРАТОРА

1. Перенесите ppbz-admin-offline.tar.gz на Linux-сервер, где уже работает RAG.
2. Распакуйте ОТДЕЛЬНО от рабочего проекта:
   mkdir -p ~/rag-admin-update
   tar -xzf ~/ppbz-admin-offline.tar.gz -C ~/rag-admin-update
3. Для обычного адреса http://сервер:8000 выполните:
   bash ~/rag-admin-update/activate.sh ~/rag --http
   Если сайт работает по HTTPS, вместо --http укажите --https.
   Замените ~/rag на фактическую папку с docker-compose.yml.
4. Сохраните показанный в терминале логин admin и случайный пароль.
   Если администратор уже существует, его данные не меняются.
5. Откройте http://сервер:8000/admin/ (либо свой HTTPS-адрес).
   Обновите страницу чата Ctrl+Shift+R. Вход пользователя — кнопка «Войти».

Интернет, GitHub, git, pip, npm и загрузка моделей не требуются.
Нужны уже работающий backend, Docker с Compose v2, bash и sha256sum.
Активатор проверяет контрольные суммы, делает снимок текущего контейнера,
создаёт новый образ из этого снимка БЕЗ сети и проверяет его перед заменой.
Так сохраняются внесённые в контейнер исправления Python-библиотек.
На время установки backend перезапускается; дождитесь окончания команды.
На диске должно хватать места для снимка контейнера, образа и резервной копии.

Модели, документы, Qdrant, ключи 1С и прочие параметры LLM сохраняются.
В .env меняется только RAG_AUTH_COOKIE_SECURE согласно --http/--https.
Без явного указания режима используется безопасный режим --https.
Пароль генерируется НА ВАШЕМ СЕРВЕРЕ и не включён в архив.
Внешняя почта и SMTP для входа по паролю не нужны.

При ошибке после начала замены активатор возвращает предыдущие код, .env
и образ. Резервные файлы: <проект>/admin-backups/<дата>/.
Ручной откат: bash <проект>/admin-backups/<дата>/rollback.sh
База пользователей и документы при откате не удаляются.
После успешной установки не пересоздавайте backend из старого образа.

Подробное руководство пользователя: README-admin.md.
"""


def payload() -> dict[str, bytes]:
    files = {
        "activate.sh": b'#!/usr/bin/env bash\nset -euo pipefail\nROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)\nexec bash "$ROOT/scripts/activate_admin_offline.sh" "$@"\n',
        "INSTALL.txt": INSTRUCTIONS.encode(),
    }
    for rel in ("README-admin.md", "README-outlook.md", "Dockerfile.admin-offline",
                "scripts/activate_admin_offline.sh", "scripts/rollback_admin_offline.sh", "scripts/check_admin_offline.py"):
        files[rel] = (ROOT / rel).read_bytes()
    for directory in ("backend/app", "frontend/src", "frontend/vendor", "frontend/login", "frontend/admin", "frontend/plain"):
        for path in sorted((ROOT / directory).rglob("*")):
            if path.is_symlink():
                raise ValueError(f"Символическая ссылка недопустима: {path}")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc" and path.name != ".DS_Store":
                files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    files["frontend/index.html"] = (ROOT / "frontend/index.html").read_bytes()
    files["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    ).encode()
    return files


def build(output: Path) -> Path:
    files = payload()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755 if name.endswith(".sh") else 0o644
                archive.addfile(info, io.BytesIO(data))
    checksum = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_name(output.name + ".sha256").write_text(f"{checksum}  {output.name}\n")
    print(f"Архив: {output}\nРазмер: {output.stat().st_size:,} байт\nФайлов: {len(files)}\nSHA-256: {checksum}")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist/ppbz-admin-offline.tar.gz")
    build(parser.parse_args().output.resolve())
