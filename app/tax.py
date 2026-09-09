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
  Such a claim is still reported under the year it was filed (see
  Claim.reporting_year), and its CEILING math runs against claim_year (see
  Claim.effective_ceiling_year) -- but its DE-MINIMIS POOL draw runs against
  reporting_year instead, sharing one pool, in ordinary priority order, with
  every other claim actually filed that same calendar year regardless of which
  claim_year each is charged to. The pool never carries a balance forward from
  one year to the next -- what wasn't drawn on by claims filed in year N is
  simply gone once year N+1 starts; tax treatment always follows WHEN a claim
  is made, never which year it's charged to. See recalc_employee_year and
  _run_pool_pass_by_reporting_year below for how the two passes are kept on
  separate groupings.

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


def _priority_key(claim):
    prepared_at = getattr(claim, "prepared_at", None) or datetime.min
    return (BenefitType(claim.benefit_type).priority, prepared_at, getattr(claim, "id", 0) or 0)


def _chronological_key(claim):
    prepared_at = getattr(claim, "prepared_at", None) or datetime.min
    return (prepared_at, getattr(claim, "id", 0) or 0)


def _compute_ceiling_pass(claims, config, tax_rate, locked_ids):
    """PASS 1 of compute_tax_for_employee_year, extracted so recalc_employee_year
    can run it against a different claim grouping (by claim_year) than pass 2
    (by reporting_year -- see the de-minimis-pool-follows-the-filing-year rule
    in the module docstring). Ceiling capping, strict posting order
    (prepared_at, then id): whatever a claim's category ceiling has room for
    at the moment it's posted is locked in right there -- a claim filed
    later, of any benefit type, can never reach back and shrink an earlier
    claim's already-capped amount.

    Returns (ceiling_info, ceiling_used):
    - ceiling_info: {claim.id: {"ceiling_consumed":, "ceiling_available_before":,
      "ceiling_available_after":}} (as Decimals) for EVERY claim passed in,
      locked or not -- a locked claim's entry replays its existing frozen
      ceiling_consumed rather than recomputing it, exactly like before.
    - ceiling_used: {"optical":, "dental":, "shared":} running totals this
      whole group consumed, for the summary.
    """
    rate = _d(tax_rate)
    chronological = sorted(claims, key=_chronological_key)
    ceiling_used = {
        BenefitType.OPTICAL.value: Decimal("0"),
        BenefitType.DENTAL.value: Decimal("0"),
        "shared": Decimal("0"),
    }
    ceiling_info = {}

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

        ceiling_info[claim.id] = {
            "ceiling_consumed": capped,
            "ceiling_available_before": remaining_cat,
            "ceiling_available_after": (remaining_cat - capped) if remaining_cat is not None else None,
        }

        if bt == BenefitType.OPTICAL.value:
            ceiling_used[BenefitType.OPTICAL.value] += capped
        elif bt == BenefitType.DENTAL.value:
            ceiling_used[BenefitType.DENTAL.value] += capped
        elif bt in SHARED_GROUP:
            ceiling_used["shared"] += capped

    return ceiling_info, ceiling_used


