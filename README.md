# Settlement Feasibility & Fee Engine

My solution to the take-home in [`ASSIGNMENT.md`](./ASSIGNMENT.md).

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

python run.py cases/case1_feasible_even
pytest -q
```

Two files are new next to the scaffolding: `feasibility/validate.py` (an
independent re-checker the tests lean on) and `tests/builders.py` (input
builders). `models.py` picked up a couple of small fixes, noted under
Assumptions.

## The shape of the solution

Everything we control happens on cadence dates. That's the observation the rest
of the design hangs off, because it means the ledger's day-by-day detail can be
squashed into one number per cadence date before we start choosing payments.

So, in order:

**Cadence.** `D₁…D_m` are the monthly dates from `first_payment_date` (or EOM of
`first_draft_date` if it's missing) that land on or before the horizon.
True-EOM cadences walk month ends, mid-month ones keep the day and clamp.
Dropping the rest means `m` caps both how many payments are possible and how
long we have to collect the fee.

**Available cash.** `A(d)` is what's in the SDA on date `d` from committed
entries alone: the opening balance plus every ledger entry after `as_of_date` up
to and including `d`. Credits land before debits, so the low point of any day is
its end-of-day figure, which is what `A` records.

**Budgets.** Our outflow is a step function that only rises on cadence dates.
Between two of them the tightest day is whichever has the lowest `A`, so:

```
B_j  = min{ A(d) : D_j ≤ d < D_{j+1} }     (last window runs to the end of the ledger)
B*_j = min(B_j, B_{j+1}, …, B_m)           (outflow is non-decreasing, so later
                                            budgets bind earlier slots too)
