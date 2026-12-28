"""Вход по паролю, смена пароля и управление пользователями."""

import asyncio
import sqlite3
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, SecretStr, StringConstraints

from app.email_auth import SESSION_COOKIE, SESSION_TTL
from app.user_auth import ACCOUNT_COOKIE, AuthError


def protect_origin(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    expected_origin = (request.url.scheme, request.url.netloc)
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        origin and (urlsplit(origin).scheme, urlsplit(origin).netloc) != expected_origin
    ):
        raise HTTPException(403, "Запрос должен быть отправлен с этого сайта.")


router = APIRouter(prefix="/api/v1", dependencies=[Depends(protect_origin)])
LoginName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class Login(BaseModel):
    username: LoginName
    password: SecretStr


class NewUser(BaseModel):
    username: LoginName
    password: SecretStr | None = None


class ChangePassword(BaseModel):
    current_password: SecretStr
    new_password: SecretStr


def _password(value: SecretStr) -> str:
    password = value.get_secret_value()
    if not 1 <= len(password) <= 128:
        raise HTTPException(400, "Пароль должен содержать от 1 до 128 символов.")
    return password


async def _call(method, *args):
    try:
        return await asyncio.to_thread(method, *args)
    except AuthError as error:
        raise HTTPException(error.status, error.detail) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, "Хранилище пользователей недоступно. Попробуйте позже.") from None


def _token(request: Request) -> str:
    return request.cookies.get(ACCOUNT_COOKIE, "")


def _ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def set_account_cookie(request: Request, response: Response, token: str):
    response.set_cookie(ACCOUNT_COOKIE, token, max_age=SESSION_TTL, httponly=True,
                        secure=request.app.state.app.settings.auth_cookie_secure, samesite="strict")


async def admin(request: Request):
    auth = request.app.state.app.user_auth
    user = await _call(auth.session_user, _token(request))
    if not user:
        raise HTTPException(401, "Войдите по логину и паролю.")
    if user["role"] != "admin":
        raise HTTPException(403, "Доступно только администратору.")
    return auth


@router.post("/auth/login")
async def login(body: Login, request: Request, response: Response):
    app = request.app.state.app
    user, token = await _call(app.user_auth.login, body.username, _password(body.password), _ip(request), _token(request))
    # Одновременно у браузера остаётся только один способ авторизации.
    await _call(app.email_auth.logout, request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE)
    set_account_cookie(request, response, token)
    return {"user": user, "email": None}


@router.post("/auth/password")
async def change_password(body: ChangePassword, request: Request, response: Response):
    user, token = await _call(request.app.state.app.user_auth.change_password, _token(request),
                              _password(body.current_password), _password(body.new_password), _ip(request))
    set_account_cookie(request, response, token)
    return {"user": user, "email": None}


@router.get("/admin/users")
async def list_users(request: Request, auth=Depends(admin)):
    return {"users": await _call(auth.list_users, _token(request))}


@router.post("/admin/users", status_code=201)
async def create_user(body: NewUser, request: Request, auth=Depends(admin)):
    return await _call(auth.create_user, _token(request), body.username,
                       _password(body.password) if body.password is not None else None)


@router.post("/admin/users/{user_id}/password")
async def reset_password(user_id: int, request: Request, auth=Depends(admin)):
    return await _call(auth.reset_password, _token(request), user_id)


@router.delete("/admin/users/{user_id}")
async def delete_user(user_id: int, request: Request, auth=Depends(admin)):
    await _call(auth.delete_user, _token(request), user_id)
    return {"deleted": True}
