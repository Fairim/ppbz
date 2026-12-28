import asyncio
import json
import logging
import sqlite3
from contextlib import aclosing
from typing import Literal

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.access import WEB_GUEST_FIO, has_no_borders_access
from app.email_auth import SESSION_COOKIE
from app.user_auth import ACCOUNT_COOKIE
from app.fio_crypto import MAX_TOKEN_LENGTH, InvalidFioToken
from app.fio_identity import FioEncryptionNotConfigured

router = APIRouter(prefix="/api/v1")
log = logging.getLogger(__name__)
SSE_HEARTBEAT_SECONDS = 10.0


async def _with_heartbeat(events):
    """Keep the web response alive while the agent is generating or checking an answer."""
    pending = None
    try:
        while True:
            pending = asyncio.ensure_future(anext(events))
            while not pending.done():
                completed, _ = await asyncio.wait((pending,), timeout=SSE_HEARTBEAT_SECONDS)
                if not completed:
                    yield None
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            finally:
                pending = None
            yield event
    finally:
        with CancelScope(shield=True):
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await events.aclose()


class Message(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[Message] = Field(min_length=1)
    model: str | None = None  # модель Ollama для этого запроса; по умолчанию — RAG_LLM_MODEL
    doc_id: str | None = None
    fio: str | None = None  # совместимость с гостевым фронтендом; не даёт расширенный доступ
    fio_encrypted: str | None = Field(default=None, max_length=MAX_TOKEN_LENGTH)


@router.get("/models")
async def models(request: Request) -> dict:
    app = request.app.state.app
    return {"default": app.settings.llm_model, "models": await app.agent.available_models()}


@router.post("/chat")
async def chat(req: ChatRequest, request: Request) -> StreamingResponse:
    app = request.app.state.app
    agent = app.agent
    history = [m.model_dump() for m in req.messages]
    no_borders = False
    identity_verified = False
    identity_header = request.headers.get("X-Employee-Identity")
    if identity_header is not None and req.fio_encrypted is not None:
        raise HTTPException(401, "Передан неоднозначный идентификатор сотрудника")
    if identity_header is not None or req.fio_encrypted is not None:
        try:
            if identity_header is not None:
                body = await request.body()
                fio = await asyncio.to_thread(app.fio_identity.verify_zip, identity_header, body)
            else:
                fio = await asyncio.to_thread(app.fio_identity.verify, req.fio_encrypted, history, req.model)
        except FioEncryptionNotConfigured:
            log.warning("chat identity fallback mode=documents reason=key_not_configured")
        except InvalidFioToken:
            log.warning("chat identity fallback mode=documents reason=invalid_identity")
        except (sqlite3.Error, OSError):
            raise HTTPException(503, "Не удалось проверить идентификатор сотрудника") from None
        else:
            no_borders = has_no_borders_access(fio, app.settings.no_borders_fios)
            identity_verified = True
    elif account_token := request.cookies.get(ACCOUNT_COOKIE):
        try:
            no_borders = bool(await asyncio.to_thread(app.user_auth.session_user, account_token))
        except (sqlite3.Error, OSError):
            raise HTTPException(503, "Не удалось проверить сессию.") from None
    elif session_token := request.cookies.get(SESSION_COOKIE):
        try:
            no_borders = bool(await asyncio.to_thread(app.email_auth.session_email, session_token))
        except sqlite3.Error:
            raise HTTPException(503, "Не удалось проверить сессию.") from None
    scope = {}
    if req.doc_id is not None:
        document = app.catalog.get(req.doc_id)
        if document is None:
            raise HTTPException(404, "Выбранный документ не найден. Обновите список документов.")
        scope = {"document": document}
    # Agent.available_models() всегда включает настроенную модель. Для неё
    # лишний сетевой вызов до начала SSE может задержать весь запрос.
    if req.model and req.model != app.settings.llm_model and req.model not in await agent.available_models():
        raise HTTPException(400, f"Модель «{req.model}» не скачана в Ollama")

    mode = "no_borders" if no_borders else "documents"
    # Диагностика режима без записи ФИО, токена, ключа и текста запроса.
    log.info("chat mode=%s identity_verified=%s", mode, identity_verified)

    web_request = (identity_header is None and req.fio_encrypted is None
                   and (req.fio == WEB_GUEST_FIO or request.cookies.get(ACCOUNT_COOKIE)
                        or request.cookies.get(SESSION_COOKIE)))

    async def events():
        stream = agent.run(history, model=req.model, no_borders=no_borders, **scope)
        if web_request:
            stream = _with_heartbeat(stream)
        async with aclosing(stream):
            async for event in stream:
                if await request.is_disconnected():
                    break
                if event is None:
                    yield ": heartbeat\n\n"
                else:
                    yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                      "X-RAG-Mode": mode})
