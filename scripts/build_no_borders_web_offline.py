"""Собрать офлайн-обновление расширенных ответов и фильтра для Python-сайта."""

import hashlib
import io
from pathlib import Path
import tarfile


ROOT = Path(__file__).resolve().parents[1]
NAME = "ppbz-no-borders-web-python-v4"
FILES = (
    "backend/app/api/chat.py",
    "backend/app/rag/agent.py",
    "backend/app/rag/prompt_no_borders.py",
    "backend/app/rag/catalog.py",
    "backend/app/rag/tools.py",
    "scripts/install_no_borders_image_offline.sh",
    "scripts/check_llm_tools_offline.py",
)
SCRIPT_FILES = {
    "scripts/Dockerfile.no-borders-offline": "scripts/Dockerfile.no-borders-web-offline",
    "scripts/install_no_borders_offline.sh": "scripts/install_no_borders_web_offline.sh",
    "scripts/check_no_borders_offline.py": "scripts/check_no_borders_web_offline.py",
}
README = f"""Офлайн-обновление Python-backend веб-сайта (расширенные ответы, фильтр и SSE heartbeat).

Скопируйте архив и файл контрольной суммы в домашнюю папку офлайн-DGX. Выполните:

  cd "$HOME"
  sha256sum -c {NAME}.tar.gz.sha256 &&
    mkdir -p "$HOME/rag-web-update" &&
    tar -xzf {NAME}.tar.gz -C "$HOME/rag-web-update" &&
    sudo bash "$HOME/rag-web-update/{NAME}/scripts/install_no_borders_image_offline.sh" "$HOME/rag"

Если Docker работает от пользователя, запустите установщик через bash.
Для проверки связи с моделью и разбора вызова инструмента из работающего backend:

  cd "$HOME/rag"
  sudo docker compose exec -T backend python - < "$HOME/rag-web-update/{NAME}/scripts/check_llm_tools_offline.py"

Установщик сохраняет резервный тег локального образа Python-backend и копии пяти модулей,
проверяет исправление на временной базе и обновляет контейнер и локальный образ.
Веб-подключение получает служебный SSE-комментарий каждые 10 секунд ожидания модели.
Запросы к настроенной модели начинают обработку без повторной загрузки списка моделей.

После установки откройте сайт, войдите по логину и паролю и выберите «Все документы».
Проверьте общий вопрос (например, «Сколько будет 2 + 2?») и вопрос по внутренним документам.
При выборе конкретного документа поиск и ответы ограничены этим документом.
"""


def main() -> None:
    output = ROOT / "dist" / f"{NAME}.tar.gz"
    output.parent.mkdir(exist_ok=True)
    with tarfile.open(output, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        for file in FILES:
            archive.add(ROOT / file, arcname=f"{NAME}/{file}", recursive=False)
        for target, source in SCRIPT_FILES.items():
            archive.add(ROOT / source, arcname=f"{NAME}/{target}", recursive=False)
        content = README.encode("utf-8")
        info = tarfile.TarInfo(f"{NAME}/README.txt")
        info.size = len(content)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(content))

    with output.open("rb") as data:
        digest = hashlib.file_digest(data, "sha256").hexdigest()
    output.with_suffix(output.suffix + ".sha256").write_text(f"{digest}  {output.name}\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
