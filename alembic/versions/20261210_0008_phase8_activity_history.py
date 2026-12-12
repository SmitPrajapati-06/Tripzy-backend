"""Phase 8: complete activity history (audit trail).

Revision ID: 0008_phase8_activity_history
Revises: 0007_phase7_notifications
Create Date: 2026-12-10

Extends the existing ``trip_activities`` (no second log):
* ``trip_id`` becomes nullable: account entries have no trip;
* adds category, entity, name snapshots, description, old/new values,
  correlation id and idempotency key, with checks and indexes;
* describes the existing entries (nothing already recorded in them changes) and
  adds the missing "trip created" entry of each existing trip, from the trip's
  own creator and creation time;
* makes the table append-only: triggers refuse UPDATE, DELETE and TRUNCATE.

No row is deleted. ``downgrade`` refuses to run when it would lose history.
"""
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_phase8_activity_history"
down_revision: str | None = "0007_phase7_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_COLUMNS = (
    ("category", sa.String(length=16)),
    ("actor_name", sa.String(length=80)),
    ("actor_avatar_id", sa.String(length=32)),
    ("target_name", sa.String(length=80)),
    ("entity_type", sa.String(length=16)),
    ("entity_id", sa.Uuid()),
    ("entity_name", sa.String(length=200)),
    ("description", sa.String(length=500)),
    ("old_values", sa.JSON()),
    ("new_values", sa.JSON()),
    ("correlation_id", sa.Uuid()),
    ("idempotency_key", sa.String(length=120)),
)
NEW_INDEXES = (
    ("ix_trip_activities_trip_id_category_created_at", ["trip_id", "category", "created_at"], False),
    ("ix_trip_activities_trip_id_action_created_at", ["trip_id", "action", "created_at"], False),
    ("ix_trip_activities_actor_id_created_at", ["actor_id", "created_at"], False),
    ("ix_trip_activities_target_user_id_created_at", ["target_user_id", "created_at"], False),
    ("uq_trip_activities_idempotency_key", ["idempotency_key"], True),
)
CHECKS = (
    ("category_valid", "category IN ('trip', 'member', 'expense', 'settlement', 'account')"),
    ("account_has_no_trip", "(trip_id IS NULL) = (category = 'account')"),
    ("account_has_owner", "trip_id IS NOT NULL OR target_user_id IS NOT NULL"),
)
PG_FUNCTION = """
CREATE OR REPLACE FUNCTION trip_activities_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'trip_activities is append-only' USING ERRCODE = 'restrict_violation';
END $$
"""

activities = sa.table(
    "trip_activities",
    sa.column("id", sa.Uuid()),
    sa.column("trip_id", sa.Uuid()),
    sa.column("actor_id", sa.Uuid()),
    sa.column("target_user_id", sa.Uuid()),
    sa.column("invitation_id", sa.Uuid()),
    sa.column("expense_id", sa.Uuid()),
    sa.column("settlement_id", sa.Uuid()),
    sa.column("action", sa.String()),
    sa.column("details", sa.JSON()),
    sa.column("created_at", sa.DateTime(timezone=True)),
    *(sa.column(name, type_) for name, type_ in NEW_COLUMNS),
)
users = sa.table("users", sa.column("id", sa.Uuid()), sa.column("full_name", sa.String()), sa.column("avatar_id", sa.String()))
trips = sa.table(
    "trips",
    sa.column("id", sa.Uuid()),
    sa.column("name", sa.String()),
    sa.column("created_by", sa.Uuid()),
    sa.column("created_at", sa.DateTime(timezone=True)),
)


