import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.core.exceptions import PermissionDenied
from app.core.permissions import (
    ROLE_PERMISSIONS,
    TripPermission,
    TripRole,
    ensure_trip_permission,
    has_trip_permission,
)
from app.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.core.validation import AVATAR_IDS, validate_password_strength

BACKEND_DIR = Path(__file__).resolve().parents[1]


# --- Password hashing -----------------------------------------------------------------


def test_password_hashing_uses_argon2id_and_salts():
    first, second = hash_password("Sup3r$ecret!"), hash_password("Sup3r$ecret!")
    assert first.startswith("$argon2id$") and first != second
    assert verify_password("Sup3r$ecret!", first)
    assert not verify_password("wrong", first)
    assert not verify_password("Sup3r$ecret!", "not-a-hash")


@pytest.mark.parametrize(
    "password", ["short1!", "alllowercase1!", "ALLUPPERCASE1!", "NoNumbers!!", "NoSpecial123", "A1!" + "a" * 130]
)
def test_password_policy_rejects_weak(password):
    with pytest.raises(ValueError):
        validate_password_strength(password)


def test_password_policy_accepts_strong():
    assert validate_password_strength("Sup3r$ecret!") == "Sup3r$ecret!"


def test_token_hash_is_deterministic_sha256():
    assert hash_token("abc") == hash_token("abc")
    assert len(hash_token("abc")) == 64


def test_access_token_round_trip():
    user_id, sid = uuid.uuid4(), uuid.uuid4()
    token, expires_in = create_access_token(user_id=user_id, token_version=3, session_id=sid)
    payload = decode_access_token(token)
    assert payload["sub"] == str(user_id) and payload["ver"] == 3 and payload["sid"] == str(sid)
    assert expires_in == 900


def test_avatar_catalogue_has_twenty_ids():
    assert len(AVATAR_IDS) == 25 and "avatar-01" in AVATAR_IDS and "avatar-25" in AVATAR_IDS and "avatar-26" not in AVATAR_IDS


# --- Trip-level permission foundation --------------------------------------------------


def test_viewer_is_read_only():
    viewer = ROLE_PERMISSIONS[TripRole.VIEWER]
    assert TripPermission.VIEW_EXPENSES in viewer and TripPermission.VIEW_REPORTS in viewer
    assert TripPermission.ADD_EXPENSE not in viewer
    assert TripPermission.MANAGE_TRIP_SETTINGS not in viewer


def test_member_can_add_expenses_but_not_manage_trip():
    assert has_trip_permission("member", TripPermission.ADD_EXPENSE)
    assert has_trip_permission("member", TripPermission.PARTICIPATE_IN_SETTLEMENTS)
    assert not has_trip_permission("member", TripPermission.MANAGE_MEMBERS)
    assert not has_trip_permission("member", TripPermission.MANAGE_ALL_EXPENSES)


def test_admin_has_every_permission():
    assert ROLE_PERMISSIONS[TripRole.ADMIN] == frozenset(TripPermission)


def test_roles_are_strictly_nested():
    assert ROLE_PERMISSIONS[TripRole.VIEWER] < ROLE_PERMISSIONS[TripRole.MEMBER] < ROLE_PERMISSIONS[TripRole.ADMIN]


def test_ensure_permission_fails_closed():
    ensure_trip_permission(TripRole.ADMIN, [TripPermission.PROMOTE_ADMINS, TripPermission.VIEW_TRIP])
    with pytest.raises(PermissionDenied):
        ensure_trip_permission(TripRole.VIEWER, TripPermission.ADD_EXPENSE)
    with pytest.raises(PermissionDenied):
        ensure_trip_permission(None, TripPermission.VIEW_TRIP)  # not a member
    with pytest.raises(PermissionDenied):
        ensure_trip_permission("superuser", TripPermission.VIEW_TRIP)  # unknown role


# --- Migrations ------------------------------------------------------------------------------


def test_migrations_upgrade_and_downgrade(tmp_path):
    url = f"sqlite:///{(tmp_path / 'migrations.db').as_posix()}"
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    config.set_main_option("sqlalchemy.url", url)

    command.upgrade(config, "head")
    engine = create_engine(url)
    tables = set(inspect(engine).get_table_names())
    assert {"users", "refresh_tokens", "email_verification_tokens", "password_reset_tokens"} <= tables
    user_indexes = {ix["name"]: ix for ix in inspect(engine).get_indexes("users")}
    assert user_indexes["ix_users_email"]["unique"]
    assert {"trips", "trip_members", "trip_invitations", "trip_activities"} <= tables
    member_columns = {c["name"] for c in inspect(engine).get_columns("trip_members")}
    assert {"status", "joined_at", "added_by", "invitation_id", "removed_at", "removed_by"} <= member_columns
    invitation_indexes = {ix["name"]: ix for ix in inspect(engine).get_indexes("trip_invitations")}
    assert invitation_indexes["uq_trip_invitations_pending_email"]["unique"]
    assert {"expense_categories", "expenses", "expense_payers", "expense_participants"} <= tables
    assert "expense_id" in {c["name"] for c in inspect(engine).get_columns("trip_activities")}
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM expense_categories").scalar() == 12
    assert {"expense_splits", "expense_split_calculations"} <= tables
    split_checks = {c["name"] for c in inspect(engine).get_check_constraints("expense_splits")}
    assert {"ck_expense_splits_net_consistent", "ck_expense_splits_share_non_negative"} <= split_checks
    participant_checks = {c["name"] for c in inspect(engine).get_check_constraints("expense_participants")}
    assert "ck_expense_participants_split_value_non_negative" in participant_checks
    assert "settlements" in tables
    settlement_checks = {c["name"] for c in inspect(engine).get_check_constraints("settlements")}
    assert {
        "ck_settlements_amount_positive",
        "ck_settlements_payer_not_receiver",
        "ck_settlements_status_valid",
        "ck_settlements_payment_method_valid",
        "ck_settlements_confirmed_consistent",
    } <= settlement_checks
    assert "settlement_id" in {c["name"] for c in inspect(engine).get_columns("trip_activities")}
    settlement_indexes = {ix["name"] for ix in inspect(engine).get_indexes("settlements")}
    assert "ix_settlements_trip_id_status_created_at" in settlement_indexes

    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) <= {"alembic_version"}
    engine.dispose()


def test_cleanup_script_deletes_only_long_expired_tokens(db):
    from datetime import timedelta

    from sqlalchemy import func, select

    from app.db.types import utcnow
    from app.models import RefreshToken, User
    from app.scripts.cleanup_tokens import main

    user = User(full_name="Old Session", email="old@example.com", password_hash=hash_password("Sup3r$ecret!"))
    db.add(user)
    db.flush()
    for days_ago, name in ((30, "a"), (1, "b")):
        db.add(
            RefreshToken(
                user_id=user.id,
                family_id=uuid.uuid4(),
                token_hash=hash_token(name),
                expires_at=utcnow() - timedelta(days=days_ago),
            )
        )
    db.commit()
    main()
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(RefreshToken)) == 1
