"""Phase 3: membership lifecycle, trip invitations and the trip activity log.

Revision ID: 0003_phase3_members
Revises: 0002_phase2_trips
Create Date: 2026-12-09

Additive only:
* creates ``trip_invitations`` and ``trip_activities``;
* adds nullable/defaulted columns to ``trip_members`` (status, joined_at,
  added_by, invitation_id, removed_at, removed_by). Existing members become
  ``active`` with ``joined_at = created_at``; no row is changed otherwise.

No existing table, column or row is dropped. ``downgrade`` refuses to run when
it would destroy invitation/activity history or former-member records.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_phase3_members"
down_revision: str | None = "0002_phase2_trips"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)
PENDING_EMAIL = "status = 'pending' AND invitation_type = 'email'"


def upgrade() -> None:
    op.create_table(
        "trip_invitations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("invitation_type", sa.String(length=16), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=True),
        sa.Column("invited_user_id", sa.Uuid(), nullable=True),
        sa.Column("invited_by", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("accepted_at", TZ, nullable=True),
        sa.Column("accepted_by", sa.Uuid(), nullable=True),
        sa.Column("declined_at", TZ, nullable=True),
        sa.Column("revoked_at", TZ, nullable=True),
        sa.Column("revoked_by", sa.Uuid(), nullable=True),
        sa.Column("delivery_status", sa.String(length=16), nullable=True),
        sa.Column("send_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_sent_at", TZ, nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("invitation_type IN ('email', 'shareable_link')", name=op.f("ck_trip_invitations_type_valid")),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'declined', 'revoked', 'expired')",
            name=op.f("ck_trip_invitations_status_valid"),
        ),
        sa.CheckConstraint("role IN ('admin', 'member', 'viewer')", name=op.f("ck_trip_invitations_role_valid")),
        sa.CheckConstraint("invitation_type = 'email' OR role <> 'admin'", name=op.f("ck_trip_invitations_link_not_admin")),
        sa.CheckConstraint("invitation_type <> 'email' OR email IS NOT NULL", name=op.f("ck_trip_invitations_email_required")),
        sa.CheckConstraint("max_uses IS NULL OR max_uses > 0", name=op.f("ck_trip_invitations_max_uses_positive")),
        sa.CheckConstraint(
            "use_count >= 0 AND (max_uses IS NULL OR use_count <= max_uses)", name=op.f("ck_trip_invitations_use_count_valid")
        ),
        sa.CheckConstraint(
            "delivery_status IS NULL OR delivery_status IN ('sent', 'not_delivered', 'failed')",
            name=op.f("ck_trip_invitations_delivery_status_valid"),
        ),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], name=op.f("fk_trip_invitations_trip_id_trips"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["invited_user_id"], ["users.id"], name=op.f("fk_trip_invitations_invited_user_id_users"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["invited_by"], ["users.id"], name=op.f("fk_trip_invitations_invited_by_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["accepted_by"], ["users.id"], name=op.f("fk_trip_invitations_accepted_by_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["revoked_by"], ["users.id"], name=op.f("fk_trip_invitations_revoked_by_users"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_invitations")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_trip_invitations_token_hash")),
    )
    op.create_index(
        "uq_trip_invitations_pending_email",
        "trip_invitations",
        ["trip_id", "email"],
        unique=True,
        postgresql_where=sa.text(PENDING_EMAIL),
        sqlite_where=sa.text(PENDING_EMAIL),
    )
    op.create_index("ix_trip_invitations_trip_id_type_status", "trip_invitations", ["trip_id", "invitation_type", "status"])
    op.create_index("ix_trip_invitations_email_status", "trip_invitations", ["email", "status"])

    op.create_table(
        "trip_activities",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=48), nullable=False),
        sa.Column("target_user_id", sa.Uuid(), nullable=True),
        sa.Column("invitation_id", sa.Uuid(), nullable=True),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], name=op.f("fk_trip_activities_trip_id_trips"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], name=op.f("fk_trip_activities_actor_id_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["target_user_id"], ["users.id"], name=op.f("fk_trip_activities_target_user_id_users"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["invitation_id"], ["trip_invitations.id"], name=op.f("fk_trip_activities_invitation_id_trip_invitations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_activities")),
    )
    op.create_index("ix_trip_activities_trip_id_created_at", "trip_activities", ["trip_id", "created_at"])

    # --- trip_members: membership lifecycle ------------------------------------------
    with op.batch_alter_table("trip_members") as batch:
        batch.add_column(sa.Column("status", sa.String(length=16), nullable=False, server_default="active"))
        batch.add_column(sa.Column("joined_at", TZ, nullable=True))
        batch.add_column(sa.Column("added_by", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("invitation_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("removed_at", TZ, nullable=True))
        batch.add_column(sa.Column("removed_by", sa.Uuid(), nullable=True))
    op.execute("UPDATE trip_members SET joined_at = created_at WHERE joined_at IS NULL")
    with op.batch_alter_table("trip_members") as batch:
        batch.alter_column("joined_at", existing_type=TZ, nullable=False)
        batch.create_check_constraint(
            op.f("ck_trip_members_status_valid"), "status IN ('active', 'removed', 'left')"
        )
        batch.create_foreign_key(
            op.f("fk_trip_members_added_by_users"), "users", ["added_by"], ["id"], ondelete="RESTRICT"
        )
        batch.create_foreign_key(
            op.f("fk_trip_members_invitation_id_trip_invitations"), "trip_invitations", ["invitation_id"], ["id"],
            ondelete="RESTRICT",
        )
        batch.create_foreign_key(
            op.f("fk_trip_members_removed_by_users"), "users", ["removed_by"], ["id"], ondelete="RESTRICT"
        )
        batch.create_index("ix_trip_members_trip_id_status_role", ["trip_id", "status", "role"])


def downgrade() -> None:
    connection = op.get_bind()
    blockers = {
        "trip_invitations": connection.execute(sa.text("SELECT COUNT(*) FROM trip_invitations")).scalar(),
        "trip_activities": connection.execute(sa.text("SELECT COUNT(*) FROM trip_activities")).scalar(),
        "former trip_members": connection.execute(
            sa.text("SELECT COUNT(*) FROM trip_members WHERE status <> 'active'")
        ).scalar(),
    }
    held = {name: count for name, count in blockers.items() if count}
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy Phase 3 history {held}. "
            "Back up and remove these rows deliberately before downgrading."
        )
    with op.batch_alter_table("trip_members") as batch:
        batch.drop_index("ix_trip_members_trip_id_status_role")
        batch.drop_constraint(op.f("fk_trip_members_removed_by_users"), type_="foreignkey")
        batch.drop_constraint(op.f("fk_trip_members_invitation_id_trip_invitations"), type_="foreignkey")
        batch.drop_constraint(op.f("fk_trip_members_added_by_users"), type_="foreignkey")
        batch.drop_constraint(op.f("ck_trip_members_status_valid"), type_="check")
        batch.drop_column("removed_by")
        batch.drop_column("removed_at")
        batch.drop_column("invitation_id")
        batch.drop_column("added_by")
        batch.drop_column("joined_at")
        batch.drop_column("status")
    op.drop_index("ix_trip_activities_trip_id_created_at", table_name="trip_activities")
    op.drop_table("trip_activities")
    op.drop_index("ix_trip_invitations_email_status", table_name="trip_invitations")
    op.drop_index("ix_trip_invitations_trip_id_type_status", table_name="trip_invitations")
    op.drop_index("uq_trip_invitations_pending_email", table_name="trip_invitations")
    op.drop_table("trip_invitations")
