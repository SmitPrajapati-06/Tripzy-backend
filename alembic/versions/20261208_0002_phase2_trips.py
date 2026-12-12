"""Phase 2: trips and trip_members.

Revision ID: 0002_phase2_trips
Revises: 0001_phase1_auth
Create Date: 2026-12-08

Purely additive: creates two new tables and touches no Phase 1 table.
All foreign keys are ON DELETE RESTRICT (trips are soft-deleted), so no
cascade can ever remove trip history. ``downgrade`` drops only these two
tables and refuses to run if they contain data, to avoid destroying trips.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_phase2_trips"
down_revision: str | None = "0001_phase1_auth"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "trips",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("destination", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("cover_id", sa.String(length=32), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("estimated_budget", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False, server_default="INR"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="upcoming"),
        sa.Column("status_before_archive", sa.String(length=16), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("completed_at", TZ, nullable=True),
        sa.Column("archived_at", TZ, nullable=True),
        sa.Column("deleted_at", TZ, nullable=True),
        sa.Column("deleted_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('upcoming', 'active', 'completed', 'archived')", name=op.f("ck_trips_status_valid")
        ),
        sa.CheckConstraint(
            "status_before_archive IS NULL OR status_before_archive IN ('upcoming', 'active', 'completed')",
            name=op.f("ck_trips_status_before_archive_valid"),
        ),
        sa.CheckConstraint("end_date >= start_date", name=op.f("ck_trips_dates_ordered")),
        sa.CheckConstraint(
            "estimated_budget IS NULL OR estimated_budget >= 0", name=op.f("ck_trips_budget_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], name=op.f("fk_trips_created_by_users"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["deleted_by"], ["users.id"], name=op.f("fk_trips_deleted_by_users"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trips")),
        sa.UniqueConstraint("created_by", "client_request_id", name="uq_trips_created_by_client_request_id"),
    )
    op.create_index(op.f("ix_trips_created_by"), "trips", ["created_by"])
    op.create_index(op.f("ix_trips_deleted_at"), "trips", ["deleted_at"])
    op.create_index("ix_trips_status_start_date", "trips", ["status", "start_date"])

    op.create_table(
        "trip_members",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("role IN ('admin', 'member', 'viewer')", name=op.f("ck_trip_members_role_valid")),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_trip_members_trip_id_trips"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_trip_members_user_id_users"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_members")),
        sa.UniqueConstraint("trip_id", "user_id", name="uq_trip_members_trip_id_user_id"),
    )
    op.create_index("ix_trip_members_user_id_trip_id", "trip_members", ["user_id", "trip_id"])


def downgrade() -> None:
    connection = op.get_bind()
    trip_count = connection.execute(sa.text("SELECT COUNT(*) FROM trips")).scalar()
    if trip_count:
        raise RuntimeError(
            f"Refusing to downgrade: the trips table holds {trip_count} row(s). "
            "Back up and remove them deliberately before downgrading."
        )
    op.drop_index("ix_trip_members_user_id_trip_id", table_name="trip_members")
    op.drop_table("trip_members")
    op.drop_index("ix_trips_status_start_date", table_name="trips")
    op.drop_index(op.f("ix_trips_deleted_at"), table_name="trips")
    op.drop_index(op.f("ix_trips_created_by"), table_name="trips")
    op.drop_table("trips")
