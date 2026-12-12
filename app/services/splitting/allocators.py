"""Integer allocation of an amount in minor units.

Largest-remainder method (Hamilton's method), exact integer version
--------------------------------------------------------------------
To divide ``amount`` minor units in proportion to non-negative integer
``weights`` (total ``W > 0``):

1. Person *i*'s exact share is ``amount * w_i / W``. Its integer part is
   ``floor_i = (amount * w_i) // W`` and its fractional part is the remainder
   ``r_i = (amount * w_i) % W`` (over ``W``). Python integers are unbounded, so
   nothing overflows and no fraction is ever approximated.
2. ``leftover = amount - sum(floor_i)`` is the number of minor units the
   floors left unassigned. It is always ``< number of people``, and it equals
   ``sum(r_i) / W``.
3. Rank people by ``r_i`` (largest first), ties broken by the string form of
   their user id (ascending), and give one minor unit each to the first
   ``leftover`` people.

So every share differs from its exact value by less than one minor unit, the
shares always add up to ``amount`` exactly, and the same people always get the
same result whatever order they were listed in. A person with weight 0 has
``r_i = 0`` and is never ranked ahead of a positive remainder; since at least
``leftover`` people have ``r_i > 0``, a zero weight always receives 0.

Equal split  = weights of 1 each.
Shares       = the weights as entered.
Percentage   = basis points as weights (they total 10 000).
Exact amount = no allocation needed; the entered amounts are the shares.
"""

import uuid
from collections.abc import Sequence


def tie_break_key(user_id: uuid.UUID) -> str:
    """Stable tie-break order: the canonical (lower-case, hyphenated) UUID string.
    The frontend preview uses the same key so its estimate matches exactly."""
    return str(user_id)


def largest_remainder(amount: int, weights: Sequence[tuple[uuid.UUID, int]]) -> dict[uuid.UUID, tuple[int, int]]:
    """Split ``amount`` in proportion to ``weights``.

    Returns ``{user_id: (share, adjustment)}`` where ``adjustment`` (0 or 1) is
    the minor unit received from the remainder step.
    """
    if amount < 0:
        raise ValueError("amount must be non-negative")
    if not weights:
        raise ValueError("at least one weight is required")
    if any(w < 0 for _, w in weights):
        raise ValueError("weights must be non-negative")
    total = sum(w for _, w in weights)
    if total <= 0:
        raise ValueError("the weights must add up to more than zero")

    floors: dict[uuid.UUID, int] = {}
    remainders: list[tuple[int, str, uuid.UUID]] = []
    for user_id, weight in weights:
        quotient, remainder = divmod(amount * weight, total)
        floors[user_id] = quotient
        if remainder:
            remainders.append((remainder, tie_break_key(user_id), user_id))

    leftover = amount - sum(floors.values())
    # Largest fractional part first; equal fractions in user-id order.
    remainders.sort(key=lambda item: (-item[0], item[1]))
    bonus = {user_id for _, _, user_id in remainders[:leftover]}
    if len(bonus) != leftover:  # cannot happen (sum of remainders == leftover * total)
        raise ArithmeticError("largest-remainder allocation could not place every minor unit")
    return {user_id: (floors[user_id] + (1 if user_id in bonus else 0), 1 if user_id in bonus else 0) for user_id, _ in weights}


def allocate_equal(amount: int, user_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, tuple[int, int]]:
    return largest_remainder(amount, [(uid, 1) for uid in user_ids])


def allocate_weighted(amount: int, weights: Sequence[tuple[uuid.UUID, int]]) -> dict[uuid.UUID, tuple[int, int]]:
    """Shares and percentages (basis points) both allocate by weight."""
    return largest_remainder(amount, weights)


def allocate_exact(values: Sequence[tuple[uuid.UUID, int]]) -> dict[uuid.UUID, tuple[int, int]]:
    return {uid: (value, 0) for uid, value in values}
