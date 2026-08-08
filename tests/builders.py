"""Builders shared by the engine tests."""

from __future__ import annotations

from datetime import date, timedelta

from feasibility.models import Client, CreditorRules, LedgerEntry, Offer, add_months


def build_client(
    draft_amount_cents: int = 10000,
    draft_day: int = 1,
    first_draft: date = date(2026, 1, 1),
    months: int = 6,
    as_of: date | None = None,
    current_balance_cents: int = 0,
    extra_debits: tuple[tuple[date, int], ...] = (),
    extra_credits: tuple[tuple[date, int], ...] = (),
) -> Client:
    draft_dates = [add_months(first_draft, i) for i in range(months)]
    ledger = [LedgerEntry(d, draft_amount_cents, "credit") for d in draft_dates]
    ledger += [LedgerEntry(d, amount, "debit") for d, amount in extra_debits]
    ledger += [LedgerEntry(d, amount, "credit") for d, amount in extra_credits]
    return Client(
        draft_amount_cents=draft_amount_cents,
        draft_day=draft_day,
        first_draft_date=first_draft,
        last_draft_date=draft_dates[-1],
        as_of_date=as_of or (first_draft - timedelta(days=1)),
        current_balance_cents=current_balance_cents,
        ledger=ledger,
    )


def build_offer(
    creditor_balance_cents: int = 60000,
    original_balance_cents: int | None = None,
    settlement_pct: float = 0.5,
    first_payment_date: date | None = date(2026, 1, 31),
) -> Offer:
    return Offer(
        creditor="TestCo",
        current_balance_cents=creditor_balance_cents,
        original_balance_cents=(
            creditor_balance_cents
            if original_balance_cents is None
            else original_balance_cents
        ),
        settlement_pct=settlement_pct,
        first_payment_date=first_payment_date,
    )


def build_rules(
    max_terms: int = 12,
    max_payments: int = 12,
    min_payment_cents: int = 2500,
    max_token_pays: int = 12,
    min_payment_tiers: list[tuple[int, int]] | None = None,
    even_pays: bool = False,
    is_ballooning_allowed: bool = False,
    max_segments: int = 2,
    bank_fee_cents: int = 0,
    program_fee_pct: float = 0.0,
) -> CreditorRules:
    return CreditorRules(
        max_terms=max_terms,
        max_payments=max_payments,
        min_payment_cents=min_payment_cents,
        max_token_pays=max_token_pays,
        min_payment_tiers=min_payment_tiers or [],
        even_pays=even_pays,
        is_ballooning_allowed=is_ballooning_allowed,
        max_segments=max_segments,
        bank_fee_cents=bank_fee_cents,
        program_fee_pct=program_fee_pct,
    )
