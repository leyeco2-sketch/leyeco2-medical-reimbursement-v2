"""De-minimis / non-taxable benefit allocation engine.

Model (confirmed with the user):
- Per-benefit reimbursement ceilings cap how much of a claim is payable at all:
  Optical has its own ceiling, Dental has its own ceiling, and Medical + Hospital +
  HMO Premium share one combined ceiling (tax-inclusive). Medical Allowance has no
  reimbursement ceiling of its own in this model. Ceiling AND de-minimis pool
  consumption are both locked in strictly by CHRONOLOGICAL/POSTING ORDER
  (prepared_at, then id) -- whichever claim was actually submitted first gets
  first claim on both the ceiling and the pool, regardless of benefit type.
  There is no benefit-type priority order any more: in practice, the freeze
  policy below already meant pool allocation tracked registration order far
  more than a type-priority list ever did once claims were filed one at a
  time over the course of a year rather than all at once, so posting order
  is simply the rule now, matching the ceiling's own long-standing order.
  Once a claim has consumed ceiling or pool room, no LATER-posted claim (of
  any benefit type) can ever retroactively reduce it; the only way that room
  comes back is if the claim itself is cancelled.
- Each employee has ONE de-minimis "pool" ceiling per year, shared across
  every benefit type except HMO Premium. Whatever allowable amount doesn't
  fit in the remaining pool is taxable. HMO Premium is exempt from the pool
  entirely -- it never draws on it, and its full allowable amount is always
  taxable, regardless of how much pool is still unused. It still shares the
  ceiling with Medical/Hospital above; only its de-minimis treatment is
  different. A Preparer can also opt a specific Medical/Hospital claim
  entirely out of the pool at filing (Claim.apply_deminimis) -- it becomes
  fully taxable and draws nothing from the pool, leaving that room for
  other claims.
- For Optical, Dental, and Medical Allowance, tax is extracted directly from
  the (ceiling-capped) claimed amount: tax_amount = taxable * rate, where
  taxable is whatever doesn't fit in the remaining pool -- their raw claimed
  amount is entered tax-inclusive, with no gross-up at entry. Medical and
  Hospital's Amount Claimed, though, already has a worst-case-taxable markup
  baked in at entry (see compute_gross_benefit in app/prescriptions.py:
  gross = net * (1 + rate)) -- this engine unwinds it back to the net figure
  ONCE, unconditionally, before splitting it against ceiling and pool (see
  the MEDICAL/HOSPITAL branch of _compute_ceiling_and_pool_pass). From
  there, unlike every other benefit type, a Medical/Hospital claim's ceiling
  and its tax are NOT independent: the shared ceiling charges the
  reimbursement AND its tax together (ceiling_consumed = net_reimbursable +
  tax_amount), but tax_amount itself depends on how much of net_reimbursable
  the pool can cover -- so neither figure can be solved before the other.
  _medical_hospital_split resolves this directly: given the ceiling room A
  and pool room N available when the claim is reached, the largest net
  claim the ceiling can ever fully absorb (reimbursement + tax together) is
  G_max = A if A <= N, else (A + rate*N) / (1 + rate); the claim's
  reimbursable amount is min(net claim, G_max), taxed only on the slice
  beyond N. HMO Premium has no such circularity -- its claimed amount is
  already the net input (never grossed up at entry), it's always 100%
  taxable regardless of the pool, so its ceiling charge is a fixed,
  unconditional gross-up (net * (1 + rate)) computed the same way as before.
  See _compute_ceiling_and_pool_pass, which necessarily resolves ceiling and
  pool for every claim TOGETHER, in one chronological walk, rather than as
  two independently-ordered passes.
- "Chargeable to a prior year" is not a benefit category of its own -- it's what
  happens when Claim.claim_year (the benefit year) is earlier than the calendar
  year the claim was actually filed in (Claim.reporting_year, from prepared_at).
  Such a claim is still reported under the year it was filed (see
  Claim.reporting_year), and its CEILING math runs against claim_year (see
  Claim.effective_ceiling_year) -- but its DE-MINIMIS POOL draw runs against
  reporting_year instead, sharing one pool, in the same chronological order,
  with every other claim actually filed that same calendar year regardless of
  which claim_year each is charged to. The pool never carries a balance
  forward from one year to the next -- what wasn't drawn on by claims filed
  in year N is simply gone once year N+1 starts; tax treatment always
  follows WHEN a claim is made, never which year it's charged to. See
  recalc_employee_year and _apply_prior_year_pool_overrides below for how
  this (rare) case is handled once the primary claim_year-scoped pass is
  done -- ceiling stays exactly as that pass computed it (it is genuinely
  claim_year-scoped), and only the pool-dependent figures are corrected
  against reporting_year's own pool.

The engine recomputes the *entire* year for an employee every time it runs
(rather than incrementally) -- but as of the freeze policy below, it only
ever actually *writes* a new result for a claim that has never been computed
before, or one explicitly named in force_claim_ids. Every other claim in the
sweep is replayed from its existing stored snapshot purely to keep the
running ceiling/pool totals correct for whoever comes next; its own figures
are left untouched. See recalc_employee_year and detect_adjustment_gaps.

Freeze policy: once a claim has a stored tax_snapshot, it is final -- adding,
correcting, or cancelling some OTHER claim for the same employee/year must
never silently change it, even if that other claim was earlier in posting
order and its cancellation would, in principle, free up ceiling/pool
room this claim never got to use. This is a deliberate choice over full live
recomputation: a preparer's or auditor's already-visible figures were
confusing when they could change out from under them for a reason that had
nothing to do with their own claim. Any such gap between a claim's frozen
figures and what they'd be if freely recomputed today is instead surfaced by
detect_adjustment_gaps() for the tax compliance officer (Admin) to review and
resolve deliberately -- as a booked BenefitAdjustment paid through its own
Adjustment Payroll, never by rewriting the original claim's snapshot.
"""
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import object_session

from app.models import BenefitType, ClaimStatus

SHARED_GROUP = {BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value, BenefitType.HMO_PREMIUM.value}

TWO_PLACES = Decimal("0.01")

# Once a claim has been picked up into a payroll batch (or paid/closed), its
# figures are hard-locked -- not even a direct, explicit correction on that
# claim itself may recompute them. AUDITED-but-not-yet-paid claims are the one
# status that may still be force-recomputed (see recalc_employee_year), since
# that's the normal pre-payroll audit/admin correction workflow.
HARD_LOCKED_STATUSES = {
    ClaimStatus.PAYROLL_GENERATED.value,
    ClaimStatus.PAID.value,
    ClaimStatus.CLOSED.value,
}


