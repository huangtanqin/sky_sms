from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
import logging
import re
import secrets
from typing import Literal, NoReturn

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
import qrcode
from qrcode.image.svg import SvgPathImage
from sqlalchemy import delete, or_, select, update

from . import mfa
from .auth import (
    DUMMY_HASH, PASSWORD_HASH, Database, TokenView, hash_refresh, issue_access, same_origin, unauthorized,
)
from .db import utcnow
from .models import AdminTotp, AdminUser, AuthChallenge, AuthSession, RecoveryCode


COOKIE = "sky_sms_mfa"
PATH = "/api/login"
router = APIRouter(prefix=PATH, tags=["session"])
log = logging.getLogger("uvicorn.error").getChild("mfa")


class LoginForm(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=512, repr=False)


class CodeForm(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    code: str = Field(pattern=r"^[0-9]{6}$", min_length=6, max_length=6, repr=False)


class RecoveryForm(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    recovery_code: str = Field(min_length=1, max_length=64, repr=False)


class ChallengeView(BaseModel):
    state: Literal["otp_required", "enrollment_required"]
    expires_at: datetime


class RecoveryCodes(BaseModel):
    recovery_codes: list[str] = Field(repr=False)


@dataclass
class Attempt:
    user: AdminUser
    factor: AdminTotp
    challenge: AuthChallenge
    now: datetime


def source(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def cookie_digest(request: Request) -> str | None:
    value = request.cookies.get(COOKIE, "")
    return mfa.digest(value) if re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else None


def clear_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        COOKIE, path=PATH, httponly=True, secure=request.app.state.settings.cookie_secure, samesite="strict",
    )


def show_challenge(request: Request, response: Response, token: str, challenge: AuthChallenge) -> ChallengeView:
    response.set_cookie(
        COOKIE, token, path=PATH, httponly=True, secure=request.app.state.settings.cookie_secure,
        samesite="strict", max_age=max(0, int((challenge.expires_at - utcnow()).total_seconds())),
    )
    state = "otp_required" if challenge.purpose == "login" else "enrollment_required"
    return ChallengeView(state=state, expires_at=challenge.expires_at.replace(tzinfo=UTC))


def challenge_expired() -> HTTPException:
    return HTTPException(401, "login_challenge_expired")


def read_attempt(request: Request, db: Database, purpose: str, *, verifying: bool) -> Attempt:
    token_hash = cookie_digest(request)
    if token_hash is None:
        raise challenge_expired()
    now = utcnow()
    admin_id = db.scalar(select(AuthChallenge.admin_id).where(
        AuthChallenge.token_hash == token_hash, AuthChallenge.purpose == purpose,
        AuthChallenge.used_at.is_(None), AuthChallenge.expires_at > now,
    ))
    if admin_id is None:
        raise challenge_expired()

    if verifying:
        mfa.take_rate(db, now, ("otp-ip", source(request), 900, 30), ("otp-account", admin_id, 900, 10))
        user = mfa.lock_admin(db, admin_id)
        now = utcnow()
    else:
        user = db.get(AdminUser, admin_id)
    challenge = db.get(AuthChallenge, token_hash, populate_existing=True)
    factor = db.get(AdminTotp, admin_id, populate_existing=True)
    if (
        user is None or not user.enabled or challenge is None or challenge.used_at is not None
        or challenge.purpose != purpose or challenge.expires_at <= now
        or challenge.attempts >= mfa.MAX_CODE_ATTEMPTS or factor is None
        or challenge.mfa_version != factor.version
        or factor.key_id != request.app.state.settings.totp_key_id
    ):
        raise challenge_expired()
    return Attempt(user, factor, challenge, now)


def cipher_for(request: Request) -> Fernet:
    cipher = request.app.state.totp_cipher
    if cipher is None:
        raise HTTPException(503, "mfa_unavailable")
    return cipher


def decrypt_secret(request: Request, attempt: Attempt, ciphertext: bytes) -> str:
    try:
        return cipher_for(request).decrypt(ciphertext).decode("ascii")
    except (InvalidToken, UnicodeDecodeError):
        log.error("totp_secret_unavailable admin=%s", attempt.user.id)
        raise HTTPException(503, "mfa_unavailable") from None


def reject_code(db: Database, attempt: Attempt, detail: str) -> NoReturn:
    challenge = attempt.challenge
    challenge.attempts += 1
    exhausted = challenge.attempts >= mfa.MAX_CODE_ATTEMPTS
    if exhausted:
        challenge.used_at = attempt.now
        challenge.pending_secret = None
    db.commit()
    log.info("mfa_code_rejected admin=%s purpose=%s reason=%s", attempt.user.id, challenge.purpose, detail)
    if exhausted:
        raise HTTPException(429, "mfa_attempts_exhausted")
    raise HTTPException(401, detail)


def verify_current_totp(request: Request, db: Database, attempt: Attempt, code: str) -> None:
    factor = attempt.factor
    secret = decrypt_secret(request, attempt, factor.secret_ciphertext)
    step = mfa.find_totp_step(secret, code, attempt.now)
    if step is None:
        reject_code(db, attempt, "otp_invalid")
    if step <= factor.last_accepted_step:
        reject_code(db, attempt, "otp_replayed")
    factor.last_accepted_step = step


@router.post("", status_code=202, dependencies=[Depends(same_origin)])
def password_step(form: LoginForm, request: Request, response: Response, db: Database) -> ChallengeView:
    now = utcnow()
    user = db.scalar(select(AdminUser).where(AdminUser.username == form.username))
    account = user.id if user else form.username.casefold()
    mfa.take_rate(
        db, now, ("password-ip", source(request), 900, 30), ("password-account", account, 900, 15),
    )
    if not PASSWORD_HASH.verify(form.password, user.password_hash if user else DUMMY_HASH) or user is None:
        log.info("password_rejected source=%s", source(request))
        raise unauthorized()
    user = mfa.lock_admin(db, user.id)
    if user is None:
        raise unauthorized()
    factor = db.get(AdminTotp, user.id)
    if factor is None or factor.key_id != request.app.state.settings.totp_key_id:
        raise HTTPException(403, "mfa_setup_required")

    now = utcnow()
    db.execute(delete(AuthChallenge).where(
        AuthChallenge.admin_id == user.id,
        or_(AuthChallenge.expires_at <= now, AuthChallenge.token_hash == cookie_digest(request)),
    ))
    token, challenge = mfa.create_challenge(db, factor, "login", now, mfa.LOGIN_SECONDS)
    db.commit()
    return show_challenge(request, response, token, challenge)


@router.post("/otp", dependencies=[Depends(same_origin)])
def otp_step(form: CodeForm, request: Request, response: Response, db: Database) -> TokenView:
    attempt = read_attempt(request, db, "login", verifying=True)
    verify_current_totp(request, db, attempt, form.code)
    attempt.challenge.used_at = attempt.now
    settings = request.app.state.settings
    refresh_token = secrets.token_urlsafe(32)
    session = AuthSession(
        admin_id=attempt.user.id, refresh_hash=hash_refresh(refresh_token),
        expires_at=attempt.now + timedelta(seconds=settings.session_seconds),
        mfa_verified_at=attempt.now, mfa_version=attempt.factor.version,
    )
    db.add(session)
    db.commit()
    clear_cookie(request, response)
    log.info("mfa_login_succeeded admin=%s", attempt.user.id)
    return issue_access(response, settings, attempt.user, session, refresh_token, attempt.now)


def start_enrollment(request: Request, response: Response, db: Database, attempt: Attempt) -> ChallengeView:
    pending = cipher_for(request).encrypt(mfa.generate_secret().encode("ascii"))
    attempt.challenge.used_at = attempt.now
    token, enrollment = mfa.create_challenge(
        db, attempt.factor, "enrollment", attempt.now, mfa.ENROLLMENT_SECONDS, pending,
    )
    db.commit()
    return show_challenge(request, response, token, enrollment)


@router.post("/rebind", dependencies=[Depends(same_origin)])
def rebind(form: CodeForm, request: Request, response: Response, db: Database) -> ChallengeView:
    attempt = read_attempt(request, db, "login", verifying=True)
    verify_current_totp(request, db, attempt, form.code)
    view = start_enrollment(request, response, db, attempt)
    log.info("totp_rebind_started admin=%s", attempt.user.id)
    return view


@router.post("/recovery", dependencies=[Depends(same_origin)])
def recover(form: RecoveryForm, request: Request, response: Response, db: Database) -> ChallengeView:
    attempt = read_attempt(request, db, "login", verifying=True)
    code_hash = mfa.recovery_digest(form.recovery_code)
    code = db.get(RecoveryCode, (attempt.user.id, code_hash)) if code_hash else None
    if code is None or code.used_at is not None:
        reject_code(db, attempt, "recovery_code_invalid")
    code.used_at = attempt.now
    view = start_enrollment(request, response, db, attempt)
    log.info("totp_recovery_started admin=%s", attempt.user.id)
    return view


@router.get("/enrollment/qr", include_in_schema=False)
def enrollment_qr(request: Request, db: Database) -> Response:
    attempt = read_attempt(request, db, "enrollment", verifying=False)
    if attempt.challenge.pending_secret is None:
        raise challenge_expired()
    secret = decrypt_secret(request, attempt, attempt.challenge.pending_secret)
    image = qrcode.make(mfa.provisioning_uri(secret, attempt.user.username), image_factory=SvgPathImage)
    output = BytesIO()
    image.save(output)
    return Response(
        output.getvalue(), media_type="image/svg+xml",
        headers={
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/enrollment/confirm", dependencies=[Depends(same_origin)])
def confirm_enrollment(form: CodeForm, request: Request, response: Response, db: Database) -> RecoveryCodes:
    attempt = read_attempt(request, db, "enrollment", verifying=True)
    pending = attempt.challenge.pending_secret
    if pending is None:
        raise challenge_expired()
    secret = decrypt_secret(request, attempt, pending)
    step = mfa.find_totp_step(secret, form.code, attempt.now)
    if step is None:
        reject_code(db, attempt, "otp_invalid")
    codes = mfa.replace_totp(db, attempt.user.id, attempt.factor.key_id, pending, step, attempt.now)
    db.commit()
    clear_cookie(request, response)
    log.info("totp_replaced_sessions_revoked admin=%s", attempt.user.id)
    return RecoveryCodes(recovery_codes=codes)


@router.post("/cancel", status_code=204, dependencies=[Depends(same_origin)])
def cancel_attempt(request: Request, db: Database) -> Response:
    token_hash = cookie_digest(request)
    if token_hash:
        admin_id = db.scalar(select(AuthChallenge.admin_id).where(AuthChallenge.token_hash == token_hash))
        if admin_id and mfa.lock_admin(db, admin_id) is not None:
            db.execute(update(AuthChallenge).where(AuthChallenge.token_hash == token_hash).values(
                used_at=utcnow(), pending_secret=None,
            ))
            db.commit()
    response = Response(status_code=204)
    clear_cookie(request, response)
    return response