def _describe_existing(connection) -> None:
    people = {row.id: row for row in connection.execute(sa.select(users))}
    for row in connection.execute(sa.select(activities)).all():
        category = row.action.split("_", 1)[0]
        if category not in ("expense", "settlement"):
            category = "member"
        title = (row.details or {}).get("title")
        actor, target = people.get(row.actor_id), people.get(row.target_user_id)
        words = row.action.replace("_", " ")
        connection.execute(
            sa.update(activities)
            .where(activities.c.id == row.id)
            .values(
                category=category,
                entity_type=category,
                entity_id=row.expense_id or row.settlement_id or row.invitation_id or row.target_user_id,
                entity_name=title[:200] if title else None,
                actor_name=actor.full_name if actor else None,
                actor_avatar_id=actor.avatar_id if actor else None,
                target_name=target.full_name if target else None,
                description=(f"{words}: “{title}”" if title else words)[:500],
            )
        )
    for trip in connection.execute(sa.select(trips)).all():
        creator = people[trip.created_by]
        connection.execute(
            sa.insert(activities).values(
                id=uuid.uuid4(),
                trip_id=trip.id,
                actor_id=trip.created_by,
                action="trip_created",
                details={"backfilled": True},
                created_at=trip.created_at,
                category="trip",
                entity_type="trip",
                entity_id=trip.id,
                entity_name=trip.name,
                actor_name=creator.full_name,
                actor_avatar_id=creator.avatar_id,
                description=f"created the trip “{trip.name}”",
                old_values=sa.null(),
                new_values=sa.null(),
                idempotency_key=f"trip_created:{trip.id}",
            )
        )


def upgrade() -> None:
    connection = op.get_bind()
    with op.batch_alter_table("trip_activities") as batch:
        batch.alter_column("trip_id", existing_type=sa.Uuid(), nullable=True)
        for name, type_ in NEW_COLUMNS:
            batch.add_column(sa.Column(name, type_, nullable=True))

    _describe_existing(connection)

    with op.batch_alter_table("trip_activities") as batch:
        for name, length in (("category", 16), ("entity_type", 16), ("description", 500)):
            batch.alter_column(name, existing_type=sa.String(length=length), nullable=False)
        for name, condition in CHECKS:
            batch.create_check_constraint(op.f(f"ck_trip_activities_{name}"), condition)
        for name, columns, unique in NEW_INDEXES:
            batch.create_index(name, columns, unique=unique)

    if connection.dialect.name == "postgresql":
        op.execute(PG_FUNCTION)
        op.execute(
            "CREATE TRIGGER trip_activities_append_only_row BEFORE UPDATE OR DELETE ON trip_activities "
            "FOR EACH ROW EXECUTE FUNCTION trip_activities_append_only()"
        )
        op.execute(
            "CREATE TRIGGER trip_activities_append_only_truncate BEFORE TRUNCATE ON trip_activities "
            "FOR EACH STATEMENT EXECUTE FUNCTION trip_activities_append_only()"
        )
    else:
        for verb in ("UPDATE", "DELETE"):
            op.execute(
                f"CREATE TRIGGER trip_activities_append_only_{verb.lower()} BEFORE {verb} ON trip_activities "
                "BEGIN SELECT RAISE(ABORT, 'trip_activities is append-only'); END"
            )


def downgrade() -> None:
    connection = op.get_bind()
    held = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM trip_activities WHERE category IN ('trip', 'account') "
            "OR old_values IS NOT NULL OR new_values IS NOT NULL"
        )
    ).scalar()
    if held:
        raise RuntimeError(
            f"Refusing to downgrade: it would destroy {held} Phase 8 activity records. "
            "Back them up and remove them deliberately before downgrading."
        )
    if connection.dialect.name == "postgresql":
        op.execute("DROP TRIGGER trip_activities_append_only_row ON trip_activities")
        op.execute("DROP TRIGGER trip_activities_append_only_truncate ON trip_activities")
        op.execute("DROP FUNCTION trip_activities_append_only()")
    else:
        op.execute("DROP TRIGGER trip_activities_append_only_update")
        op.execute("DROP TRIGGER trip_activities_append_only_delete")
    with op.batch_alter_table("trip_activities") as batch:
        for name, _, _ in NEW_INDEXES:
            batch.drop_index(name)
        for name, _ in CHECKS:
            batch.drop_constraint(op.f(f"ck_trip_activities_{name}"), type_="check")
        for name, _ in reversed(NEW_COLUMNS):
            batch.drop_column(name)
        batch.alter_column("trip_id", existing_type=sa.Uuid(), nullable=False)