def _d(value):
    return Decimal(str(value if value is not None else 0))


def _office_charged_snapshot(claim):
    """A Hospital claim marked Chargeable to Office is a direct company
    expense, not an employee benefit -- fully tax-exempt and never touches
    the shared ceiling/de-minimis pool at all. Carved out here, before
    compute_tax_for_employee_year's two passes ever see it, rather than
    threading a special case through that carefully-tuned engine; every
    figure just mirrors amount_claimed straight through. Trivial and fully
    independent of every other claim (no freeze policy needed -- recomputing
    it always gives the same answer)."""
    amount = float(claim.amount_claimed or 0)
    return {
        "gross_claimed": amount,
        "allowable_claim": amount,
        "excess_over_ceiling": 0.0,
        "nontaxable_portion": amount,
        "taxable_portion": 0.0,
        "tax_amount": 0.0,
        "net_reimbursable": amount,
        "display_mode": "net_only",
        "ceiling_consumed": 0.0,
        "ceiling_available_before": None,
        "ceiling_available_after": None,
    }


def _chronological_key(claim):
    prepared_at = getattr(claim, "prepared_at", None) or datetime.min
    return (prepared_at, getattr(claim, "id", 0) or 0)


def _medical_hospital_split(gross, ceiling_available, pool_available, rate):
    """The Medical/Hospital reimbursement/tax/excess split, given how much
    ceiling and de-minimis pool room this specific claim can draw on.

    `gross` is the claim's raw NET amount (what the employee actually paid,
    e.g. the pharmacy/hospital receipt total) -- already unwound by the
    caller from Claim.amount_claimed, which stores a worst-case-taxable
    figure grossed up at entry (see compute_gross_benefit in
    app/prescriptions.py). This function does no further unwind/regross
    round-trip of its own -- everything below is in that same net scale
    except ceiling_available/ceiling_consumed, which stay in the shared
    ceiling's own tax-inclusive scale (net + tax together).

    Unlike every other benefit type, a Medical/Hospital claim's ceiling and
    its tax are NOT independent: the ceiling must cover the reimbursement
    AND whatever tax that reimbursement generates, together (confirmed via
    worked examples -- see git history for this function). So the claim
    can't simply be capped at the ceiling first and taxed second (that's
    what the OLD version of this engine did, and it's wrong): the maximum
    claim the ceiling can support, G_max, has to be solved for directly.

    Derivation: let G' be the reimbursable amount and T its tax. If G' fits
    entirely within the pool (G' <= pool_available), T = 0 and the ceiling
    only has to cover G' itself -- so as much as G' = ceiling_available can
    be nontaxable, capped at G_max = ceiling_available (whenever
    ceiling_available <= pool_available, the whole ceiling is exactly this
    case). Otherwise, tax applies to the slice of G' beyond the pool:
    T = (G' - pool_available) * rate, and G' + T = ceiling_available (the
    claim uses the whole ceiling). Solving that for G':
        G'(1 + rate) = ceiling_available + rate * pool_available
        G' = (ceiling_available + rate * pool_available) / (1 + rate)
    Then the actual reimbursable is min(gross, G_max) -- the claim's own
    amount if it fits, otherwise the ceiling caps it at G_max.

    Returns (net_reimbursable, tax_amount, nontaxable, taxable,
    excess_over_ceiling, ceiling_consumed) -- ceiling_consumed is
    net_reimbursable + tax_amount, i.e. what this claim actually uses up
    of the shared ceiling (reimbursement and its tax together)."""
    A = ceiling_available
    N = max(pool_available, Decimal("0"))
    if A <= N:
        g_max = A
    else:
        g_max = ((A + rate * N) / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)

    net_reimbursable = min(gross, g_max)
    nontaxable = min(net_reimbursable, N)
    taxable = net_reimbursable - nontaxable
    tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    excess_over_ceiling = gross - net_reimbursable
    ceiling_consumed = net_reimbursable + tax_amount
    return net_reimbursable, tax_amount, nontaxable, taxable, excess_over_ceiling, ceiling_consumed


def _full_medical_hospital_split(net_claimed, pool_available, rate):
    """_medical_hospital_split without the ceiling cap -- for a claim whose
    excess the Preparer chose to reimburse in full. The whole net claim is
    reimbursed, taxed only on the part the de minimis pool can't cover.
    Returns (net_reimbursable, tax_amount, nontaxable, taxable,
    ceiling_consumed)."""
    n = max(pool_available, Decimal("0"))
    net_reimbursable = net_claimed
    nontaxable = min(net_reimbursable, n)
    taxable = net_reimbursable - nontaxable
    tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
    return net_reimbursable, tax_amount, nontaxable, taxable, net_reimbursable + tax_amount


