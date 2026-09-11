"""Business logic for the Medical-claim prescription registry.

A Prescription is one doctor's visit/paper (doctor, date, control number); it
lists several medicines/lab tests as PrescriptionItem line items, each with
its own dosage, period, and maintenance flag -- different medicines on the
same prescription can have completely different regimens. Every Medical
claim charges quantity + an invoice amount against one or more items, either
brand new ones or existing ones already on the employee's registry (see
ClaimPrescriptionCharge in app/models.py).

This module holds the handful of calculations and checks that would
otherwise be left to a human to get right by hand:
    - the control number assigned to each new prescription
    - each item's Max Limit at creation time (dosage x capped period,
      normalized to a standard unit -- e.g. teaspoon -> ml)
    - blocking a new maintenance item whose period overlaps one already
      active for the same employee and the same medicine
    - grossing up a purchase's net invoice amount into the tax-inclusive
      "Gross Benefit" this system's claims are entered in
    - recomputing an item's Max Limit when its dosage changes mid-period,
      without touching what's already been claimed
"""
from datetime import timedelta, datetime
from decimal import Decimal, ROUND_HALF_UP

from app.extensions import db
from app.models import Prescription, PrescriptionItem

PRESCRIPTION_PREFIX = "RX"
MAINTENANCE_CAP_DAYS = 90

# Unit -> (normalized unit, multiplier). Anything not listed here is left as-is.
UNIT_CONVERSIONS = {
    "teaspoon": ("ml", Decimal("5")),
    "tsp": ("ml", Decimal("5")),
    "tablespoon": ("ml", Decimal("15")),
    "tbsp": ("ml", Decimal("15")),
}


def normalize_unit(unit, quantity):
    """Converts a quantity into a standard unit where one is defined (e.g.
    teaspoon -> ml), so Max Limit/Balance always read in a consistent,
    comparable unit. Returns (display_unit, converted_quantity)."""
    key = (unit or "").strip().lower()
    if key in UNIT_CONVERSIONS:
        target_unit, factor = UNIT_CONVERSIONS[key]
        return target_unit, quantity * factor
    return unit, quantity


def assign_prescription_control_number(date_issued):
    """One control number per unique prescription (doctor's visit), in its
    own YYYYMM+RX+XXX series (see app/form_numbering.py for the equivalent
    claim-side scheme). Every item on that prescription shares this number."""
    date_prefix = date_issued.strftime("%Y%m") if date_issued else "000000"
    prefix = f"{date_prefix}{PRESCRIPTION_PREFIX}"

    existing = (
        Prescription.query.filter(Prescription.control_number.like(f"{prefix}%"))
        .order_by(Prescription.control_number.desc())
        .first()
    )
    next_seq = 1
    if existing and existing.control_number:
        try:
            next_seq = int(existing.control_number[-3:]) + 1
        except ValueError:
            next_seq = 1

    return f"{prefix}{next_seq:03d}"


def effective_period_days(prescribed_period_days, is_maintenance):
    if not prescribed_period_days:
        return None
    return min(prescribed_period_days, MAINTENANCE_CAP_DAYS) if is_maintenance else prescribed_period_days


def compute_item_max(dosage_per_day, dosage_unit, prescribed_period_days, is_maintenance):
    """Max Limit = dosage_per_day x capped period, normalized to a standard
    unit. Returns (max_quantity, max_quantity_unit) -- both None if there's
    no dosage/period to compute from (a pure lab test)."""
    if not dosage_per_day or not prescribed_period_days:
        return None, None
    days = effective_period_days(prescribed_period_days, is_maintenance)
    raw_max = dosage_per_day * days
    display_unit, converted_max = normalize_unit(dosage_unit, raw_max)
    return converted_max, display_unit


