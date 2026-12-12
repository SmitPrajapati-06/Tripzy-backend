"""Phase 4: expense categories, expenses, payers, participants and expense history.

Revision ID: 0004_phase4_expenses
Revises: 0003_phase3_members
Create Date: 2026-12-09

Additive only:
* creates ``expense_categories`` (seeded with the 12 predefined categories),
  ``expenses``, ``expense_payers`` and ``expense_participants``;
* adds a nullable ``expense_id`` column (+ foreign key and index) to
  ``trip_activities`` so expense events share the Phase 3 activity log.

No existing table, column or row is dropped or changed. ``downgrade`` refuses
to run while any expense or expense activity exists.
"""
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0004_phase4_expenses"
down_revision: str | None = "0003_phase3_members"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TZ = sa.DateTime(timezone=True)

# Frozen copy of app/core/expense_categories.py at the time of this migration.
CATEGORIES = (
    ("food_dining", "Food & Dining", "utensils", 10),
    ("accommodation", "Accommodation", "bed-double", 20),
    ("transportation", "Transportation", "bus", 30),
    ("flights_tickets", "Flights & Tickets", "plane", 40),
    ("shopping", "Shopping", "shopping-bag", 50),
    ("groceries", "Groceries", "shopping-cart", 60),
    ("entertainment", "Entertainment", "clapperboard", 70),
    ("activities", "Activities & Adventure", "mountain", 80),
    ("fuel", "Fuel", "fuel", 90),
    ("medical", "Medical & Emergency", "heart-pulse", 100),
    ("utilities", "Utilities", "plug-zap", 110),
    ("other", "Other", "receipt-text", 120),
)


def upgrade() -> None:
    categories = op.create_table(
        "expense_categories",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("icon", sa.String(length=32), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_categories")),
    )
    now = datetime.now(UTC)
    op.bulk_insert(
        categories,
        [
            {"id": key, "name": name, "icon": icon, "sort_order": order, "is_active": True, "created_at": now}
            for key, name, icon, order in CATEGORIES
        ],
    )

    op.create_table(
        "expenses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("category_id", sa.String(length=32), nullable=False),
        sa.Column("expense_date", sa.Date(), nullable=False),
        sa.Column("expense_time", sa.Time(), nullable=True),
        sa.Column("split_type", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("deleted_at", TZ, nullable=True),
        sa.Column("deleted_by", sa.Uuid(), nullable=True),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount_minor > 0", name=op.f("ck_expenses_amount_positive")),
        sa.CheckConstraint("status IN ('active', 'deleted')", name=op.f("ck_expenses_status_valid")),
        sa.CheckConstraint(
            "split_type IN ('equal', 'exact', 'percentage', 'shares')", name=op.f("ck_expenses_split_type_valid")
        ),
        sa.CheckConstraint("(status = 'deleted') = (deleted_at IS NOT NULL)", name=op.f("ck_expenses_deleted_consistent")),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], name=op.f("fk_expenses_trip_id_trips"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["category_id"], ["expense_categories.id"], name=op.f("fk_expenses_category_id_expense_categories"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], name=op.f("fk_expenses_created_by_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["updated_by"], ["users.id"], name=op.f("fk_expenses_updated_by_users"), ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["deleted_by"], ["users.id"], name=op.f("fk_expenses_deleted_by_users"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expenses")),
        sa.UniqueConstraint("created_by", "client_request_id", name="uq_expenses_created_by_client_request_id"),
    )
    op.create_index("ix_expenses_created_by", "expenses", ["created_by"])
    op.create_index("ix_expenses_trip_id_status_expense_date", "expenses", ["trip_id", "status", "expense_date"])
    op.create_index("ix_expenses_trip_id_status_created_at", "expenses", ["trip_id", "status", "created_at"])
    op.create_index("ix_expenses_trip_id_category_id", "expenses", ["trip_id", "category_id"])

    op.create_table(
        "expense_payers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("paid_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("paid_amount_minor > 0", name=op.f("ck_expense_payers_paid_amount_positive")),
        sa.ForeignKeyConstraint(
            ["expense_id"], ["expenses.id"], name=op.f("fk_expense_payers_expense_id_expenses"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_expense_payers_user_id_users"), ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_payers")),
        sa.UniqueConstraint("expense_id", "user_id", name="uq_expense_payers_expense_id_user_id"),
    )
    op.create_index("ix_expense_payers_user_id", "expense_payers", ["user_id"])

    op.create_table(
        "expense_participants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("expense_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("split_value", sa.BigInteger(), nullable=True),
        sa.Column("created_at", TZ, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("split_value IS NULL OR split_value > 0", name=op.f("ck_expense_participants_split_value_positive")),
        sa.ForeignKeyConstraint(
            ["expense_id"], ["expenses.id"], name=op.f("fk_expense_participants_expense_id_expenses"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_expense_participants_user_id_users"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expense_participants")),
        sa.UniqueConstraint("expense_id", "user_id", name="uq_expense_participants_expense_id_user_id"),
    )
    op.create_index("ix_expense_participants_user_id", "expense_participants", ["user_id"])

    with op.batch_alter_table("trip_activities") as batch:
        batch.add_column(sa.Column("expense_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            op.f("fk_trip_activities_expense_id_expenses"), "expenses", ["expense_id"], ["id"], ondelete="RESTRICT"
        )
        batch.create_index("ix_trip_activities_expense_id_created_at", ["expense_id", "created_at"])


def downgrade() -> None:
    connection = op.get_bind()
    blockers = {
        "expenses": connection.execute(sa.text("SELECT COUNT(*) FROM expenses")).scalar(),
        "expense activity": connection.execute(
            sa.text("SELECT COUNT(*) FROM trip_activities WHERE expense_id IS NOT NULL")
        ).scalar(),
    }
    held = {name: count for name, count in blockers.items() if count}
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy Phase 4 expense records {held}. "
            "Back up and remove these rows deliberately before downgrading."
        )
    with op.batch_alter_table("trip_activities") as batch:
        batch.drop_index("ix_trip_activities_expense_id_created_at")
        batch.drop_constraint(op.f("fk_trip_activities_expense_id_expenses"), type_="foreignkey")
        batch.drop_column("expense_id")
    op.drop_index("ix_expense_participants_user_id", table_name="expense_participants")
    op.drop_table("expense_participants")
    op.drop_index("ix_expense_payers_user_id", table_name="expense_payers")
    op.drop_table("expense_payers")
    op.drop_index("ix_expenses_trip_id_category_id", table_name="expenses")
    op.drop_index("ix_expenses_trip_id_status_created_at", table_name="expenses")
    op.drop_index("ix_expenses_trip_id_status_expense_date", table_name="expenses")
    op.drop_index("ix_expenses_created_by", table_name="expenses")
    op.drop_table("expenses")
    op.drop_table("expense_categories")