def _compute_pool_and_tax_pass(claims, ceiling_info, config, tax_rate, locked_ids):
    """PASS 2 of compute_tax_for_employee_year, extracted for the same reason
    as _compute_ceiling_pass. De-minimis pool + tax, in benefit-TYPE-priority
    order (Medical Allowance -> Optical & Dental -> Medical & Hospitalization
    -> HMO Premium), using each claim's ceiling_consumed from ceiling_info
    (produced by _compute_ceiling_pass, possibly against a DIFFERENT claim
    grouping/config than this pass's own de-minimis pool -- see
    recalc_employee_year) as its starting point.

    Returns (results, pool_summary): results is a dict keyed by claim.id ->
    result dict, for non-locked claims only (locked ones aren't recomputed,
    matching the caller's existing contract). pool_summary carries just the
    pool-related summary keys; the caller merges in ceiling_used/ceiling
    figures from _compute_ceiling_pass separately.
    """
    rate = _d(tax_rate)
    ordered = sorted(claims, key=_priority_key)
    remaining_pool = _d(config.deminimis_pool_ceiling)

    results = {}
    for claim in ordered:
        bt = claim.benefit_type
        capped_gross = ceiling_info[claim.id]["ceiling_consumed"]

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
                # The Preparer can opt this specific claim entirely out of
                # the de-minimis pool at filing (Claim.apply_deminimis) --
                # False routes through the same nontaxable==0 path below as
                # a claim that simply didn't fit in the pool: fully taxable,
                # draws nothing from remaining_pool, leaving that room for
                # other claims.
                if getattr(claim, "apply_deminimis", True):
                    nontaxable = min(net_capped, max(remaining_pool, Decimal("0")))
                else:
                    nontaxable = Decimal("0")
                taxable = net_capped - nontaxable
                tax_amount = (taxable * rate).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                if nontaxable == 0:
                    # No pool exemption applies here -- the whole claim is
                    # taxable, so unwinding capped_gross to net and then
                    # re-grossing it back up (net_capped + tax_amount) is a
                    # round trip that SHOULD reconstruct capped_gross exactly,
                    # but two independently-.01-rounded halves don't always
                    # sum back to a third independently-rounded whole (e.g.
                    # capped_gross=100.03 at a 20% rate: net_capped=83.36,
                    # tax=16.67, sum=100.03 -- fine, but plenty of other cent
                    # values land a cent off either way). That's exactly the
                    # Table-of-Claims-vs-Tax-Breakdown .01 mismatch reported
                    # on the printed forms. Since nothing here was spared tax,
                    # there's no reason for the reported claim to differ from
                    # capped_gross at all, so skip the round trip: anchor
                    # reportable_claim to capped_gross directly and derive
                    # net_reimbursable from it (rather than net_capped) so
                    # net_reimbursable + tax_amount still reconciles exactly
                    # with reportable_claim on the same printed row. Confined
                    # to this branch/condition only -- every currently-tested
                    # pool-covered scenario (nontaxable > 0) is a deliberate,
                    # often much-larger difference (real tax savings, not a
                    # rounding artifact) and is left exactly as before.
                    reportable_claim = capped_gross
                    net_reimbursable = (reportable_claim - tax_amount).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
                else:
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

            before = ceiling_info[claim.id]["ceiling_available_before"]
            after = ceiling_info[claim.id]["ceiling_available_after"]
            # How much of the prescription-level gross-up (see
            # app.prescriptions.compute_gross_benefit) turned out not to be
            # needed because part or all of this claim landed inside the
            # de-minimis pool -- i.e. the gap between the grossed-up
            # ceiling-capped figure and what's actually reportable, once the
            # exempt portion is correctly left un-grossed. Medical/Hospital
            # only (the only types that gross up at the prescription level
            # before this pass unwinds it) -- 0 everywhere else, since there
            # capped_gross and reportable_claim are the same figure by
            # construction.
            deminimis_grossup_waived = (
                (capped_gross - reportable_claim) if bt in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value)
                else Decimal("0")
            )
            results[claim.id] = {
                "gross_claimed": float(gross),
                "allowable_claim": float(reportable_claim),
                "excess_over_ceiling": float(excess_over_ceiling),
                "nontaxable_portion": float(nontaxable),
                "taxable_portion": float(taxable),
                "tax_amount": float(tax_amount),
                "net_reimbursable": float(net_reimbursable),
                "deminimis_grossup_waived": float(deminimis_grossup_waived),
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
                "ceiling_available_before": float(before) if before is not None else None,
                "ceiling_available_after": float(after) if after is not None else None,
            }

        remaining_pool -= nontaxable

    pool_summary = {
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
    }
    return results, pool_summary


