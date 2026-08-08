"""Behavioural tests for the feasibility engine."""

from __future__ import annotations

from datetime import date

import pytest

from feasibility.engine import (
    cadence_dates,
    evaluate_offer,
    payment_floors,
    solve,
)
from feasibility.models import (
    Client,
    LedgerEntry,
    load_case,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
    round_half_up,
)
from feasibility.validate import validate_schedule
from tests.builders import build_client, build_offer, build_rules

ALL_CASES = [
    "case1_feasible_even",
    "case2_infeasible_minima",
    "case3_balloon",
    "case4_tiers",
]


def payments_of(result):
    return [r.creditor_payment_cents for r in result.schedule if r.creditor_payment_cents]


# ---------------------------------------------------------------------------
# Provided cases
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", ALL_CASES)
def test_every_feasible_case_passes_independent_validation(case):
    client, offer, rules = load_case(f"cases/{case}")
    result = evaluate_offer(client, offer, rules)
    if result.feasible:
        validate_schedule(client, offer, rules, result)
    else:
        assert result.schedule is None
        assert result.additional_funds is not None


def test_case1_even_split_is_as_equal_as_possible():
    client, offer, rules = load_case("cases/case1_feasible_even")
    result = evaluate_offer(client, offer, rules)
    payments = payments_of(result)
    assert payments == [8333, 8333, 8333, 8333, 8334, 8334]
    assert sum(payments) == 50000
    assert result.schedule[0].program_fee_cents > 0


def test_case4_uses_two_levels_and_respects_the_tier():
    client, offer, rules = load_case("cases/case4_tiers")
    result = evaluate_offer(client, offer, rules)
    payments = payments_of(result)
    assert len(set(payments)) <= rules.max_segments
    assert all(p >= 5000 for p in payments[6:])
    assert sum(payments) == offer_total_cents(offer)


def test_case3_balloon_defers_everything_to_the_final_payment():
    client, offer, rules = load_case("cases/case3_balloon")
    result = evaluate_offer(client, offer, rules)
    payments = payments_of(result)
    assert result.pay_shape_used == "balloon"
    assert payments[:-1] == [2500] * (len(payments) - 1)
    assert payments[-1] > payments[-2]


# ---------------------------------------------------------------------------
# Money and date conventions
# ---------------------------------------------------------------------------

def test_round_half_up_never_rounds_to_even():
    assert round_half_up(0.5) == 1
    assert round_half_up(1.5) == 2
    assert round_half_up(2.5) == 3
    assert round_half_up(-0.5) == -1


def test_offer_total_uses_round_half_up():
    offer = build_offer(creditor_balance_cents=12345, settlement_pct=0.5)
    assert offer_total_cents(offer) == 6173


def test_program_fee_uses_round_half_up():
    offer = build_offer(creditor_balance_cents=100, original_balance_cents=12345)
    rules = build_rules(program_fee_pct=0.5)
    assert program_fee_cents(offer, rules) == 6173


def test_cadence_defaults_to_end_of_first_draft_month():
    client = build_client(first_draft=date(2026, 1, 15), months=4)
    offer = build_offer(first_payment_date=None)
    assert cadence_dates(client, offer)[0] == date(2026, 1, 31)


def test_end_of_month_cadence_walks_month_ends():
    client = build_client(first_draft=date(2026, 1, 1), months=4)
    offer = build_offer(first_payment_date=date(2026, 1, 31))
    assert cadence_dates(client, offer) == [
        date(2026, 1, 31),
        date(2026, 2, 28),
        date(2026, 3, 31),
    ]


def test_mid_month_cadence_clamps_to_month_length():
    assert monthly_payment_dates(date(2026, 1, 30), 3) == [
        date(2026, 1, 30),
        date(2026, 2, 28),
        date(2026, 3, 30),
    ]


def test_cadence_never_crosses_the_horizon():
    client = build_client(first_draft=date(2026, 1, 1), months=3)
    offer = build_offer(first_payment_date=date(2026, 1, 31))
    dates = cadence_dates(client, offer)
    assert dates and all(d <= client.last_draft_date for d in dates)
    assert date(2026, 3, 31) not in dates


