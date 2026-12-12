"""Structural validation of a split input.

Membership (are these people on the trip?) needs the database and is checked
by the expense service before the engine runs; everything here is pure.
"""

from app.core.money import format_minor
from app.services.splitting.exceptions import SplitError
from app.services.splitting.types import (
    EQUAL,
    EXACT,
    MAX_SHARES,
    PERCENT_TOTAL_BP,
    PERCENTAGE,
    SHARES,
    SPLIT_TYPES,
    SplitInput,
)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _percent(bp: int) -> str:
    whole, fraction = divmod(bp, 100)
    return f"{whole}%" if fraction == 0 else f"{whole}.{fraction:02d}%"


def validate(data: SplitInput) -> None:
    money = lambda v: format_minor(v, data.currency)  # noqa: E731

    if not _is_int(data.amount_minor) or data.amount_minor <= 0:
        raise SplitError("amount_minor", "The amount must be a whole number of minor units greater than zero.", code="validation_error")
    if data.split_type not in SPLIT_TYPES:
        raise SplitError("split_type", "Choose how to split: equally, custom amounts, percentages or shares.")

    # --- Payers (who paid) -----------------------------------------------------------------
    if not data.payers:
        raise SplitError("payers", "Add at least one person who paid.", code="validation_error")
    payer_ids = [p.user_id for p in data.payers]
    if len(set(payer_ids)) != len(payer_ids):
        raise SplitError("payers", "Each person can be listed as a payer only once.", code="duplicate_payer")
    if any(not _is_int(p.amount_minor) or p.amount_minor <= 0 for p in data.payers):
        raise SplitError("payers", "Each payer's amount must be greater than zero.", code="validation_error")
    paid = sum(p.amount_minor for p in data.payers)
    if paid != data.amount_minor:
        gap = data.amount_minor - paid
        where = f"{money(gap)} still to assign" if gap > 0 else f"{money(-gap)} too much"
        raise SplitError(
            "payers",
            f"Payer contributions add up to {money(paid)}, but the expense is {money(data.amount_minor)} ({where}).",
            code="payer_total_mismatch",
        )

    # --- Participants (who shares it) and how ---------------------------------------------------
    if not data.participants:
        raise SplitError("participants", "Choose at least one person to share this expense.")
    participant_ids = [p.user_id for p in data.participants]
    if len(set(participant_ids)) != len(participant_ids):
        raise SplitError("participants", "Each person can be included only once.", code="duplicate_participant")

    values = [p.value for p in data.participants]
    if data.split_type == EQUAL:
        if any(v is not None for v in values):
            raise SplitError("participants", "Leave the split values empty for an equal split.")
        return
    if any(v is None for v in values):
        raise SplitError("participants", "Enter a split value for every participant.")
    if any(not _is_int(v) or v < 0 for v in values):
        raise SplitError("participants", "Split values must be whole numbers of zero or more.")
    total = sum(values)

    if data.split_type == EXACT:
        if total != data.amount_minor:
            gap = data.amount_minor - total
            detail = f"{money(gap)} remaining to allocate" if gap > 0 else f"{money(-gap)} more than the expense total"
            raise SplitError(
                "participants",
                f"Custom amounts add up to {money(total)}, but the expense is {money(data.amount_minor)} ({detail}).",
            )
    elif data.split_type == PERCENTAGE:
        if any(v > PERCENT_TOTAL_BP for v in values):
            raise SplitError("participants", "A percentage can't be more than 100%.")
        if total != PERCENT_TOTAL_BP:
            raise SplitError(
                "participants",
                f"Your percentages must total 100%. They add up to {_percent(total)}.",
            )
    elif data.split_type == SHARES:
        if any(v > MAX_SHARES for v in values):
            raise SplitError("participants", f"A share can be at most {MAX_SHARES:,}.")
        if total <= 0:
            raise SplitError("participants", "Enter valid share values: at least one person needs a share above zero.")
