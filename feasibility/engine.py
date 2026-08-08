"""Settlement feasibility and fee engine.

``evaluate_offer`` decides whether a settlement offer fits inside a client's SDA
and, when it does, returns the schedule that collects the program fee as early as
the rules allow. When it does not fit, it returns the minimum lump sum and the
minimum uniform monthly draft increment that would make it fit.

See ASSIGNMENT.md for the specification and README.md for the modelling notes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

from feasibility.models import (
    Client,
    CreditorRules,
    Offer,
    default_first_payment_date,
    monthly_payment_dates,
    offer_total_cents,
    program_fee_cents,
    round_half_up,
)

MAX_COMPOSITIONS = 8_000
MAX_CANDIDATES = 32


@dataclass
class ScheduleRow:
    date: date
    creditor_payment_cents: int
    program_fee_cents: int
    bank_fee_cents: int
    balance_cents: int


@dataclass
class FundsOption:
    amount_cents: int
    within_guardrail: bool
    reason: str
    # lump-sum only:
    date: date | None = None
    # monthly-increment only:
    num_drafts: int | None = None


@dataclass
class AdditionalFunds:
    lump_sum: FundsOption
    monthly_increment: FundsOption


@dataclass
class Result:
    feasible: bool
    # One of "even", "staircase", or "balloon" — the shape your solution produced
    # (driven by the creditor flags). None when infeasible.
    pay_shape_used: str | None = None
    schedule: list[ScheduleRow] | None = None
    additional_funds: AdditionalFunds | None = None

    def to_dict(self) -> dict:
        out: dict = {"feasible": self.feasible, "pay_shape_used": self.pay_shape_used}
        out["schedule"] = (
            [
                {
                    "date": r.date.isoformat(),
                    "creditor_payment_cents": r.creditor_payment_cents,
                    "program_fee_cents": r.program_fee_cents,
                    "bank_fee_cents": r.bank_fee_cents,
                    "balance_cents": r.balance_cents,
                }
                for r in self.schedule
            ]
            if self.schedule is not None
            else None
        )
        if self.additional_funds is None:
            out["additional_funds"] = None
        else:
            def opt(o: FundsOption) -> dict:
                d = {
                    "amount_cents": o.amount_cents,
                    "within_guardrail": o.within_guardrail,
                    "reason": o.reason,
                }
                if o.date is not None:
                    d["date"] = o.date.isoformat()
                if o.num_drafts is not None:
                    d["num_drafts"] = o.num_drafts
                return d

            out["additional_funds"] = {
                "lump_sum": opt(self.additional_funds.lump_sum),
                "monthly_increment": opt(self.additional_funds.monthly_increment),
            }
        return out


@dataclass(frozen=True)
class Plan:
    """A fully-resolved candidate: payments, fee split and the simulated rows."""

    num_payments: int
    payments: tuple[int, ...]
    fees: tuple[int, ...]
    shape: str
    fee_progress: tuple[int, ...]
    creditor_outflow: tuple[int, ...]
    rows: tuple[ScheduleRow, ...]


def cadence_dates(client: Client, offer: Offer) -> list[date]:
    start = offer.first_payment_date or default_first_payment_date(client)
    horizon = client.last_draft_date
    if start > horizon:
        return []
    span = (horizon.year - start.year) * 12 + (horizon.month - start.month) + 2
    return [d for d in monthly_payment_dates(start, span) if d <= horizon]


def payment_floors(rules: CreditorRules, count: int) -> list[int]:
    base = rules.min_payment_cents
    tiers = sorted(rules.min_payment_tiers)
    floors: list[int] = []
    running = 0
    for position in range(1, count + 1):
        floor = base
        if position > max(rules.max_token_pays, 0):
            floor = max(floor, base + 1)
        for from_position, amount in tiers:
            if position >= from_position:
                floor = max(floor, amount)
        running = max(running, floor, 1)
        floors.append(running)
    return floors


def _daily_balances(
    client: Client,
    checkpoints: list[date],
    extra_credits: tuple[tuple[date, int], ...],
) -> tuple[list[date], dict[date, int]]:
    deltas: dict[date, int] = {}
    for entry in client.ledger:
        if entry.date <= client.as_of_date:
            continue
        signed = entry.amount_cents if entry.type == "credit" else -entry.amount_cents
        deltas[entry.date] = deltas.get(entry.date, 0) + signed
    for when, amount in extra_credits:
        if when > client.as_of_date:
            deltas[when] = deltas.get(when, 0) + amount
    ordered = sorted(set(deltas) | set(checkpoints))
    balances: dict[date, int] = {}
    running = client.current_balance_cents
    for when in ordered:
        running += deltas.get(when, 0)
        balances[when] = running
    return ordered, balances


def _budgets(
    client: Client,
    cadence: list[date],
    extra_credits: tuple[tuple[date, int], ...],
) -> tuple[list[int], list[int]] | None:
    ordered, balances = _daily_balances(client, cadence, extra_credits)
    if client.current_balance_cents < 0:
        return None
    for when in ordered:
        if when < cadence[0] and balances[when] < 0:
            return None
    windows: list[int] = []
    for index, day in enumerate(cadence):
        end = cadence[index + 1] if index + 1 < len(cadence) else None
        window = [
            balances[when]
            for when in ordered
            if when >= day and (end is None or when < end)
        ]
        windows.append(min(window))
    capped = list(windows)
    for index in range(len(capped) - 2, -1, -1):
        capped[index] = min(capped[index], capped[index + 1])
    return [balances[day] for day in cadence], capped


def _compositions(total: int, max_parts: int, last_min: int) -> list[tuple[int, ...]]:
    out: list[tuple[int, ...]] = []
    current: list[int] = []

    def walk(remaining: int) -> None:
        if remaining == 0:
            if current and current[-1] >= last_min:
                out.append(tuple(current))
            return
        if len(current) == max_parts:
            return
        for take in range(1, remaining + 1):
            current.append(take)
            walk(remaining - take)
            current.pop()

    walk(total)
    return out


def _bounded_compositions(count: int, max_parts: int, last_min: int) -> list[tuple[int, ...]]:
    parts = max(1, min(max_parts, count))
    while parts > 1 and _composition_count(count, parts) > MAX_COMPOSITIONS:
        parts -= 1
    return _compositions(count, parts, last_min)


def _composition_count(total: int, max_parts: int) -> int:
    rows = [[0] * (max_parts + 1) for _ in range(total + 1)]
    rows[0][0] = 1
    for remaining in range(1, total + 1):
        for parts in range(1, max_parts + 1):
            rows[remaining][parts] = sum(
                rows[remaining - take][parts - 1] for take in range(1, remaining + 1)
            )
    return sum(rows[total][parts] for parts in range(1, max_parts + 1))


def _solve_levels(
    lengths: tuple[int, ...], floors: list[int], target: int
) -> list[int] | None:
    size = len(lengths)
    run_floor: list[int] = []
    cursor = 0
    for length in lengths:
        cursor += length
        run_floor.append(floors[cursor - 1])
    tail_length = lengths[-1]

    def min_tail(start: int, level: int) -> int:
        total = 0
        current = level
        for index in range(start, size):
            current = max(current, run_floor[index])
            total += lengths[index] * current
        return total

    def walk(index: int, previous: int, remaining: int) -> list[int] | None:
        low = max(run_floor[index], previous)
        if index == size - 1:
            length = lengths[index]
            if remaining % length:
                return None
            level = remaining // length
            return [level] if level >= low else None
        for level in range(low, low + tail_length):
            rest = remaining - lengths[index] * level
            if rest < min_tail(index + 1, level):
                break
            tail = walk(index + 1, level, rest)
            if tail is not None:
                return [level] + tail
        return None

    return walk(0, 0, target)


def _even_payments(target: int, count: int, floors: list[int]) -> list[int] | None:
    base, remainder = divmod(target, count)
    payments = [base] * (count - remainder) + [base + 1] * remainder
    if any(payments[i] < floors[i] for i in range(count)):
        return None
    return payments


def _balloon_payments(target: int, count: int, floors: list[int]) -> list[int] | None:
    payments: list[int] = []
    previous = 0
    for index in range(count - 1):
        level = max(floors[index], previous)
        payments.append(level)
        previous = level
    final = target - sum(payments)
    if final < max(floors[count - 1], previous):
        return None
    payments.append(final)
    return payments


@lru_cache(maxsize=4096)
def _staircase_payments(
    target: int, count: int, floors: tuple[int, ...], max_segments: int
) -> tuple[tuple[int, ...], ...]:
    last_min = 1 if count == 1 else 2
    found: set[tuple[int, ...]] = set()
    for lengths in _bounded_compositions(count, max_segments, last_min):
        levels = _solve_levels(lengths, list(floors), target)
        if levels is None:
            continue
        payments: list[int] = []
        for length, level in zip(lengths, levels):
            payments.extend([level] * length)
        found.add(tuple(payments))
    return tuple(_undominated(sorted(found)))


def _undominated(candidates: list[tuple[int, ...]]) -> list[tuple[int, ...]]:
    kept: list[tuple[int, ...]] = []
    prefixes: list[list[int]] = []
    for payments in candidates:
        prefix: list[int] = []
        running = 0
        for amount in payments:
            running += amount
            prefix.append(running)
        if any(all(a <= b for a, b in zip(other, prefix)) for other in prefixes):
            continue
        kept.append(payments)
        prefixes.append(prefix)
        if len(kept) >= MAX_CANDIDATES:
            break
    return kept


def _shape_of(payments: list[int], rules: CreditorRules) -> str:
    if rules.even_pays:
        return "even"
    if len(payments) >= 2 and payments[-1] > payments[-2]:
        return "balloon"
    return "staircase"


def _build_plan(
    payments: list[int],
    cadence: list[date],
    balances: list[int],
    capped: list[int],
    fee_total: int,
    rules: CreditorRules,
) -> Plan | None:
    count = len(payments)
    slots = len(cadence)
    outflow: list[int] = []
    running = 0
    for index in range(slots):
        if index < count:
            running += payments[index] + rules.bank_fee_cents
        outflow.append(running)

    slack = [capped[index] - outflow[index] for index in range(slots)]
    if any(value < 0 for value in slack):
        return None
    headroom = list(slack)
    for index in range(slots - 2, -1, -1):
        headroom[index] = min(headroom[index], headroom[index + 1])
    if headroom[-1] < fee_total:
        return None

    progress = [min(fee_total, headroom[index]) for index in range(slots)]
    fees = [progress[0]] + [
        progress[index] - progress[index - 1] for index in range(1, slots)
    ]

    rows: list[ScheduleRow] = []
    spent = 0
    for index, day in enumerate(cadence):
        payment = payments[index] if index < count else 0
        bank = rules.bank_fee_cents if index < count else 0
        spent += payment + bank + fees[index]
        if index >= count and fees[index] == 0:
            continue
        rows.append(
            ScheduleRow(
                date=day,
                creditor_payment_cents=payment,
                program_fee_cents=fees[index],
                bank_fee_cents=bank,
                balance_cents=balances[index] - spent,
            )
        )
    if any(row.balance_cents < 0 for row in rows):
        return None
    return Plan(
        num_payments=count,
        payments=tuple(payments),
        fees=tuple(fees),
        shape=_shape_of(payments, rules),
        fee_progress=tuple(progress),
        creditor_outflow=tuple(outflow),
        rows=tuple(rows),
    )


def _max_payments(client: Client, offer: Offer, rules: CreditorRules) -> int:
    return min(rules.max_payments, rules.max_terms, len(cadence_dates(client, offer)))


def _candidate_payments(
    target: int, count: int, floors: list[int], rules: CreditorRules
) -> list[list[int]]:
    if rules.even_pays:
        single = _even_payments(target, count, floors)
    elif rules.is_ballooning_allowed:
        single = _balloon_payments(target, count, floors)
    else:
        return [
            list(p)
            for p in _staircase_payments(
                target, count, tuple(floors), rules.max_segments
            )
        ]
    return [] if single is None else [single]


def solve(
    client: Client,
    offer: Offer,
    rules: CreditorRules,
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> Plan | None:
    cadence = cadence_dates(client, offer)
    if not cadence:
        return None
    budgets = _budgets(client, cadence, extra_credits)
    if budgets is None:
        return None
    balances, capped = budgets
    target = offer_total_cents(offer)
    fee_total = program_fee_cents(offer, rules)
    if target < 0 or fee_total < 0:
        return None

    best: Plan | None = None
    for count in range(1, _max_payments(client, offer, rules) + 1):
        floors = payment_floors(rules, count)
        for payments in _candidate_payments(target, count, floors, rules):
            plan = _build_plan(payments, cadence, balances, capped, fee_total, rules)
            if plan is None:
                continue
            if best is None or _plan_key(plan) > _plan_key(best):
                best = plan
    return best


def _plan_key(plan: Plan):
    return (
        plan.fee_progress,
        tuple(-value for value in plan.creditor_outflow),
        -plan.num_payments,
    )


def _funding_cap(client: Client, offer: Offer, rules: CreditorRules) -> int:
    debits = sum(
        e.amount_cents
        for e in client.ledger
        if e.type == "debit" and e.date > client.as_of_date
    )
    payments = max(_max_payments(client, offer, rules), 1)
    return (
        offer_total_cents(offer)
        + program_fee_cents(offer, rules)
        + payments * rules.bank_fee_cents
        + debits
        + max(0, -client.current_balance_cents)
        + 1
    )


def _min_amount(is_feasible, cap: int) -> int | None:
    if not is_feasible(cap):
        return None
    low, high = 1, cap
    while low < high:
        mid = (low + high) // 2
        if is_feasible(mid):
            high = mid
        else:
            low = mid + 1
    return low


def _future_drafts(client: Client) -> list[date]:
    return [
        e.date
        for e in client.ledger
        if e.type == "credit" and e.date > client.as_of_date
    ]


def _lump_sum_option(client: Client, offer: Offer, rules: CreditorRules) -> FundsOption:
    when = min(client.as_of_date + timedelta(days=1), client.last_draft_date)
    amount = _min_amount(
        lambda value: solve(client, offer, rules, ((when, value),)) is not None,
        _funding_cap(client, offer, rules),
    )
    if amount is None:
        return FundsOption(
            amount_cents=None,
            within_guardrail=False,
            reason="no valid schedule exists at any funding level",
            date=when,
        )
    limit = round_half_up(0.65 * offer_total_cents(offer))
    within = amount <= limit
    reason = "" if within else f"lump sum {amount} exceeds guardrail {limit}"
    return FundsOption(
        amount_cents=amount, within_guardrail=within, reason=reason, date=when
    )


def _monthly_increment_option(
    client: Client, offer: Offer, rules: CreditorRules
) -> FundsOption:
    drafts = _future_drafts(client)
    count = len(drafts)
    if count == 0:
        return FundsOption(
            amount_cents=None,
            within_guardrail=False,
            reason="no future drafts to increase",
            num_drafts=0,
        )
    amount = _min_amount(
        lambda value: solve(
            client, offer, rules, tuple((when, value) for when in drafts)
        )
        is not None,
        _funding_cap(client, offer, rules),
    )
    if amount is None:
        return FundsOption(
            amount_cents=None,
            within_guardrail=False,
            reason="no increment to the remaining drafts can make the offer feasible",
            num_drafts=count,
        )
    limit = max(10000, round_half_up(0.40 * client.draft_amount_cents))
    within = amount <= limit
    reason = "" if within else f"monthly increment {amount} exceeds guardrail {limit}"
    return FundsOption(
        amount_cents=amount,
        within_guardrail=within,
        reason=reason,
        num_drafts=count,
    )


def evaluate_offer(client: Client, offer: Offer, rules: CreditorRules) -> Result:
    """Evaluate a single offer. See ASSIGNMENT.md for the full specification."""
    plan = solve(client, offer, rules)
    if plan is not None:
        return Result(
            feasible=True,
            pay_shape_used=plan.shape,
            schedule=list(plan.rows),
            additional_funds=None,
        )
    return Result(
        feasible=False,
        pay_shape_used=None,
        schedule=None,
        additional_funds=AdditionalFunds(
            lump_sum=_lump_sum_option(client, offer, rules),
            monthly_increment=_monthly_increment_option(client, offer, rules),
        ),
    )
