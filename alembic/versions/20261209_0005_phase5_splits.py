"""Phase 5: calculated expense splits and their revision history.

Revision ID: 0005_phase5_splits
Revises: 0004_phase4_expenses
Create Date: 2026-12-09

Additive only:
* creates ``expense_split_calculations`` (append-only revision history: the
  inputs and full result of every calculation) and ``expense_splits`` (the
  current result: one row per person involved in an expense);
* relaxes the ``expense_participants.split_value`` check from ``> 0`` to
  ``>= 0`` so a participant can be given a 0 % or 0-share part (the engine
  still requires the shares to total more than zero). Every existing row
  satisfies the new rule, so no data changes.

Existing expenses get their split from ``python -m app.scripts.backfill_splits``
(idempotent), not from this migration, so the migration never depends on
application code. ``downgrade`` refuses to run while any calculated split or
zero split value exists.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_phase5_splits"
down_revision: str | None = "0004_phase4_expenses"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "expense_split_calculations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.Uuid(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("engine_version", sa.String(length=16), nullable=False),
        sa.Column("split_type", sa.String(length=16), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("allocations", sa.JSON(), nullable=False),
        sa.Column("remainder_minor", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("calculated_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name=op.f("ck_expense_split_calculations_revision_positive")),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_expense_split_calculations_amount_positive")),
        sa.CheckConstraint("remainder_minor >= 0", name=op.f("ck_expense_split_calculations_remainder_non_negative")),
        sa.CheckConstraint(
            "split_type IN ('equal', 'exact', 'percentage', 'shares')",
            name=op.f("ck_expense_split_calculations_split_type_valid"),
        ),
        sa.CheckConstraint(
            "reason IN ('created', 'updated', 'recalculated', 'backfill')",
            name=op.f("ck_expense_split_calculations_reason_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["expense_id"], ["expenses.id"], name=op.f("fk_expense_split_calculations_expense_id_expenses"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["calculated_by"], ["users.id"], name=op.f("fk_expense_split_calculations_calculated_by_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_split_calculations")),
        sa.UniqueConstraint("expense_id", "revision", name="uq_expense_split_calculations_expense_id_revision"),
    )

    op.create_table(
        "expense_splits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.Uuid(), nullable=False),
        sa.Column("calculation_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("is_participant", sa.Boolean(), nullable=False),
        sa.Column("is_payer", sa.Boolean(), nullable=False),
        sa.Column("configured_value", sa.BigInteger(), nullable=True),
        sa.Column("paid_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("share_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("net_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("rounding_adjustment_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("paid_amount_minor >= 0", name=op.f("ck_expense_splits_paid_non_negative")),
        sa.CheckConstraint("share_amount_minor >= 0", name=op.f("ck_expense_splits_share_non_negative")),
        sa.CheckConstraint(
            "net_amount_minor = paid_amount_minor - share_amount_minor", name=op.f("ck_expense_splits_net_consistent")
        ),
        sa.CheckConstraint("rounding_adjustment_minor >= 0", name=op.f("ck_expense_splits_adjustment_non_negative")),
        sa.CheckConstraint(
            "is_participant OR share_amount_minor = 0", name=op.f("ck_expense_splits_share_only_for_participants")
        ),
        sa.CheckConstraint("is_payer = (paid_amount_minor > 0)", name=op.f("ck_expense_splits_payer_consistent")),
        sa.CheckConstraint("is_participant OR is_payer", name=op.f("ck_expense_splits_involved")),
        sa.ForeignKeyConstraint(
            ["expense_id"], ["expenses.id"], name=op.f("fk_expense_splits_expense_id_expenses"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["calculation_id"], ["expense_split_calculations.id"],
            name=op.f("fk_expense_splits_calculation_id_expense_split_calculations"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_expense_splits_user_id_users"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_splits")),
        sa.UniqueConstraint("expense_id", "user_id", name="uq_expense_splits_expense_id_user_id"),
    )
    op.create_index("ix_expense_splits_user_id", "expense_splits", ["user_id"])
    op.create_index("ix_expense_splits_calculation_id", "expense_splits", ["calculation_id"])

    with op.batch_alter_table("expense_participants") as batch:
        batch.drop_constraint(op.f("ck_expense_participants_split_value_positive"), type_="check")
        batch.create_check_constraint(
            op.f("ck_expense_participants_split_value_non_negative"), "split_value IS NULL OR split_value >= 0"
        )


def downgrade() -> None:
    connection = op.get_bind()
    blockers = {
        "split calculations": connection.execute(sa.text("SELECT COUNT(*) FROM expense_split_calculations")).scalar(),
        "zero split values": connection.execute(
            sa.text("SELECT COUNT(*) FROM expense_participants WHERE split_value = 0")
        ).scalar(),
    }
    held = {name: count for name, count in blockers.items() if count}
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy Phase 5 split records {held}. "
            "Back up and remove these rows deliberately before downgrading."
        )
    with op.batch_alter_table("expense_participants") as batch:
        batch.drop_constraint(op.f("ck_expense_participants_split_value_non_negative"), type_="check")
        batch.create_check_constraint(
            op.f("ck_expense_participants_split_value_positive"), "split_value IS NULL OR split_value > 0"
        )
    op.drop_index("ix_expense_splits_calculation_id", table_name="expense_splits")
    op.drop_index("ix_expense_splits_user_id", table_name="expense_splits")
    op.drop_table("expense_splits")
    op.drop_table("expense_split_calculations")
