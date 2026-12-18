from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import secrets
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import jwt
from pwdlib import PasswordHash
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .config import Settings
from .db import get_db, utcnow
from .models import AdminTotp, AdminUser, AuthSession


COOKIE_NAME = "sky_sms_refresh"
COOKIE_PATH = "/api"
ALGORITHM = "HS256"
PASSWORD_HASH = PasswordHash.recommended()
DUMMY_HASH = PASSWORD_HASH.hash(secrets.token_urlsafe(32))
bearer = HTTPBearer(auto_error=False)
Database = Annotated[Session, Depends(get_db)]
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
router = APIRouter(prefix="/api", tags=["session"])


class SessionView(BaseModel):
    username: str
    provider: str
    reuse_enabled: bool
    expires_at: datetime


class TokenView(BaseModel):
    access_token: str
    session: SessionView


@dataclass(frozen=True)
class Principal:
    admin_id: str
    username: str
    session_id: str
    expires_at: datetime


def unauthorized() -> HTTPException:
    return HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})


def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin is None:
        try:
            referer = urlsplit(request.headers.get("referer", ""))
            origin = f"{referer.scheme}://{referer.netloc}"
        except ValueError:
            origin = ""
    if origin != request.app.state.settings.app_origin:
        raise HTTPException(403, "origin_mismatch")


def hash_refresh(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def read_refresh(request: Request) -> str | None:
    value = request.cookies.get(COOKIE_NAME, "")
    if len(value) == 43 and value.isascii():
        return hash_refresh(value)
    return None


def verified_session(settings: Settings):
    return (
        AuthSession.mfa_verified_at.is_not(None),
        AuthSession.mfa_version == AdminTotp.version,
        AdminTotp.key_id == settings.totp_key_id,
    )


def principal_for_token(
    settings: Settings, db: Session, credentials: HTTPAuthorizationCredentials | None
) -> Principal:
    if credentials is None or len(credentials.credentials) > 4096:
        raise unauthorized()
    try:
        claims = jwt.decode(
            credentials.credentials,
            settings.jwt_secret.get_secret_value(),
            algorithms=[ALGORITHM],
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["sub", "sid", "iss", "aud", "iat", "exp"]},
        )
    except jwt.InvalidTokenError:
        raise unauthorized() from None

    session_id = claims["sid"]
    if not isinstance(session_id, str) or len(session_id) != 36:
        raise unauthorized()
    row = db.execute(
        select(AuthSession, AdminUser)
        .join(AdminUser, AuthSession.admin_id == AdminUser.id)
        .join(AdminTotp, AdminTotp.admin_id == AdminUser.id)
        .where(
            AuthSession.id == session_id,
            AdminUser.id == claims["sub"],
            AdminUser.enabled.is_(True),
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > utcnow(),
            *verified_session(settings),
        )
    ).one_or_none()
    if row is None:
        raise unauthorized()
    session, user = row
    return Principal(user.id, user.username, session.id, session.expires_at)


def current_user(request: Request, db: Database, credentials: Credentials) -> Principal:
    return principal_for_token(request.app.state.settings, db, credentials)


Authenticated = Annotated[Principal, Depends(current_user)]


def session_view(settings: Settings, username: str, expires_at: datetime) -> SessionView:
    return SessionView(
        username=username,
        provider=settings.provider,
        reuse_enabled=settings.enable_reuse,
        expires_at=expires_at.replace(tzinfo=UTC),
    )


def issue_access(
    response: Response,
    settings: Settings,
    user: AdminUser,
    session: AuthSession,
    refresh_token: str,
    now: datetime,
) -> TokenView:
    session_expires = session.expires_at.replace(tzinfo=UTC)
    access_expires = min(session_expires, now.replace(tzinfo=UTC) + timedelta(seconds=settings.access_seconds))
    access_token = jwt.encode(
        {
            "sub": user.id,
            "sid": session.id,
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": now.replace(tzinfo=UTC),
            "exp": access_expires,
        },
        settings.jwt_secret.get_secret_value(),
        algorithm=ALGORITHM,
    )
    response.set_cookie(
        COOKIE_NAME,
        refresh_token,
        max_age=max(0, int((session.expires_at - now).total_seconds())),
        path=COOKIE_PATH,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    return TokenView(
        access_token=access_token, session=session_view(settings, user.username, session.expires_at)
    )


@router.post("/refresh", dependencies=[Depends(same_origin)])
def refresh(request: Request, response: Response, db: Database) -> TokenView:
    old_hash = read_refresh(request)
    if old_hash is None:
        raise unauthorized()
    settings = request.app.state.settings
    now = utcnow()
    row = db.execute(
        select(AuthSession, AdminUser)
        .join(AdminUser, AuthSession.admin_id == AdminUser.id)
        .join(AdminTotp, AdminTotp.admin_id == AdminUser.id)
        .where(AuthSession.refresh_hash == old_hash, AdminUser.enabled.is_(True), *verified_session(settings))
    ).one_or_none()
    if row is None:
        raise unauthorized()
    session, user = row
    replacement = secrets.token_urlsafe(32)
    changed = db.execute(
        update(AuthSession)
        .where(
            AuthSession.id == session.id,
            AuthSession.refresh_hash == old_hash,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
        )
        .values(refresh_hash=hash_refresh(replacement))
    )
    if changed.rowcount != 1:
        raise unauthorized()
    db.commit()
    return issue_access(response, settings, user, session, replacement, now)


@router.post("/logout", dependencies=[Depends(same_origin)], status_code=204)
def logout(request: Request, db: Database, credentials: Credentials) -> Response:
    settings = request.app.state.settings
    refresh_hash = read_refresh(request)
    session_ids = set()
    if credentials is not None:
        try:
            session_ids.add(principal_for_token(settings, db, credentials).session_id)
        except HTTPException as error:
            if error.status_code != 401:
                raise
    if refresh_hash is not None:
        cookie_session = db.scalar(select(AuthSession.id).where(AuthSession.refresh_hash == refresh_hash))
        if cookie_session is not None:
            session_ids.add(cookie_session)
    if session_ids:
        db.execute(
            update(AuthSession)
            .where(AuthSession.id.in_(session_ids), AuthSession.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )
        db.commit()
    response = Response(status_code=204)
    response.delete_cookie(
        COOKIE_NAME, path=COOKIE_PATH, secure=settings.cookie_secure, httponly=True, samesite="lax"
    )
    return response


@router.get("/session")
def session_status(request: Request, user: Authenticated) -> SessionView:
    return session_view(request.app.state.settings, user.username, user.expires_at)
