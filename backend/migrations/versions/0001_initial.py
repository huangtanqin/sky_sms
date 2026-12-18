"""Create administrator sessions and the durable SMS order queue."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME


revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

timestamp = sa.DateTime().with_variant(DATETIME(fsp=6), "mysql")


def upgrade() -> None:
    op.create_table(
        "admin_user",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("username", sa.String(64), nullable=False, unique=True),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "auth_session",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), nullable=False),
        sa.Column("refresh_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("revoked_at", timestamp),
    )
    op.create_index("ix_auth_session_admin_id", "auth_session", ["admin_id"])
    op.create_index("ix_auth_session_expires_at", "auth_session", ["expires_at"])
    op.create_table(
        "sms_order",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), nullable=False),
        sa.Column("parent_id", sa.String(36), sa.ForeignKey("sms_order.id")),
        sa.Column("upstream", sa.String(16), nullable=False),
        sa.Column("service_id", sa.String(64), nullable=False),
        sa.Column("country_code", sa.String(2), nullable=False),
        sa.Column("country_name", sa.String(150), nullable=False),
        sa.Column("service_name", sa.String(150), nullable=False),
        sa.Column("supplier", sa.String(100), nullable=False),
        sa.Column("cost", sa.Numeric(12, 4)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("request_id", sa.String(96)),
        sa.Column("active_request_key", sa.String(64), unique=True),
        sa.Column("phone", sa.String(48)),
        sa.Column("code_ciphertext", sa.LargeBinary()),
        sa.Column("code_visible_until", timestamp),
        sa.Column("received_at", timestamp),
        sa.Column("deadline_at", timestamp),
        sa.Column("next_poll_at", timestamp),
        sa.Column("poll_failures", sa.Integer(), nullable=False),
        sa.Column("claim_id", sa.String(36)),
        sa.Column("lease_until", timestamp),
        sa.Column("last_error", sa.String(48)),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("updated_at", timestamp, nullable=False),
    )
    op.create_index("ix_sms_order_status_poll", "sms_order", ["status", "next_poll_at"])
    op.create_index("ix_sms_order_admin_created", "sms_order", ["admin_id", "created_at"])
    op.create_table(
        "sms_order_action",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), sa.ForeignKey("sms_order.id"), nullable=False),
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("idempotency_key", sa.String(36), nullable=False),
        sa.Column("pending_slot", sa.String(36), unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("previous_status", sa.String(16)),
        sa.Column("target_request_id", sa.String(96)),
        sa.Column("claim_id", sa.String(36)),
        sa.Column("result_code", sa.String(48)),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Column("started_at", timestamp),
        sa.Column("finished_at", timestamp),
        sa.Column("reviewed_by", sa.String(36), sa.ForeignKey("admin_user.id")),
        sa.Column("reviewed_at", timestamp),
        sa.Column("review_decision", sa.String(24)),
        sa.Column("review_reference", sa.String(160)),
        sa.UniqueConstraint("admin_id", "idempotency_key", name="uq_sms_action_intent"),
    )
    op.create_index("ix_sms_action_state_created", "sms_order_action", ["status", "created_at"])
    op.create_index("ix_sms_action_order_created", "sms_order_action", ["order_id", "created_at"])


def downgrade() -> None:
    op.drop_table("sms_order_action")
    op.drop_table("sms_order")
    op.drop_table("auth_session")
    op.drop_table("admin_user")