def compute_gross_benefit(amount, discount, tax_rate):
    """This system's claim amounts are entered tax-exclusive -- the employee
    only ever sees/pays the net (post-discount) price at the pharmacy, and
    tax is a straight rate% markup added on top of that net figure to reach
    the claim's recorded Amount Claimed (tax = net * rate, gross-up =
    net * (1 + rate)) -- the same direction as HMO Premium's gross-up in
    app/tax.py. app/tax.py's own tax computation for Medical/Hospital unwinds
    this same markup (see the MEDICAL/HOSPITAL branch there) before applying
    the de-minimis pool, so the two stay consistent instead of double-taxing.

    Rounded to the cent immediately, for the PER-LINE-ITEM figure shown on
    each ClaimPrescriptionCharge (the itemized "Table of Claims" breakdown).
    Never sum these to get a Medical claim's authoritative Amount Claimed --
    see compute_total_gross_benefit for that; independently rounding each
    line item before summing them drifts up to a cent from grossing up the
    total once, which is exactly the discrepancy that function avoids."""
    net_amount = amount - discount
    rate = Decimal(str(tax_rate or 0))
    gross = net_amount * (Decimal("1") + rate)
    return gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_total_gross_benefit(net_pairs, tax_rate):
    """A Medical claim's authoritative Amount Claimed: grosses up the SUM of
    every line item's (amount - discount) ONCE, rounding only at the end --
    matching workspace.html's registration-time live preview
    (recomputeNewItemsTotals) exactly, rather than summing each line's own
    compute_gross_benefit() (which rounds per item first and can drift up to
    a cent from this total, since independently-rounded numbers don't
    generally sum to the same thing as rounding their sum once). Used for
    the claim-level total everywhere Medical claim's Amount Claimed is set
    or recomputed; each charge still keeps its own compute_gross_benefit()
    for the itemized per-line display, unaffected by this.

    net_pairs: iterable of (amount, discount) Decimal pairs."""
    rate = Decimal(str(tax_rate or 0))
    total_net = sum((amount - discount for amount, discount in net_pairs), Decimal("0"))
    gross = total_net * (Decimal("1") + rate)
    return gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def find_overlapping_item(employee_id, particulars, date_issued, prescribed_period_days, is_maintenance,
                           exclude_item_id=None):
    """Returns the first active maintenance-medicine PrescriptionItem for
    this employee with the SAME particulars (medicine name, case-insensitive)
    whose period overlaps the proposed one, or None. Different medicines are
    allowed to have overlapping maintenance periods -- e.g. Metformin and
    Losartan running concurrently is normal, not a double-claim; the concern
    is only claiming the SAME medicine's window twice. "Active" means at
    least one charge against it is on a non-cancelled claim."""
    if not is_maintenance:
        return None
    days = effective_period_days(prescribed_period_days, is_maintenance)
    if not days:
        return None
    new_start = date_issued
    new_end = date_issued + timedelta(days=days)

    query = (
        PrescriptionItem.query.join(Prescription)
        .filter(
            Prescription.employee_id == employee_id,
            PrescriptionItem.is_maintenance.is_(True),
            db.func.lower(PrescriptionItem.particulars) == particulars.strip().lower(),
        )
    )
    if exclude_item_id:
        query = query.filter(PrescriptionItem.id != exclude_item_id)

    for item in query.all():
        if not item.prescribed_period_days:
            continue
        # Per the docstring's definition of "active" (>=1 non-cancelled
        # charge): an item with NO charges at all -- e.g. one registered
        # without an invoice yet, never claimed -- is just as inactive as
        # one whose every charge was cancelled, and must free the window
        # the same way. any() on an empty list is already False, so this
        # one check covers both cases.
        has_active_charge = any(not c.claim.is_cancelled for c in item.charges)
        if not has_active_charge:
            continue
        existing_start = item.prescription.date_issued
        existing_days = effective_period_days(item.prescribed_period_days, item.is_maintenance)
        existing_end = existing_start + timedelta(days=existing_days)
        if new_start <= existing_end and existing_start <= new_end:
            return item
    return None


def elapsed_and_remaining_days(period_start, total_days, effective_date, remaining_total_days=None):
    """Splits a period into days-elapsed (under the OLD dosage/period, up to
    effective_date) and days-remaining (under the NEW one, from
    effective_date to ITS OWN period end), both clamped to their own
    period's length. Shared by recompute_max_after_dosage_change and the
    Dosage Change History computation breakdown shown in the UI, so the two
    never drift apart.

    remaining_total_days: the period length to measure days-remaining
    against, when the Medication Period is changing as part of the same
    update (not just the dosage) -- defaults to total_days (the ordinary
    single-period case, every pre-existing caller's exact original
    behavior: days_remaining = total_days - days_elapsed)."""
    if not period_start or not total_days:
        return 0, 0
    days_elapsed = max(min((effective_date - period_start).days, total_days), 0)
    remaining_total_days = total_days if remaining_total_days is None else remaining_total_days
    new_period_end = period_start + timedelta(days=remaining_total_days)
    days_remaining = max(min((new_period_end - effective_date).days, remaining_total_days), 0)
    return days_elapsed, days_remaining


