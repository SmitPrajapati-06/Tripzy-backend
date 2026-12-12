"""Value objects for the splitting engine. All money is integer minor units."""

import uuid
from dataclasses import dataclass, field

EQUAL = "equal"
EXACT = "exact"
PERCENTAGE = "percentage"
SHARES = "shares"
SPLIT_TYPES = (EQUAL, EXACT, PERCENTAGE, SHARES)

PERCENT_TOTAL_BP = 10_000  # 100 % in basis points (two decimal places of a percent)
MAX_SHARES = 1_000_000


@dataclass(frozen=True, slots=True)
class PayerInput:
    user_id: uuid.UUID
    amount_minor: int


@dataclass(frozen=True, slots=True)
class ParticipantInput:
    """One person the expense is shared with, plus their split configuration.

    ``value`` depends on the split type: ``None`` for equal, minor units for
    exact, basis points for percentage, a whole-number weight for shares.
    """

    user_id: uuid.UUID
    value: int | None = None


@dataclass(frozen=True, slots=True)
class SplitInput:
    """*Who* shares the expense (``participants``) is independent of *how* it is
    divided (``split_type``): any split type works with any selection of
    members, and payers need not be participants (or vice versa)."""

    amount_minor: int
    currency: str
    split_type: str
    payers: tuple[PayerInput, ...]
    participants: tuple[ParticipantInput, ...]


@dataclass(frozen=True, slots=True)
class PersonAllocation:
    user_id: uuid.UUID
    is_participant: bool
    is_payer: bool
    configured_value: int | None
    paid_minor: int
    share_minor: int
    # Minor units this person received from remainder distribution (0 or 1 for
    # proportional splits, always 0 for exact amounts).
    rounding_adjustment_minor: int

    @property
    def net_minor(self) -> int:
        """Positive: should receive money for this expense. Negative: owes."""
        return self.paid_minor - self.share_minor


@dataclass(frozen=True, slots=True)
class SplitResult:
    engine_version: str
    split_type: str
    amount_minor: int
    currency: str
    # Sorted by user id (the deterministic order the engine works in).
    allocations: tuple[PersonAllocation, ...]
    # Minor units handed out one by one by the largest-remainder step.
    remainder_minor: int
    fingerprint: str = field(default="")

    def by_user(self) -> dict[uuid.UUID, PersonAllocation]:
        return {a.user_id: a for a in self.allocations}

    @property
    def participant_count(self) -> int:
        return sum(1 for a in self.allocations if a.is_participant)

    def snapshot(self, names: dict[uuid.UUID, str] | None = None) -> list[dict]:
        """JSON-safe copy of the allocations for the calculation history."""
        names = names or {}
        return [
            {
                "user_id": str(a.user_id),
                "name": names.get(a.user_id),
                "is_participant": a.is_participant,
                "is_payer": a.is_payer,
                "configured_value": a.configured_value,
                "paid_minor": a.paid_minor,
                "share_minor": a.share_minor,
                "net_minor": a.net_minor,
                "rounding_adjustment_minor": a.rounding_adjustment_minor,
            }
            for a in self.allocations
        ]
