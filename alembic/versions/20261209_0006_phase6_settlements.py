"""Phase 6: settlements (payments between members) and their activity link.

Revision ID: 0006_phase6_settlements
Revises: 0005_phase5_splits
Create Date: 2026-12-09

Additive only:
* creates ``settlements`` (reported / recorded payments with their full
  pending -> confirmed / rejected / cancelled lifecycle);
* adds the nullable ``trip_activities.settlement_id`` so settlement events
  share the existing activity log.

Balances are calculated on request from the Phase 5 split rows and confirmed
settlements; nothing is stored or backfilled here. No existing table, column
or row is dropped or changed. ``downgrade`` refuses to run while any
settlement or settlement activity exists.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_phase6_settlements"
down_revision: str | None = "0005_phase5_splits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def _ck(name: str, sql: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(sql, name=op.f(f"ck_settlements_{name}"))


def _fk(column: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], ["users.id"], name=op.f(f"fk_settlements_{column}_users"), ondelete="RESTRICT"
    )


def upgrade() -> None:
    op.create_table(
        "settlements",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("payer_id", sa.Uuid(), nullable=False),
        sa.Column("receiver_id", sa.Uuid(), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("payment_method", sa.String(length=16), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column("confirmed_by", sa.Uuid(), nullable=True),
        sa.Column("confirmed_at", TZ, nullable=True),
        sa.Column("rejected_by", sa.Uuid(), nullable=True),
        sa.Column("rejected_at", TZ, nullable=True),
        sa.Column("rejection_reason", sa.String(length=300), nullable=True),
        sa.Column("cancelled_by", sa.Uuid(), nullable=True),
        sa.Column("cancelled_at", TZ, nullable=True),
        sa.Column("cancellation_reason", sa.String(length=300), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        _ck("amount_positive", "amount_minor > 0"),
        _ck("payer_not_receiver", "payer_id <> receiver_id"),
        _ck("status_valid", "status IN ('pending', 'confirmed', 'rejected', 'cancelled')"),
        _ck("payment_method_valid", "payment_method IN ('cash', 'upi', 'bank_transfer', 'other')"),
        _ck("confirmed_consistent", "(status = 'confirmed') = (confirmed_at IS NOT NULL AND cancelled_at IS NULL)"),
        _ck(
            "rejected_consistent",
            "(status = 'rejected') = (rejected_at IS NOT NULL) AND (rejected_at IS NULL OR rejection_reason IS NOT NULL)",
        ),
        _ck("cancelled_consistent", "(status = 'cancelled') = (cancelled_at IS NOT NULL)"),
        _ck("not_confirmed_and_rejected", "confirmed_at IS NULL OR rejected_at IS NULL"),
        _ck("reversal_has_reason", "confirmed_at IS NULL OR cancelled_at IS NULL OR cancellation_reason IS NOT NULL"),
        _ck("version_positive", "version > 0"),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_settlements_trip_id_trips"), ondelete="RESTRICT"
        ),
        _fk("payer_id"),
        _fk("receiver_id"),
        _fk("created_by"),
        _fk("confirmed_by"),
        _fk("rejected_by"),
        _fk("cancelled_by"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_settlements")),
        sa.UniqueConstraint("created_by", "client_request_id", name="uq_settlements_created_by_client_request_id"),
    )
    op.create_index("ix_settlements_trip_id_status_created_at", "settlements", ["trip_id", "status", "created_at"])
    op.create_index("ix_settlements_trip_id_created_at", "settlements", ["trip_id", "created_at"])
    op.create_index("ix_settlements_payer_id", "settlements", ["payer_id"])
    op.create_index("ix_settlements_receiver_id", "settlements", ["receiver_id"])

    with op.batch_alter_table("trip_activities") as batch:
        batch.add_column(sa.Column("settlement_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            op.f("fk_trip_activities_settlement_id_settlements"), "settlements", ["settlement_id"], ["id"],
            ondelete="RESTRICT",
        )
        batch.create_index("ix_trip_activities_settlement_id_created_at", ["settlement_id", "created_at"])


def downgrade() -> None:
    connection = op.get_bind()
    blockers = {
        "settlements": connection.execute(sa.text("SELECT COUNT(*) FROM settlements")).scalar(),
        "settlement activity": connection.execute(
            sa.text("SELECT COUNT(*) FROM trip_activities WHERE settlement_id IS NOT NULL")
        ).scalar(),
    }
    held = {name: count for name, count in blockers.items() if count}
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy Phase 6 settlement records {held}. "
            "Back up and remove these rows deliberately before downgrading."
        )
    with op.batch_alter_table("trip_activities") as batch:
        batch.drop_index("ix_trip_activities_settlement_id_created_at")
        batch.drop_constraint(op.f("fk_trip_activities_settlement_id_settlements"), type_="foreignkey")
        batch.drop_column("settlement_id")
    op.drop_index("ix_settlements_receiver_id", table_name="settlements")
    op.drop_index("ix_settlements_payer_id", table_name="settlements")
    op.drop_index("ix_settlements_trip_id_created_at", table_name="settlements")
    op.drop_index("ix_settlements_trip_id_status_created_at", table_name="settlements")
    op.drop_table("settlements")
