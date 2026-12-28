"""Проверка содержимого офлайн-образа без LLM, Qdrant, сети и рабочей базы."""

import argparse
import tempfile
from pathlib import Path
from types import SimpleNamespace


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-imports", action="store_true")
    parser.add_argument("--frontend", type=Path, default=Path("/app/frontend"))
    args = parser.parse_args()
    if args.check_imports:
        import app.main  # noqa: F401 — совместимость с реальными Python/ML-библиотеками

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import accounts, auth, chat
    from app.config import Settings
    from app.email_auth import EmailAuth
    from app.user_auth import UserAuth

    required = ["index.html", "admin/index.html", "login/index.html", "src/admin.js", "src/auth.js",
                "src/chat-stream.js", "src/style.css", "vendor/vue.esm-browser.prod.js",
                "vendor/marked.esm.js", "vendor/purify.es.mjs"]
    required += [f"src/components/{name}{suffix}" for name in (
        "ChatView", "LoginForm", "AccountPanel", "AdminView", "MessageItem", "SourceCard"
    ) for suffix in (".js", ".render.js")]
    for rel in required:
        assert (args.frontend / rel).is_file(), f"Нет файла frontend/{rel}"

    class Agent:
        async def run(self, history, model=None, *, no_borders=False):
            yield {"type": "done"}

    with tempfile.TemporaryDirectory(prefix="admin-probe-") as folder:
        settings = Settings(_env_file=None, storage_dir=Path(folder))
        users = UserAuth(settings)
        users.bootstrap_admin("admin", "offline-probe-admin-password")
        app = FastAPI()
        for router in (accounts.router, auth.router, chat.router):
            app.include_router(router)
        app.state.app = SimpleNamespace(settings=settings, user_auth=users, email_auth=EmailAuth(settings), agent=Agent())
        with TestClient(app, base_url="https://offline.test") as admin, TestClient(app, base_url="https://offline.test") as user:
            credentials = {"username": "admin", "password": "offline-probe-admin-password"}
            assert admin.post("/api/v1/auth/login", json=credentials).status_code == 200
            response = admin.post("/api/v1/admin/users", json={"username": "tester"})
            assert response.status_code == 201
            issued = response.json()
            assert user.post("/api/v1/auth/login", json={"username": "tester", "password": issued["password"]}).status_code == 200
            question = {"messages": [{"role": "user", "content": "Test"}]}
            assert user.post("/api/v1/chat", json=question).headers["X-RAG-Mode"] == "no_borders"
            assert user.get("/api/v1/admin/users").status_code == 403
            assert admin.delete(f'/api/v1/admin/users/{issued["user"]["id"]}').status_code == 200
            assert user.post("/api/v1/chat", json=question).headers["X-RAG-Mode"] == "documents"
    print("Проверка офлайн-образа: файлы, вход, права и отзыв доступа — OK")


if __name__ == "__main__":
    main()
