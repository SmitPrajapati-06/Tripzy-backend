"""Trip-level role & permission foundation.

Tripzy has no global administrator. Roles exist *per trip*: a user can be an
Admin of one trip and a Viewer of another. Phase 1 defines the vocabulary and
the policy (which role grants which permission) and the enforcement helper.
The ``trip_members`` table (Phase 2) stores each user's role per trip; the trip
service resolves the caller's membership and calls
:func:`ensure_trip_permission` — so authorization is always decided on the
backend, never by hiding buttons in the UI.
"""

import enum
from collections.abc import Iterable

from app.core.exceptions import PermissionDenied


class TripRole(enum.StrEnum):
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"


class TripPermission(enum.StrEnum):
    VIEW_TRIP = "trip:view"
    MANAGE_TRIP_SETTINGS = "trip:manage_settings"
    # Granted to admins, but the trip service additionally requires the caller
    # to be the trip's creator before deleting.
    DELETE_TRIP = "trip:delete"
    # Membership (Phase 3)
    VIEW_MEMBERS = "member:view"
    VIEW_ACTIVITY = "activity:view"
    INVITE_MEMBERS = "member:invite"
    # Change roles of / remove other members, manage invitations and links.
    MANAGE_MEMBERS = "trip:manage_members"
    # Assign the admin role or change an existing admin's role.
    PROMOTE_ADMINS = "trip:promote_admins"
    VIEW_EXPENSES = "expense:view"
    ADD_EXPENSE = "expense:add"
    MANAGE_OWN_EXPENSES = "expense:manage_own"
    MANAGE_ALL_EXPENSES = "expense:manage_all"
    VIEW_BALANCES = "balance:view"
    PARTICIPATE_IN_SETTLEMENTS = "settlement:participate"
    MANAGE_SETTLEMENTS = "settlement:manage"
    VIEW_REPORTS = "report:view"


_VIEWER = frozenset(
    {
        TripPermission.VIEW_TRIP,
        TripPermission.VIEW_MEMBERS,
        TripPermission.VIEW_ACTIVITY,
        TripPermission.VIEW_EXPENSES,
        TripPermission.VIEW_BALANCES,
        TripPermission.VIEW_REPORTS,
    }
)
_MEMBER = _VIEWER | {
    TripPermission.ADD_EXPENSE,
    TripPermission.MANAGE_OWN_EXPENSES,
    TripPermission.PARTICIPATE_IN_SETTLEMENTS,
}
_ADMIN = _MEMBER | {
    TripPermission.MANAGE_TRIP_SETTINGS,
    TripPermission.DELETE_TRIP,
    TripPermission.INVITE_MEMBERS,
    TripPermission.MANAGE_MEMBERS,
    TripPermission.PROMOTE_ADMINS,
    TripPermission.MANAGE_ALL_EXPENSES,
    TripPermission.MANAGE_SETTLEMENTS,
}

ROLE_PERMISSIONS: dict[TripRole, frozenset[TripPermission]] = {
    TripRole.VIEWER: frozenset(_VIEWER),
    TripRole.MEMBER: frozenset(_MEMBER),
    TripRole.ADMIN: frozenset(_ADMIN),
}


def permissions_for(role: TripRole | str | None) -> frozenset[TripPermission]:
    if role is None:
        return frozenset()
    try:
        return ROLE_PERMISSIONS[TripRole(role)]
    except ValueError:
        return frozenset()  # unknown roles grant nothing (fail closed)


def has_trip_permission(role: TripRole | str | None, permission: TripPermission) -> bool:
    return permission in permissions_for(role)


def ensure_trip_permission(
    role: TripRole | str | None, required: TripPermission | Iterable[TripPermission]
) -> None:
    """Raise 403 unless ``role`` grants every required permission.

    ``role`` is ``None`` when the user is not a member of the trip.
    """
    needed = {required} if isinstance(required, TripPermission) else set(required)
    if not needed <= permissions_for(role):
        raise PermissionDenied()
