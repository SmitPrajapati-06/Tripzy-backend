"""Phase 6: trip-wide balances and settlement suggestions (pure functions).

No database, no HTTP, no floating point: every amount is an integer number of
minor units (paise). The balance service feeds this module with the
*persisted* Phase 5 allocations and the confirmed settlements.

Balances
--------
For every person::

    expense_net = total_paid - total_share                  (Phase 5 nets, summed)
    adjusted    = expense_net + confirmed_paid - confirmed_received

``adjusted > 0``: still to get back; ``< 0``: still owes; ``0``: settled.
Because every expense's nets sum to 0 and every settlement adds the same
amount to one person and removes it from another, the adjusted balances of a
trip always sum to 0; :func:`verify_balances` checks it.

Suggestions (debt simplification)
---------------------------------
:func:`suggest_transfers` turns the adjusted balances into payments:

1. *Exact matches first*: a debtor who owes exactly what a creditor is owed
   pays that creditor (one payment clears two people).
2. *Greedy*: the largest remaining debtor pays the largest remaining
   creditor ``min(owed, due)``; whoever reaches zero drops out; repeat.

Every step clears at least one person, so the result has at most
``debtors + creditors - 1`` payments. It is a practical, near-minimal plan but
**not guaranteed to be the mathematical minimum** (finding that is NP-hard).
Ties are broken by user id, so the same balances always give the same plan.
Every payment is > 0 and applying all of them brings everyone to exactly 0.
"""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass


class BalanceInvariantError(RuntimeError):
    """A balance or suggestion broke a financial invariant (a bug or corrupt data)."""


@dataclass(frozen=True, slots=True)
class Ledger:
    user_id: uuid.UUID
    paid_minor: int = 0
    share_minor: int = 0
    settled_paid_minor: int = 0  # confirmed settlements this person paid
    settled_received_minor: int = 0  # confirmed settlements this person received

    @property
    def expense_net_minor(self) -> int:
        return self.paid_minor - self.share_minor

    @property
    def adjusted_minor(self) -> int:
        return self.expense_net_minor + self.settled_paid_minor - self.settled_received_minor

    @property
    def status(self) -> str:
        if self.adjusted_minor > 0:
            return "gets_back"
        if self.adjusted_minor < 0:
            return "owes"
        return "settled"


@dataclass(frozen=True, slots=True)
class Transfer:
    payer_id: uuid.UUID
    receiver_id: uuid.UUID
    amount_minor: int


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def verify_balances(ledgers: Iterable[Ledger]) -> None:
    ledgers = list(ledgers)
    for ledger in ledgers:
        values = (ledger.paid_minor, ledger.share_minor, ledger.settled_paid_minor, ledger.settled_received_minor)
        if not all(_is_int(v) for v in values):
            raise BalanceInvariantError("balances must be integers")
        if any(v < 0 for v in values):
            raise BalanceInvariantError("paid, share and settlement totals can't be negative")
    if len({ledger.user_id for ledger in ledgers}) != len(ledgers):
        raise BalanceInvariantError("a person appears twice")
    if sum(ledger.paid_minor for ledger in ledgers) != sum(ledger.share_minor for ledger in ledgers):
        raise BalanceInvariantError("total paid does not equal total shares")
    if sum(ledger.adjusted_minor for ledger in ledgers) != 0:
        raise BalanceInvariantError("balances do not sum to zero")


def suggest_transfers(balances: Mapping[uuid.UUID, int]) -> list[Transfer]:
    """Payments that settle ``balances`` ({user: adjusted balance}, summing to 0)."""
    if any(not _is_int(v) for v in balances.values()):
        raise BalanceInvariantError("balances must be integers")
    if sum(balances.values()) != 0:
        raise BalanceInvariantError("balances do not sum to zero")

    key = str  # deterministic tie-break: canonical user-id string
    debtors = {uid: -amount for uid, amount in balances.items() if amount < 0}
    creditors = {uid: amount for uid, amount in balances.items() if amount > 0}
    transfers: list[Transfer] = []

    # 1. Exact matches (largest amounts first, then by id).
    by_amount: dict[int, list[uuid.UUID]] = {}
    for uid in sorted(creditors, key=lambda u: (-creditors[u], key(u))):
        by_amount.setdefault(creditors[uid], []).append(uid)
    for debtor in sorted(debtors, key=lambda u: (-debtors[u], key(u))):
        candidates = by_amount.get(debtors[debtor])
        if candidates:
            creditor = candidates.pop(0)
            transfers.append(Transfer(debtor, creditor, debtors[debtor]))
            del creditors[creditor]
            debtors[debtor] = 0
    debtors = {u: a for u, a in debtors.items() if a}

    # 2. Greedy: largest debtor pays largest creditor.
    order = lambda pool: sorted(pool, key=lambda u: (-pool[u], key(u)))  # noqa: E731
    while debtors and creditors:
        debtor = order(debtors)[0]
        creditor = order(creditors)[0]
        amount = min(debtors[debtor], creditors[creditor])
        transfers.append(Transfer(debtor, creditor, amount))
        debtors[debtor] -= amount
        creditors[creditor] -= amount
        if not debtors[debtor]:
            del debtors[debtor]
        if not creditors[creditor]:
            del creditors[creditor]

    verify_transfers(balances, transfers)
    return transfers


def verify_transfers(balances: Mapping[uuid.UUID, int], transfers: list[Transfer]) -> None:
    """Applying ``transfers`` must bring every balance to exactly zero."""
    remaining = dict(balances)
    for t in transfers:
        if not _is_int(t.amount_minor) or t.amount_minor <= 0:
            raise BalanceInvariantError("a suggested payment is not positive")
        if t.payer_id == t.receiver_id:
            raise BalanceInvariantError("a suggested payment is to oneself")
        remaining[t.payer_id] = remaining.get(t.payer_id, 0) + t.amount_minor
        remaining[t.receiver_id] = remaining.get(t.receiver_id, 0) - t.amount_minor
    if any(remaining.values()):
        raise BalanceInvariantError("suggested payments do not settle every balance")
    debtors = sum(1 for v in balances.values() if v < 0)
    creditors = sum(1 for v in balances.values() if v > 0)
    if transfers and len(transfers) > debtors + creditors - 1:
        raise BalanceInvariantError("more suggested payments than debtors + creditors - 1")