def test_first_payment_date_past_the_horizon_is_infeasible():
    client = build_client(months=3)
    offer = build_offer(first_payment_date=date(2027, 1, 31))
    rules = build_rules()
    assert solve(client, offer, rules) is None


# ---------------------------------------------------------------------------
# Floors: base minimum, token pays, tiers
# ---------------------------------------------------------------------------

def test_token_pays_force_payments_above_the_base_minimum():
    rules = build_rules(min_payment_cents=2500, max_token_pays=2)
    assert payment_floors(rules, 4) == [2500, 2500, 2501, 2501]


def test_zero_token_pays_forbid_sitting_at_the_minimum():
    rules = build_rules(min_payment_cents=2500, max_token_pays=0)
    assert payment_floors(rules, 3) == [2501, 2501, 2501]


def test_tiers_step_the_floor_up_and_never_down():
    rules = build_rules(min_payment_tiers=[(4, 9000), (2, 5000)])
    assert payment_floors(rules, 5) == [2500, 5000, 5000, 9000, 9000]


def test_schedule_honours_the_token_pay_cap():
    client = build_client(draft_amount_cents=20000, months=8)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=2500,
        max_token_pays=3,
        max_segments=2,
        is_ballooning_allowed=True,
    )
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    payments = payments_of(result)
    assert sum(1 for p in payments if p == 2500) <= 3


def test_balloon_respects_tier_floors_on_the_early_payments():
    client = build_client(draft_amount_cents=30000, months=8)
    offer = build_offer(creditor_balance_cents=100000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=2500,
        min_payment_tiers=[(3, 4000)],
        is_ballooning_allowed=True,
    )
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    payments = payments_of(result)
    assert result.pay_shape_used == "balloon"
    assert payments[:2] == [2500, 2500]
    assert all(p >= 4000 for p in payments[2:])
    assert payments[2:-1] == [4000] * (len(payments) - 3)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------

def test_even_pays_reports_the_even_shape_and_equal_payments():
    client = build_client(draft_amount_cents=20000, months=8)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(even_pays=True, max_segments=1)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert result.pay_shape_used == "even"
    assert len(set(payments_of(result))) <= 2


def test_even_pays_puts_the_remainder_on_the_latest_payments():
    client = build_client(draft_amount_cents=50000, months=6)
    offer = build_offer(creditor_balance_cents=20002, settlement_pct=1.0)
    rules = build_rules(even_pays=True, max_payments=4, max_terms=4)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    payments = payments_of(result)
    assert payments == sorted(payments)
    assert sum(payments) == 20002


def test_staircase_never_ends_in_a_single_absorbing_payment():
    client = build_client(draft_amount_cents=50000, months=8)
    offer = build_offer(creditor_balance_cents=90000, settlement_pct=0.5)
    rules = build_rules(max_segments=2, is_ballooning_allowed=False)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    payments = payments_of(result)
    assert result.pay_shape_used == "staircase"
    assert payments[-1] == payments[-2]


def test_max_segments_of_one_forces_a_single_level():
    client = build_client(draft_amount_cents=50000, months=8)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(max_segments=1)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert len(set(payments_of(result))) == 1


def test_ballooning_flag_changes_the_shape_for_identical_inputs():
    client = build_client(draft_amount_cents=50000, months=8)
    offer = build_offer(creditor_balance_cents=90000, settlement_pct=0.5)
    flat = build_rules(max_segments=2, is_ballooning_allowed=False)
    ballooning = build_rules(max_segments=2, is_ballooning_allowed=True)
    assert evaluate_offer(client, offer, flat).pay_shape_used == "staircase"
    assert evaluate_offer(client, offer, ballooning).pay_shape_used == "balloon"


def test_payments_are_non_decreasing_and_sum_exactly():
    client = build_client(draft_amount_cents=17000, months=9)
    offer = build_offer(creditor_balance_cents=99999, settlement_pct=0.5)
    rules = build_rules(max_segments=3, bank_fee_cents=125, program_fee_pct=0.1)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    payments = payments_of(result)
    assert payments == sorted(payments)
    assert sum(payments) == offer_total_cents(offer) == 50000


# ---------------------------------------------------------------------------
# Simulation: ordering, exact zero, committed debits
# ---------------------------------------------------------------------------