```

Constraint 10 is now a single line: `cumulative_outflow_j ≤ B*_j` for every `j`.
Off-cadence dates, the committed debits from other settlements, and the horizon
are all folded in, and a balance of exactly zero passes.

**Floors.** All the positional minimums collapse into one non-decreasing vector
`f₁…f_k`: the base minimum; the token rule; the tiers; and a floor of 1 cent
(see Assumptions). The token rule is nicer than it looks. Payments are
non-decreasing, so the ones sitting exactly at the base minimum are always a
prefix, and "at most `max_token_pays` of them" is just
`f_i ≥ min_payment_cents + 1` for `i > max_token_pays`. Take a running max over
the three sources and constraint 4 becomes `p_i ≥ f_i`.

**Fee placement.** With payments fixed, let `O_j` be cumulative payments plus
bank fees through slot `j` and `slack_j = B*_j − O_j`. Fee collected by slot `j`
has to satisfy `F_j ≤ slack_i` for every `i ≥ j`, because a dollar of fee taken
early isn't there for a payment later. So the best possible profile is:

```
F_j = min( program_fee_total , min{ slack_i : i ≥ j } )
```

which is the lexicographic maximum over `(F₁ … F_m)`, i.e. exactly "as early as
possible". Feasible iff every `slack_j ≥ 0` and `slack_m ≥ program_fee_total`.

I originally wrote the obvious greedy here, taking as much fee as fits on each
date in turn. It's wrong: it strands a later creditor payment, and the schedule
either fails or (worse) a valid `k` gets silently discarded. That's now a
regression test.

**Choosing payments.** Since `F_j` falls as any `O_i` rises, "collect the fee
earliest" and "keep cumulative creditor outflow lowest, earliest" are the same
objective. Candidates get ranked by fee profile first, then outflow profile as
the tie-break, then fewer payments for determinism.

The tie-break does more work than you'd expect. When the fee is small or zero,
lots of `k` values tie on the primary objective, and my first tie-break (fewest
payments) collapsed everything to one big payment on day one. Perfectly legal,
but the exact opposite of the economics the assignment describes, and it hides
the payment shape entirely. Ranking on outflow instead is also just the
assignment's own phrasing: keep creditor payments as low as the rules allow
early on.

## Payment shapes

`k` is searched over `1 … min(max_payments, max_terms, m)`. For each `k` the
flags decide which generator runs, and the ranking above picks the winner.
Nothing about the shape is hard-coded; `pay_shape_used` is read back off the
schedule that got built, not off the flags.

### even

`⌊T/k⌋` each, remainder cents onto the latest payments so the sequence stays
non-decreasing. Floors still apply, so a `k` whose even split dips under a floor
just gets rejected. `max_segments` is ignored per the spec, which it has to be:
an inexact split needs two adjacent levels.

### balloon

Every payment but the last sits at its absolute floor and the last one absorbs
the rest:

```
p_i = max(f_i, p_{i-1})   for i < k        p_k = T − Σ p_i
```

That's the pointwise-minimal prefix-sum vector, so it's optimal with no search
at all. The balloon isn't a special case I coded for, it's what the objective
produces when nothing forbids it.

*Token pays and tiers under a balloon.* Floors are positional and apply to every
payment including the balloon, so in practice they only bind on the small early
ones. Once `max_token_pays` base-minimum payments are used up the early payments
step to `min_payment_cents + 1`, and a tier at payment `n` steps them again from
`n` onward. The balloon clears its own floor trivially. The only way a balloon
`k` fails on shape grounds is `T` being smaller than the sum of the floors.

### staircase

This is the one that needed a real decision. The objective on its own wants a
balloon here too, and constraint 8 forbids that, so the ban has to mean
something structural. What I settled on:

> A balloon is a final payment that is a segment of length one, strictly larger
> than the level before it. One payment absorbing the residual. So banning
> balloons means the top level has to be carried by at least two payments (for
> `k ≥ 2`).

Given that, I enumerate the run-length compositions of `k` into at most
`max_segments` runs whose last run has length ≥ 2, and for each one solve for the
lexicographically smallest level vector `v₁ ≤ … ≤ v_s` with
`v_j ≥ max(floor in run j, v_{j−1})` and `Σ Lⱼvⱼ = T` exactly. Where the steps go
isn't prescribed anywhere; it falls out of minimising the early levels, which
pushes each boundary as late as the exact-sum arithmetic permits.

Exactness is the fiddly part. A run has to be flat, and the residual isn't always
divisible by the tail length, so sometimes an earlier level has to be nudged up
by a cent or two. The search range for that is bounded: if you raise `v_j` by
`L_s` you can lower `v_s` by `L_j` and get a lexicographically smaller solution,
so a minimal solution never needs `v_j` past `b_j + L_s − 1`.

The provided cases show all three:

| case | flags | result |
|---|---|---|
| 1 | `even_pays` | `8333 ×4, 8334 ×2`, remainder on the latest payments |
| 3 | ballooning | `2500 ×5, 17500` |
| 4 | neither, `max_segments = 2` | `2500 ×6, 7500 ×6` |

Case 4 is the nicest illustration that the shape is derived rather than picked.
The first six payments sit at the base minimum because six token pays are
allowed, and the step to 7500 lands at payment 7 because that's precisely where
the token cap runs out and the `[7, 5000]` tier kicks in.

## Part 2, minimum funds

Feasibility is monotone in added credit. Any extra credit raises every `A(d)` at
or after its date, so every `B*_j`, and every constraint is an upper bound on
cumulative outflow. So both minima are binary searches against the same solver,
which is nice because Part 1 and Part 2 can't drift apart.

The lump goes on `as_of_date + 1 day` (clamped to the horizon), the earliest
still-modifiable date and therefore weakly the most useful. The increment applies
to every ledger credit after `as_of_date`, and `num_drafts` is that count.

Search bound is `offer_total + program_fee + k·bank_fee + future debits +
max(0, −opening balance) + 1`, which provably covers any funding level that could
work. If even that fails, the offer is structurally infeasible: no legal payment
vector exists at any funding level, e.g. floors that can't sum to the offer total,
or a cadence that runs out before the fee can be collected. That gets reported as
`amount_cents: null` with a reason rather than a made-up number.

Rather than hand-computing expected constants, the tests check minimality
directly: `X` feasible and `X − 1` infeasible. The fuzz suite asserts the same
across random inputs.

Guardrails are applied after the fact and never change the amount, only
`within_guardrail` and `reason`.

## Alternatives I considered

ILP or CP-SAT would express exact-sum, monotonicity, floors and segment counts
cleanly, with a staged solve for the lexicographic objective. I didn't want to
pull in a solver for a problem whose structure is this exploitable, and the shape
reasoning (the part you actually asked about) would end up buried in the model
instead of readable.

A DP over `(position, level, segments used)` was the other candidate. The level
dimension is cents-wide, so it needs discretisation or state compression. The
composition enumeration is the same idea with the expensive dimension solved in
closed form instead of searched.

I also tried and abandoned: greedy fee placement (wrong, see above); building a
balloon and then flattening it when ballooning is banned (repair steps break the
exact-sum and floor invariants in ways that are hard to reason about, whereas
generating only legal shapes keeps every candidate valid by construction); and
returning the first feasible `k` (the objective should choose `k`, not the loop
order).

## Assumptions

1. The shipped `cases/*/offer.json` still use `current_balance_cents`, not the
   renamed `creditor_balance_cents`. The loader takes either key, preferring the
   new name, and `Offer.creditor_balance_cents` exposes it.
2. Rounding goes through `Decimal` with `ROUND_HALF_UP`. The scaffolding's
   `round()` is half-to-even and float-lossy, so I replaced it. Percentages go
   through `Decimal(str(pct))` so `0.1 × 150000` can't drift.
3. "Balance ≥ 0 at every date" is checked end-of-day. Credits before debits means
   end-of-day is the intra-day minimum, so this is equivalent to sub-day checking
   and considerably simpler.
4. A creditor payment is at least 1 cent, even if `min_payment_cents` is 0. The
   output format tells a payment date from a fee-only date by whether there's a
   creditor payment, so a 0-cent payment makes the bank fee rule ambiguous. The
   consequence is that an offer total of 0 comes back infeasible.
5. The spec says the ledger credits *are* the drafts, so the monthly increment
   applies to every credit dated after `as_of_date` rather than to a recomputed
   draft schedule. `draft_day` and `first_draft_date` only feed the default
   cadence; the ledger is the source of truth for cash.
6. Fee can only go on cadence dates, including fee-only ones after the last
   payment, up to and including the horizon.
7. Committed ledger debits are immovable and simulated as-is. If they alone drive
   the account negative the offer is infeasible, and the funding search prices
   the fix.
8. A row is emitted for every cadence date carrying anything: every payment date
   plus any fee-only date. Trailing empty cadence dates are left out.

## Edge cases

| Case | Behaviour | Test |
|---|---|---|
| `first_payment_date` omitted | EOM of `first_draft_date` | `test_cadence_defaults_to_end_of_first_draft_month` |
| EOM vs mid-month cadence | Jan 31 → Feb 28; day 30 → Feb 28 → Mar 30 | `test_end_of_month_cadence_walks_month_ends`, `test_mid_month_cadence_clamps_to_month_length` |
| Cadence past the horizon | dropped, capping `k` and the fee window | `test_cadence_never_crosses_the_horizon` |
| First payment past the horizon | infeasible | `test_first_payment_date_past_the_horizon_is_infeasible` |
| Balance lands on exactly 0 | allowed | `test_balance_may_touch_exactly_zero` |
| One cent short | infeasible | `test_one_cent_short_of_zero_is_infeasible` |
| Credit and debit same date | credit first | `test_credits_land_before_debits_on_the_same_date` |
| Entries on/before `as_of_date` | already in the balance, not reapplied | `test_entries_on_or_before_as_of_date_are_already_in_the_balance` |
| Debits from other settlements | respected, never touched | `test_committed_debits_are_respected` |
| `max_token_pays = 0` | every payment must exceed the base minimum | `test_zero_token_pays_forbid_sitting_at_the_minimum` |
| Unsorted or multiple tiers | running max, never steps down | `test_tiers_step_the_floor_up_and_never_down` |
| Tier floors under a balloon | bind on the early payments only | `test_balloon_respects_tier_floors_on_the_early_payments` |
| `max_segments = 1` | one level, so `k` must divide the total | `test_max_segments_of_one_forces_a_single_level` |
| Balloon ban | top level carried by ≥ 2 payments | `test_staircase_never_ends_in_a_single_absorbing_payment` |
| Fee before the first payment | never, even with earlier drafts sitting there | `test_no_program_fee_before_the_first_creditor_payment` |
| Fee-only date | no bank fee | `test_fee_only_dates_carry_no_bank_fee` |
| Fee can't land by the horizon | infeasible | `test_fee_that_cannot_be_collected_by_the_horizon_is_infeasible` |
| Increment arriving too late to help | needs more in total than the lump | `test_late_arriving_increment_can_need_more_than_the_lump` |
| Guardrail breach | amount still reported, flagged with a reason | `test_guardrails_reject_oversized_funding` |
| No funding level works | `amount_cents: null` plus reason, still serializes | `test_structurally_impossible_offer_reports_no_funding_amount` |
| Negative opening balance, pre-cadence shortfall | infeasible, priced by the funding search | fuzzing |

## Tests

Three layers, none of which share code with the solver.

`feasibility/validate.py` re-derives the cadence from the raw inputs, re-checks
all ten hard constraints, and re-simulates the ledger day by day, asserting the
reported `balance_cents` matches. Every feasible result in the suite goes through
it, so a solver bug can't hide behind the solver's own bookkeeping.

`tests/test_optimality.py` brute-forces every legal payment vector and every
legal fee split on small instances and asserts the engine's fee profile is the
lexicographic maximum. That's an optimality check rather than a legality check,
and it covers all three shapes. It caught a bug in my own harness before it
caught anything in the engine, which is roughly what you'd hope for.

The same file fuzzes randomised clients, offers and rules: feasible results must
validate, reported minima must be exactly minimal, and adding money must never
break a feasible offer. The fuzzer is what turned up the 0-cent payment
ambiguity in assumption 4.

## Known limitations

Staircase enumeration is bounded by `MAX_COMPOSITIONS` and `MAX_CANDIDATES`.
Neither binds for realistic inputs (`max_terms ≤ 24` with `max_segments ≤ 4` runs
in milliseconds), but for very long terms combined with many segments the
staircase could come out slightly sub-optimal. It can't come out invalid;
`validate.py` still holds either way.

The outflow tie-break is a judgement call, and it cuts both ways: spreading
payments minimises early creditor outflow but racks up more bank fees over the
life of the plan. If the business would rather get clients out of the program
sooner, it's one line in `_plan_key`, and the primary fee objective is unaffected.

`max_terms` and `max_payments` are treated as redundant, `k ≤ min(…)`, per the
assignment's own note.
