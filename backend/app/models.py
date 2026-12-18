from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, LargeBinary, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .db import utcnow


UTC_DATETIME = DateTime().with_variant(MySQLDateTime(fsp=6), "mysql")


def new_id() -> str:
    return str(uuid4())


class OrderStatus(StrEnum):
    QUEUED = "queued"
    WAITING = "waiting"
    RECEIVED = "received"
    EXPIRED = "expired"
    PAUSED = "paused"
    RELEASED = "released"
    FAILED = "failed"
    REVIEW = "review"


class ActionKind(StrEnum):
    TAKE = "take"
    RELEASE = "release"
    REUSE = "reuse"


class ActionStatus(StrEnum):
    QUEUED = "queued"
    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


class Base(DeclarativeBase):
    pass


class AdminUser(Base):
    __tablename__ = "admin_user"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(default=True)


class AuthSession(Base):
    __tablename__ = "auth_session"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"), index=True)
    refresh_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTC_DATETIME, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    mfa_verified_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    mfa_version: Mapped[int | None]


class AdminTotp(Base):
    __tablename__ = "admin_totp"

    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"), primary_key=True)
    key_id: Mapped[str] = mapped_column(String(32))
    version: Mapped[int]
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    last_accepted_step: Mapped[int] = mapped_column(BigInteger)


class AuthChallenge(Base):
    __tablename__ = "auth_challenge"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(16))
    mfa_version: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(UTC_DATETIME, index=True)
    used_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    attempts: Mapped[int] = mapped_column(default=0)
    pending_secret: Mapped[bytes | None] = mapped_column(LargeBinary)


class RecoveryCode(Base):
    __tablename__ = "auth_recovery_code"

    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    used_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)


class AuthRateLimit(Base):
    __tablename__ = "auth_rate_limit"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(UTC_DATETIME, index=True)
    attempts: Mapped[int]


class SmsOrder(Base):
    __tablename__ = "sms_order"
    __table_args__ = (
        Index("ix_sms_order_status_poll", "status", "next_poll_at"),
        Index("ix_sms_order_admin_created", "admin_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("sms_order.id"))
    upstream: Mapped[str] = mapped_column(String(16))
    service_id: Mapped[str] = mapped_column(String(64))
    country_code: Mapped[str] = mapped_column(String(2))
    country_name: Mapped[str] = mapped_column(String(150))
    service_name: Mapped[str] = mapped_column(String(150))
    supplier: Mapped[str] = mapped_column(String(100))
    cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    status: Mapped[str] = mapped_column(String(16), default=OrderStatus.QUEUED)
    request_id: Mapped[str | None] = mapped_column(String(96))
    active_request_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    phone: Mapped[str | None] = mapped_column(String(48))
    code_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    code_visible_until: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    received_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    deadline_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    next_poll_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    poll_failures: Mapped[int] = mapped_column(default=0)
    claim_id: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    last_error: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTC_DATETIME, default=utcnow, onupdate=utcnow)


class SmsOrderAction(Base):
    __tablename__ = "sms_order_action"
    __table_args__ = (
        UniqueConstraint("admin_id", "idempotency_key", name="uq_sms_action_intent"),
        Index("ix_sms_action_state_created", "status", "created_at"),
        Index("ix_sms_action_order_created", "order_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    order_id: Mapped[str] = mapped_column(ForeignKey("sms_order.id"))
    admin_id: Mapped[str] = mapped_column(ForeignKey("admin_user.id"))
    kind: Mapped[str] = mapped_column(String(16))
    idempotency_key: Mapped[str] = mapped_column(String(36))
    pending_slot: Mapped[str | None] = mapped_column(String(36), unique=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default=ActionStatus.QUEUED)
    previous_status: Mapped[str | None] = mapped_column(String(16))
    target_request_id: Mapped[str | None] = mapped_column(String(96))
    claim_id: Mapped[str | None] = mapped_column(String(36))
    result_code: Mapped[str | None] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(UTC_DATETIME, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    finished_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    reviewed_by: Mapped[str | None] = mapped_column(ForeignKey("admin_user.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTC_DATETIME)
    review_decision: Mapped[str | None] = mapped_column(String(24))
    review_reference: Mapped[str | None] = mapped_column(String(160))