def test_credits_land_before_debits_on_the_same_date():
    client = build_client(
        draft_amount_cents=10000, draft_day=15, first_draft=date(2026, 1, 15), months=3
    )
    offer = build_offer(
        creditor_balance_cents=60000,
        settlement_pct=0.5,
        first_payment_date=date(2026, 1, 15),
    )
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert payments_of(result) == [10000, 10000, 10000]
    assert all(row.balance_cents == 0 for row in result.schedule)


def test_balance_may_touch_exactly_zero():
    client = build_client(draft_amount_cents=10000, months=4)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert min(row.balance_cents for row in result.schedule) == 0


def test_one_cent_short_of_zero_is_infeasible():
    client = build_client(draft_amount_cents=9999, months=4)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    assert evaluate_offer(client, offer, rules).feasible is False


def test_committed_debits_are_respected():
    client = build_client(
        draft_amount_cents=10000,
        months=4,
        extra_debits=((date(2026, 1, 20), 10000),),
    )
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    assert evaluate_offer(client, offer, rules).feasible is False


def test_entries_on_or_before_as_of_date_are_already_in_the_balance():
    ledger = [
        LedgerEntry(date(2025, 12, 1), 40000, "credit"),
        LedgerEntry(date(2026, 1, 1), 10000, "credit"),
    ]
    client = Client(
        draft_amount_cents=10000,
        draft_day=1,
        first_draft_date=date(2025, 12, 1),
        last_draft_date=date(2026, 1, 1),
        as_of_date=date(2025, 12, 31),
        current_balance_cents=40000,
        ledger=ledger,
    )
    offer = build_offer(
        creditor_balance_cents=60000,
        settlement_pct=0.5,
        first_payment_date=date(2025, 12, 31),
    )
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=1, max_terms=1)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert payments_of(result) == [30000]
    assert result.schedule[0].balance_cents == 10000


# ---------------------------------------------------------------------------
# Program fee placement
# ---------------------------------------------------------------------------

def test_no_program_fee_before_the_first_creditor_payment():
    client = build_client(draft_amount_cents=40000, months=8)
    offer = build_offer(
        creditor_balance_cents=60000,
        settlement_pct=0.5,
        first_payment_date=date(2026, 4, 30),
    )
    rules = build_rules(program_fee_pct=0.25, max_segments=2)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    assert result.schedule[0].date == date(2026, 4, 30)
    assert result.schedule[0].program_fee_cents > 0


def test_fee_is_collected_as_early_as_the_cash_allows():
    client = build_client(draft_amount_cents=40000, months=6)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=2500, max_segments=2, program_fee_pct=0.5)
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    first = result.schedule[0]
    assert first.program_fee_cents == program_fee_cents(offer, rules)
    assert first.creditor_payment_cents == rules.min_payment_cents
    assert all(row.program_fee_cents == 0 for row in result.schedule[1:])


def test_fee_only_dates_carry_no_bank_fee():
    client = build_client(draft_amount_cents=15000, months=8)
    offer = build_offer(creditor_balance_cents=40000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=10000,
        max_payments=2,
        max_terms=2,
        max_segments=1,
        bank_fee_cents=500,
        program_fee_pct=0.5,
    )
    result = evaluate_offer(client, offer, rules)
    validate_schedule(client, offer, rules, result)
    fee_only = [r for r in result.schedule if r.creditor_payment_cents == 0]
    assert fee_only
    assert all(r.bank_fee_cents == 0 and r.program_fee_cents > 0 for r in fee_only)


def test_fee_that_cannot_be_collected_by_the_horizon_is_infeasible():
    client = build_client(draft_amount_cents=10000, months=3)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=10000,
        max_segments=1,
        max_payments=3,
        max_terms=3,
        program_fee_pct=0.5,
    )
    assert evaluate_offer(client, offer, rules).feasible is False


# ---------------------------------------------------------------------------
# Part 2: minimum additional funds
# ---------------------------------------------------------------------------

def assert_is_minimal_lump(client, offer, rules, amount, when):
    assert solve(client, offer, rules, ((when, amount),)) is not None
    assert solve(client, offer, rules, ((when, amount - 1),)) is None


