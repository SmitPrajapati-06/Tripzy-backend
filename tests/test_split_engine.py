"""Phase 5: the pure splitting engine. Exact integer results, rounding,
invariants, determinism and validation (no database)."""

import uuid

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.services.splitting import (
    ParticipantInput,
    PayerInput,
    SplitError,
    SplitInput,
    SplitInvariantError,
    calculate,
    input_fingerprint,
)
from app.services.splitting.allocators import largest_remainder
from app.services.splitting.engine import verify

# Fixed ids in a known order: A < B < C < D < E (as strings), so the
# documented tie-break (ascending user id) makes "A gets the extra paisa".
A, B, C, D, E = (uuid.UUID(f"00000000-0000-0000-0000-00000000000{i}") for i in range(1, 6))


def split(amount, split_type="equal", payers=None, participants=None):
    payers = payers or [(A, amount)]
    participants = participants or [(A, None), (B, None), (C, None)]
    return calculate(
        SplitInput(
            amount_minor=amount,
            currency="INR",
            split_type=split_type,
            payers=tuple(PayerInput(uid, amt) for uid, amt in payers),
            participants=tuple(ParticipantInput(uid, value) for uid, value in participants),
        )
    )


def shares(result):
    return {a.user_id: a.share_minor for a in result.allocations if a.is_participant}


def nets(result):
    return {a.user_id: a.net_minor for a in result.allocations}


# --- The five methods ----------------------------------------------------------------------


def test_equal_split_with_remainder():
    result = split(100_000)  # ₹1,000 among A, B, C
    assert shares(result) == {A: 33_334, B: 33_333, C: 33_333}
    assert result.remainder_minor == 1
    assert {a.user_id: a.rounding_adjustment_minor for a in result.allocations} == {A: 1, B: 0, C: 0}


def test_custom_amount_split():
    result = split(200_000, "exact", participants=[(A, 50_000), (B, 70_000), (C, 80_000)])
    assert shares(result) == {A: 50_000, B: 70_000, C: 80_000}
    assert result.remainder_minor == 0


def test_percentage_split():
    result = split(100_000, "percentage", participants=[(A, 5_000), (B, 3_000), (C, 2_000)])
    assert shares(result) == {A: 50_000, B: 30_000, C: 20_000}


def test_percentage_split_with_remainder():
    # ₹100 at 33.33 % / 33.33 % / 33.34 %: the larger percentage gets the larger part.
    result = split(10_000, "percentage", participants=[(A, 3_333), (B, 3_333), (C, 3_334)])
    assert shares(result) == {A: 3_333, B: 3_333, C: 3_334}
    # Equal percentages that can't divide evenly: ₹1 at 33.33 % x 3 is not 100 %, so
    # use ₹100 at 50/25/25 of an odd amount instead.
    odd = split(10_001, "percentage", participants=[(A, 5_000), (B, 2_500), (C, 2_500)])
    assert shares(odd) == {A: 5_001, B: 2_500, C: 2_500}  # 5000.5 / 2500.25 / 2500.25
    assert sum(shares(odd).values()) == 10_001


def test_share_based_split():
    result = split(120_000, "shares", participants=[(A, 1), (B, 2), (C, 3)])
    assert shares(result) == {A: 20_000, B: 40_000, C: 60_000}
    equal_weights = split(100_000, "shares", participants=[(A, 1), (B, 1), (C, 1)])
    assert shares(equal_weights) == shares(split(100_000))  # same rule as an equal split


def test_selective_split_gives_non_selected_members_nothing():
    result = split(90_000, payers=[(D, 90_000)], participants=[(A, None), (B, None), (C, None)])
    assert shares(result) == {A: 30_000, B: 30_000, C: 30_000}
    payer = result.by_user()[D]
    assert not payer.is_participant and payer.share_minor == 0 and payer.net_minor == 90_000
    assert E not in result.by_user()


