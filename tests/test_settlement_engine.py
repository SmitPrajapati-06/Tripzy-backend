"""Phase 6: the pure balance and debt-simplification engine (no database)."""

import random
import uuid

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.settlement_engine import (
    BalanceInvariantError,
    Ledger,
    Transfer,
    suggest_transfers,
    verify_balances,
    verify_transfers,
)


def ids(n: int) -> list[uuid.UUID]:
    return sorted((uuid.UUID(int=i + 1) for i in range(n)), key=str)


def apply(balances: dict, transfers: list[Transfer]) -> dict:
    out = dict(balances)
    for t in transfers:
        out[t.payer_id] += t.amount_minor
        out[t.receiver_id] -= t.amount_minor
    return out


# --- Ledgers ------------------------------------------------------------------------------


def test_ledger_formula_and_status():
    uid = uuid.uuid4()
    owes = Ledger(uid, paid_minor=1000, share_minor=4000, settled_paid_minor=1000)
    assert owes.expense_net_minor == -3000
    assert owes.adjusted_minor == -2000  # paying reduces what you owe
    assert owes.status == "owes"
    creditor = Ledger(uid, paid_minor=5000, share_minor=1000, settled_received_minor=1500)
    assert creditor.adjusted_minor == 2500  # receiving reduces what you get back
    assert creditor.status == "gets_back"
    assert Ledger(uid, paid_minor=10, share_minor=10).status == "settled"
    assert Ledger(uid).adjusted_minor == 0


def test_verify_balances_accepts_a_consistent_trip():
    a, b = ids(2)
    verify_balances([Ledger(a, 3000, 1500, 0, 500), Ledger(b, 0, 1500, 500, 0)])


@pytest.mark.parametrize(
    "ledgers, message",
    [
        (lambda a, b: [Ledger(a, 1000, 500), Ledger(b, 0, 400)], "total paid"),
        (lambda a, b: [Ledger(a, 1000, 500, 100, 0), Ledger(b, 0, 500)], "sum to zero"),
        (lambda a, b: [Ledger(a, 1000, 500.0), Ledger(b, 0, 500)], "integers"),
        (lambda a, b: [Ledger(a, 1000, -5), Ledger(b, 0, 1005)], "negative"),
        (lambda a, b: [Ledger(a, 1000, 500), Ledger(a, 0, 500)], "twice"),
        (lambda a, b: [Ledger(a, True, 0), Ledger(b, 0, 1)], "integers"),
    ],
)
def test_verify_balances_rejects_broken_data(ledgers, message):
    a, b = ids(2)
    with pytest.raises(BalanceInvariantError, match=message):
        verify_balances(ledgers(a, b))


# --- Suggestions ------------------------------------------------------------------------------


def test_no_balances_means_no_payments():
    assert suggest_transfers({}) == []
    a, b = ids(2)
    assert suggest_transfers({a: 0, b: 0}) == []


def test_two_people():
    a, b = ids(2)
    assert suggest_transfers({a: 5000, b: -5000}) == [Transfer(b, a, 5000)]


def test_exact_matches_are_paired_first():
    a, b, c, d = ids(4)
    # Greedy alone would send c's 7000 to a (the largest creditor) and need 3
    # payments; matching c with b's exactly-equal 7000 first needs only 2.
    balances = {a: 8000, b: 7000, c: -7000, d: -8000}
    transfers = suggest_transfers(balances)
    assert sorted(transfers, key=lambda t: str(t.payer_id)) == [Transfer(c, b, 7000), Transfer(d, a, 8000)]


def test_greedy_largest_first():
    a, b, c, d = ids(4)
    balances = {a: 10000, b: -6000, c: -3000, d: -1000}
    assert suggest_transfers(balances) == [Transfer(b, a, 6000), Transfer(c, a, 3000), Transfer(d, a, 1000)]


def test_phase6_spec_example_in_paise():
    # The four-member example: A +166.67, B -366.67, C -366.66, D +566.66.
    a, b, c, d = ids(4)
    balances = {a: 16667, b: -36667, c: -36666, d: 56666}
    transfers = suggest_transfers(balances)
    assert all(apply(balances, transfers)[u] == 0 for u in balances)
    assert len(transfers) <= 3
    assert all(isinstance(t.amount_minor, int) and t.amount_minor > 0 for t in transfers)


def test_ties_are_broken_by_user_id_and_order_never_matters():
    people = ids(6)
    balances = {people[0]: 3000, people[1]: 3000, people[2]: -2000, people[3]: -2000, people[4]: -2000, people[5]: 0}
    expected = suggest_transfers(balances)
    for seed in range(20):
        items = list(balances.items())
        random.Random(seed).shuffle(items)
        assert suggest_transfers(dict(items)) == expected
    # Largest creditor tie (3000 / 3000): the lower id is paid first.
    assert expected[0].receiver_id == people[0]


def test_rejects_unbalanced_or_float_input():
    a, b = ids(2)
    with pytest.raises(BalanceInvariantError, match="sum to zero"):
        suggest_transfers({a: 100, b: -99})
    with pytest.raises(BalanceInvariantError, match="integers"):
        suggest_transfers({a: 100.0, b: -100.0})


def test_verify_transfers_catches_bad_plans():
    a, b, c = ids(3)
    balances = {a: 100, b: -100}
    with pytest.raises(BalanceInvariantError, match="positive"):
        verify_transfers(balances, [Transfer(b, a, 0), Transfer(b, a, 100)])
    with pytest.raises(BalanceInvariantError, match="oneself"):
        verify_transfers(balances, [Transfer(a, a, 5)])
    with pytest.raises(BalanceInvariantError, match="settle"):
        verify_transfers(balances, [Transfer(b, a, 50)])
    with pytest.raises(BalanceInvariantError, match="debtors"):
        verify_transfers({a: 100, b: -100, c: 0}, [Transfer(b, c, 100), Transfer(c, a, 100)])


@st.composite
def zero_sum_balances(draw):
    n = draw(st.integers(min_value=0, max_value=12))
    values = draw(st.lists(st.integers(min_value=-10**12, max_value=10**12), min_size=n, max_size=n))
    if values:
        values.append(-sum(values))
    people = [uuid.UUID(int=draw(st.integers(min_value=1, max_value=2**64))) for _ in values]
    balances: dict[uuid.UUID, int] = {}
    for uid, value in zip(people, values):
        balances[uid] = balances.get(uid, 0) + value
    return balances


@settings(max_examples=400, deadline=None)
@given(zero_sum_balances())
def test_property_every_plan_settles_everyone_within_the_bound(balances):
    transfers = suggest_transfers(balances)
    assert all(v == 0 for v in apply(balances, transfers).values())
    debtors = sum(1 for v in balances.values() if v < 0)
    creditors = sum(1 for v in balances.values() if v > 0)
    assert len(transfers) <= max(0, debtors + creditors - 1)
    for t in transfers:
        assert type(t.amount_minor) is int and t.amount_minor > 0
        assert balances[t.payer_id] < 0 < balances[t.receiver_id]  # only debtors pay, only creditors receive
    assert suggest_transfers(dict(reversed(list(balances.items())))) == transfers  # deterministic
