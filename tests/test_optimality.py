"""Brute-force cross-checks and randomised fuzzing.

``test_matches_brute_force_*`` enumerates every legal schedule on small instances
with an implementation that shares no code with the solver, and asserts the
solver's fee-collection profile is the lexicographic maximum. The fuzz tests
assert the invariants that must hold for any input.
"""

from __future__ import annotations

import random
from datetime import date, timedelta
from itertools import combinations_with_replacement

import pytest

from feasibility.engine import cadence_dates, evaluate_offer, solve
from feasibility.models import (
    CreditorRules,
    offer_total_cents,
    program_fee_cents,
)
from feasibility.validate import validate_schedule
from tests.builders import build_client, build_offer, build_rules

UNIT = 1000


def _legal_payment_vectors(target: int, limit: int, rules: CreditorRules):
    for count in range(1, limit + 1):
        for combo in combinations_with_replacement(
            range(0, target // UNIT + 1), count
        ):
            payments = [value * UNIT for value in combo]
            if sum(payments) != target:
                continue
            if _payments_are_legal(payments, target, rules):
                yield payments


def _payments_are_legal(payments: list[int], target: int, rules: CreditorRules) -> bool:
    count = len(payments)
    tokens = 0
    for position, amount in enumerate(payments, start=1):
        floor = rules.min_payment_cents
        for from_position, tier in rules.min_payment_tiers:
            if position >= from_position:
                floor = max(floor, tier)
        if amount < floor:
            return False
        if amount == rules.min_payment_cents:
            tokens += 1
    if tokens > rules.max_token_pays:
        return False
    if rules.even_pays:
        base, remainder = divmod(target, count)
        return payments == [base] * (count - remainder) + [base + 1] * remainder
    balloon = count >= 2 and payments[-1] > payments[-2]
    if balloon:
        return rules.is_ballooning_allowed
    if rules.is_ballooning_allowed:
        return True
    return len(set(payments)) <= rules.max_segments


def _fee_splits(total: int, slots: int):
    if slots == 0:
        return
    units = total // UNIT
    if slots == 1:
        yield [units * UNIT]
        return
    for head in range(units + 1):
        for tail in _fee_splits((units - head) * UNIT, slots - 1):
            yield [head * UNIT] + tail


def _simulate_ok(client, cadence, payments, fees, rules):
    credits: dict[date, int] = {}
    debits: dict[date, int] = {}
    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        bucket = credits if entry.type == "credit" else debits
        bucket[entry.date] = bucket.get(entry.date, 0) + entry.amount_cents
    for index, day in enumerate(cadence):
        outflow = fees[index]
        if index < len(payments):
            outflow += payments[index] + rules.bank_fee_cents
        debits[day] = debits.get(day, 0) + outflow
    balance = client.current_balance_cents
    for when in sorted(set(credits) | set(debits)):
        balance += credits.get(when, 0)
        balance -= debits.get(when, 0)
        if balance < 0:
            return False
    return True


def _brute_force_best_fee_profile(client, offer, rules):
    cadence = cadence_dates(client, offer)
    if not cadence:
        return None
    target = offer_total_cents(offer)
    fee_total = program_fee_cents(offer, rules)
    assert target % UNIT == 0 and fee_total % UNIT == 0
    limit = min(rules.max_payments, rules.max_terms, len(cadence))
    best = None
    for payments in _legal_payment_vectors(target, limit, rules):
        for fees in _fee_splits(fee_total, len(cadence)):
            if not _simulate_ok(client, cadence, payments, fees, rules):
                continue
            profile = []
            running = 0
            for amount in fees:
                running += amount
                profile.append(running)
            profile = tuple(profile)
            if best is None or profile > best:
                best = profile
    return best


def _engine_fee_profile(result):
    profile = []
    running = 0
    for row in result.schedule:
        running += row.program_fee_cents
        profile.append(running)
    return tuple(profile)


BRUTE_FORCE_SETUPS = [
    dict(draft=20000, months=4, balance=30000, pct=1.0, fee_pct=0.2, bank=0,
         segments=2, even=False, balloon=False, min_pay=5000, tokens=9, tiers=[]),
    dict(draft=20000, months=4, balance=30000, pct=1.0, fee_pct=0.2, bank=1000,
         segments=2, even=False, balloon=True, min_pay=5000, tokens=9, tiers=[]),
    dict(draft=20000, months=4, balance=36000, pct=1.0, fee_pct=0.25, bank=0,
         segments=1, even=True, balloon=False, min_pay=5000, tokens=9, tiers=[]),
    dict(draft=15000, months=4, balance=30000, pct=1.0, fee_pct=0.2, bank=0,
         segments=3, even=False, balloon=False, min_pay=5000, tokens=1, tiers=[]),
    dict(draft=25000, months=4, balance=40000, pct=1.0, fee_pct=0.25, bank=0,
         segments=2, even=False, balloon=False, min_pay=5000, tokens=9,
         tiers=[(3, 10000)]),
]


@pytest.mark.parametrize("setup", BRUTE_FORCE_SETUPS)
def test_matches_brute_force_optimum(setup):
    client = build_client(draft_amount_cents=setup["draft"], months=setup["months"])
    offer = build_offer(
        creditor_balance_cents=setup["balance"], settlement_pct=setup["pct"]
    )
    rules = build_rules(
        min_payment_cents=setup["min_pay"],
        max_token_pays=setup["tokens"],
        min_payment_tiers=setup["tiers"],
        even_pays=setup["even"],
        is_ballooning_allowed=setup["balloon"],
        max_segments=setup["segments"],
        bank_fee_cents=setup["bank"],
        program_fee_pct=setup["fee_pct"],
    )
    expected = _brute_force_best_fee_profile(client, offer, rules)
    result = evaluate_offer(client, offer, rules)

    if expected is None:
        assert result.feasible is False
        return
    assert result.feasible is True
    validate_schedule(client, offer, rules, result)
    profile = _engine_fee_profile(result)
    padded = profile + (profile[-1],) * (len(expected) - len(profile))
    assert padded == expected


# ---------------------------------------------------------------------------
# Fuzzing
# ---------------------------------------------------------------------------

def _random_inputs(rng: random.Random):
    months = rng.randint(2, 9)
    draft = rng.choice([5000, 10000, 20000, 33333])
    debits = tuple(
        (date(2026, rng.randint(1, months), rng.randint(1, 28)), rng.randint(0, 20000))
        for _ in range(rng.randint(0, 2))
    )
    client = build_client(
        draft_amount_cents=draft,
        months=months,
        current_balance_cents=rng.choice([0, 0, 15000]),
        extra_debits=debits,
    )
    offer = build_offer(
        creditor_balance_cents=rng.randint(10000, 200000),
        original_balance_cents=rng.randint(10000, 200000),
        settlement_pct=rng.choice([0.25, 0.4, 0.5, 0.55]),
        first_payment_date=rng.choice(
            [None, date(2026, 1, 31), date(2026, 1, 15), date(2026, 2, 28)]
        ),
    )
    terms = rng.randint(1, 12)
    rules = build_rules(
        max_terms=terms,
        max_payments=terms,
        min_payment_cents=rng.choice([0, 1000, 2500, 5000]),
        max_token_pays=rng.randint(0, 6),
        min_payment_tiers=rng.choice([[], [(3, 5000)], [(2, 4000), (5, 9000)]]),
        even_pays=rng.random() < 0.25,
        is_ballooning_allowed=rng.random() < 0.35,
        max_segments=rng.randint(1, 4),
        bank_fee_cents=rng.choice([0, 250, 500]),
        program_fee_pct=rng.choice([0.0, 0.1, 0.2, 0.3]),
    )
    return client, offer, rules


def test_fuzz_feasible_results_always_validate():
    rng = random.Random(20260809)
    feasible = 0
    for _ in range(400):
        client, offer, rules = _random_inputs(rng)
        result = evaluate_offer(client, offer, rules)
        if result.feasible:
            feasible += 1
            validate_schedule(client, offer, rules, result)
        else:
            assert result.schedule is None
            assert result.additional_funds is not None
        result.to_dict()
    assert feasible > 50


def test_fuzz_reported_minima_are_exactly_minimal():
    rng = random.Random(4242)
    checked = 0
    for _ in range(150):
        client, offer, rules = _random_inputs(rng)
        result = evaluate_offer(client, offer, rules)
        if result.feasible:
            continue
        funds = result.additional_funds
        lump = funds.lump_sum
        if lump.amount_cents is not None:
            assert solve(client, offer, rules, ((lump.date, lump.amount_cents),))
            assert (
                solve(client, offer, rules, ((lump.date, lump.amount_cents - 1),))
                is None
            )
            checked += 1
        increment = funds.monthly_increment
        if increment.amount_cents is not None:
            drafts = tuple(
                e.date
                for e in client.ledger
                if e.type == "credit" and e.date > client.as_of_date
            )
            assert solve(
                client, offer, rules, tuple((d, increment.amount_cents) for d in drafts)
            )
            assert (
                solve(
                    client,
                    offer,
                    rules,
                    tuple((d, increment.amount_cents - 1) for d in drafts),
                )
                is None
            )
    assert checked > 10


def test_fuzz_adding_money_never_breaks_a_feasible_offer():
    rng = random.Random(777)
    for _ in range(200):
        client, offer, rules = _random_inputs(rng)
        if solve(client, offer, rules) is None:
            continue
        when = client.as_of_date + timedelta(days=1)
        assert solve(client, offer, rules, ((when, rng.randint(1, 50000)),)) is not None
