"""Independent re-checker for a produced schedule.

The solver builds schedules; this module verifies them from scratch against every
hard constraint in ASSIGNMENT.md §5, re-simulating the ledger day by day. Tests
use it so that a solver bug cannot hide behind the solver's own bookkeeping.
"""

from __future__ import annotations

from datetime import date

from feasibility.engine import Result, ScheduleRow
from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
)


class ScheduleViolation(AssertionError):
    pass


def _fail(message: str) -> None:
    raise ScheduleViolation(message)


def _expected_cadence(client: Client, offer: Offer, count: int) -> list[date]:
    start = offer.first_payment_date or default_first_payment_date(client)
    return monthly_payment_dates(start, count)


def _distinct_levels(payments: list[int]) -> int:
    return len(set(payments))


def validate_schedule(
    client: Client, offer: Offer, rules: CreditorRules, result: Result
) -> None:
    if not result.feasible or result.schedule is None:
        _fail("expected a feasible result with a schedule")

    rows: list[ScheduleRow] = list(result.schedule)
    if not rows:
        _fail("schedule is empty")

    horizon = client.last_draft_date
    dates = [row.date for row in rows]
    if dates != sorted(dates) or len(set(dates)) != len(dates):
        _fail("schedule rows must be strictly increasing in date")
    if dates[-1] > horizon:
        _fail(f"row dated {dates[-1]} is past the horizon {horizon}")

    cadence = _expected_cadence(client, offer, len(rows) + 24)
    for row in rows:
        if row.date not in cadence:
            _fail(f"{row.date} is not on the payment cadence")

    pay_rows = [row for row in rows if row.creditor_payment_cents > 0]
    payments = [row.creditor_payment_cents for row in pay_rows]
    count = len(payments)
    if count == 0:
        _fail("schedule contains no creditor payment")

    limit = min(rules.max_payments, rules.max_terms)
    if count > limit:
        _fail(f"{count} payments exceeds the cap of {limit}")

    expected_pay_dates = _expected_cadence(client, offer, count)
    if [row.date for row in pay_rows] != expected_pay_dates:
        _fail("creditor payments must occupy consecutive cadence dates from the first")

    target = offer_total_cents(offer)
    if sum(payments) != target:
        _fail(f"payments sum to {sum(payments)}, expected exactly {target}")

    if any(b < a for a, b in zip(payments, payments[1:])):
        _fail("creditor payments must be non-decreasing")

    tokens = 0
    for position, amount in enumerate(payments, start=1):
        floor = rules.min_payment_cents
        for from_position, tier in rules.min_payment_tiers:
            if position >= from_position:
                floor = max(floor, tier)
        if amount < floor:
            _fail(f"payment {position} of {amount} is below its floor {floor}")
        if amount == rules.min_payment_cents:
            tokens += 1
    if tokens > rules.max_token_pays:
        _fail(f"{tokens} token pays exceeds max_token_pays {rules.max_token_pays}")

    for row in rows:
        expected_bank = rules.bank_fee_cents if row.creditor_payment_cents > 0 else 0
        if row.bank_fee_cents != expected_bank:
            _fail(f"bank fee on {row.date} should be {expected_bank}")

    fee_total = program_fee_cents(offer, rules)
    if sum(row.program_fee_cents for row in rows) != fee_total:
        _fail("program fee is not collected in full")
    if any(row.program_fee_cents < 0 for row in rows):
        _fail("program fee instalments must be non-negative")
    first_payment_date = expected_pay_dates[0]
    for row in rows:
        if row.program_fee_cents and row.date < first_payment_date:
            _fail(f"program fee collected on {row.date}, before the first payment")

    if rules.even_pays:
        base, remainder = divmod(target, count)
        if payments != [base] * (count - remainder) + [base + 1] * remainder:
            _fail("even_pays requires payments as equal as possible")
    else:
        balloon = count >= 2 and payments[-1] > payments[-2]
        if balloon and not rules.is_ballooning_allowed:
            _fail("a balloon final payment is not allowed for this creditor")
        if not balloon and not rules.is_ballooning_allowed:
            if _distinct_levels(payments) > rules.max_segments:
                _fail(
                    f"{_distinct_levels(payments)} payment levels exceeds "
                    f"max_segments {rules.max_segments}"
                )

    _simulate(client, rows)


def _simulate(client: Client, rows: list[ScheduleRow]) -> None:
    credits: dict[date, int] = {}
    debits: dict[date, int] = {}
    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        bucket = credits if entry.type == "credit" else debits
        bucket[entry.date] = bucket.get(entry.date, 0) + entry.amount_cents
    for row in rows:
        outflow = row.creditor_payment_cents + row.program_fee_cents + row.bank_fee_cents
        debits[row.date] = debits.get(row.date, 0) + outflow

    balance = client.current_balance_cents
    by_date = {row.date: row for row in rows}
    for when in sorted(set(credits) | set(debits)):
        balance += credits.get(when, 0)
        balance -= debits.get(when, 0)
        if balance < 0:
            _fail(f"balance goes negative ({balance}) on {when}")
        row = by_date.get(when)
        if row is not None and row.balance_cents != balance:
            _fail(
                f"reported balance {row.balance_cents} on {when} "
                f"does not match the simulation ({balance})"
            )
