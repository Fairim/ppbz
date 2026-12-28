"""Упаковать компилятор Vue и переносимый Node для Linux без npm на целевой машине."""

import argparse
import hashlib
import io
import json
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NODE_VERSION = "v24.22.3"
NODE_HASHES = {
    "arm64": "6e51a2ada00f0011cc266f65d98922b403d7ad88f809ca2aa615a5fe1ce6e86c",
    "x64": "4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb",
}
PACKAGES = ("@vue/compiler-dom", "@vue/compiler-core", "@vue/shared", "@babel/parser",
            "entities", "estree-walker", "source-map-js")
INSTRUCTIONS = """ОФЛАЙН-ОБНОВЛЕНИЕ ВАШИХ HTML-ШАБЛОНОВ

Этот комплект НЕ содержит фронтенд автора. Он читает frontend из вашего проекта,
компилирует ваши *.template.html в *.render.js, проверяет синтаксис и совместимость
с вашим Vue runtime, обновляет контейнер и сохраняет frontend в локальном образе.
Проверяется совпадение файлов с тем, что отдаёт HTTP-сервер.

На MSI (Linux), после переноса frontend-compiler-offline.tar.gz в домашнюю папку:

mkdir -p ~/frontend-compiler
tar -xzf ~/frontend-compiler-offline.tar.gz -C ~/frontend-compiler
bash ~/frontend-compiler/update.sh ~/rag

Вместо ~/rag укажите вашу папку с docker-compose.yml и изменённым frontend.
Backend должен быть запущен. После окончания нажмите в браузере Ctrl+Shift+R.
При ошибке HTML установка останавливается до изменения сайта.

Интернет, npm и установка Node.js на MSI не требуются. Переносимый Node.js
и Vue compiler включены в комплект. Поддерживаются Linux ARM64 и x86_64 с glibc
(обычные Ubuntu/Debian, включая MSI EdgeXpert). Нужны Docker Compose v2,
tar с поддержкой xz и sha256sum. Корневые права для Node не нужны.

Исходные HTML, JS и CSS остаются вашими. Компилируются все *.template.html из
frontend/src/components, в том числе ChatView.template.html и LoginForm.template.html.
Backend, его библиотеки, .env, модели и документы не заменяются.
Снимок текущего контейнера сохраняет его прежние исправления библиотек.
Резервная копия: <проект>/frontend-backups/<дата>.
Ручной откат: bash <проект>/frontend-backups/<дата>/rollback.sh
Нужен запас места на диске для образа, снимка контейнера и распаковки Node.

Node.js получен из https://nodejs.org/dist/v24.22.3/ с проверкой официальных SHA-256.
Vue compiler: 3.5.43; лицензии зависимостей включены в node_modules.
Комплект не запускает npm и ничего не скачивает на целевом сервере.
"""


def prepare(cache: Path, modules: Path, download=False) -> dict[str, bytes]:
    cache.mkdir(parents=True, exist_ok=True)
    files = {
        "update.sh": (ROOT / "scripts/update_frontend_offline.sh").read_bytes(),
        "rollback.sh": (ROOT / "scripts/rollback_frontend_offline.sh").read_bytes(),
        "compile.mjs": (ROOT / "scripts/compile_frontend_offline.mjs").read_bytes(),
        "INSTALL.txt": INSTRUCTIONS.encode(),
        "package.json": b'{"private":true,"type":"module"}\n',
    }
    for arch, expected in NODE_HASHES.items():
        filename = f"node-{NODE_VERSION}-linux-{arch}.tar.xz"
        path = cache / filename
        if not path.exists():
            if not download:
                raise FileNotFoundError(f"Нет {path}; для загрузки укажите --download")
            url = f"https://nodejs.org/dist/{NODE_VERSION}/{filename}"
            print(f"Загрузка {filename}…", flush=True)
            partial = path.with_suffix(path.suffix + ".partial")
            with urllib.request.urlopen(url, timeout=60) as response, partial.open("wb") as target:
                shutil.copyfileobj(response, target)
            partial.replace(path)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Не совпала официальная контрольная сумма: {filename}")
        # Проверяем структуру архива и наличие исполняемого файла ещё при сборке.
        with tarfile.open(path) as archive:
            assert archive.getmember(f"node-{NODE_VERSION}-linux-{arch}/bin/node").mode & 0o111
        files[f"runtime/node-linux-{arch}.tar.xz"] = data
        print(f"Проверен Node.js Linux {arch}: {len(data):,} байт", flush=True)
    for name in PACKAGES:
        package = modules / name
        metadata = json.loads((package / "package.json").read_text())
        if name.startswith("@vue/") and metadata["version"] != "3.5.43":
            raise ValueError(f"Требуется {name} версии 3.5.43")
        for path in sorted(package.rglob("*")):
            if path.is_file() and "node_modules" not in path.relative_to(package).parts and path.suffix != ".map":
                files[f"node_modules/{name}/{path.relative_to(package).as_posix()}"] = path.read_bytes()
    files["SHA256SUMS"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())).encode()
    return files


def build(cache: Path, modules: Path, output: Path, download=False):
    files = prepare(cache, modules, download)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz", compresslevel=3) as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            archive.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    output.with_name(output.name + ".sha256").write_text(f"{digest}  {output.name}\n")
    print(f"Готово: {output}\nРазмер: {output.stat().st_size:,} байт\nФайлов: {len(files)}\nSHA-256: {digest}", flush=True)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modules", type=Path, required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "dist/frontend-toolchain-cache")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/frontend-compiler-offline.tar.gz")
    parser.add_argument("--download", action="store_true")
    args = parser.parse_args()
    build(args.cache.resolve(), args.modules.resolve(), args.output.resolve(), args.download)