def recompute_max_after_dosage_change(item, new_dosage_per_day, new_dosage_unit,
                                       new_prescribed_period_days=None, effective_date=None):
    """A dosage change is a change in estimate for the item's WHOLE period,
    not a top-up on top of what was actually claimed -- actual claims
    (availed_quantity) never factor into this calculation at all. The new
    Max Limit is what the prescription would allow: the OLD dosage's
    allowance for the days already elapsed up to the effective date (what
    would have been allowed if no adjustment were ever made), plus the NEW
    dosage's allowance for the days still remaining in the period. Returns
    (new_max_quantity, new_max_quantity_unit); caller is responsible for
    persisting it and logging a PrescriptionCorrection.

    new_prescribed_period_days: the Medication Period can be corrected in
    the same update as the dosage (e.g. a typo, or the doctor revised it) --
    defaults to the item's own current prescribed_period_days (period
    unchanged), every pre-existing caller's exact original behavior. When
    it does differ, "days still remaining" is measured against the NEW
    period's own end date, not the old one -- see elapsed_and_remaining_days."""
    effective_date = effective_date or datetime.utcnow().date()
    period_start = item.prescription.date_issued
    total_days = item.effective_period_days or 0
    new_total_days = effective_period_days(
        new_prescribed_period_days if new_prescribed_period_days is not None else item.prescribed_period_days,
        item.is_maintenance,
    ) or 0
    days_elapsed, days_remaining = elapsed_and_remaining_days(
        period_start, total_days, effective_date, remaining_total_days=new_total_days,
    )

    _, old_daily = normalize_unit(item.dosage_unit, item.dosage_per_day or Decimal("0"))
    display_unit, new_daily = normalize_unit(new_dosage_unit, new_dosage_per_day)

    elapsed_allowance = old_daily * days_elapsed
    remaining_allowance = new_daily * days_remaining
    return elapsed_allowance + remaining_allowance, display_unit


def correction_computation_breakdown(correction):
    """The full show-your-work breakdown behind a PrescriptionCorrection's
    New Max: (old dosage x days elapsed) + (new dosage x days remaining).
    Returns None if the entry predates the Effective Date field (no
    effective_date on file) -- there's no reliable elapsed/remaining split
    to show for those.

    Always recomputed under the CURRENT formula, so an entry logged before
    this formula existed (e.g. an older availed-quantity-based calculation)
    won't sum to that entry's own stored New Max -- "matches_stored" flags
    that mismatch so the caller can note it instead of presenting a
    breakdown that looks like it doesn't add up.

    old/new_prescribed_period_days on the correction itself (not the item's
    current, possibly-since-changed-again one) drive the elapsed/remaining
    split when this entry recorded a period change too -- falls back to the
    item's own prescribed_period_days for whichever side is missing (both,
    for an entry logged before Medication Period became editable here)."""
    if not correction.effective_date:
        return None
    item = correction.prescription_item
    period_start = item.prescription.date_issued
    old_period = correction.old_prescribed_period_days if correction.old_prescribed_period_days is not None else item.prescribed_period_days
    new_period = correction.new_prescribed_period_days if correction.new_prescribed_period_days is not None else item.prescribed_period_days
    total_days = effective_period_days(old_period, item.is_maintenance) or 0
    new_total_days = effective_period_days(new_period, item.is_maintenance) or 0
    days_elapsed, days_remaining = elapsed_and_remaining_days(
        period_start, total_days, correction.effective_date, remaining_total_days=new_total_days,
    )

    _, old_daily = normalize_unit(correction.old_dosage_unit, correction.old_dosage_per_day)
    _, new_daily = normalize_unit(correction.new_dosage_unit, correction.new_dosage_per_day)
    elapsed_allowance = old_daily * days_elapsed
    remaining_allowance = new_daily * days_remaining
    computed_total = elapsed_allowance + remaining_allowance

    return {
        "days_elapsed": days_elapsed, "days_remaining": days_remaining,
        "old_daily": old_daily, "new_daily": new_daily,
        "elapsed_allowance": elapsed_allowance, "remaining_allowance": remaining_allowance,
        "computed_total": computed_total,
        "matches_stored": abs(computed_total - correction.new_max_quantity) < Decimal("0.01"),
    }
