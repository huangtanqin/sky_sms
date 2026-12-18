"""Store TOTP bindings, login challenges and MFA session state."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import DATETIME


revision = "0002_totp"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

timestamp = sa.DateTime().with_variant(DATETIME(fsp=6), "mysql")


def upgrade() -> None:
    op.add_column("auth_session", sa.Column("mfa_verified_at", timestamp))
    op.add_column("auth_session", sa.Column("mfa_version", sa.Integer()))
    op.create_table(
        "admin_totp",
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), primary_key=True),
        sa.Column("key_id", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("last_accepted_step", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "auth_challenge",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("mfa_version", sa.Integer(), nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("used_at", timestamp),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("pending_secret", sa.LargeBinary()),
    )
    op.create_index("ix_auth_challenge_admin_id", "auth_challenge", ["admin_id"])
    op.create_index("ix_auth_challenge_expires_at", "auth_challenge", ["expires_at"])
    op.create_table(
        "auth_recovery_code",
        sa.Column("admin_id", sa.String(36), sa.ForeignKey("admin_user.id"), primary_key=True),
        sa.Column("code_hash", sa.String(64), primary_key=True),
        sa.Column("used_at", timestamp),
    )
    op.create_table(
        "auth_rate_limit",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
    )
    op.create_index("ix_auth_rate_limit_expires_at", "auth_rate_limit", ["expires_at"])


def downgrade() -> None:
    op.drop_table("auth_rate_limit")
    op.drop_table("auth_recovery_code")
    op.drop_table("auth_challenge")
    op.drop_table("admin_totp")
    op.drop_column("auth_session", "mfa_version")
    op.drop_column("auth_session", "mfa_verified_at")