def assert_is_minimal_increment(client, offer, rules, amount):
    drafts = [
        e.date for e in client.ledger if e.type == "credit" and e.date > client.as_of_date
    ]
    assert solve(client, offer, rules, tuple((d, amount) for d in drafts)) is not None
    assert solve(client, offer, rules, tuple((d, amount - 1) for d in drafts)) is None


def test_case2_minima_are_exactly_minimal():
    client, offer, rules = load_case("cases/case2_infeasible_minima")
    result = evaluate_offer(client, offer, rules)
    funds = result.additional_funds
    assert funds.lump_sum.amount_cents == 10000
    assert funds.lump_sum.date == date(2026, 1, 1)
    assert funds.monthly_increment.amount_cents == 2500
    assert funds.monthly_increment.num_drafts == 5
    assert_is_minimal_lump(client, offer, rules, 10000, date(2026, 1, 1))
    assert_is_minimal_increment(client, offer, rules, 2500)


def test_lump_sum_is_placed_on_the_first_modifiable_date():
    client = build_client(draft_amount_cents=9999, months=4)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    funds = evaluate_offer(client, offer, rules).additional_funds
    assert funds.lump_sum.date == date(2026, 1, 1)
    assert funds.lump_sum.amount_cents == 3
    assert_is_minimal_lump(client, offer, rules, 3, date(2026, 1, 1))


def test_monthly_increment_counts_only_future_drafts():
    client = build_client(draft_amount_cents=9999, months=4)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3)
    funds = evaluate_offer(client, offer, rules).additional_funds
    assert funds.monthly_increment.num_drafts == 4
    assert funds.monthly_increment.amount_cents == 1
    assert_is_minimal_increment(client, offer, rules, 1)


def test_late_arriving_increment_can_need_more_than_the_lump():
    client = build_client(draft_amount_cents=10000, months=4)
    offer = build_offer(creditor_balance_cents=60000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=15000, max_segments=1, max_payments=2, max_terms=2
    )
    funds = evaluate_offer(client, offer, rules).additional_funds
    lump = funds.lump_sum
    increment = funds.monthly_increment
    assert_is_minimal_lump(client, offer, rules, lump.amount_cents, lump.date)
    assert_is_minimal_increment(client, offer, rules, increment.amount_cents)
    assert increment.amount_cents * increment.num_drafts > lump.amount_cents


def test_guardrails_reject_oversized_funding():
    client = build_client(draft_amount_cents=1000, months=4)
    offer = build_offer(creditor_balance_cents=90000, settlement_pct=0.5)
    rules = build_rules(
        min_payment_cents=10000, max_segments=1, max_payments=3, max_terms=3
    )
    funds = evaluate_offer(client, offer, rules).additional_funds
    assert funds.lump_sum.amount_cents == 42000
    assert funds.lump_sum.amount_cents > round_half_up(0.65 * offer_total_cents(offer))
    assert funds.lump_sum.within_guardrail is False
    assert funds.lump_sum.reason
    assert funds.monthly_increment.amount_cents == 14000
    assert funds.monthly_increment.amount_cents > max(
        10000, round_half_up(0.40 * client.draft_amount_cents)
    )
    assert funds.monthly_increment.within_guardrail is False
    assert funds.monthly_increment.reason
    assert_is_minimal_lump(client, offer, rules, 42000, date(2026, 1, 1))
    assert_is_minimal_increment(client, offer, rules, 14000)


def test_structurally_impossible_offer_reports_no_funding_amount():
    client = build_client(draft_amount_cents=100000, months=6)
    offer = build_offer(creditor_balance_cents=2000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=5000, max_payments=1, max_terms=1)
    result = evaluate_offer(client, offer, rules)
    assert result.feasible is False
    assert result.additional_funds.lump_sum.amount_cents is None
    assert result.additional_funds.lump_sum.within_guardrail is False
    assert result.additional_funds.monthly_increment.amount_cents is None


def test_result_serializes_when_funding_is_unattainable():
    client = build_client(draft_amount_cents=100000, months=6)
    offer = build_offer(creditor_balance_cents=2000, settlement_pct=0.5)
    rules = build_rules(min_payment_cents=5000, max_payments=1, max_terms=1)
    payload = evaluate_offer(client, offer, rules).to_dict()
    assert payload["feasible"] is False
    assert payload["schedule"] is None
    assert payload["additional_funds"]["lump_sum"]["amount_cents"] is None
