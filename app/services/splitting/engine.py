"""``calculate()``: the single entry point of the splitting engine."""

import hashlib
import json

from app.services.splitting.allocators import allocate_equal, allocate_exact, allocate_weighted
from app.services.splitting.exceptions import SplitInvariantError
from app.services.splitting.types import (
    EQUAL,
    EXACT,
    PersonAllocation,
    SplitInput,
    SplitResult,
)
from app.services.splitting.validators import validate

# Bump when the allocation rules change: stored results then show as stale and
# a recalculation records a new revision instead of silently differing.
ENGINE_VERSION = "1"


def input_fingerprint(data: SplitInput) -> str:
    """SHA-256 of the canonical (order-independent) input plus the engine version.

    Two inputs with the same fingerprint always produce the same result, so an
    unchanged expense is never recalculated into a new revision.
    """
    canonical = {
        "engine": ENGINE_VERSION,
        "amount_minor": data.amount_minor,
        "currency": data.currency,
        "split_type": data.split_type,
        "payers": sorted([str(p.user_id), p.amount_minor] for p in data.payers),
        "participants": sorted([str(p.user_id), p.value] for p in data.participants),
    }
    encoded = json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _shares(data: SplitInput) -> dict:
    # Work in a fixed order (user id) so the result never depends on input order.
    people = sorted(data.participants, key=lambda p: str(p.user_id))
    if data.split_type == EQUAL:
        return allocate_equal(data.amount_minor, [p.user_id for p in people])
    if data.split_type == EXACT:
        return allocate_exact([(p.user_id, p.value) for p in people])
    # percentage (basis points) and shares are both proportional weights
    return allocate_weighted(data.amount_minor, [(p.user_id, p.value) for p in people])


def calculate(data: SplitInput) -> SplitResult:
    """Validate ``data`` and return every involved person's paid, share and net.

    Raises ``SplitError`` for invalid input (shown to the user) and
    ``SplitInvariantError`` if a result would be wrong (never returned).
    """
    validate(data)
    shares = _shares(data)
    paid = {p.user_id: p.amount_minor for p in data.payers}
    configured = {p.user_id: p.value for p in data.participants}

    allocations = tuple(
        PersonAllocation(
            user_id=uid,
            is_participant=uid in shares,
            is_payer=uid in paid,
            configured_value=configured.get(uid),
            paid_minor=paid.get(uid, 0),
            share_minor=shares[uid][0] if uid in shares else 0,
            rounding_adjustment_minor=shares[uid][1] if uid in shares else 0,
        )
        for uid in sorted(shares.keys() | paid.keys(), key=str)
    )
    result = SplitResult(
        engine_version=ENGINE_VERSION,
        split_type=data.split_type,
        amount_minor=data.amount_minor,
        currency=data.currency,
        allocations=allocations,
        remainder_minor=sum(a.rounding_adjustment_minor for a in allocations),
        fingerprint=input_fingerprint(data),
    )
    verify(result)
    return result


def verify(result: SplitResult) -> None:
    """Re-check the financial invariants of a result. Never skipped."""
    allocations = result.allocations
    if sum(a.share_minor for a in allocations) != result.amount_minor:
        raise SplitInvariantError("shares do not add up to the expense amount")
    if sum(a.paid_minor for a in allocations) != result.amount_minor:
        raise SplitInvariantError("payments do not add up to the expense amount")
    if sum(a.net_minor for a in allocations) != 0:
        raise SplitInvariantError("net positions do not add up to zero")
    if any(a.share_minor < 0 or a.paid_minor < 0 for a in allocations):
        raise SplitInvariantError("negative share or payment")
    if any(not a.is_participant and a.share_minor for a in allocations):
        raise SplitInvariantError("a non-participant was given a share")
    if len({a.user_id for a in allocations}) != len(allocations):
        raise SplitInvariantError("a person appears twice")
