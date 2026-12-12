"""Wording of activity entries. Presentation only: no queries, no decisions.

``describe`` says what was done without naming the actor ("added “Dinner”");
it is shown next to their name. It never mentions an invitee's address.
"""

from collections.abc import Mapping
from typing import Any

from app.core.money import format_minor
from app.models import ActivityAction as A

ROLES = {"admin": "Admin", "member": "Member", "viewer": "Viewer"}

_TRIP_FIELDS = (
    ("name", ("name",)),
    ("destination", ("destination",)),
    ("description", ("description",)),
    ("cover", ("cover_id",)),
    ("dates", ("start_date", "end_date")),
    ("budget", ("estimated_budget_minor", "currency")),
)
_EXPENSE_FIELDS = (
    ("title", ("title",)),
    ("notes", ("description",)),
    ("amount", ("amount_minor",)),
    ("category", ("category",)),
    ("date", ("expense_date", "expense_time")),
    ("payers", ("payers",)),
    ("participants", ("participants",)),
    ("split", ("split_type",)),
)
_FIXED = {
    A.TRIP_COMPLETED: "marked the trip as completed",
    A.TRIP_REOPENED: "reopened the trip",
    A.TRIP_ARCHIVED: "archived the trip",
    A.TRIP_RESTORED: "restored the trip",
    A.TRIP_DELETED: "deleted the trip",
    A.INVITATION_RESENT: "sent an invitation again",
    A.INVITATION_REVOKED: "revoked an invitation",
    A.INVITATION_DECLINED: "declined the invitation",
    A.INVITATION_EXPIRED: "closed an invitation nobody answered in time",
    A.LINK_REGENERATED: "replaced an invitation link with a new one",
    A.LINK_REVOKED: "revoked an invitation link",
    A.MEMBER_LEFT: "left the trip",
    A.ACCOUNT_CREATED: "created the account",
    A.ACCOUNT_EMAIL_VERIFIED: "verified the email address",
    A.ACCOUNT_EMAIL_CHANGED: "changed the email address",
    A.ACCOUNT_PROFILE_UPDATED: "changed the profile name",
    A.ACCOUNT_AVATAR_CHANGED: "changed the avatar",
    A.ACCOUNT_PASSWORD_CHANGED: "changed the password and signed out other devices",
    A.ACCOUNT_PASSWORD_RESET: "reset the password and signed out every device",
    A.ACCOUNT_SESSION_REVOKED: "signed out a device after suspicious use of its session",
}


def _listed(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _fields(changed: Mapping[str, Any], groups, fallback: str) -> str:
    labels = [label for label, names in groups if any(n in changed for n in names)]
    return _listed(labels) if labels else fallback


def describe(
    action: A, *, target: str | None, entity: str | None, details: Mapping[str, Any], changed: Mapping[str, Any]
) -> str:
    """``changed``: the changed fields (only the keys matter)."""
    if action in _FIXED:
        return _FIXED[action]
    someone = target or "a member"
    role = ROLES.get(details.get("role") or details.get("to_role") or "", "Member")
    title = f"“{entity}”" if entity else "an expense"
    amount = format_minor(details["amount_minor"], details.get("currency", "INR")) if "amount_minor" in details else ""
    match action:
        case A.TRIP_CREATED:
            return f"created the trip {title}"
        case A.TRIP_UPDATED:
            return f"changed the trip's {_fields(changed, _TRIP_FIELDS, 'details')}"
        case A.MEMBER_INVITED:
            return f"invited someone as {role}"
        case A.INVITATION_ACCEPTED:
            return f"accepted the invitation and joined as {role}"
        case A.LINK_CREATED:
            return f"created an invitation link ({role})"
        case A.MEMBER_JOINED_VIA_LINK:
            return f"joined through an invitation link as {role}"
        case A.MEMBER_ROLE_CHANGED:
            return f"changed {someone}'s role from {ROLES.get(details.get('from_role'), 'Member')} to {role}"
        case A.MEMBER_REMOVED:
            return f"removed {someone} from the trip"
        case A.EXPENSE_CREATED:
            return f"added {title} ({amount})"
        case A.EXPENSE_UPDATED:
            return f"changed the {_fields(changed, _EXPENSE_FIELDS, 'details')} of {title}"
        case A.EXPENSE_DELETED:
            return f"deleted {title} ({amount})"
        case A.EXPENSE_SPLIT_RECALCULATED:
            return f"recalculated the split of {title}"
        case A.SETTLEMENT_REPORTED:
            return f"reported paying {someone} {amount}"
        case A.SETTLEMENT_RECORDED:
            return f"recorded receiving {amount} from {someone}"
        case A.SETTLEMENT_CONFIRMED:
            return f"confirmed receiving {amount} from {someone}"
        case A.SETTLEMENT_REJECTED:
            return f"rejected a payment of {amount} reported by {someone}"
        case A.SETTLEMENT_CANCELLED:
            return f"cancelled a reported payment of {amount}"
        case A.SETTLEMENT_REVERSED:
            return f"reversed a confirmed payment of {amount} from {someone}"
    return action.value.replace("_", " ")
