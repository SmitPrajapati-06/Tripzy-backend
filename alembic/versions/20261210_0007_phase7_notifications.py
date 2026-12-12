"""Phase 7: notifications, notification preferences and the email outbox.

Revision ID: 0007_phase7_notifications
Revises: 0006_phase6_settlements
Create Date: 2026-12-10

Additive only: creates ``notifications``, ``notification_preferences`` and
``email_deliveries``. No existing table, column or row is touched and nothing
is backfilled (notifications start with events that happen from now on).
``downgrade`` refuses to run while any notification or preference exists.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_phase7_notifications"
down_revision: str | None = "0006_phase6_settlements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("recipient_user_id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=True),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("notification_type", sa.String(length=40), nullable=False),
        sa.Column("category", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column("action_url", sa.String(length=300), nullable=True),
        sa.Column("entity_type", sa.String(length=32), nullable=True),
        sa.Column("entity_id", sa.Uuid(), nullable=True),
        sa.Column("metadata", sa.JSON(), nullable=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("read_at", TZ, nullable=True),
        sa.Column("dismissed_at", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", TZ, nullable=True),
        sa.Column("idempotency_key", sa.String(length=160), nullable=True),
        sa.CheckConstraint(
            "category IN ('trip', 'expense', 'settlement', 'invitation', 'system')", name=op.f("ck_notifications_category_valid")
        ),
        sa.CheckConstraint("is_read = (read_at IS NOT NULL)", name=op.f("ck_notifications_read_consistent")),
        sa.CheckConstraint(
            "action_url IS NULL OR (action_url LIKE '/%' AND action_url NOT LIKE '//%')",
            name=op.f("ck_notifications_action_url_local"),
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"], ["users.id"], name=op.f("fk_notifications_recipient_user_id_users"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_notifications_trip_id_trips"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], name=op.f("fk_notifications_actor_user_id_users"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifications")),
        sa.UniqueConstraint(
            "recipient_user_id", "idempotency_key", name="uq_notifications_recipient_user_id_idempotency_key"
        ),
    )
    op.create_index("ix_notifications_recipient_created", "notifications", ["recipient_user_id", "created_at"])
    op.create_index("ix_notifications_recipient_unread", "notifications", ["recipient_user_id", "is_read", "dismissed_at"])
    op.create_index("ix_notifications_trip_id", "notifications", ["trip_id"])
    op.create_index("ix_notifications_expires_at", "notifications", ["expires_at"])

    op.create_table(
        "notification_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("in_app_trip", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("in_app_expense", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("in_app_settlement", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("email_trip", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("email_expense", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("email_settlement", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_notification_preferences_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_notification_preferences")),
    )

    op.create_table(
        "email_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("recipient_user_id", sa.Uuid(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("subject", sa.String(length=300), nullable=False),
        sa.Column("text_body", sa.Text(), nullable=False),
        sa.Column("html_body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", TZ, nullable=False),
        sa.Column("sent_at", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'not_delivered', 'failed', 'skipped')", name=op.f("ck_email_deliveries_status_valid")
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"], ["users.id"], name=op.f("fk_email_deliveries_recipient_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_email_deliveries")),
        sa.UniqueConstraint(
            "recipient_user_id", "idempotency_key", name="uq_email_deliveries_recipient_user_id_idempotency_key"
        ),
    )
    op.create_index("ix_email_deliveries_status_next_attempt_at", "email_deliveries", ["status", "next_attempt_at"])


def downgrade() -> None:
    connection = op.get_bind()
    held = {
        table: count
        for table in ("notifications", "notification_preferences")
        if (count := connection.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar())  # noqa: S608 - fixed names
    }
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy Phase 7 records {held}. "
            "Back up and remove these rows deliberately before downgrading."
        )
    op.drop_table("email_deliveries")
    op.drop_table("notification_preferences")
    op.drop_table("notifications")
