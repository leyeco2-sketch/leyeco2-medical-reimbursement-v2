"""De-minimis / non-taxable benefit allocation engine.

Model (confirmed with the user):
- Per-benefit reimbursement ceilings cap how much of a claim is payable at all:
  Optical has its own ceiling, Dental has its own ceiling, and Medical + Hospital +
  HMO Premium share one combined ceiling (tax-inclusive). Medical Allowance has no
  reimbursement ceiling of its own in this model. Ceiling consumption is locked in
  strictly by POSTING ORDER (prepared_at, then id) -- whichever claim was actually
  submitted first gets first claim on the ceiling, regardless of benefit type. Once
  a claim has consumed ceiling room, no LATER-posted claim (of any benefit type,
  including a higher-priority one) can ever retroactively reduce it; the only way
  that room comes back is if the claim itself is cancelled. This is intentionally
  different from the de-minimis pool below, which still runs on benefit-type
  priority -- the two are computed in separate passes (see compute_tax_for_employee_year).
- Separately, each employee has ONE de-minimis "pool" ceiling per year. The pool
  is not a benefit in its own right -- it's purely the base used to determine how
  much of an actually-claimed benefit's (already ceiling-capped) allowable amount
  is non-taxable, and it can only be drawn against once per year, starting with
  whichever benefit is claimed first in priority order:
    1. Medical Allowance
    2. Optical & Dental
    3. Medical & Hospitalization (tied -- whichever was actually filed first)
    4. HMO Premium
  Whatever allowable amount doesn't fit in the remaining pool is taxable. HMO
  Premium is exempt from the pool entirely -- it never draws on it, and its
  full allowable amount is always taxable, regardless of how much pool is
  still unused. It still shares the ceiling with Medical/Hospital above;
  only its de-minimis treatment is different.
- HMO Premium, Medical, and Hospital claims are all entered tax-exclusive:
  the employee's net pay is exactly the (ceiling-capped, pool-adjusted) claim
  amount, and tax is a straight rate% markup added on top of it rather than
  deducted from it (tax = net * rate, gross-up = net * (1 + rate)). Medical
  and Hospital's Amount Claimed already has this markup baked in at entry
  (see compute_gross_benefit in app/prescriptions.py), so this engine unwinds
  it back to the net figure before applying the de-minimis pool -- otherwise
  the pre-marked-up figure would get taxed a second time. HMO Premium is
  exempt from the pool (always 100% taxable) so its version of this needs no
  unwind-then-pool-split step; Medical/Hospital do the full unwind -> pool
  split -> re-markup-the-taxable-slice sequence (see the MEDICAL/HOSPITAL
  branch below). Optical, Dental, and Medical Allowance are NOT grossed up
  at entry -- their raw claimed amount is already tax-inclusive, so they
  keep the simpler tax_amount = taxable * rate extraction applied directly
  to the claimed figure.
- "Chargeable to a prior year" is not a benefit category of its own -- it's what
  happens when Claim.claim_year (the benefit year) is earlier than the calendar
  year the claim was actually filed in (Claim.reporting_year, from prepared_at).
  Such a claim is still reported under the year it was filed, but its
  ceiling/pool math runs against claim_year instead -- see
  Claim.effective_ceiling_year and recalc_employee_year below.

The engine recomputes the *entire* year for an employee every time it runs
(rather than incrementally) -- but as of the freeze policy below, it only
ever actually *writes* a new result for a claim that has never been computed
before, or one explicitly named in force_claim_ids. Every other claim in the
sweep is replayed from its existing stored snapshot purely to keep the
running ceiling/pool totals correct for whoever comes next; its own figures
are left untouched. See recalc_employee_year and detect_adjustment_gaps.

Freeze policy: once a claim has a stored tax_snapshot, it is final -- adding,
correcting, or cancelling some OTHER claim for the same employee/year must
never silently change it, even if that other claim was earlier in posting/
priority order and its cancellation would, in principle, free up ceiling/pool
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


def _priority_key(claim):
    prepared_at = getattr(claim, "prepared_at", None) or datetime.min
    return (BenefitType(claim.benefit_type).priority, prepared_at, getattr(claim, "id", 0) or 0)


def _chronological_key(claim):
    prepared_at = getattr(claim, "prepared_at", None) or datetime.min
    return (prepared_at, getattr(claim, "id", 0) or 0)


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

    Runs in two passes, deliberately in different orders (see module docstring):

    1. Ceiling capping, in POSTING order (prepared_at, then id). Whatever a
       claim's category ceiling has room for at the moment it's posted is
       locked in right there -- a claim filed later, of any benefit type,
       can never reach back and shrink an earlier claim's already-capped
       amount. This produces each claim's `ceiling_consumed` (its raw
       ceiling-capped gross, in gross/tax-inclusive units).

    2. De-minimis pool + tax, in benefit-TYPE-priority order (Medical
       Allowance -> Optical & Dental -> Medical & Hospitalization -> HMO
       Premium), using each claim's `ceiling_consumed` from pass 1 as its
       starting point. This is the original priority waterfall, unchanged.

    Returns a dict keyed by claim.id -> result dict (only for non-locked claims),
    plus a '_summary' key.
    """
    locked_ids = locked_ids or set()
    rate = _d(tax_rate)

    # ---------- Pass 1: ceiling capping, strict posting order ----------
    chronological = sorted(claims, key=_chronological_key)
    ceiling_used = {
        BenefitType.OPTICAL.value: Decimal("0"),
        BenefitType.DENTAL.value: Decimal("0"),
        "shared": Decimal("0"),
    }
    ceiling_capped = {}
    ceiling_before = {}
    ceiling_after = {}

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

        if claim.id in locked_ids:
            # Frozen: replay its already-final ceiling consumption so later
            # (chronologically) claims still see the correct remaining room.
            snap = claim.tax_snapshot or {}
            capped = _d(snap.get("ceiling_consumed", snap.get("allowable_claim", 0)))
        else:
            gross = _d(claim.amount_claimed)
            if bt == BenefitType.HMO_PREMIUM.value:
                # HMO's claimed amount is the net input -- the ceiling is
                # charged the full grossed-up total (net + tax), not the net
                # claim itself, before any capping. Quantized immediately,
                # matching every other money figure in this module (pass 2
                # below), so a fractional tax_rate (e.g. 12.34%) can't leave
                # sub-cent noise in ceiling_consumed or bleed into the next
                # claim's remaining_cat.
                full_gross_up = (gross * (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                capped = full_gross_up if remaining_cat is None else min(full_gross_up, remaining_cat)
            else:
                # Medical/Hospital's amount_claimed is already grossed up at
                # entry (see compute_gross_benefit); Optical/Dental/Medical
                # Allowance's is entered raw/tax-inclusive directly. Either
                # way this is what's capped against the ceiling -- the pool's
                # effect on the taxable slice (pass 2) never feeds back to
                # shrink this ceiling consumption.
                capped = gross if remaining_cat is None else min(gross, remaining_cat)

        ceiling_capped[claim.id] = capped
        ceiling_before[claim.id] = remaining_cat
        ceiling_after[claim.id] = (remaining_cat - capped) if remaining_cat is not None else None

        if bt == BenefitType.OPTICAL.value:
            ceiling_used[BenefitType.OPTICAL.value] += capped
        elif bt == BenefitType.DENTAL.value:
            ceiling_used[BenefitType.DENTAL.value] += capped
        elif bt in SHARED_GROUP:
            ceiling_used["shared"] += capped

    # ---------- Pass 2: de-minimis pool + tax, benefit-type priority order ----------
    ordered = sorted(claims, key=_priority_key)
    remaining_pool = _d(config.deminimis_pool_ceiling)

    results = {}
    for claim in ordered:
        bt = claim.benefit_type
        capped_gross = ceiling_capped[claim.id]

        if claim.id in locked_ids:
            # Frozen: don't recompute -- just replay its already-final pool
            # draw so the running pool total stays accurate for whatever
            # comes next in priority order.
            snap = claim.tax_snapshot or {}
            nontaxable = _d(snap.get("nontaxable_portion", 0))
        else:
            gross = _d(claim.amount_claimed)

            if bt == BenefitType.HMO_PREMIUM.value:
                # HMO Premium's claimed amount is tax-exclusive: tax is a
                # straight rate% markup added on top of the net claim
                # (tax = net * rate, gross-up = net * (1 + rate)). The net
                # portion actually payable is backed out of whatever of the
                # (already ceiling-capped) grossed-up budget fits.
                net_allowable = (capped_gross / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                tax_amount = (capped_gross - net_allowable).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                nontaxable = Decimal("0")  # HMO Premium is exempt from the de-minimis pool
                taxable = net_allowable
                net_reimbursable = net_allowable
                reportable_claim = net_allowable  # same (net) units as gross_claimed
                excess_over_ceiling = gross - net_allowable  # both in net units
            elif bt in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
                # Same tax-exclusive convention as HMO Premium above: the
                # (already ceiling-capped) gross from pass 1 is unwound back
                # to net before anything else. Unlike HMO, Medical/Hospital
                # still draw on the de-minimis pool: only the taxable slice
                # of that unwound net figure gets the markup re-applied as
                # tax; whatever's covered by the pool passes through at face
                # value (no markup needed -- it was never going to be taxed).
                net_capped = (capped_gross / (Decimal("1") + rate)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                nontaxable = min(net_capped, max(remaining_pool, Decimal("0")))
                taxable = net_capped - nontaxable
                tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                net_reimbursable = net_capped
                reportable_claim = (net_capped + tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                # Only the portion actually cut off by the ceiling counts as
                # "excess" -- NOT the gap between gross and reportable_claim,
                # which also shrinks whenever the pool spares part of the
                # claim its tax markup even with no ceiling capping at all.
                excess_over_ceiling = gross - capped_gross
            else:
                nontaxable = min(capped_gross, max(remaining_pool, Decimal("0")))
                taxable = capped_gross - nontaxable
                tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                net_reimbursable = (capped_gross - tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                reportable_claim = capped_gross
                excess_over_ceiling = gross - reportable_claim

            results[claim.id] = {
                "gross_claimed": float(gross),
                "allowable_claim": float(reportable_claim),
                "excess_over_ceiling": float(excess_over_ceiling),
                "nontaxable_portion": float(nontaxable),
                "taxable_portion": float(taxable),
                "tax_amount": float(tax_amount),
                "net_reimbursable": float(net_reimbursable),
                "display_mode": BenefitType(bt).display_mode,
                # The raw ceiling-capped gross from pass 1 -- equal to
                # allowable_claim for every type except HMO Premium (net
                # units) and Medical/Hospital when the pool spares part of
                # the claim its tax (reportable_claim comes out lower).
                "ceiling_consumed": float(capped_gross),
                # Ceiling headroom immediately before/after this claim was
                # counted, in POSTING order -- shown on the Hospital/Medical
                # claim detail pages so Audit can see the ceiling impact of
                # approving this one claim without cross-checking the
                # Employee Ledger. None for a benefit type with no ceiling
                # of its own (Medical Allowance).
                "ceiling_available_before": float(ceiling_before[claim.id]) if ceiling_before[claim.id] is not None else None,
                "ceiling_available_after": float(ceiling_after[claim.id]) if ceiling_after[claim.id] is not None else None,
            }

        remaining_pool -= nontaxable

    results["_summary"] = {
        "deminimis_pool_ceiling": float(_d(config.deminimis_pool_ceiling)),
        # Replaying a locked claim's own frozen pool draw (above) can push
        # the running total negative -- e.g. it was computed before a
        # higher-priority claim existed and is now frozen, per the freeze
        # policy, at a draw the pool can no longer actually cover. Every
        # individual claim's own nontaxable draw is already floored at 0
        # (see the min(..., max(remaining_pool, 0)) calls above), so this
        # only clamps the summary figure shown to users -- it never lets a
        # negative pool silently grant more non-taxable room to anyone.
        "deminimis_pool_remaining": float(max(remaining_pool, Decimal("0"))),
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

    Two different claim sets are in play here, because a claim whose benefit
    year (claim_year) is earlier than the year it was actually filed
    (reporting_year) is *reported* under the year it was filed but its pool
    usage counts against the earlier benefit year:
    - "reported" claims (reporting_year == claim_year) drive the per-category
      totals table, using each claim's own already-computed tax_snapshot.
    - "effective" claims (effective_ceiling_year == claim_year, which is just
      claim_year itself) drive the pool / ceiling summary -- this is the set
      that actually consumes claim_year's pool and category ceilings, which may
      include claims filed in a *later* year but chargeable back to claim_year,
      and excludes this year's own claims that are chargeable to an earlier year.
    """
    active_claims = [c for c in employee.claims if c.status != ClaimStatus.CANCELLED.value]
    reported_claims = [c for c in active_claims if c.reporting_year == claim_year]
    effective_claims = [c for c in active_claims if c.effective_ceiling_year == claim_year]

    if effective_claims:
        # Read-only: never force-recomputes anything, so every claim that
        # already has a stored snapshot is simply replayed (see the freeze
        # policy in the module docstring) -- only a brand-new, never-yet-
        # computed claim would produce a fresh result here.
        locked_ids = {c.id for c in effective_claims if c.tax_snapshot is not None}
        results = compute_tax_for_employee_year(effective_claims, config, employee.tax_rate, locked_ids=locked_ids)
        summary = results["_summary"]
    else:
        summary = {
            "deminimis_pool_ceiling": float(_d(config.deminimis_pool_ceiling)),
            "deminimis_pool_remaining": float(_d(config.deminimis_pool_ceiling)),
            "optical_used": 0.0, "dental_used": 0.0, "shared_used": 0.0,
            "optical_ceiling": float(_d(config.optical_ceiling)),
            "dental_ceiling": float(_d(config.dental_ceiling)),
            "shared_ceiling": float(_d(config.shared_medical_hospital_hmo_ceiling)),
        }

    labels = dict(BenefitType.choices())
    by_type = {
        bt.value: {"label": labels[bt.value], "gross": 0.0, "allowable": 0.0, "ceiling_consumed": 0.0, "tax": 0.0, "net": 0.0, "count": 0}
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

    return {"by_type": by_type, "summary": summary}


def recalc_employee_year(employee, effective_year, config, force_claim_ids=None, preloaded_claims=None):
    """DB-facing helper: recompute and write tax_snapshot onto every unlocked
    Claim whose claim_year (benefit year) matches -- i.e. every claim that
    actually draws on this year's ceilings/pool, regardless of which calendar
    year each was actually filed in. Cancelled claims are excluded entirely,
    freeing up the ceiling/pool space they used to occupy for whatever NEW
    claim gets posted after them (this is the one place cancelling something
    still has a real effect -- see the freeze policy below for what it does
    NOT do). Does not commit -- caller controls the transaction.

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
    flushed this same request).
    """
    force_claim_ids = force_claim_ids or set()
    if preloaded_claims is not None:
        claims = [
            c for c in preloaded_claims
            if c.effective_ceiling_year == effective_year and c.status != ClaimStatus.CANCELLED.value
        ]
    else:
        # employee.claims may already be cached from an earlier read this
        # same request (e.g. a ceiling-availability check run before a new
        # claim was created) -- expire it so this always sees any claim(s)
        # just flushed, rather than silently omitting them from the
        # recompute.
        session = object_session(employee)
        if session is not None:
            session.expire(employee, ["claims"])
        claims = [
            c for c in employee.claims
            if c.effective_ceiling_year == effective_year and c.status != ClaimStatus.CANCELLED.value
        ]
    if not claims:
        return None

    locked_ids = {
        c.id for c in claims
        if c.status in HARD_LOCKED_STATUSES
        or (c.tax_snapshot is not None and c.id not in force_claim_ids)
    }
    results = compute_tax_for_employee_year(claims, config, employee.tax_rate, locked_ids=locked_ids)
    for claim in claims:
        if claim.id in results:
            claim.tax_snapshot = results[claim.id]
    return results["_summary"]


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
    whose net_reimbursable would differ from its frozen figure by 1 centavo
    or more: {claim, frozen, fresh, delta_net_reimbursable, delta_tax_amount}.

    delta_net_reimbursable = fresh - frozen is the ONE figure that matters for
    booking an adjustment -- positive means the claim would now be entitled to
    MORE net benefit than it was actually paid (additional reimbursement due);
    negative means it was actually paid MORE than it would now be entitled to
    (excess benefit to recover). net_reimbursable already reflects both the
    ceiling and pool passes for every benefit type, so this single delta fully
    captures the cash impact -- delta_tax_amount is included only as
    supporting disclosure (the withholding-tax side of the same reallocation)
    and must never be added on top of delta_net_reimbursable when booking an
    adjustment_amount.
    """
    claims = [
        c for c in employee.claims
        if c.effective_ceiling_year == effective_year and c.status != ClaimStatus.CANCELLED.value
    ]
    if not claims:
        return []

    fresh_results = compute_tax_for_employee_year(claims, config, employee.tax_rate, locked_ids=set())

    gaps = []
    for claim in claims:
        frozen = claim.tax_snapshot
        fresh = fresh_results.get(claim.id)
        if not frozen or not fresh:
            continue
        delta_net = round(fresh["net_reimbursable"] - frozen.get("net_reimbursable", 0), 2)
        delta_tax = round(fresh["tax_amount"] - frozen.get("tax_amount", 0), 2)
        # Gate on delta_net alone, matching the docstring above: for every
        # benefit type net_reimbursable already reflects the full ceiling
        # + pool recomputation, so a claim can show a nonzero delta_tax
        # (its taxable/nontaxable split shifted) with delta_net == 0 (e.g.
        # a Medical/Hospital claim whose net_capped, and therefore
        # net_reimbursable, didn't change even though which portion of it
        # is taxable did) -- that has nothing to pay or recover, so it's
        # not a real adjustment gap even though the tax composition moved.
        if abs(delta_net) < 0.01:
            continue
        gaps.append({
            "claim": claim,
            "frozen": frozen,
            "fresh": fresh,
            "delta_net_reimbursable": delta_net,
            "delta_tax_amount": delta_tax,
        })
    return gaps


def detect_all_adjustment_gaps(exclude_claim_ids=None):
    """DB-facing: runs detect_adjustment_gaps() across every employee and
    every effective_ceiling_year that has at least one non-cancelled claim on
    file. Used by the Claims Workspace Adjustments tab and the Dashboard's
    Needs Attention count -- both need the same full scan, so it lives here
    rather than duplicated in each blueprint.

    exclude_claim_ids: claim ids to skip entirely, e.g. ones that already
    have a non-cancelled BenefitAdjustment booked -- the caller passes this
    in (rather than this function querying BenefitAdjustment itself) to keep
    app.tax free of any dependency on when/whether that table exists.
    """
    from app.models import BenefitConfig, Employee

    exclude_claim_ids = exclude_claim_ids or set()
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
                if gap["claim"].id in exclude_claim_ids:
                    continue
                gaps.append(gap)
    return gaps