@pytest.mark.parametrize(
    "split_type,participants",
    [
        ("equal", [(A, None), (C, None)]),
        ("exact", [(A, 30_000), (C, 60_000)]),
        ("percentage", [(A, 2_500), (C, 7_500)]),
        ("shares", [(A, 1), (C, 3)]),
    ],
)
def test_every_method_works_with_any_selection(split_type, participants):
    result = split(90_000 if split_type == "exact" else 80_000, split_type, participants=participants)
    assert set(shares(result)) == {A, C}
    assert sum(shares(result).values()) == result.amount_minor


# --- Multiple payers and net positions -------------------------------------------------------


def test_multiple_payers_net_positions():
    result = split(300_000, payers=[(A, 200_000), (B, 100_000)])
    assert shares(result) == {A: 100_000, B: 100_000, C: 100_000}
    assert nets(result) == {A: 100_000, B: 0, C: -100_000}
    assert sum(nets(result).values()) == 0


@pytest.mark.parametrize(
    "split_type,participants",
    [
        ("equal", [(B, None), (C, None)]),
        ("exact", [(B, 100_001), (C, 199_999)]),
        ("percentage", [(B, 3_333), (C, 6_667)]),
        ("shares", [(B, 2), (C, 7)]),
    ],
)
def test_payers_need_not_participate_and_vice_versa(split_type, participants):
    result = split(300_000, split_type, payers=[(A, 250_000), (D, 50_000)], participants=participants)
    by_user = result.by_user()
    assert by_user[A].share_minor == 0 and by_user[A].net_minor == 250_000
    assert by_user[D].share_minor == 0 and by_user[D].net_minor == 50_000
    assert by_user[B].paid_minor == 0 and by_user[B].net_minor == -by_user[B].share_minor
    assert sum(nets(result).values()) == 0


def test_payer_who_also_participates_has_combined_row():
    result = split(1_000, payers=[(A, 999), (B, 1)], participants=[(A, None), (B, None)])
    assert len(result.allocations) == 2
    assert nets(result) == {A: 499, B: -499}


# --- Rounding -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "amount,people,expected",
    [
        (1, 3, [1, 0, 0]),
        (2, 3, [1, 1, 0]),
        (100, 3, [34, 33, 33]),
        (10_000, 6, [1_667, 1_667, 1_667, 1_667, 1_666, 1_666]),
        (1, 1, [1]),
        (7, 2, [4, 3]),
    ],
)
def test_equal_rounding_cases(amount, people, expected):
    ids = [A, B, C, D, E, uuid.UUID(int=99)][:people]
    result = split(amount, participants=[(uid, None) for uid in ids])
    assert [shares(result)[uid] for uid in sorted(ids, key=str)] == expected
    assert sum(shares(result).values()) == amount


def test_unequal_weights_with_fractional_paise():
    # ₹1.00 by 1:1:1:4 -> 14.28.. x3 and 57.14..: the leftover paisa goes to the largest fraction.
    result = split(100, "shares", participants=[(A, 1), (B, 1), (C, 1), (D, 4)])
    assert shares(result) == {A: 15, B: 14, C: 14, D: 57}
    assert sum(shares(result).values()) == 100


def test_largest_fraction_wins_before_tie_break():
    # 10 split 1:2 -> 3.33 and 6.67; B's fraction (.67) beats A's (.33) despite A sorting first.
    assert largest_remainder(10, [(A, 1), (B, 2)]) == {A: (3, 0), B: (7, 1)}


def test_zero_weight_participants_get_nothing():
    result = split(100, "shares", participants=[(A, 0), (B, 1), (C, 2)])
    assert shares(result) == {A: 0, B: 33, C: 67}
    zero_percent = split(10_000, "percentage", participants=[(A, 0), (B, 10_000)])
    assert shares(zero_percent) == {A: 0, B: 10_000}
    zero_custom = split(10_000, "exact", participants=[(A, 0), (B, 10_000)])
    assert shares(zero_custom) == {A: 0, B: 10_000}