def _run_pool_pass_by_reporting_year(active_claims, target_claims, ceiling_info, effective_year, config, tax_rate, target_locked_ids):
    """Shared orchestration for recalc_employee_year (writes real snapshots)
    and detect_adjustment_gaps (pure simulation): per the module docstring,
    the de-minimis pool for a claim charged to claim_year effective_year is
    actually drawn from the pool of the year the claim was FILED in
    (reporting_year) -- not effective_year's own pool -- shared with every
    other claim (any claim_year) filed that same calendar year, in ordinary
    priority order.

    active_claims: this employee's full non-cancelled claim list (any year),
        used to find pool-sharing siblings outside target_claims.
    target_claims: the claim_year == effective_year group (already ceiling-
        capped -- ceiling_info has an entry for every one of them).
    target_locked_ids: ids within target_claims that must NOT be freshly
        recomputed (already frozen, or hard-locked) -- only the remaining,
        unlocked members of target_claims actually get a fresh result.

    Returns a dict keyed by claim.id -> result dict. In practice this is
    always exactly the unlocked subset of target_claims: any OTHER claim
    pulled in because it shares a reporting year (a different claim_year)
    always already has its own tax_snapshot -- a claim is computed the
    moment it's first created -- so it's always locked/replayed here, never
    given a fresh entry.
    """
    from app.models import BenefitConfig

    newly_unlocked = [c for c in target_claims if c.id not in target_locked_ids]
    if not newly_unlocked:
        return {}

    results = {}
    for reporting_year in {c.reporting_year for c in newly_unlocked}:
        pool_group = [c for c in active_claims if c.reporting_year == reporting_year]
        if reporting_year == effective_year:
            pool_config = config
        else:
            # A prior-year charge filed in a year Admin never configured at
            # all is an edge case that shouldn't come up in practice (it'd
            # mean ceilings/pool were never set up for the year claims are
            # actively being filed in) -- fall back to effective_year's own
            # config rather than crashing the whole recompute over it.
            pool_config = BenefitConfig.query.filter_by(effective_year=reporting_year).first() or config

        this_years_unlocked_ids = {c.id for c in newly_unlocked if c.reporting_year == reporting_year}
        pool_locked_ids = {c.id for c in pool_group if c.id not in this_years_unlocked_ids}

        pool_ceiling_info = {}
        for c in pool_group:
            if c.id in ceiling_info:
                pool_ceiling_info[c.id] = ceiling_info[c.id]
            else:
                # Not part of this claim_year's ceiling group -- a claim from
                # a different claim_year sharing this reporting_year. Always
                # locked (see docstring above), so only its ceiling_consumed
                # is ever read; pulled from its own frozen snapshot instead
                # of being recomputed here.
                snap = c.tax_snapshot or {}
                pool_ceiling_info[c.id] = {
                    "ceiling_consumed": _d(snap.get("ceiling_consumed", snap.get("allowable_claim", 0))),
                    "ceiling_available_before": None,
                    "ceiling_available_after": None,
                }

        group_results, _pool_summary = _compute_pool_and_tax_pass(
            pool_group, pool_ceiling_info, pool_config, tax_rate, pool_locked_ids
        )
        results.update(group_results)

    return results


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

    Runs both passes (see module docstring and _compute_ceiling_pass /
    _compute_pool_and_tax_pass) against the SAME claims/config -- correct
    whenever every claim in the group is charged to and filed in the same
    year, which recalc_employee_year guarantees before calling this
    directly (see there for how a prior-year charge, where those two years
    differ, is handled instead).

    Returns a dict keyed by claim.id -> result dict (only for non-locked claims),
    plus a '_summary' key.
    """
    locked_ids = locked_ids or set()
    ceiling_info, ceiling_used = _compute_ceiling_pass(claims, config, tax_rate, locked_ids)
    results, pool_summary = _compute_pool_and_tax_pass(claims, ceiling_info, config, tax_rate, locked_ids)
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

    # Read-only: never force-recomputes anything, so every claim that already
    # has a stored snapshot is simply replayed (see the freeze policy in the
    # module docstring) -- only a brand-new, never-yet-computed claim would
    # produce a fresh (unused, since we only need pool_summary/ceiling_used
    # here) result.
    ceiling_locked_ids = {c.id for c in effective_claims if c.tax_snapshot is not None}
    _ceiling_info, ceiling_used = _compute_ceiling_pass(effective_claims, config, employee.tax_rate, ceiling_locked_ids)

    pool_ceiling_info = {
        c.id: {
            "ceiling_consumed": _d((c.tax_snapshot or {}).get("ceiling_consumed", (c.tax_snapshot or {}).get("allowable_claim", 0))),
            "ceiling_available_before": None,
            "ceiling_available_after": None,
        }
        for c in reporting_claims
    }
    _pool_results, pool_summary = _compute_pool_and_tax_pass(
        reporting_claims, pool_ceiling_info, config, employee.tax_rate,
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
        "ceiling": summary["shared_ceiling"],
        "available": max(summary["shared_ceiling"] - summary["shared_used"], 0.0),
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

    Two passes run against two DIFFERENT claim groupings (see module
    docstring): CEILING is scoped to this claim_year (effective_year) group,
    unchanged from before. The DE-MINIMIS POOL is scoped to whichever
    calendar year each claim was actually FILED in (reporting_year) -- for
    an ordinary same-year claim that's identical to effective_year, but a
    claim filed this year and chargeable to an earlier claim_year draws on
    THIS year's pool instead, shared in priority order with every other
    claim actually filed this year (see _run_pool_pass_by_reporting_year).
    Medical Allowance and HMO Premium can never be prior-year-charged (see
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
    ceiling_info, _ceiling_used = _compute_ceiling_pass(claims, config, employee.tax_rate, locked_ids)
    pool_results = _run_pool_pass_by_reporting_year(
        active_claims, claims, ceiling_info, effective_year, config, employee.tax_rate, locked_ids
    )
    for claim in claims:
        if claim.id in pool_results:
            claim.tax_snapshot = pool_results[claim.id]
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

    ceiling_info, _ceiling_used = _compute_ceiling_pass(claims, config, employee.tax_rate, locked_ids=set())
    fresh_results = _run_pool_pass_by_reporting_year(
        active_claims, claims, ceiling_info, effective_year, config, employee.tax_rate, target_locked_ids=set()
    )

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
