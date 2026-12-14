"""Small password gate for a single-user demonstration API.

No secrets are placed in React or committed to GitHub. If PPE_DEMO_PASSWORD is
absent, local developer workflows remain unchanged. Configure the password on
Render before exposing the API publicly.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

COOKIE = "ppe_demo_session"
TTL = 12 * 3600


class LoginInput(BaseModel):
    username: str
    password: str


def install_demo_auth(app):
    user = os.getenv("PPE_DEMO_USER", "demo").strip() or "demo"
    password = os.getenv("PPE_DEMO_PASSWORD", "").strip()
    secret = os.getenv("PPE_SESSION_SECRET", "").strip() or password
    required = bool(password)

    if os.getenv("RENDER", "").lower() in {"true", "1", "yes"} and not required:
        raise RuntimeError("Set PPE_DEMO_PASSWORD in Render before exposing this demonstration API")

    def sign(expiry):
        mac = hmac.new(secret.encode(), str(expiry).encode(), hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{expiry}.{mac}".encode()).decode()

    def check(token):
        try:
            payload = base64.urlsafe_b64decode((token or "").encode()).decode()
            exp_text, mac = payload.split(".", 1)
            exp = int(exp_text)
            return exp > time.time() and hmac.compare_digest(sign(exp), token)
        except (ValueError, TypeError, UnicodeDecodeError):
            return False

    @app.middleware("http")
    async def protect_api(request: Request, call_next):
        path = request.url.path
        if not required or not path.startswith("/api/") or path in {
            "/api/health", "/api/auth/login", "/api/auth/me"
        }:
            return await call_next(request)
        if not check(request.cookies.get(COOKIE)):
            return JSONResponse(status_code=401, content={"detail": "Please sign in to the PPE demo."})
        return await call_next(request)

    @app.get("/api/auth/me")
    def session_info(request: Request):
        return {"authenticated": not required or check(request.cookies.get(COOKIE)),
                "auth_required": required}

    @app.post("/api/auth/login")
    def login(payload: LoginInput):
        if required and not (secrets.compare_digest(payload.username, user)
                             and secrets.compare_digest(payload.password, password)):
            return JSONResponse(status_code=401, content={"detail": "Invalid username or password."})
        response = JSONResponse(content={"authenticated": True})
        if required:
            response.set_cookie(COOKIE, sign(int(time.time()) + TTL),
                                httponly=True, secure=True, samesite="lax",
                                path="/api", max_age=TTL)
        return response

    @app.post("/api/auth/logout")
    def logout():
        response = JSONResponse(content={"authenticated": False})
        response.delete_cookie(COOKIE, path="/api", secure=True, httponly=True, samesite="lax")
        return response
