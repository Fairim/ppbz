"""Вход, проверка текущей сессии и выход из веб-чата."""

import asyncio
import re
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, StringConstraints

from app.email_auth import SESSION_COOKIE, SESSION_TTL, EmailAuth, LoginRateLimited
from app.api.accounts import protect_origin, _call
from app.user_auth import ACCOUNT_COOKIE

router = APIRouter(prefix="/api/v1/auth", dependencies=[Depends(protect_origin)])
_EMAIL = re.compile(r"(?=.{1,64}@)[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@[a-z0-9.-]+")


class StartLogin(BaseModel):
    email: Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254)]


class VerifyLogin(BaseModel):
    challenge: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
    code: Annotated[str, StringConstraints(pattern=r"^[0-9]{6}$")]


def _configured(request: Request) -> EmailAuth:
    auth = request.app.state.app.email_auth
    if not auth.enabled:
        raise HTTPException(503, "Вход по почте пока не настроен.")
    return auth


@router.post("/start")
async def start(body: StartLogin, request: Request, response: Response) -> dict:
    auth = _configured(request)
    domain = body.email.rpartition("@")[2]
    if not _EMAIL.fullmatch(body.email) or domain not in {d.strip().lower() for d in auth.settings.auth_email_domains}:
        raise HTTPException(400, "Введите адрес Outlook или разрешённой рабочей почты.")
    try:
        challenge = await asyncio.to_thread(auth.start, body.email)
    except LoginRateLimited:
        raise HTTPException(429, "Слишком много запросов. Попробуйте позже.") from None
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "Не удалось отправить код. Попробуйте позже.") from None
    response.headers["Cache-Control"] = "no-store"
    return {"challenge": challenge}


@router.post("/verify")
async def verify(body: VerifyLogin, request: Request, response: Response) -> dict:
    auth = _configured(request)
    try:
        result = await asyncio.to_thread(auth.verify, body.challenge, body.code, request.cookies.get(SESSION_COOKIE))
    except sqlite3.Error:
        raise HTTPException(503, "Не удалось проверить код. Попробуйте позже.") from None
    if result is None:
        raise HTTPException(401, "Код неверен или истёк. При необходимости запросите новый.")
    email, token = result
    if user_auth := getattr(request.app.state.app, "user_auth", None):
        await _call(user_auth.logout, request.cookies.get(ACCOUNT_COOKIE))
        response.delete_cookie(ACCOUNT_COOKIE)
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True,
                        secure=auth.settings.auth_cookie_secure, samesite="strict")
    return {"email": email}


@router.get("/session")
async def session(request: Request, response: Response) -> dict:
    auth = request.app.state.app.email_auth
    response.headers["Cache-Control"] = "no-store"
    if token := request.cookies.get(ACCOUNT_COOKIE):
        user_auth = getattr(request.app.state.app, "user_auth", None)
        user = await _call(user_auth.session_user, token) if user_auth else None
        return {"email": None, "user": user}
    try:
        email = await asyncio.to_thread(auth.session_email, request.cookies.get(SESSION_COOKIE))
    except sqlite3.Error:
        raise HTTPException(503, "Не удалось проверить сессию.") from None
    return {"email": email}


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict:
    auth = request.app.state.app.email_auth
    if user_auth := getattr(request.app.state.app, "user_auth", None):
        await _call(user_auth.logout, request.cookies.get(ACCOUNT_COOKIE))
    response.delete_cookie(ACCOUNT_COOKIE, httponly=True, secure=auth.settings.auth_cookie_secure, samesite="strict")
    try:
        await asyncio.to_thread(auth.logout, request.cookies.get(SESSION_COOKIE))
    except sqlite3.Error:
        raise HTTPException(503, "Не удалось завершить сессию. Попробуйте ещё раз.") from None
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=auth.settings.auth_cookie_secure, samesite="strict")
    return {"email": None}
