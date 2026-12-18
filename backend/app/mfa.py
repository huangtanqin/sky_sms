from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
import re
import secrets

from cryptography.fernet import Fernet
from fastapi import HTTPException
import pyotp
from sqlalchemy import delete, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .config import Settings
from .models import AdminTotp, AdminUser, AuthChallenge, AuthRateLimit, AuthSession, RecoveryCode


TOTP_PERIOD = 30
LOGIN_SECONDS = 300
ENROLLMENT_SECONDS = 600
MAX_CODE_ATTEMPTS = 5


def totp_cipher(settings: Settings) -> Fernet | None:
    key = settings.totp_key.get_secret_value() if settings.totp_key else ""
    return Fernet(key.encode()) if key else None


def generate_secret() -> str:
    return pyotp.random_base32(length=32)


def provisioning_uri(secret: str, account: str) -> str:
    return pyotp.TOTP(secret, interval=TOTP_PERIOD).provisioning_uri(name=account, issuer_name="Skyai SMS")


def find_totp_step(secret: str, code: str, now: datetime) -> int | None:
    if not re.fullmatch(r"[0-9]{6}", code):
        return None
    clock = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
    totp = pyotp.TOTP(secret, interval=TOTP_PERIOD)
    step = totp.timecode(clock)
    matches = [
        step + offset for offset in (-1, 0, 1)
        if step + offset >= 0 and compare_digest(code, totp.at(clock + timedelta(seconds=offset * TOTP_PERIOD)))
    ]
    return max(matches, default=None)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def recovery_digest(code: str) -> str | None:
    normalized = code.replace("-", "").lower()
    return digest(normalized) if re.fullmatch(r"[a-f0-9]{32}", normalized) else None


def take_rate(db: Session, now: datetime, *limits: tuple[str, str, int, int]) -> None:
    table = AuthRateLimit.__table__
    mysql = db.get_bind().dialect.name in {"mysql", "mariadb"}
    db.execute(delete(AuthRateLimit).where(AuthRateLimit.expires_at <= now))
    epoch = int(now.replace(tzinfo=UTC).timestamp())
    for scope, subject, seconds, maximum in limits:
        bucket = epoch // seconds
        key = digest(f"{scope}:{bucket}:{subject}")
        end = (bucket + 1) * seconds
        values = {
            "key": key, "expires_at": datetime.fromtimestamp(end, UTC).replace(tzinfo=None), "attempts": 0,
        }
        if mysql:
            statement = mysql_insert(table).values(**values).on_duplicate_key_update(key=table.c.key)
        else:
            statement = sqlite_insert(table).values(**values).on_conflict_do_nothing(index_elements=["key"])
        db.execute(statement)
        result = db.execute(
            update(AuthRateLimit).where(AuthRateLimit.key == key, AuthRateLimit.attempts < maximum)
            .values(attempts=AuthRateLimit.attempts + 1)
        )
        if result.rowcount != 1:
            db.commit()
            raise HTTPException(429, "auth_rate_limited", headers={"Retry-After": str(end - epoch)})
    db.commit()


def lock_admin(db: Session, admin_id: str) -> AdminUser | None:
    # Serialize MFA changes for this account, including on SQLite where SELECT FOR UPDATE is ignored.
    result = db.execute(
        update(AdminUser).where(AdminUser.id == admin_id, AdminUser.enabled.is_(True))
        .values(enabled=AdminUser.enabled).execution_options(synchronize_session=False)
    )
    return db.get(AdminUser, admin_id, populate_existing=True) if result.rowcount == 1 else None


def create_challenge(
    db: Session, factor: AdminTotp, purpose: str, now: datetime, seconds: int,
    pending_secret: bytes | None = None,
) -> tuple[str, AuthChallenge]:
    token = secrets.token_urlsafe(32)
    challenge = AuthChallenge(
        token_hash=digest(token), admin_id=factor.admin_id, purpose=purpose, mfa_version=factor.version,
        expires_at=now + timedelta(seconds=seconds), pending_secret=pending_secret,
    )
    db.add(challenge)
    return token, challenge


def replace_totp(
    db: Session, admin_id: str, key_id: str, ciphertext: bytes, step: int, now: datetime,
) -> list[str]:
    factor = db.get(AdminTotp, admin_id, populate_existing=True)
    if factor is None:
        factor = AdminTotp(admin_id=admin_id, version=0)
        db.add(factor)
    factor.version += 1
    factor.key_id = key_id
    factor.secret_ciphertext = ciphertext
    factor.last_accepted_step = step
    db.execute(
        update(AuthSession).where(AuthSession.admin_id == admin_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.execute(delete(AuthChallenge).where(AuthChallenge.admin_id == admin_id))
    db.execute(delete(RecoveryCode).where(RecoveryCode.admin_id == admin_id))
    codes = []
    for _ in range(8):
        raw = secrets.token_hex(16)
        db.add(RecoveryCode(admin_id=admin_id, code_hash=digest(raw)))
        codes.append("-".join(raw[index:index + 4] for index in range(0, len(raw), 4)))
    return codes
