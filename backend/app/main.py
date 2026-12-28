"""uvicorn app.main:app --app-dir backend"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api import accounts, auth, chat, documents
from app.api.deps import AppState
from app.config import ROOT_DIR, get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.app = AppState.create(get_settings())
    yield


app = FastAPI(title="RAG по нормативным документам", lifespan=lifespan)
app.include_router(chat.router)
app.include_router(documents.router)
app.include_router(auth.router)
app.include_router(accounts.router)


class FrontendFiles(StaticFiles):
    """Статика без сборки и без хэшей в именах файлов: no-cache заставляет браузер сверять ETag
    при каждой загрузке — после обновления интерфейса не остаются старые JS-модули из кэша."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


FRONTEND = ROOT_DIR / "frontend"
if (FRONTEND / "index.html").exists():
    app.mount("/", FrontendFiles(directory=FRONTEND, html=True), name="frontend")
