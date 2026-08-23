from __future__ import annotations

import secrets

from fastapi import HTTPException, Request, status


def is_admin(request: Request) -> bool:
    return request.session.get("role") == "admin" or request.session.get("admin") is True


def current_api_key_id(request: Request) -> int | None:
    if request.session.get("role") != "api_key":
        return None
    key_id = request.session.get("api_key_id")
    return key_id if isinstance(key_id, int) and key_id > 0 else None


def is_authenticated(request: Request) -> bool:
    return is_admin(request) or current_api_key_id(request) is not None


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")


def start_admin_session(request: Request) -> str:
    csrf_token = secrets.token_urlsafe(32)
    request.session.clear()
    request.session["role"] = "admin"
    request.session["admin"] = True
    request.session["csrf_token"] = csrf_token
    return csrf_token


def start_api_key_session(request: Request, api_key_id: int) -> str:
    csrf_token = secrets.token_urlsafe(32)
    request.session.clear()
    request.session["role"] = "api_key"
    request.session["api_key_id"] = api_key_id
    request.session["csrf_token"] = csrf_token
    return csrf_token


def current_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    return token if isinstance(token, str) else ""


def require_csrf(request: Request, supplied_token: str | None) -> None:
    expected = current_csrf_token(request)
    supplied = supplied_token or ""
    if not expected or not secrets.compare_digest(expected, supplied):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF 校验失败")