def _compute_ceiling_and_pool_pass(claims, config, tax_rate, locked_ids):
    """Replaces the old, separate _compute_ceiling_pass (posting order) and
    _compute_pool_and_tax_pass (benefit-type priority order) split with ONE
    pass, in plain chronological order (prepared_at, then id) throughout --
    no more benefit-type priority for the de-minimis pool. Confirmed with
    the user: in practice, the freeze policy already meant pool allocation
    tracked registration order far more than the documented priority list
    ever did once claims were filed one at a time over a year rather than
    all at once, so this makes the actual rule match that reality instead
    of a priority order that was never really achievable.

    Merging the two passes (rather than keeping them separate but both
    chronological) is what actually makes Medical/Hospital's ceiling-
    and-tax-together formula (_medical_hospital_split) possible at all: a
    Medical/Hospital claim's ceiling consumption now depends on its own
    tax, which depends on the pool -- so ceiling and pool have to be
    resolved for each claim TOGETHER, in the same single walk, not as two
    independently-ordered passes where neither could ever see the other's
    result in time.

    Returns (ceiling_info, results, ceiling_used, pool_summary) -- same
    four pieces of information the old two functions returned between
    them, in the same shapes callers already expect.
    """
    from app.excess import reimbursement_overrides

    rate = _d(tax_rate)
    chronological = sorted(claims, key=_chronological_key)
    # Claims whose Preparer chose something other than the ceiling cap
    # (Settings -> "Allow claims beyond the ceiling"; see app/excess.py):
    # {claim_id: None} = reimburse in full, {claim_id: amount} = reimburse
    # exactly that amount. Empty unless that option was used.
    overrides = reimbursement_overrides([c.id for c in claims])

    ceiling_used = {
        BenefitType.OPTICAL.value: Decimal("0"),
        BenefitType.DENTAL.value: Decimal("0"),
        "shared": Decimal("0"),
    }
    remaining_pool = _d(config.deminimis_pool_ceiling)
    ceiling_info = {}
    results = {}

    for claim in chronological:
        bt = claim.benefit_type

        if bt == BenefitType.OPTICAL.value:
            remaining_cat = max(_d(config.optical_ceiling) - ceiling_used[BenefitType.OPTICAL.value], Decimal("0"))
        elif bt == BenefitType.DENTAL.value:
            remaining_cat = max(_d(config.dental_ceiling) - ceiling_used[BenefitType.DENTAL.value], Decimal("0"))
        elif bt in SHARED_GROUP:
            remaining_cat = max(_d(config.shared_medical_hospital_hmo_ceiling) - ceiling_used["shared"], Decimal("0"))
        else:
            remaining_cat = None  # Medical Allowance: no reimbursement ceiling in this model

        before = remaining_cat

        if claim.id in locked_ids:
            # Frozen: replay its already-final consumption so later
            # (chronologically) claims still see the correct remaining
            # ceiling AND pool room -- exactly like before, just now both
            # in the same pass instead of two separately-ordered ones.
            snap = claim.tax_snapshot or {}
            capped = _d(snap.get("ceiling_consumed", snap.get("allowable_claim", 0)))
            nontaxable = _d(snap.get("nontaxable_portion", 0))
        else:
            gross = _d(claim.amount_claimed)

            if bt == BenefitType.HMO_PREMIUM.value:
                # HMO's claimed amount is the net input -- the ceiling is
                # charged the full grossed-up total (net + tax), not the net
                # claim itself, before any capping. HMO is exempt from the
                # de-minimis pool entirely (always 100% taxable), so unlike
                # Medical/Hospital there's no ceiling/tax circularity here --
                # the full markup is a fixed, unconditional part of the
                # gross-up, not something the pool could ever reduce.
                full_gross_up = (gross * (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                capped = full_gross_up if remaining_cat is None else min(full_gross_up, remaining_cat)
                net_allowable = (capped / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                tax_amount = (capped - net_allowable).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                nontaxable = Decimal("0")
                taxable = net_allowable
                net_reimbursable = net_allowable
                reportable_claim = net_allowable  # same (net) units as gross_claimed
                excess_over_ceiling = gross - net_allowable  # both in net units
            elif bt in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
                # amount_claimed already has a worst-case-taxable markup
                # baked in at entry (see compute_gross_benefit in
                # app/prescriptions.py: gross = net * (1 + rate)) -- unwind
                # it back to the raw net figure ONCE, unconditionally,
                # before splitting it against ceiling and pool.
                # _medical_hospital_split then runs on that net figure with
                # no further unwind/regross round-trip of its own -- tax is
                # simply added back on top of whatever ends up taxable, and
                # THAT (net + tax) is what's actually charged to the shared
                # ceiling (see that function's docstring for why this
                # matters: it's what lets a claim's tax reduce the ceiling
                # room left for a later claim).
                net_claimed = (gross / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                # The Preparer can opt this specific claim entirely out of
                # the de-minimis pool at filing (Claim.apply_deminimis) --
                # False means zero pool room for this claim's own split,
                # and (since nontaxable ends up 0) it draws nothing from
                # remaining_pool either, leaving that room for other claims.
                pool_for_this_claim = remaining_pool if getattr(claim, "apply_deminimis", True) else Decimal("0")
                net_reimbursable, tax_amount, nontaxable, taxable, excess_over_ceiling, capped = _medical_hospital_split(
                    net_claimed, remaining_cat, pool_for_this_claim, rate
                )
                # By construction (see _medical_hospital_split), not a
                # separately-rounded figure that could drift a cent from
                # this sum -- no rounding-anchor special case needed here,
                # unlike the old unwind-then-regross version of this branch.
                reportable_claim = net_reimbursable + tax_amount
            else:
                # Optical/Dental/Medical Allowance: entered raw/tax-inclusive
                # directly (no prescription-level gross-up), and none of
                # these draw on a ceiling+pool combination that could ever
                # create the Medical/Hospital circularity above, so this
                # stays the simple, direct split it's always been.
                capped = gross if remaining_cat is None else min(gross, remaining_cat)
                nontaxable = min(capped, max(remaining_pool, Decimal("0")))
                taxable = capped - nontaxable
                tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                net_reimbursable = (capped - tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                reportable_claim = capped
                excess_over_ceiling = gross - reportable_claim

            # Excess reimbursed in full: the claim is no longer capped at
            # the ceiling. The excess is taxed exactly like the allowed part
            # (remaining de minimis first, then the employee's tax rate --
            # HMO Premium stays fully taxable as always), and what it
            # charges to the ceiling counts in full, so the ceiling reads as
            # used up for every later claim (remaining is floored at 0
            # above). excess_reimbursed records how much went beyond.
            # "Other amount" works the same way, reimbursing exactly the
            # amount entered (never more than the claim itself), in the
            # claim's own terms: net for Medical/Hospital/HMO, tax-inclusive
            # for Optical/Dental. excess_over_ceiling then holds whatever
            # of the claim was NOT reimbursed.
            # ceiling_allowed: what the ceiling alone would let this claim
            # reimburse, in the claim's own terms (net for Medical/Hospital/
            # HMO, before tax for Optical/Dental/Medical Allowance) -- the
            # yardstick for the Adjustments & Excess report: reimbursed
            # MORE than this = excess (excess_reimbursed); reimbursed LESS
            # than this (an "other amount" below it) = under_reimbursed.
            if bt == BenefitType.HMO_PREMIUM.value:
                ceiling_allowed = net_allowable
            elif bt in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
                ceiling_allowed = net_reimbursable
            else:
                ceiling_allowed = capped
            under_reimbursed = Decimal("0")
            excess_reimbursed = Decimal("0")
            has_override = claim.id in overrides
            custom = overrides.get(claim.id)
            if has_override and (custom is not None or excess_over_ceiling > 0):
                if bt == BenefitType.HMO_PREMIUM.value:
                    target = gross if custom is None else min(_d(custom), gross)
                    excess_reimbursed = max(target - net_allowable, Decimal("0"))
                    net_allowable = target
                    capped = (target * (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                    tax_amount = (capped - net_allowable).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                    nontaxable = Decimal("0")
                    taxable = net_allowable
                    net_reimbursable = net_allowable
                    reportable_claim = net_allowable
                    excess_over_ceiling = gross - target
                elif bt in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
                    target = net_claimed if custom is None else min(_d(custom), net_claimed)
                    excess_reimbursed = max(target - net_reimbursable, Decimal("0"))
                    net_reimbursable, tax_amount, nontaxable, taxable, capped = _full_medical_hospital_split(
                        target, pool_for_this_claim, rate
                    )
                    reportable_claim = net_reimbursable + tax_amount
                    excess_over_ceiling = net_claimed - target
                else:
                    target = gross if custom is None else min(_d(custom), gross)
                    excess_reimbursed = max(target - capped, Decimal("0"))
                    capped = target
                    nontaxable = min(capped, max(remaining_pool, Decimal("0")))
                    taxable = capped - nontaxable
                    tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                    net_reimbursable = (capped - tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                    reportable_claim = capped
                    excess_over_ceiling = gross - target
                under_reimbursed = max(ceiling_allowed - target, Decimal("0"))

            results[claim.id] = {
                "excess_reimbursed": float(excess_reimbursed),
                "ceiling_allowed": float(ceiling_allowed),
                "under_reimbursed": float(under_reimbursed),
                "gross_claimed": float(gross),
                "allowable_claim": float(reportable_claim),
                "excess_over_ceiling": float(excess_over_ceiling),
                "nontaxable_portion": float(nontaxable),
                "taxable_portion": float(taxable),
                "tax_amount": float(tax_amount),
                "net_reimbursable": float(net_reimbursable),
                "display_mode": BenefitType(bt).display_mode,
                # What this claim actually uses up of its shared/category
                # ceiling -- equal to allowable_claim for every type except
                # HMO Premium (net units) -- includes this claim's own tax
                # for Medical/Hospital (see _medical_hospital_split), which
                # is what lets it correctly reduce the ceiling room left for
                # the next claim, chronologically, below.
                "ceiling_consumed": float(capped),
                # Ceiling headroom immediately before/after this claim was
                # counted, in chronological order -- shown on the Hospital/
                # Medical claim detail pages so Audit can see the ceiling
                # impact of approving this one claim without cross-checking
                # the Employee Ledger. None for a benefit type with no
                # ceiling of its own (Medical Allowance).
                "ceiling_available_before": float(before) if before is not None else None,
                "ceiling_available_after": (float(before - capped) if before is not None else None),
            }

        ceiling_info[claim.id] = {
            "ceiling_consumed": capped,
            "ceiling_available_before": before,
            "ceiling_available_after": (before - capped) if before is not None else None,
        }

        if bt == BenefitType.OPTICAL.value:
            ceiling_used[BenefitType.OPTICAL.value] += capped
        elif bt == BenefitType.DENTAL.value:
            ceiling_used[BenefitType.DENTAL.value] += capped
        elif bt in SHARED_GROUP:
            ceiling_used["shared"] += capped

        remaining_pool -= nontaxable

    pool_summary = {
        "deminimis_pool_ceiling": float(_d(config.deminimis_pool_ceiling)),
        # Replaying a locked claim's own frozen pool draw (above) can push
        # the running total negative -- e.g. it was computed before an
        # earlier-filed claim existed and is now frozen, per the freeze
        # policy, at a draw the pool can no longer actually cover. Every
        # individual claim's own nontaxable draw is already floored at 0
        # (see the min(..., max(remaining_pool, 0)) calls above), so this
        # only clamps the summary figure shown to users -- it never lets a
        # negative pool silently grant more non-taxable room to anyone.
        "deminimis_pool_remaining": float(max(remaining_pool, Decimal("0"))),
    }
    return ceiling_info, results, ceiling_used, pool_summary


def _apply_prior_year_pool_overrides(claims, config, tax_rate, locked_ids, active_claims, ceiling_info, results):
    """Ceiling is genuinely claim_year-scoped, so the merged pass above
    (already run over `claims` = one claim_year's group, using `config`) got
    every claim's ceiling figures right. The de-minimis POOL, though, is
    scoped to whichever calendar year a claim was actually FILED in
    (reporting_year) per the module docstring -- identical to claim_year for
    the overwhelming majority of claims, but different for a prior-year
    charge (BenefitType.allows_prior_year_charge), which draws on the pool
    of the year it was filed in, not the year it's charged to. The primary
    pass above assumed everyone shared claim_year's own pool; this corrects
    just the (rare) claims where that assumption was wrong.

    active_claims: this employee's FULL non-cancelled claim list (any
    claim_year) -- needed to find prior-year-charge siblings elsewhere
    already drawing on the same reporting_year's pool.

    Mutates `results` in place for the affected claims (pool-dependent
    figures only -- allowable_claim, excess_over_ceiling, nontaxable/taxable
    portions, tax_amount, net_reimbursable). ceiling_consumed and the
    ceiling_available_before/after already recorded in `ceiling_info` are
    deliberately left as the primary pass computed them: re-deriving them
    here too would require re-running the whole claim_year chronologically
    with a per-claim pool-year swap baked in, for a scenario rare enough
    that this narrower, documented approximation is the pragmatic choice.
    """
    from app.models import BenefitConfig
    from app.excess import reimbursement_overrides

    rate = _d(tax_rate)
    overrides = reimbursement_overrides([c.id for c in claims])
    prior_year_claims = [
        c for c in claims
        if c.id not in locked_ids and c.id in results and c.reporting_year != c.effective_ceiling_year
    ]
    for claim in prior_year_claims:
        reporting_year = claim.reporting_year
        # A prior-year charge filed in a year Admin never configured at all
        # is an edge case that shouldn't come up in practice (it'd mean
        # ceilings/pool were never set up for the year claims are actively
        # being filed in) -- fall back to this claim_year's own config
        # rather than crashing the whole recompute over it.
        pool_config = BenefitConfig.query.filter_by(effective_year=reporting_year).first() or config

        already_drawn = sum(
            (
                _d((c.tax_snapshot or {}).get("nontaxable_portion", 0))
                for c in active_claims
                if c.id != claim.id and c.reporting_year == reporting_year and c.tax_snapshot is not None
            ),
            Decimal("0"),
        )
        pool_available = max(_d(pool_config.deminimis_pool_ceiling) - already_drawn, Decimal("0"))

        gross = _d(claim.amount_claimed)
        before = ceiling_info[claim.id]["ceiling_available_before"]
        ceiling_available = _d(before) if before is not None else None
        capped = _d(ceiling_info[claim.id]["ceiling_consumed"])

        if claim.benefit_type in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
            # Same one-time unwind as the primary pass (see its MEDICAL/
            # HOSPITAL branch) -- amount_claimed is a worst-case-taxable
            # figure baked in at entry, not the raw net claim.
            net_claimed = (gross / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            # Same apply_deminimis opt-out as the primary pass -- missed here
            # originally, so a prior-year-charged claim with the exemption
            # unchecked still silently drew on the pool (this branch is the
            # only place a prior-year charge's pool-dependent figures are
            # actually produced; the primary pass's own gate above never
            # touches these claims' results, see the locked_ids filter this
            # function is called with).
            pool_for_this_claim = pool_available if getattr(claim, "apply_deminimis", True) else Decimal("0")
            net_reimbursable, tax_amount, nontaxable, taxable, excess_over_ceiling, _capped = _medical_hospital_split(
                net_claimed, ceiling_available, pool_for_this_claim, rate
            )
            custom = overrides.get(claim.id)
            results[claim.id]["ceiling_allowed"] = float(net_reimbursable)
            results[claim.id]["under_reimbursed"] = 0.0
            if claim.id in overrides and (custom is not None or excess_over_ceiling > 0):
                target = net_claimed if custom is None else min(_d(custom), net_claimed)
                results[claim.id]["excess_reimbursed"] = float(max(target - net_reimbursable, Decimal("0")))
                results[claim.id]["under_reimbursed"] = float(max(net_reimbursable - target, Decimal("0")))
                net_reimbursable, tax_amount, nontaxable, taxable, _capped = _full_medical_hospital_split(
                    target, pool_for_this_claim, rate
                )
                excess_over_ceiling = net_claimed - target
            reportable_claim = net_reimbursable + tax_amount
        else:
            nontaxable = min(capped, pool_available)
            taxable = capped - nontaxable
            tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            net_reimbursable = (capped - tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
            reportable_claim = capped
            excess_over_ceiling = gross - reportable_claim

        entry = results[claim.id]
        entry["allowable_claim"] = float(reportable_claim)
        entry["excess_over_ceiling"] = float(excess_over_ceiling)
        entry["nontaxable_portion"] = float(nontaxable)
        entry["taxable_portion"] = float(taxable)
        entry["tax_amount"] = float(tax_amount)
        entry["net_reimbursable"] = float(net_reimbursable)


def compute_tax_for_employee_year(claims, config, tax_rate, locked_ids=None):
    """Pure computation, no DB access.

    claims: iterable of objects with .id, .benefit_type, .amount_claimed, .prepared_at
    config: object with optical_ceiling, dental_ceiling,
            shared_medical_hospital_hmo_ceiling, deminimis_pool_ceiling
    tax_rate: fraction, e.g. Decimal('0.20') for 20%
    locked_ids: optional set of claim ids whose figures are already final (audited
        or paid) and must be treated as fixed. Their existing tax_snapshot is
        replayed to advance the running ceiling/pool totals -- so later claims
        still see the correct remaining capacity -- but no new result is
        produced for them, so the caller must not overwrite their stored
        snapshot.

    Runs the merged ceiling+pool pass (see module docstring and
    _compute_ceiling_and_pool_pass) against the SAME claims/config --
    correct whenever every claim in the group is charged to and filed in the
    same year, which recalc_employee_year guarantees before calling this
    directly (see there for how a prior-year charge, where those two years
    differ, is handled instead).

    Returns a dict keyed by claim.id -> result dict (only for non-locked claims),
    plus a '_summary' key.
    """
    locked_ids = locked_ids or set()
    _ceiling_info, results, ceiling_used, pool_summary = _compute_ceiling_and_pool_pass(claims, config, tax_rate, locked_ids)
    results["_summary"] = {
        **pool_summary,
        "optical_used": float(ceiling_used[BenefitType.OPTICAL.value]),
        "dental_used": float(ceiling_used[BenefitType.DENTAL.value]),
        "shared_used": float(ceiling_used["shared"]),
        "optical_ceiling": float(_d(config.optical_ceiling)),
        "dental_ceiling": float(_d(config.dental_ceiling)),
        "shared_ceiling": float(_d(config.shared_medical_hospital_hmo_ceiling)),
    }
    return results


def ledger_summary_for_employee(employee, claim_year, config):
    """Read-only summary for the Employee Ledger screen: per-benefit-type totals
    and remaining balance, plus the overall de-minimis pool position. Does not
    persist anything.

    Three different claim sets are in play here:
    - "reported" claims (reporting_year == claim_year) drive the per-category
      totals table, using each claim's own already-computed tax_snapshot.
    - "effective" claims (effective_ceiling_year == claim_year, which is just
      claim_year itself) are the set that actually consumes claim_year's
      category CEILINGS -- may include claims filed in a *later* year but
      chargeable back to claim_year, and excludes this year's own claims that
      are chargeable to an earlier year. Drives optical/dental/shared_used.
    - "reporting" claims (reporting_year == claim_year, same filter as
      "reported" above, named separately because it's used for a different
      purpose here) are the set that actually draws on claim_year's shared
      DE-MINIMIS POOL -- per the module docstring, the pool follows the
      filing year, not the charged year, so this is a different group from
      "effective" whenever a prior-year charge is in play. Drives the pool
      ceiling/remaining figures.

    Each by_type row's combined Gross/Tax/Net (and shared_group_totals')
    still comes from the full "reported" set above -- unchanged, so every
    other caller of this function keeps seeing the same figures. Each row
    additionally carries "prior_year" and "current_year" dicts with the
    same fields, splitting the reported claims by Claim.is_prior_year_charge
    -- the two always sum back to the row's own combined total. Only
    prior_year claims consumed some OTHER year's ceiling (see "effective"
    above); the Employee Ledger uses this split to show the two as separate
    line items instead of one blended total that doesn't reconcile against
    Ceiling/Available.
    """
    # Chargeable-to-Office Hospital claims never touch the ceiling/pool (see
    # _office_charged_snapshot) -- they get their own table on the Employee
    # Ledger (employees/routes.py) instead of feeding into by_type/summary
    # here, since they'd otherwise inflate Hospital's Gross/Net totals with
    # figures that were never actually ceiling-relevant.
    active_claims = [c for c in employee.claims if c.status != ClaimStatus.CANCELLED.value and not c.is_chargeable_to_office]
    reported_claims = [c for c in active_claims if c.reporting_year == claim_year]
    effective_claims = [c for c in active_claims if c.effective_ceiling_year == claim_year]
    reporting_claims = reported_claims  # same filter, see docstring -- kept as a separate name for clarity below

    # Within reported_claims (filed in claim_year), is_prior_year_charge
    # splits out the ones actually charged to an EARLIER year's ceiling/pool
    # (claim.claim_year < claim_year, since reporting_year == claim_year
    # here by construction) -- surfaced as each row's "prior_year" figures
    # below so the Employee Ledger can show that a filed-this-year total
    # includes amounts that don't touch this year's own ceiling, rather than
    # silently blending the two the way the combined total alone would.
    prior_year_reported_claims = [c for c in reported_claims if c.is_prior_year_charge]
    current_year_reported_claims = [c for c in reported_claims if not c.is_prior_year_charge]

    # Read-only: never force-recomputes anything, so every claim that already
    # has a stored snapshot is simply replayed (see the freeze policy in the
    # module docstring) -- only a brand-new, never-yet-computed claim would
    # produce a fresh (unused, since we only need pool_summary/ceiling_used
    # here) result.
    ceiling_locked_ids = {c.id for c in effective_claims if c.tax_snapshot is not None}
    _ceiling_info, _ceiling_results, ceiling_used, _ceiling_pool_summary = _compute_ceiling_and_pool_pass(
        effective_claims, config, employee.tax_rate, ceiling_locked_ids
    )

    # Every claim here already has a stored tax_snapshot (a claim is computed
    # the moment it's first created -- see the freeze policy in the module
    # docstring), so this second call is pure replay too: only its
    # pool_summary is actually used below, over reporting_claims' own scope
    # (see the docstring above on why this can differ from effective_claims).
    _pool_ceiling_info, _pool_results, _pool_ceiling_used, pool_summary = _compute_ceiling_and_pool_pass(
        reporting_claims, config, employee.tax_rate,
        locked_ids={c.id for c in reporting_claims},
    )

    summary = {
        **pool_summary,
        "optical_used": float(ceiling_used[BenefitType.OPTICAL.value]),
        "dental_used": float(ceiling_used[BenefitType.DENTAL.value]),
        "shared_used": float(ceiling_used["shared"]),
        "optical_ceiling": float(_d(config.optical_ceiling)),
        "dental_ceiling": float(_d(config.dental_ceiling)),
        "shared_ceiling": float(_d(config.shared_medical_hospital_hmo_ceiling)),
    }

    labels = dict(BenefitType.choices())
    by_type = {
        bt.value: {
            "label": labels[bt.value], "gross": 0.0, "allowable": 0.0, "ceiling_consumed": 0.0,
            "tax": 0.0, "net": 0.0, "count": 0, "excess_over_ceiling": 0.0,
        }
        for bt in BenefitType
    }
    for claim in reported_claims:
        snap = claim.tax_snapshot or {}
        row = by_type[claim.benefit_type]
        row["gross"] += snap.get("gross_claimed", 0.0)
        row["allowable"] += snap.get("allowable_claim", 0.0)
        # ceiling_consumed is the true tax-inclusive total for every benefit
        # type, including HMO Premium -- unlike allowable_claim, which HMO
        # deliberately reports in net units (see tax.py's HMO branch). This
        # is what the ledger's "Gross Claimed" column should show.
        row["ceiling_consumed"] += snap.get("ceiling_consumed", snap.get("allowable_claim", 0.0))
        row["tax"] += snap.get("tax_amount", 0.0)
        row["net"] += snap.get("net_reimbursable", 0.0)
        row["count"] += 1
        # What was posted/claimed but never reimbursed because it exceeded
        # the ceiling -- computed and stored on every claim's own
        # tax_snapshot already (see compute_tax_for_employee_year), just not
        # previously surfaced on the Employee Ledger.
        row["excess_over_ceiling"] += snap.get("excess_over_ceiling", 0.0)

    # Same fields as each by_type row's own combined totals above, split into
    # "prior_year" (claims charged to an earlier year's ceiling) and
    # "current_year" (everything else reported this year) -- together they
    # always sum back to the row's own combined gross/tax/net/count, so the
    # Employee Ledger can show either the two as separate line items or the
    # single blended total, without the two ever needing to be reconciled
    # against each other.
    def _accumulate(claims):
        totals = {
            bt.value: {"ceiling_consumed": 0.0, "tax": 0.0, "net": 0.0, "count": 0, "excess_over_ceiling": 0.0}
            for bt in BenefitType
        }
        for claim in claims:
            snap = claim.tax_snapshot or {}
            row = totals[claim.benefit_type]
            row["ceiling_consumed"] += snap.get("ceiling_consumed", snap.get("allowable_claim", 0.0))
            row["tax"] += snap.get("tax_amount", 0.0)
            row["net"] += snap.get("net_reimbursable", 0.0)
            row["count"] += 1
            row["excess_over_ceiling"] += snap.get("excess_over_ceiling", 0.0)
        return totals

    prior_year_totals = _accumulate(prior_year_reported_claims)
    current_year_totals = _accumulate(current_year_reported_claims)
    for bt in BenefitType:
        by_type[bt.value]["prior_year"] = prior_year_totals[bt.value]
        by_type[bt.value]["current_year"] = current_year_totals[bt.value]

    ceilings = {
        BenefitType.OPTICAL.value: summary["optical_ceiling"],
        BenefitType.DENTAL.value: summary["dental_ceiling"],
        BenefitType.MEDICAL.value: summary["shared_ceiling"],
        BenefitType.HOSPITAL.value: summary["shared_ceiling"],
        BenefitType.HMO_PREMIUM.value: summary["shared_ceiling"],
    }
    used_for_ceiling = {
        BenefitType.OPTICAL.value: summary["optical_used"],
        BenefitType.DENTAL.value: summary["dental_used"],
        BenefitType.MEDICAL.value: summary["shared_used"],
        BenefitType.HOSPITAL.value: summary["shared_used"],
        BenefitType.HMO_PREMIUM.value: summary["shared_used"],
    }
    for bt in BenefitType:
        row = by_type[bt.value]
        if bt.value in ceilings:
            row["ceiling"] = ceilings[bt.value]
            row["available"] = max(ceilings[bt.value] - used_for_ceiling[bt.value], 0.0)
        else:
            row["ceiling"] = None  # Medical Allowance: no reimbursement ceiling
            row["available"] = None

    # Medical/Hospital/HMO Premium (SHARED_GROUP) share one ceiling, so
    # showing the same ceiling/available figure on all three of their rows
    # is correct individually but reads as if there's 3x the room actually
    # left, and a naive sum of "Available" across the whole table would
    # triple-count it. This is the one combined row the Employee Ledger
    # shows instead -- Claims/Gross/Tax/Net summed across the three, with
    # the shared ceiling/available carried once, not per member.
    shared_group_totals = {
        "label": "Medical & Healthcare Benefits",
        "gross": sum(by_type[bt]["ceiling_consumed"] for bt in SHARED_GROUP),
        "tax": sum(by_type[bt]["tax"] for bt in SHARED_GROUP),
        "net": sum(by_type[bt]["net"] for bt in SHARED_GROUP),
        "count": sum(by_type[bt]["count"] for bt in SHARED_GROUP),
        "excess_over_ceiling": sum(by_type[bt]["excess_over_ceiling"] for bt in SHARED_GROUP),
        "ceiling": summary["shared_ceiling"],
        "available": max(summary["shared_ceiling"] - summary["shared_used"], 0.0),
        "prior_year": {
            "ceiling_consumed": sum(by_type[bt]["prior_year"]["ceiling_consumed"] for bt in SHARED_GROUP),
            "tax": sum(by_type[bt]["prior_year"]["tax"] for bt in SHARED_GROUP),
            "net": sum(by_type[bt]["prior_year"]["net"] for bt in SHARED_GROUP),
            "count": sum(by_type[bt]["prior_year"]["count"] for bt in SHARED_GROUP),
            "excess_over_ceiling": sum(by_type[bt]["prior_year"]["excess_over_ceiling"] for bt in SHARED_GROUP),
        },
        "current_year": {
            "ceiling_consumed": sum(by_type[bt]["current_year"]["ceiling_consumed"] for bt in SHARED_GROUP),
            "tax": sum(by_type[bt]["current_year"]["tax"] for bt in SHARED_GROUP),
            "net": sum(by_type[bt]["current_year"]["net"] for bt in SHARED_GROUP),
            "count": sum(by_type[bt]["current_year"]["count"] for bt in SHARED_GROUP),
            "excess_over_ceiling": sum(by_type[bt]["current_year"]["excess_over_ceiling"] for bt in SHARED_GROUP),
        },
    }

    return {"by_type": by_type, "summary": summary, "shared_group_totals": shared_group_totals}


def recalc_employee_year(employee, effective_year, config, force_claim_ids=None, preloaded_claims=None):
    """DB-facing helper: recompute and write tax_snapshot onto every unlocked
    Claim whose claim_year (benefit year) matches effective_year -- i.e. every
    claim that actually draws on this year's category CEILINGS. Its DE-MINIMIS
    POOL draw may instead be shared with claims of a DIFFERENT claim_year that
    happen to have been filed the same calendar year (see the two-grouping
    note further down) -- so this can also end up writing a fresh snapshot
    conceptually "for" another year's pool group, though never for a claim
    outside this claim_year. Cancelled claims are excluded entirely, freeing
    up the ceiling/pool space they used to occupy for whatever NEW claim gets
    posted after them (this is the one place cancelling something still has a
    real effect -- see the freeze policy below for what it does NOT do). Does
    not commit -- caller controls the transaction. Always returns None (no
    caller uses the return value; a single combined summary wouldn't even
    make sense once the pool spans a different claim grouping than the
    ceiling -- use ledger_summary_for_employee for a display-ready summary).

    Freeze policy: a claim is locked the moment it has ANY stored
    tax_snapshot -- not just once it reaches AUDITED. In practice this means
    a claim's figures are computed exactly once, at the moment it's first
    submitted, using whatever ceiling/pool room every other already-submitted
    claim's frozen figures say is left; after that, nothing else that happens
    to any OTHER claim for this employee/year -- a new submission, a
    correction, a cancellation -- ever touches it again. Every locked claim's
    existing snapshot is still replayed here (not overwritten) purely to keep
    the running ceiling/pool totals correct for whichever claim in THIS call
    isn't locked. HARD_LOCKED_STATUSES claims are always locked regardless of
    force_claim_ids. If a cancellation elsewhere means a claim's frozen
    figures no longer match what they'd be if freely recomputed today, that
    gap is deliberately NOT auto-corrected here -- see
    detect_adjustment_gaps().

    force_claim_ids: ids that should be recomputed even though they already
    have a snapshot -- used by the checker/audit/admin-edit routes for the
    one claim currently being directly, deliberately corrected right now, so
    its own just-made correction is reflected before it freezes again.

    preloaded_claims: skips the expire-and-lazy-load below in favor of this
    employee's slice of a batch-fetched claims list, for callers processing
    many employees in one request (e.g. the Medical Allowance/HMO Premium
    batch route) -- one query for everyone instead of one per employee,
    which on Vercel's per-request network latency to Neon is the difference
    between seconds and minutes for a 100+-employee batch. Caller is
    responsible for making sure it's actually fresh (includes anything just
    flushed this same request), and that it holds this employee's FULL
    non-cancelled claim list (any benefit type, any claim_year) -- not just
    the claims relevant to whatever this particular batch is submitting --
    since the reporting-year pool pass below needs to see every pool-sharing
    sibling, not only the ones this call's claim_year group contains. Both
    existing preloaded_claims callers already fetch exactly that.

    The primary pass (_compute_ceiling_and_pool_pass) is scoped to this
    claim_year (effective_year) group, and gets CEILING right for every
    claim in it -- ceiling is genuinely claim_year-scoped. The DE-MINIMIS
    POOL, though, is scoped to whichever calendar year each claim was
    actually FILED in (reporting_year) -- for an ordinary same-year claim
    that's identical to effective_year (so the primary pass already has the
    pool right too), but a claim filed this year and chargeable to an
    earlier claim_year draws on THAT filing year's pool instead, shared
    chronologically with every other claim actually filed that year. A
    second, narrower pass (_apply_prior_year_pool_overrides) corrects just
    those (rare) claims' pool-dependent figures afterward. Medical Allowance
    and HMO Premium can never be prior-year-charged (see
    BenefitType.allows_prior_year_charge), so for the preloaded_claims batch
    route reporting_year always equals effective_year and this never
    triggers an extra DB round trip -- it's a pure in-memory filter of the
    same preloaded list.
    """
    force_claim_ids = force_claim_ids or set()
    if preloaded_claims is not None:
        source = preloaded_claims
    else:
        # employee.claims may already be cached from an earlier read this
        # same request (e.g. a ceiling-availability check run before a new
        # claim was created) -- expire it so this always sees any claim(s)
        # just flushed, rather than silently omitting them from the
        # recompute.
        session = object_session(employee)
        if session is not None:
            session.expire(employee, ["claims"])
        source = employee.claims

    active_claims = [c for c in source if c.status != ClaimStatus.CANCELLED.value]

    # Chargeable-to-Office Hospital claims are carved out before the engine
    # ever sees them -- see _office_charged_snapshot.
    for c in active_claims:
        if c.is_chargeable_to_office and c.effective_ceiling_year == effective_year:
            c.tax_snapshot = _office_charged_snapshot(c)
    active_claims = [c for c in active_claims if not c.is_chargeable_to_office]

    claims = [c for c in active_claims if c.effective_ceiling_year == effective_year]
    if not claims:
        return None

    locked_ids = {
        c.id for c in claims
        if c.status in HARD_LOCKED_STATUSES
        or (c.tax_snapshot is not None and c.id not in force_claim_ids)
    }
    ceiling_info, results, _ceiling_used, _pool_summary = _compute_ceiling_and_pool_pass(
        claims, config, employee.tax_rate, locked_ids
    )
    _apply_prior_year_pool_overrides(
        claims, config, employee.tax_rate, locked_ids, active_claims, ceiling_info, results
    )
    for claim in claims:
        if claim.id in results:
            claim.tax_snapshot = results[claim.id]
    return None


def detect_adjustment_gaps(employee, effective_year, config):
    """Read-only: for every non-cancelled claim in this employee/year, compares
    its frozen tax_snapshot (what's actually on file, and was actually paid)
    against what the de-minimis/ceiling allocation would be if the whole year
    were freely recomputed right now with nothing locked -- i.e. honoring
    every cancellation and correction made since each claim's own figures
    froze. Does not persist anything; purely for the Adjustments window and
    Dashboard to surface a gap for the tax compliance officer (Admin) to
    review and, if warranted, book as a BenefitAdjustment.

    Returns a list of dicts (empty if nothing has drifted), one per claim
    whose net_reimbursable OR tax_amount differs from its frozen figure by 1
    centavo or more: {claim, frozen, fresh, delta_net_reimbursable,
    delta_tax_amount, tax_only}.

    delta_net_reimbursable = fresh - frozen is the ONE figure that matters for
    the CASH side of an adjustment -- positive means the claim would now be
    entitled to MORE net benefit than it was actually paid (additional
    reimbursement due); negative means it was actually paid MORE than it
    would now be entitled to (excess benefit to recover). net_reimbursable
    already reflects both the ceiling and pool passes for every benefit type,
    so this single delta fully captures the cash impact -- delta_tax_amount
    must never be added on top of delta_net_reimbursable when booking a cash
    adjustment_amount.

    tax_only=True marks a claim whose delta_net_reimbursable is zero but
    whose delta_tax_amount is not: only possible for Medical/Hospital/HMO
    Premium, where tax is a separate additive ceiling charge rather than
    something subtracted from net_reimbursable, so a pool/ceiling
    reallocation can shift how much of the claim is taxable without changing
    what the employee was actually paid. There's nothing to pay or recover
    from the employee in this case, but the employee's withholding-tax
    liability still moved -- the tax compliance officer may still want that
    recorded for BIR remittance reconciliation, even though it never becomes
    a payroll-facing adjustment_amount.

    The "freely recomputed" simulation follows the same two-grouping split as
    recalc_employee_year: CEILING is freely recomputed within this claim_year
    group only; the DE-MINIMIS POOL simulation additionally reaches into any
    OTHER claim_year's claims that share a reporting_year with one of this
    group's claims (a prior-year charge) -- but only to replay THEIR already-
    frozen figures as fixed inputs, never to flag or recompute a gap for them
    (they get their own turn when detect_all_adjustment_gaps loops their own
    claim_year).
    """
    active_claims = [c for c in employee.claims if c.status != ClaimStatus.CANCELLED.value and not c.is_chargeable_to_office]
    claims = [c for c in active_claims if c.effective_ceiling_year == effective_year]
    if not claims:
        return []

    ceiling_info, fresh_results, _ceiling_used, _pool_summary = _compute_ceiling_and_pool_pass(
        claims, config, employee.tax_rate, locked_ids=set()
    )
    _apply_prior_year_pool_overrides(
        claims, config, employee.tax_rate, set(), active_claims, ceiling_info, fresh_results
    )

    gaps = []
    for claim in claims:
        frozen = claim.tax_snapshot
        fresh = fresh_results.get(claim.id)
        if not frozen or not fresh:
            continue
        delta_net = round(fresh["net_reimbursable"] - frozen.get("net_reimbursable", 0), 2)
        delta_tax = round(fresh["tax_amount"] - frozen.get("tax_amount", 0), 2)
        # A claim can show a nonzero delta_tax (its taxable/nontaxable split
        # shifted) with delta_net == 0 -- e.g. a Medical/Hospital/HMO claim
        # whose ceiling-capped reimbursable amount, and therefore
        # net_reimbursable, didn't change even though which portion of it is
        # taxable did. That's nothing to pay or recover, so it's not a cash
        # gap -- but it's still surfaced, tagged tax_only, so the tax
        # compliance officer can record the corrected withholding-tax figure
        # (see the docstring above).
        if abs(delta_net) < 0.01 and abs(delta_tax) < 0.01:
            continue
        gaps.append({
            "claim": claim,
            "frozen": frozen,
            "fresh": fresh,
            "delta_net_reimbursable": delta_net,
            "delta_tax_amount": delta_tax,
            "tax_only": abs(delta_net) < 0.01,
        })
    return gaps


def detect_all_adjustment_gaps(exclude_pairs=None):
    """DB-facing: runs detect_adjustment_gaps() across every employee and
    every effective_ceiling_year that has at least one non-cancelled claim on
    file. Used by the Claims Workspace Adjustments tab and the Dashboard's
    Needs Attention count -- both need the same full scan, so it lives here
    rather than duplicated in each blueprint.

    exclude_pairs: a set of (claim_id, tax_only) tuples to skip, e.g. ones
    that already have a non-cancelled BenefitAdjustment of that SAME kind
    booked -- the caller passes this in (rather than this function querying
    BenefitAdjustment itself) to keep app.tax free of any dependency on
    when/whether that table exists. Keyed by kind, not just claim_id: a cash
    (Reimbursable/Chargeable) correction and a tax-only correction are
    independent slots on the same claim, so a routine tax-only entry already
    on file must never suppress a later, genuinely different cash gap on
    that same claim (or vice versa) -- see create_adjustment's own
    same-kind duplicate check for the other half of this rule.
    """
    from app.models import BenefitConfig, Employee

    exclude_pairs = exclude_pairs or set()
    gaps = []
    config_by_year = {}
    for employee in Employee.query.all():
        years = {
            c.effective_ceiling_year for c in employee.claims
            if c.status != ClaimStatus.CANCELLED.value
        }
        for year in years:
            if year not in config_by_year:
                config_by_year[year] = BenefitConfig.query.filter_by(effective_year=year).first()
            config = config_by_year[year]
            if not config:
                continue
            for gap in detect_adjustment_gaps(employee, year, config):
                if (gap["claim"].id, gap["tax_only"]) in exclude_pairs:
                    continue
                gaps.append(gap)
    return gaps