def test_tiny_and_huge_amounts():
    assert shares(split(1, participants=[(A, None), (B, None)])) == {A: 1, B: 0}
    huge = 100_000_000_000_000  # far beyond any float's exact integer range
    result = split(huge + 1, participants=[(A, None), (B, None), (C, None)])
    assert sum(shares(result).values()) == huge + 1
    assert shares(result)[A] == (huge + 1) // 3 + 1


def test_large_group():
    ids = [uuid.UUID(int=i) for i in range(1, 101)]
    result = split(1_000_001, participants=[(uid, None) for uid in ids])
    values = list(shares(result).values())
    assert sum(values) == 1_000_001 and max(values) - min(values) == 1
    assert result.remainder_minor == 1


# --- Determinism ---------------------------------------------------------------------------------


def test_input_order_does_not_change_the_result():
    forward = split(100, participants=[(A, None), (B, None), (C, None)], payers=[(A, 60), (B, 40)])
    backward = split(100, participants=[(C, None), (B, None), (A, None)], payers=[(B, 40), (A, 60)])
    assert forward.allocations == backward.allocations
    assert forward.fingerprint == backward.fingerprint


def test_fingerprint_changes_with_any_money_input():
    base = split(100)
    assert split(101, payers=[(A, 101)]).fingerprint != base.fingerprint
    assert split(100, "shares", participants=[(A, 1), (B, 1), (C, 1)]).fingerprint != base.fingerprint
    assert split(100, payers=[(B, 100)]).fingerprint != base.fingerprint


# --- Validation ----------------------------------------------------------------------------------


def code(**kwargs):
    with pytest.raises(SplitError) as info:
        split(**kwargs)
    return info.value.code, info.value.field, info.value.message


def test_payer_total_must_match():
    assert code(amount=1_000, payers=[(A, 600), (B, 300)])[:2] == ("payer_total_mismatch", "payers")
    assert "₹1.00 still to assign" in code(amount=1_000, payers=[(A, 600), (B, 300)])[2]
    assert "too much" in code(amount=1_000, payers=[(A, 600), (B, 500)])[2]


def test_duplicates_rejected():
    assert code(amount=100, payers=[(A, 50), (A, 50)])[0] == "duplicate_payer"
    assert code(amount=100, participants=[(A, None), (A, None)])[0] == "duplicate_participant"


def test_custom_amounts_must_add_up_and_say_by_how_much():
    _, field, message = code(amount=200_000, split_type="exact", participants=[(A, 50_000), (B, 70_000), (C, 60_000)])
    assert field == "participants" and "₹200.00 remaining to allocate" in message
    message = code(amount=200_000, split_type="exact", participants=[(A, 150_000), (B, 70_000)])[2]
    assert "₹200.00 more than the expense total" in message
    assert code(amount=100, split_type="exact", participants=[(A, 100), (B, None)])[0] == "invalid_split"
    assert code(amount=100, split_type="exact", participants=[(A, -1), (B, 101)])[0] == "invalid_split"


def test_percentages_must_total_exactly_100():
    message = code(amount=100_000, split_type="percentage", participants=[(A, 5_000), (B, 4_000)])[2]
    assert "Your percentages must total 100%" in message and "90%" in message
    assert code(amount=100, split_type="percentage", participants=[(A, 10_001), (B, 0)])[0] == "invalid_split"


def test_shares_need_a_positive_total():
    message = code(amount=100, split_type="shares", participants=[(A, 0), (B, 0)])[2]
    assert "Enter valid share values" in message
    assert code(amount=100, split_type="shares", participants=[(A, 1_000_001)])[0] == "invalid_split"


def test_equal_split_rejects_values_and_empty_participants():
    assert code(amount=100, participants=[(A, 5)])[0] == "invalid_split"
    with pytest.raises(SplitError):
        calculate(SplitInput(100, "INR", "equal", (PayerInput(A, 100),), ()))


def test_non_integer_money_is_rejected():
    with pytest.raises(SplitError):
        calculate(SplitInput(100.0, "INR", "equal", (PayerInput(A, 100),), (ParticipantInput(A),)))  # type: ignore[arg-type]
    with pytest.raises(SplitError):
        split(100, "shares", participants=[(A, 1.5), (B, 1)])  # type: ignore[list-item]


def test_verify_refuses_a_wrong_result():
    good = split(100)
    broken = type(good)(**{**{f: getattr(good, f) for f in good.__dataclass_fields__}, "amount_minor": 101})
    with pytest.raises(SplitInvariantError):
        verify(broken)


# --- Property-based tests --------------------------------------------------------------------------

people_ids = st.lists(st.uuids(), min_size=1, max_size=25, unique=True)


@st.composite
def split_inputs(draw):
    amount = draw(st.integers(min_value=1, max_value=10**15))
    split_type = draw(st.sampled_from(["equal", "exact", "percentage", "shares"]))
    participants = draw(people_ids)
    if split_type == "equal":
        values = [None] * len(participants)
    elif split_type == "shares":
        values = draw(st.lists(st.integers(0, 1_000_000), min_size=len(participants), max_size=len(participants)))
        if sum(values) == 0:
            values[0] = 1
    else:
        total = amount if split_type == "exact" else 10_000
        cuts = sorted(draw(st.lists(st.integers(0, total), min_size=len(participants) - 1, max_size=len(participants) - 1)))
        bounds = [0, *cuts, total]
        values = [bounds[i + 1] - bounds[i] for i in range(len(participants))]
    payer_pool = draw(st.lists(st.uuids(), min_size=0, max_size=5, unique=True))
    payer_ids = list(dict.fromkeys(draw(st.lists(st.sampled_from(participants), max_size=3)) + payer_pool)) or [participants[0]]
    payer_ids = payer_ids[: min(len(payer_ids), amount)]
    cuts = sorted(draw(st.sets(st.integers(1, amount - 1), min_size=len(payer_ids) - 1, max_size=len(payer_ids) - 1))) if amount > 1 else []
    payer_ids = payer_ids[: len(cuts) + 1]
    bounds = [0, *cuts, amount]
    paid = [bounds[i + 1] - bounds[i] for i in range(len(payer_ids))]
    return SplitInput(
        amount_minor=amount,
        currency="INR",
        split_type=split_type,
        payers=tuple(PayerInput(uid, amt) for uid, amt in zip(payer_ids, paid, strict=True)),
        participants=tuple(ParticipantInput(uid, v) for uid, v in zip(participants, values, strict=True)),
    )


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(split_inputs(), st.randoms(use_true_random=False))
def test_properties_hold_for_every_valid_input(data, rnd):
    result = calculate(data)
    allocations = result.allocations
    # 1. no negative allocation; 2. nobody twice
    assert all(a.share_minor >= 0 and a.paid_minor >= 0 for a in allocations)
    assert len({a.user_id for a in allocations}) == len(allocations)
    # 3. shares total the amount; 4. nets total zero
    assert sum(a.share_minor for a in allocations) == data.amount_minor
    assert sum(a.net_minor for a in allocations) == 0
    # 5. same input (in any order) -> same output
    shuffled_participants = list(data.participants)
    shuffled_payers = list(data.payers)
    rnd.shuffle(shuffled_participants)
    rnd.shuffle(shuffled_payers)
    again = calculate(
        SplitInput(data.amount_minor, data.currency, data.split_type, tuple(shuffled_payers), tuple(shuffled_participants))
    )
    assert again.allocations == allocations and again.fingerprint == input_fingerprint(data)
    # 6. no precision lost: every proportional share is within one minor unit of exact
    if data.split_type != "exact":
        weights = {p.user_id: (1 if p.value is None else p.value) for p in data.participants}
        total = sum(weights.values())
        for a in allocations:
            if a.is_participant:
                exact_times_total = data.amount_minor * weights[a.user_id]
                assert a.share_minor * total - exact_times_total < total  # share < exact + 1
                assert exact_times_total - a.share_minor * total < total  # share > exact - 1
                assert a.rounding_adjustment_minor in (0, 1)
    else:
        assert {a.user_id: a.share_minor for a in allocations if a.is_participant} == {
            p.user_id: p.value for p in data.participants
        }
