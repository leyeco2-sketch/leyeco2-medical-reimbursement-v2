import csv
import io
import os
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from flask import (
    Blueprint, render_template, redirect, url_for, flash, request,
    current_app, abort, Response, jsonify
)
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename

from sqlalchemy.orm import joinedload

from app import storage
from app.extensions import db
from app.payroll_unlock import (
    tables_ready as payroll_unlock_ready, open_unlock as payroll_open_unlock, unlocks_for_batch,
    can_unlock as can_unlock_paid_claim, unlock_claims as unlock_paid_claims,
    reclose_unlocked, remove_unlocked as remove_unlocked_claim,
)
from app.excess import (
    excess_allowed, excess_allowed_years, decision_for as excess_decision_for,
    custom_amount_supported as excess_custom_amount_supported,
    record_decision as record_excess_decision,
)
from app.models import (
    Claim, ClaimDocument, ClaimCorrection, Employee, BenefitConfig,
    PayrollBatch, Role, ClaimStatus, BenefitType, FormSignatories, FormSignatoryCategory,
    Prescription, PrescriptionItem, ClaimPrescriptionCharge, PrescriptionCorrection,
    CashAdvance, ClaimHospitalCharge, ClaimOpticalDentalCharge, ClaimCashAdvanceCharge, CashAdvanceStatus,
    BenefitAdjustment, AdjustmentBatch, AdjustmentStatus, Capability, ClaimExcessDecision,
)
from app.claims.forms import (
    ClaimForm, AuditForm, AdminEditForm, PrescriptionDosageForm, DeletePrescriptionCorrectionForm,
    CashAdvanceForm, AddPrescriptionItemForm,
)
from app.utils import roles_required, current_year
from app.tax import (
    recalc_employee_year, HARD_LOCKED_STATUSES, ledger_summary_for_employee,
    detect_adjustment_gaps, detect_all_adjustment_gaps,
)
from app.form_numbering import assign_form_number, assign_batch_form_number, assign_liquidation_number
from app.prescriptions import (
    find_overlapping_item, find_unutilized_item, maintenance_pool_days_used, compute_item_max,
    compute_gross_benefit, compute_total_gross_benefit,
    assign_prescription_control_number, recompute_max_after_dosage_change, normalize_unit,
    correction_computation_breakdown,
)

claims_bp = Blueprint("claims", __name__, url_prefix="/claims")


def _get_config(year):
    return BenefitConfig.query.filter_by(effective_year=year).first()


@claims_bp.route("/<int:claim_id>/preview-apply-deminimis", methods=["POST"])
@login_required
@roles_required(
    Role.PREPARER.value, Role.CHECKER.value, Role.AUDIT.value,
    Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
)
def preview_apply_deminimis(claim_id):
    """Read-only preview for the Apply De Minimis Exemption checkbox on
    Resubmit Claim, Checker/Audit Review, and Admin Edit: flips
    apply_deminimis on this claim in memory, replays the real tax engine
    (recalc_employee_year) to see what its tax_snapshot would become, then
    rolls back -- nothing here is ever persisted. This lets the Computation
    card update instantly as the checkbox is toggled instead of only after a
    full Save/Resubmit, without reimplementing the engine's ceiling/pool math
    a second time in JS (which is exactly the kind of drift this app's live
    previews have already been bitten by once -- see workspace.html's own
    preview)."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)
    # Same ownership restriction as resubmit_claim() itself -- a Preparer
    # previewing a claim is only ever legitimate for their own.
    if current_user.role == Role.PREPARER.value and claim.prepared_by_id != current_user.id:
        abort(403)
    if claim.benefit_type not in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value):
        abort(400)

    config = _get_config(claim.effective_ceiling_year)
    if not config:
        return {"error": f"No Settings configured for {claim.effective_ceiling_year} -- can't preview."}, 400

    payload = request.get_json(silent=True) or {}
    try:
        claim.apply_deminimis = bool(payload.get("apply_deminimis"))
        recalc_employee_year(claim.employee, claim.effective_ceiling_year, config, force_claim_ids={claim.id})
        snapshot = dict(claim.tax_snapshot or {})
    finally:
        # Never commits -- this route only ever reports what Save WOULD
        # produce. Rollback discards the in-memory apply_deminimis flip and
        # every snapshot recalc_employee_year just wrote (this claim's and
        # any pool-sharing sibling's), so nothing leaks into the real data.
        db.session.rollback()
    return snapshot


def _resolve_register_signatory(actual_names, fallback_name, fallback_position):
    """A consolidated register (e.g. the Medical Allowance/HMO Premium
    payroll register) shows the one actual person who did the work when
    every claim on it agrees -- but falls back to the Settings-registered
    designated signer (never a literal 'Various') when more than one
    different person actually prepared/checked/audited the claims on it, or
    when none did yet. Returns (name, position); position is None for a
    real single actor, matching how this register has always displayed a
    real name (no position shown) versus the registered fallback (which
    does carry a position)."""
    if len(actual_names) == 1:
        return next(iter(actual_names)), None
    return (fallback_name or "Various"), fallback_position


def _net_of_tax_available(gross_available, remaining_pool, tax_rate):
    """The ceiling-remaining figure is tax-inclusive (net + tax together --
    see app.tax's MEDICAL/HOSPITAL branch) -- this converts it to the
    largest NET claim the ceiling can still fully absorb, tax included:
    same g_max derivation as app.tax._medical_hospital_split (kept here as
    a standalone two-line formula rather than importing that "private"
    helper, since this is reference-only display math, not part of the
    engine's own authoritative computation)."""
    gross_available = Decimal(str(gross_available))
    remaining_pool = max(Decimal(str(remaining_pool)), Decimal("0"))
    rate = Decimal(str(tax_rate))
    if gross_available <= remaining_pool:
        g_max = gross_available
    else:
        g_max = (gross_available + rate * remaining_pool) / (Decimal("1") + rate)
    return float(g_max.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _available_balance_for_employee_year(employee, year, config):
    """One employee's balance dict for one specific year -- the shared body
    behind both _employee_available_balances' bulk current-year precompute
    and the on-demand available_balance() endpoint a prior-year claim's live
    preview calls. Optical and Dental each have their own ceiling and are
    shown as their whole tax-inclusive (gross) remaining amount, matching
    how their claims are themselves displayed (gross/tax/net). Medical,
    Hospital (and HMO Premium, sharing the same ceiling) are shown net of
    tax instead."""
    result = ledger_summary_for_employee(employee, year, config)
    by_type = result["by_type"]
    remaining_pool = result["summary"]["deminimis_pool_remaining"]
    return {
        "optical": by_type[BenefitType.OPTICAL.value]["available"],
        "dental": by_type[BenefitType.DENTAL.value]["available"],
        "shared": _net_of_tax_available(by_type[BenefitType.MEDICAL.value]["available"], remaining_pool, employee.tax_rate),
        # Gross (tax-inclusive) shared ceiling remaining -- same units as
        # a Medical/Hospital claim's own grossed-up Total Benefit, used
        # by the Total vs Available vs Reimbursable breakdown on those
        # forms (the net-of-tax "shared" figure above is only for the
        # separate reference box, not comparable to a gross claim total).
        "shared_gross": by_type[BenefitType.MEDICAL.value]["available"],
        # The employee's remaining de-minimis pool -- needed alongside
        # shared_gross by the Hospital breakdown box to replicate the
        # server's own ceiling-then-pool split client-side (see
        # recomputeHospitalPreview in workspace.html).
        "deminimis_pool_remaining": remaining_pool,
    }


def _employee_available_balances(employees):
    """Available (remaining) balance per employee for the CURRENT year only
    -- precomputed once for every employee at New Claim page load, so the
    live preview has an instant, no-fetch answer for the common case (Claim
    Year left at the current year). A claim charged to a PRIOR year needs
    that year's own ceiling/pool instead (see the module docstring on
    claim_year vs reporting_year) -- precomputing every past year for every
    employee up front would be unbounded, so that case is looked up lazily,
    one employee/year at a time, via the available_balance() endpoint below
    (see workspace.html's activeBalancesForEmployee). Shown on the New Claim
    form as a reference for the maximum claimable benefit -- informational
    only, same disclaimer as the live Gross Benefit/Total Benefit previews:
    the server always recomputes authoritatively at submission time. Empty
    if the current year's Benefit Amounts haven't been configured yet."""
    year = current_year()
    config = _get_config(year)
    if not config:
        return {}
    return {employee.id: _available_balance_for_employee_year(employee, year, config) for employee in employees}


@claims_bp.route("/available-balance")
@login_required
def available_balance():
    """On-demand JSON balance lookup for one employee/year -- backs the New
    Claim form's live Breakdown of Claims preview when Claim Year is set to
    something other than the current year (a prior-year charge), since
    _employee_available_balances only precomputes the current year in bulk.
    Same access level as the bulk precompute already sends to the page
    (every employee's current-year balance, to any logged-in user who can
    see the New Claim form) -- login_required only, no extra role gate."""
    employee = db.session.get(Employee, request.args.get("employee_id", type=int) or 0)
    year = request.args.get("year", type=int)
    if not employee or not year:
        return jsonify(None), 400
    config = _get_config(year)
    if not config:
        return jsonify(None)
    return jsonify(_available_balance_for_employee_year(employee, year, config))


def _available_benefit_before(employee, claim_year, config, benefit_type_key):
    """Available (gross, tax-inclusive) ceiling headroom for one benefit
    type, computed from every already-recorded claim for this employee/year
    -- i.e. before whatever new claim is about to be checked against it.
    Used to block posting a claim that would reimburse nothing at all
    because the ceiling is already exhausted."""
    result = ledger_summary_for_employee(employee, claim_year, config)
    return Decimal(str(result["by_type"][benefit_type_key]["available"]))


def _validate_claim_year(bt, claim_year):
    """Returns an error message if the (benefit_type, claim_year) combination is
    invalid, else None. claim_year can be the current year or an earlier year
    (a late filing against that prior year's ceiling/pool) but never later --
    and only Optical/Dental/Medical/Hospital may be filed against a prior year."""
    today_year = current_year()
    if claim_year > today_year:
        return f"Claim Year cannot be later than the current year ({today_year})."
    if claim_year < today_year and not BenefitType(bt).allows_prior_year_charge:
        return "Only Optical, Dental, Medical, or Hospital claims can be filed for a prior year."
    return None


def _recalc_effective_years(employee, years, force_claim_ids=None):
    """Recalculate tax for each distinct claim_year (benefit year) touched by a
    change -- a correction can move a claim's claim_year, which means both the
    old and new year's buckets need recomputing. Returns the list of years that
    had no BenefitConfig, so the caller can warn instead of silently skipping.

    force_claim_ids lets the caller's own in-flight claim be recomputed even if
    its status already reads as "locked" (e.g. it was just flipped to AUDITED a
    few lines up) -- every other already-audited/paid claim in the same
    employee/year stays frozen."""
    missing = []
    for year in years:
        config = _get_config(year)
        if config:
            recalc_employee_year(employee, year, config, force_claim_ids=force_claim_ids)
        else:
            missing.append(year)
    return missing


class _ClaimEntry:
    """Display wrapper collapsing claims that share one control number into a
    single row. A Medical Allowance / HMO Premium batch submission draws one
    shared control number for every employee in it (see
    assign_batch_form_number), so grouping by form_number naturally collapses
    it back into the single entry it was actually submitted as -- everywhere
    it's shown (All Claims, Audit Queue, Payroll). Every other benefit type
    still gets its own unique number per claim, so grouping is a no-op there
    and behaves exactly like a plain Claim.

    Attributes not overridden below (benefit_type_enum, form_number, claim_year,
    prepared_by, prepared_at, is_prior_year_charge, reporting_year, audited_by,
    ...) fall through to the first member claim -- safe because every claim in
    a real group shares those values by construction (created together, one
    batch, one control number)."""

    def __init__(self, claims):
        self.claims = sorted(claims, key=lambda c: c.employee.full_name)

    def __getattr__(self, name):
        return getattr(self.first, name)

    @property
    def first(self):
        return self.claims[0]

    @property
    def ids(self):
        return [c.id for c in self.claims]

    @property
    def ids_csv(self):
        return ",".join(str(i) for i in self.ids)

    @property
    def is_group(self):
        return len(self.claims) > 1

    @property
    def is_recurring_batch(self):
        """True only for an actual Medical Allowance / HMO Premium
        payroll-style batch -- the one kind of grouped entry
        recurring_benefit_batch_result was built to print/display. Every
        other grouped entry (an Optical & Dental merged pair, a
        hospitalization cash-advance liquidation batch, ...) is still
        "grouped" by a shared control number, but uses the ordinary
        claims.detail / claims.audit_review views instead -- see where this
        is used in the templates for the View/Review link routing."""
        return self.is_group and self.first.benefit_type in RECURRING_BENEFIT_TYPES

    @property
    def spans_multiple_employees(self):
        return len({c.employee_id for c in self.claims}) > 1

    @property
    def is_mixed_type_group(self):
        """True for a grouped entry spanning more than one benefit type --
        so far, only the Optical & Dental merged entry. Needs a combined
        label since no single BenefitType describes the whole row."""
        return self.is_group and len({c.benefit_type for c in self.claims}) > 1

    @property
    def benefit_label(self):
        if self.is_mixed_type_group:
            return "Optical & Dental"
        return BenefitType(self.first.benefit_type).value.replace("_", " ").title()

    @property
    def active_claims(self):
        return [c for c in self.claims if not c.is_cancelled]

    @property
    def employee_display(self):
        employee_ids = {c.employee_id for c in self.claims}
        if len(employee_ids) == 1:
            return self.first.employee.full_name
        return f"Multiple ({len(self.claims)})"

    @property
    def amount_claimed(self):
        return sum((c.amount_claimed or 0) for c in self.active_claims)

    @property
    def net_reimbursable(self):
        values = [c.net_reimbursable for c in self.active_claims if c.net_reimbursable is not None]
        return sum(values) if values else None

    @property
    def payroll_due(self):
        values = [c.payroll_due for c in self.active_claims if c.payroll_due is not None]
        return sum(values) if values else None

    @property
    def cash_advance_drawn_total(self):
        values = [c.cash_advance_drawn_total for c in self.active_claims if c.cash_advance_drawn_total is not None]
        return sum(values) if values else None

    @property
    def tax_amount(self):
        values = [c.tax_snapshot["tax_amount"] for c in self.active_claims if c.tax_snapshot]
        return sum(values) if values else None

    @property
    def status(self):
        statuses = {c.status for c in self.claims}
        return statuses.pop() if len(statuses) == 1 else "mixed"

    _STATUS_LABELS = {
        ClaimStatus.SUBMITTED.value: "Still with Checker",
        ClaimStatus.CHECKED.value: "Still with Audit",
        ClaimStatus.AUDITED.value: "Ready for Payroll",
        ClaimStatus.PAYROLL_GENERATED.value: "In Payroll",
        ClaimStatus.PAID.value: "Paid",
        ClaimStatus.CLOSED.value: "Closed",
        ClaimStatus.CANCELLED.value: "Cancelled",
        ClaimStatus.RETURNED.value: "Returned for Revision",
        "mixed": "Mixed",
    }

    @property
    def status_label(self):
        # A Hospital claim never actually reaches Payroll -- it settles when
        # its Cash Advance's liquidation is confirmed instead (see
        # claims.confirm_cash_advance_liquidation), so "Ready for Payroll"
        # would be misleading here. Hospital claims never share a form_number
        # with any other benefit type, so self.first is safe to check
        # directly even for a grouped entry.
        if self.status == ClaimStatus.AUDITED.value and self.first.benefit_type == BenefitType.HOSPITAL.value:
            return "Waiting for Liquidation"
        return self._STATUS_LABELS.get(self.status, self.status)

    # The timestamp each status was actually entered at -- the moment the
    # claim started waiting on whoever's named in _STATUS_LABELS above.
    _STAGE_START_ATTR = {
        ClaimStatus.SUBMITTED.value: "prepared_at",
        ClaimStatus.CHECKED.value: "checked_at",
        ClaimStatus.AUDITED.value: "audited_at",
        ClaimStatus.RETURNED.value: "returned_at",
    }

    # Which *_stage_days_banked / *_stage_reentered_at column pair (see
    # Claim model) backs the cumulative count for a re-enterable stage --
    # only SUBMITTED and CHECKED can be revisited (via revert_claim or
    # resubmit_claim) after already being left once, so only those two
    # need one. AUDITED doesn't: audited_at is unconditionally overwritten
    # every time audit_review approves a claim, first pass or a later one
    # after a revert, so it's already self-correcting with no banking.
    _BANKED_STAGE_ATTRS = {
        ClaimStatus.SUBMITTED.value: ("submitted_stage_days_banked", "submitted_stage_reentered_at"),
        ClaimStatus.CHECKED.value: ("checked_stage_days_banked", "checked_stage_reentered_at"),
    }

    @property
    def stage_days(self):
        """Days elapsed since this claim entered its CURRENT stage -- i.e.
        how long it's been sitting with whoever's next in line, per the
        wording in status_label. None (rendered as "--") once a claim is no
        longer waiting on anyone (paid/closed/cancelled), or for a grouped
        row spanning more than one status ("mixed") where a single stage
        start wouldn't mean anything.

        For SUBMITTED/CHECKED, this is a running total across every visit
        to that stage, not just the current one -- a claim reverted or
        returned back into a stage it already passed through once picks
        the count back up where it left off (see _bank_and_reenter_stage)
        rather than restarting at 0 or, worse, silently reusing the
        original prepared_at/checked_at from its very first visit."""
        status = self.status
        if status in self._BANKED_STAGE_ATTRS:
            banked_attr, reentered_attr = self._BANKED_STAGE_ATTRS[status]
            banked = getattr(self.first, banked_attr) or 0
            stage_start = getattr(self.first, reentered_attr) or getattr(self.first, self._STAGE_START_ATTR[status])
            if not stage_start:
                return None
            return banked + (datetime.utcnow() - stage_start).days
        stage_start = None
        if status in self._STAGE_START_ATTR:
            stage_start = getattr(self.first, self._STAGE_START_ATTR[status])
        elif status == ClaimStatus.PAYROLL_GENERATED.value:
            batch = self.first.payroll_batch
            stage_start = batch.generated_at if batch else None
        if not stage_start:
            return None
        return (datetime.utcnow() - stage_start).days

    @property
    def processing_days(self):
        """Total days elapsed from prepared_at (when this claim was
        originally posted/filed) to closed_at/cancelled_at (the moment it
        was actually paid or cancelled), or to now if it's still moving
        through the pipeline -- a running count of how long the whole
        thing has taken so far, as opposed to stage_days above which only
        covers the current stage."""
        posted_at = self.first.prepared_at
        if not posted_at:
            return None
        end_at = self.first.closed_at or self.first.cancelled_at or datetime.utcnow()
        return max(0, (end_at - posted_at).days)


def _bank_and_reenter_stage(claim, leaving_status, entering_status):
    """Call at every claim status transition that touches SUBMITTED or
    CHECKED on either side -- forward (checker_review, audit_review, their
    batch equivalents, admin_edit's SUBMITTED->AUDITED promotion) or
    backward (revert_claim, return_to_preparer, resubmit_claim) -- so
    _ClaimEntry.stage_days stays accurate across a stage being revisited.
    A no-op for any status other than SUBMITTED/CHECKED on either side
    (e.g. AUDITED->PAYROLL_GENERATED), so it's safe to call unconditionally
    rather than only from the specific paths that actually need it.

    Leaving SUBMITTED or CHECKED: banks the elapsed time since this visit
    started (its *_stage_reentered_at if this was itself a re-entry, else
    the normal prepared_at/checked_at) onto that stage's running total, so
    the time isn't lost once the claim moves on.

    Entering SUBMITTED or CHECKED: only revert_claim and resubmit_claim
    land here (checker_review/audit_review/their batch equivalents always
    freshly set checked_at/audited_at themselves), and neither of those
    touches prepared_at/checked_at -- without this, a claim sent back into
    a stage it already left once would compute stage_days from that
    original, now-stale timestamp instead of from the moment it actually
    came back.

    A no-op if leaving_status == entering_status -- e.g. a Checker re-saving
    an edit on a claim that was already CHECKED (checker_review allows this,
    see its own docstring) isn't a real transition, and must not reset the
    stage clock for a claim that never actually stopped waiting on Audit."""
    if leaving_status == entering_status:
        return
    now = datetime.utcnow()
    if leaving_status in _ClaimEntry._BANKED_STAGE_ATTRS:
        banked_attr, reentered_attr = _ClaimEntry._BANKED_STAGE_ATTRS[leaving_status]
        stage_start = getattr(claim, reentered_attr) or getattr(claim, _ClaimEntry._STAGE_START_ATTR[leaving_status])
        if stage_start:
            setattr(claim, banked_attr, (getattr(claim, banked_attr) or 0) + (now - stage_start).days)
    if entering_status in _ClaimEntry._BANKED_STAGE_ATTRS:
        _, reentered_attr = _ClaimEntry._BANKED_STAGE_ATTRS[entering_status]
        setattr(claim, reentered_attr, now)


def _optical_dental_sibling(claim):
    """The other half of a historical combined Optical & Dental submission,
    if any -- same control number, the other of the two benefit types.
    Optical and Dental are filed as fully independent claims going forward
    (each with its own control number, see app/form_numbering.py), so this
    only ever finds a match for claims filed before that change; a new
    Optical or Dental claim never shares a form_number with anything and
    always returns None here, by construction, not as a special case."""
    if claim.benefit_type not in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value) or not claim.form_number:
        return None
    sibling_type = BenefitType.DENTAL.value if claim.benefit_type == BenefitType.OPTICAL.value else BenefitType.OPTICAL.value
    return Claim.query.filter(
        Claim.form_number == claim.form_number, Claim.benefit_type == sibling_type, Claim.id != claim.id,
    ).first()


def _group_entries_by_department(entries):
    """Splits claim list entries (_ClaimEntry) into department groups --
    [{"name", "entries"}] -- alphabetical by the employee's department,
    keeping the given order within each. Entries that aren't one
    employee's come last in their own groups: "No Department", "Charge to
    Office" (Chargeable to Office Hospital claims) and "Batches (multiple
    employees)" (Medical Allowance / HMO batches). Used by the Claims list,
    the Payroll tab's ready-for-payroll list and the payroll batch page."""
    def key(entry):
        if entry.is_group and entry.spans_multiple_employees:
            return (3, "", "Batches (multiple employees)")
        if entry.first.is_chargeable_to_office or entry.first.employee is None:
            return (2, "", "Charge to Office")
        dept = (entry.first.employee.department or "").strip()
        return (1, "", "No Department") if not dept else (0, dept.upper(), dept)
    groups = []
    for entry in sorted(entries, key=lambda e: key(e)[:2]):
        name = key(entry)[2]
        if not groups or groups[-1]["name"] != name:
            groups.append({"name": name, "entries": []})
        groups[-1]["entries"].append(entry)
    return groups


def _group_claims_for_display(claims):
    """Collapse a flat claim list into _ClaimEntry rows, one per distinct
    control number, preserving the input order of first appearance."""
    groups = {}
    order = []
    for c in claims:
        key = c.form_number or f"__unnumbered_{c.id}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(c)
    return [_ClaimEntry(groups[key]) for key in order]


def _consolidate_payroll_by_benefit(claims):
    """Groups a payroll batch's claims into one section per benefit type
    (in BenefitType's own declared order), and within each section,
    consolidates multiple claims for the SAME employee of that same
    benefit type into a single summed row -- for the printable payroll
    reimbursement form (see claims.payroll_print). Cancelled claims are
    excluded entirely, same convention as everywhere else totals are shown."""
    active = [c for c in claims if not c.is_cancelled]
    by_type = {}
    for c in active:
        by_type.setdefault(c.benefit_type, []).append(c)

    sections = []
    for bt in BenefitType:
        type_claims = by_type.get(bt.value)
        if not type_claims:
            continue

        by_employee = {}
        emp_order = []
        for c in type_claims:
            if c.employee_id not in by_employee:
                by_employee[c.employee_id] = []
                emp_order.append(c.employee_id)
            by_employee[c.employee_id].append(c)

        # Medical, Hospital, and HMO Premium share one tax model (see
        # _medical_hospital_split / the HMO branch in app/tax.py): the
        # shared ceiling charges the reimbursement AND its tax together, so
        # nontaxable + taxable sums to net_reimbursable for these three, NOT
        # the reportable/gross claim -- "Benefit" has to be net + tax to
        # show the actual claim, same convention HMO already used. Optical,
        # Dental, and Medical Allowance are the opposite: tax comes out of
        # the claim itself, so nontaxable + taxable already IS the
        # reportable gross amount there.
        uses_gross_up = bt in (BenefitType.MEDICAL, BenefitType.HOSPITAL, BenefitType.HMO_PREMIUM)
        rows = []
        for emp_id in emp_order:
            emp_claims = by_employee[emp_id]
            totals = {"benefit": Decimal("0"), "nontaxable": Decimal("0"), "taxable": Decimal("0"),
                      "tax": Decimal("0"), "cash_advance": Decimal("0"), "net": Decimal("0")}
            for c in emp_claims:
                snap = c.tax_snapshot or {}
                nontaxable = Decimal(str(snap.get("nontaxable_portion", 0)))
                taxable = Decimal(str(snap.get("taxable_portion", 0)))
                tax = Decimal(str(snap.get("tax_amount", 0)))
                net = Decimal(str(snap.get("net_reimbursable", 0)))
                # net + tax for Medical/Hospital/HMO (see uses_gross_up
                # above); nontaxable + taxable for every other type -- NOT
                # gross_claimed, which is what the employee originally asked
                # for before any ceiling capped it down, so a claim that
                # exceeded its ceiling would show an inflated "Benefit" here
                # that didn't reconcile with Net Pay. The excess itself is
                # never reimbursed, so it has no place on a form about
                # what's actually being paid out.
                benefit = (net + tax) if uses_gross_up else (nontaxable + taxable)
                # A Hospital claim charged to a cash advance already had this
                # much handed to the employee up front -- shown here so "Net
                # Pay" (below) is legible as net minus this deduction, not
                # the full entitlement paid out a second time.
                cash_advance = Decimal(str(c.cash_advance_drawn_total or 0))
                # payroll_due is what's actually still owed through Payroll --
                # same net-minus-advance-floored-at-0 formula as cash_advance
                # above, but read from the one property everywhere else in
                # the payroll flow uses (generate_payroll, revert_claim's
                # batch-total recompute), instead of re-deriving it here too.
                net_payable = Decimal(str(c.payroll_due if c.payroll_due is not None else 0))
                totals["benefit"] += benefit
                totals["nontaxable"] += nontaxable
                totals["taxable"] += taxable
                totals["tax"] += tax
                totals["cash_advance"] += cash_advance
                totals["net"] += net_payable
            rows.append({
                "employee": emp_claims[0].employee,
                "claim_ids": [c.id for c in emp_claims],
                **totals,
            })
        # Grouped by department (alphabetical, "No Department" last), then
        # by name; the form prints a heading before and a subtotal after
        # each department's rows (dept_start / dept_end / dept_total).
        def dept_of(row):
            return (row["employee"].department or "").strip() if row["employee"] else ""
        rows.sort(key=lambda r: (dept_of(r) == "", dept_of(r).upper(), r["employee"].full_name.upper()))
        sum_keys = ("benefit", "nontaxable", "taxable", "tax", "cash_advance", "net")
        for i, row in enumerate(rows):
            dept = dept_of(row)
            row["department"] = dept or "No Department"
            row["dept_start"] = i == 0 or dept_of(rows[i - 1]) != dept
            row["dept_end"] = i == len(rows) - 1 or dept_of(rows[i + 1]) != dept
        start = 0
        for i, row in enumerate(rows):
            if row["dept_end"]:
                members = rows[start:i + 1]
                row["dept_total"] = {k: sum((m[k] for m in members), Decimal("0")) for k in sum_keys}
                row["dept_count"] = len(members)
                for m in members:
                    m["dept_count"] = len(members)
                start = i + 1

        subtotal = {
            key: sum((r[key] for r in rows), Decimal("0"))
            for key in sum_keys
        }
        sections.append({
            "benefit_type": bt.value,
            "label": bt.value.replace("_", " ").title(),
            "rows": rows,
            "subtotal": subtotal,
        })
    return sections


def _parse_claim_ids(raw_values):
    """Checkbox values from a grouped row carry every member id as a
    comma-joined string (see _ClaimEntry.ids_csv); a single-claim row's
    checkbox is just its own id. Flattens either into a plain int list."""
    ids = []
    for value in raw_values:
        for part in value.split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    return ids


def _sticky_rows(form, field_map):
    """Rebuilds a dynamic-row table's (medicine/lab-test, existing-
    prescription-charge, or hospital Table of Claims row) submitted values
    as a list of per-row dicts, so a validation failure can re-populate
    those JS-rendered rows in the template instead of silently wiping
    whatever the preparer already typed. field_map: {row dict key ->
    request.form field name}; rows are aligned positionally by list length
    (the longest of the mapped fields), same order originally submitted.
    Checkbox-only fields (only present in the form when checked, with no
    positional correspondence to a row) don't belong in field_map -- they're
    left for the preparer to re-check rather than risk misaligning every
    other field in the row."""
    lists = {key: form.getlist(name) for key, name in field_map.items()}
    row_count = max((len(v) for v in lists.values()), default=0)
    return [
        {key: (lists[key][i] if i < len(lists[key]) else "") for key in field_map}
        for i in range(row_count)
    ]


def _build_workspace_context(active_tab="all", claim_form_override=None):
    """Shared by index() and new()'s validation-failure paths so both land on the
    same tabbed Claims Workspace (All Claims / New Claim / Audit Queue / Payroll)
    instead of bouncing the user out to a separate standalone page.

    "All Claims" is deliberately unrestricted for every role -- any logged-in
    user can browse any claim, any status, any preparer, same as Admin always
    could (the Checker/Audit/Payroll queues below are separate, role-scoped
    views for actually acting on a claim at its current workflow stage; this
    tab is pure browsing/reference, not a work queue). It shows every claim,
    every type, by default -- grouped by benefit type then by control number,
    reading top-to-bottom like the printed control-number register -- with
    the benefit-type buttons above the table narrowing it down to one type
    on request, rather than requiring a type to be picked before anything
    shows at all."""
    browse_choices = BenefitType.choices()
    type_order = {value: i for i, (value, _label) in enumerate(browse_choices)}
    valid_types = set(type_order)
    selected_benefit_type = request.args.get("benefit_type") or None
    if selected_benefit_type == "__all__":
        selected_benefit_type = None  # old sentinel for "no filter" -- kept accepted for any bookmarked link
    elif selected_benefit_type not in valid_types:
        selected_benefit_type = None  # ignore a bogus/unrecognized value the same as none at all

    if selected_benefit_type is None:
        claims = sorted(
            _group_claims_for_display(Claim.query.all()),
            key=lambda e: (type_order.get(e.first.benefit_type, len(type_order)), e.first.form_number or ""),
        )
    else:
        claims = sorted(
            _group_claims_for_display(Claim.query.filter_by(benefit_type=selected_benefit_type).all()),
            key=lambda e: -max(e.ids),
        )

    # Grouped by the employee's department (alphabetical), keeping the order
    # above within each department. Entries that aren't one employee's go
    # last, in their own groups: Chargeable to Office Hospital claims, then
    # Medical Allowance / HMO batches spanning several employees.
    claim_groups = _group_entries_by_department(claims)

    context = {
        "claims": claims,
        "claim_groups": claim_groups,
        "selected_benefit_type": selected_benefit_type,
        "benefit_type_choices": browse_choices,
        "active_tab": active_tab,
        "new_claim_form": None,
        "no_employees": False,
    }

    if current_user.role in (Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        all_employees = Employee.active_query() \
            .order_by(Employee.surname, Employee.first_name).all()
        context["all_employees"] = all_employees
        # For the New Claim form's live Gross Benefit preview only -- the
        # server always recomputes authoritatively from this same rate at
        # submission time, so this is informational, not load-bearing.
        context["employee_tax_rates"] = {e.id: str(e.tax_rate) for e in all_employees}
        # Available (remaining) benefit balance per employee, shown on the
        # New Claim form as a reference for max claimable benefit -- see
        # _employee_available_balances.
        context["employee_available_balances"] = _employee_available_balances(all_employees)
        context["excess_allowed_years"] = excess_allowed_years()
        context["excess_custom_supported"] = excess_custom_amount_supported()
        context["balance_reference_year"] = current_year()
        # Every prescription + its items, for the New Claim form's "Charge to
        # existing Prescription Control Number" picker -- filtered client-side
        # to the selected employee, see workspace.html's script block. Items
        # are fixed once registered (particulars/dosage/period/maintenance),
        # so only quantity/invoice fields are editable when charging one.
        context["employee_prescriptions"] = [
            {
                "employee_id": rx.employee_id,
                "control_number": rx.control_number,
                "doctor_name": rx.doctor_name,
                "date_issued": rx.date_issued.strftime("%Y-%m-%d") if rx.date_issued else "",
                "items": [
                    {
                        "id": item.id,
                        "particulars": item.particulars,
                        "dosage_per_day": str(item.dosage_per_day) if item.dosage_per_day is not None else "",
                        "dosage_unit": item.dosage_unit or "",
                        "prescribed_period_days": item.prescribed_period_days or "",
                        "is_maintenance": item.is_maintenance,
                        "max_quantity": str(item.max_quantity) if item.max_quantity is not None else None,
                        "max_quantity_unit": item.max_quantity_unit or "",
                        "available_quantity": str(item.available_quantity) if item.available_quantity is not None else None,
                        # A no-cap item (plain lab test/consultation fee, no
                        # dosage tracking) has no available_quantity to fall
                        # to zero once used -- this is what lets the New
                        # Claim form's item picker tell "already claimed
                        # once, a one-off service" apart from "never
                        # charged yet, still worth offering" for those.
                        "has_active_charge": any(not c.claim.is_cancelled for c in item.charges),
                        # Lets the New Claim form mirror maintenance_pool_days_used()
                        # client-side, so a new maintenance-medicine row's live
                        # Maximum Benefit preview already reflects days used by an
                        # existing item for the same medicine this year, instead of
                        # only finding out once it's actually submitted.
                        "maintenance_days_granted": item.maintenance_days_granted,
                    }
                    for item in rx.items
                ],
            }
            for rx in Prescription.query.order_by(Prescription.date_issued.desc()).all()
        ]
        # Suggestion/autocomplete <datalist> sources for the New Claim form
        # only (medicine Particulars/Brand/Doctor's Name, Hospital
        # Particulars/Patient Name/Name of Hospital) -- gated to that tab
        # since every other Claims Workspace tab (All Claims, Checker,
        # Audit, Payroll, Cash Advances, Adjustments) is a full page load of
        # its own (no client-side tab switching -- see workspace.html) and
        # never renders these datalists, so computing all 6 distinct-value
        # queries on every one of those loads was pure waste.
        if active_tab == "new":
            context["medicine_suggestions"] = [
                row[0] for row in db.session.query(PrescriptionItem.particulars)
                .filter(PrescriptionItem.particulars.isnot(None), PrescriptionItem.particulars != "")
                .distinct().order_by(PrescriptionItem.particulars).limit(500).all()
            ]
            context["doctor_name_suggestions"] = [
                row[0] for row in db.session.query(Prescription.doctor_name)
                .filter(Prescription.doctor_name.isnot(None), Prescription.doctor_name != "")
                .distinct().order_by(Prescription.doctor_name).limit(500).all()
            ]
            context["medicine_brand_suggestions"] = [
                row[0] for row in db.session.query(ClaimPrescriptionCharge.brand)
                .filter(ClaimPrescriptionCharge.brand.isnot(None), ClaimPrescriptionCharge.brand != "")
                .distinct().order_by(ClaimPrescriptionCharge.brand).limit(500).all()
            ]
            context["hospital_particulars_suggestions"] = [
                row[0] for row in db.session.query(ClaimHospitalCharge.particulars)
                .filter(ClaimHospitalCharge.particulars.isnot(None), ClaimHospitalCharge.particulars != "")
                .distinct().order_by(ClaimHospitalCharge.particulars).limit(500).all()
            ]
            context["patient_name_suggestions"] = [
                row[0] for row in db.session.query(Claim.patient_name)
                .filter(Claim.benefit_type == BenefitType.HOSPITAL.value,
                        Claim.patient_name.isnot(None), Claim.patient_name != "")
                .distinct().order_by(Claim.patient_name).limit(500).all()
            ]
            context["hospital_name_suggestions"] = [
                row[0] for row in db.session.query(Claim.provider_name)
                .filter(Claim.benefit_type == BenefitType.HOSPITAL.value,
                        Claim.provider_name.isnot(None), Claim.provider_name != "")
                .distinct().order_by(Claim.provider_name).limit(500).all()
            ]
        employee_choices = [(e.id, f"{e.full_name} ({e.department})") for e in all_employees]
        if not employee_choices:
            context["no_employees"] = True

        if claim_form_override is not None:
            context["new_claim_form"] = claim_form_override
            # claim_form_override is only ever passed from new()'s own
            # validation-failure paths -- i.e. this is always a re-render of
            # a real rejected submission, never a plain GET. new_claim_form
            # above (a real WTForms form) already keeps its own fields'
            # submitted values, but the medicine/lab-test, existing-
            # prescription-charge, and hospital Table of Claims rows are
            # plain JS-rendered markup fed from raw request.form lists, not
            # WTForms fields -- without this they'd be silently wiped on
            # re-render, forcing everything already typed to be retyped
            # just to fix the one field that actually failed validation.
            context["sticky_rx_items"] = _sticky_rows(request.form, {
                "particulars": "rx_item_particulars", "dosage_per_day": "rx_item_dosage_per_day",
                "dosage_unit": "rx_item_dosage_unit", "prescribed_period_days": "rx_item_prescribed_period_days",
                "is_maintenance": "rx_item_is_maintenance", "invoice_number": "rx_item_invoice_number",
                "invoice_date": "rx_item_invoice_date", "brand": "rx_item_brand",
                "quantity_claimed": "rx_item_quantity_claimed", "amount": "rx_item_amount",
                "discount": "rx_item_discount",
            })
            context["sticky_rx_existing_items"] = _sticky_rows(request.form, {
                "item_id": "rx_existing_item_ids", "quantity": "rx_existing_quantities",
                "invoice_number": "rx_existing_invoice_number", "invoice_date": "rx_existing_invoice_date",
                "brand": "rx_existing_brand", "amount": "rx_existing_amount", "discount": "rx_existing_discount",
            })
            context["sticky_hospital_items"] = _sticky_rows(request.form, {
                "date": "hospital_item_date", "invoice_number": "hospital_item_invoice_number",
                "supplier_name": "hospital_item_supplier_name", "particulars": "hospital_item_particulars",
                "amount": "hospital_item_amount",
            })
            context["sticky_od_items"] = _sticky_rows(request.form, {
                "provider_name": "od_item_provider_name",
                "invoice_number": "od_item_invoice_number", "invoice_date": "od_item_invoice_date",
                "amount": "od_item_amount",
            })
        elif employee_choices:
            form = ClaimForm()
            form.employee_id.choices = employee_choices
            if not form.claim_year.data:
                form.claim_year.data = current_year()
            context["new_claim_form"] = form

    if current_user.role in (Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        checker_claims = Claim.query.filter_by(status=ClaimStatus.SUBMITTED.value).order_by(Claim.prepared_at).all()
        context["checker_claims"] = sorted(
            _group_claims_for_display(checker_claims), key=lambda e: e.first.prepared_at or datetime.min
        )

    if current_user.role in (Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        audit_claims = Claim.query.filter_by(status=ClaimStatus.CHECKED.value).order_by(Claim.checked_at).all()
        context["audit_claims"] = sorted(
            _group_claims_for_display(audit_claims), key=lambda e: e.first.checked_at or datetime.min
        )

    if current_user.role in (Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value) \
            or current_user.has_capability(Capability.GENERATE_PAYROLL.value):
        # Cashier can see this tab too (they need the Payroll Batches list
        # to reach payroll_detail and mark one Paid) but can't generate a
        # batch -- see the Generate Payroll Batch section's own role gate in
        # workspace.html. Also shown to anyone separately granted the
        # generate_payroll capability -- without this, that grant would be
        # inert: the tab (and the button whose own visibility check already
        # honors the capability) would never even render for them. Hospital
        # claims never reach Payroll -- they're
        # charged to a Cash Advance and settle when that CV's liquidation is
        # confirmed instead (see claims.confirm_cash_advance_liquidation),
        # or, if Chargeable to Office, they're already tax-exempt and
        # outside this whole workflow.
        # payroll_batch_id IS NULL: an unlocked claim (see app/payroll_unlock.py)
        # is Audited but still belongs to the paid batch it came from -- it
        # must never be swept into a new payroll and paid twice.
        payroll_claims = Claim.query.filter(
            Claim.status == ClaimStatus.AUDITED.value, Claim.benefit_type != BenefitType.HOSPITAL.value,
            Claim.payroll_batch_id.is_(None),
        ).order_by(Claim.audited_at).all()
        context["payroll_claims"] = sorted(
            _group_claims_for_display(payroll_claims), key=lambda e: e.first.audited_at or datetime.min
        )
        context["payroll_claim_groups"] = _group_entries_by_department(context["payroll_claims"])
        context["payroll_batches"] = PayrollBatch.query.order_by(PayrollBatch.generated_at.desc()).all()

    if current_user.role in (Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        # A Preparer only ever needs to act on their OWN returned claims;
        # Admin/TCO see every one, for oversight (same broad-access pattern
        # as every other tab here).
        returned_query = Claim.query.filter_by(status=ClaimStatus.RETURNED.value)
        if current_user.role == Role.PREPARER.value:
            returned_query = returned_query.filter_by(prepared_by_id=current_user.id)
        context["returned_claims"] = sorted(
            _group_claims_for_display(returned_query.all()), key=lambda e: e.first.returned_at or datetime.min
        )

    if current_user.role in (
        Role.PREPARER.value, Role.AUDIT.value, Role.BOOKKEEPER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    ) or current_user.has_capability(Capability.CONFIRM_LIQUIDATION.value):
        # Audit/Bookkeeper need this tab for its Confirm Liquidation button
        # (see claims.confirm_cash_advance_liquidation) -- the "Register a
        # Cash Advance" form is really a Preparer action, but showing it to
        # Audit/Bookkeeper too is harmless (new_cash_advance's own role
        # gate still rejects them if they somehow submitted it). Also shown
        # to anyone separately granted the confirm_liquidation capability,
        # for the same reason as the Payroll tab's capability check above.
        context["cash_advance_form"] = CashAdvanceForm(formdata=None)
        all_advances = CashAdvance.query.order_by(CashAdvance.date_advanced.desc()).all()
        context["cash_advances"] = all_advances
        # Informational data for the JS on the "Register a Cash Advance"
        # form: an autocomplete list of requestor names already used (typos
        # against a past name would otherwise silently break the unreturned-
        # balance lookup below), plus every advance with money still
        # outstanding, so a warning can be shown -- non-blocking -- when the
        # entered requestor already has one open.
        seen_names = set()
        distinct_requestor_names = []
        for a in all_advances:
            name = (a.requested_by or "").strip()
            key = name.lower()
            if name and key not in seen_names:
                seen_names.add(key)
                distinct_requestor_names.append(name)
        context["distinct_requestor_names"] = distinct_requestor_names
        context["open_cash_advances_json"] = [
            {
                "requested_by": a.requested_by or "",
                "control_number": a.control_number or "",
                # What's STILL actually outstanding, not raw remaining_balance
                # -- an advance whose unused balance was already recorded as
                # returned (see update_cash_advance_return_info) has nothing
                # left owing even though remaining_balance itself stays
                # positive forever (it's Advance - Charged, not touched by a
                # return), which was making this warning fire on advances
                # already fully reconciled and liquidated.
                "remaining_balance": float(a.total_recoverable - (a.return_amount or 0)),
            }
            for a in all_advances if (a.total_recoverable - (a.return_amount or 0)) > 0
        ]

    if current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        # Keyed by (claim_id, is_tax_only) -- a cash correction and a
        # tax-only correction are independent slots on the same claim (see
        # create_adjustment's own same-kind duplicate check), so a claim
        # with only a tax-only entry on file must still surface a later,
        # genuinely different cash gap, and vice versa.
        already_booked_pairs = {
            (a.claim_id, a.is_tax_only) for a in BenefitAdjustment.query.filter(
                BenefitAdjustment.status != AdjustmentStatus.CANCELLED.value
            ).all()
        }
        # Surfaced for review regardless of the claim's stage -- workspace.html's
        # Adjustments tab shows a "Create Adjustment Entry" button only for a
        # claim create_adjustment() would actually accept (see
        # ADJUSTMENT_ELIGIBLE_STATUSES there), and points at the right
        # alternative (reopen Checker/Audit, or revert + return to the
        # Preparer) for everything still correctable directly.
        context["detected_gaps"] = detect_all_adjustment_gaps(exclude_pairs=already_booked_pairs)
        # Every claim that went over its ceiling this year -- reimbursed
        # beyond it (with the tax on that excess) or not -- same rows as the
        # Adjustments & Excess report (app/reports/routes.py).
        from app.reports.routes import _build_adjustments_and_excess_report
        excess_year = request.args.get("excess_year", type=int) or current_year()
        excess_claims, excess_totals, _adjs, _adj_totals = _build_adjustments_and_excess_report(excess_year)
        context.update(excess_claims=excess_claims, excess_totals=excess_totals, excess_year=excess_year)
        context["pending_adjustments"] = BenefitAdjustment.query.options(
            joinedload(BenefitAdjustment.employee)
        ).filter_by(status=AdjustmentStatus.PENDING.value).order_by(BenefitAdjustment.created_at).all()
        context["tax_correction_entries"] = BenefitAdjustment.query.options(
            joinedload(BenefitAdjustment.employee)
        ).filter(
            BenefitAdjustment.status == AdjustmentStatus.RECORDED.value,
            BenefitAdjustment.batch_id.is_(None),
        ).order_by(BenefitAdjustment.created_at.desc()).all()
        # A standalone tax-only entry (never grouped into a Tax Correction
        # Summary batch) has no AdjustmentBatch row to keep it visible under
        # Adjustment Batches once Closed -- without this, closing it would
        # make it vanish from this tab entirely (it's still on the Employee
        # Ledger and the Adjustments & Excess report, but not here, where
        # Admin/TCO are actually working). Kept as its own reference-only
        # list, same as Adjustment Batches below.
        context["closed_tax_corrections"] = BenefitAdjustment.query.options(
            joinedload(BenefitAdjustment.employee)
        ).filter(
            BenefitAdjustment.status == AdjustmentStatus.CLOSED.value,
            BenefitAdjustment.batch_id.is_(None),
        ).order_by(BenefitAdjustment.created_at.desc()).all()
        context["adjustment_batches"] = AdjustmentBatch.query.order_by(AdjustmentBatch.generated_at.desc()).all()

    return context


@claims_bp.route("/")
@login_required
def index():
    """Combined Claims workspace: All Claims, New Claim, Audit Queue, and Payroll
    together as tabs on one screen, each tab shown only if the user's role allows it."""
    context = _build_workspace_context(request.args.get("tab", "all"))
    return render_template("claims/workspace.html", **context)


@claims_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def new():
    if request.method == "GET":
        return redirect(url_for("claims.index", tab="new"))

    form = ClaimForm()
    form.employee_id.choices = [(e.id, f"{e.full_name} ({e.department})") for e in
                                 Employee.active_query()
                                 .order_by(Employee.surname, Employee.first_name).all()]
    if not form.employee_id.choices:
        flash("Enroll at least one employee before creating a claim.", "warning")
        return redirect(url_for("employees.new"))

    if form.validate_on_submit():
        bt = form.benefit_type.data
        # Read directly from raw form data, ahead of the Hospital-specific
        # block further down, so it can decide how `employee` itself gets
        # resolved -- employee_id's own DataRequired was relaxed to Optional
        # specifically for this case (see ClaimForm).
        is_chargeable_to_office = bt == BenefitType.HOSPITAL.value and bool(request.form.get("chargeable_to_office"))
        if is_chargeable_to_office:
            employee = Employee.get_office_placeholder(created_by_id=current_user.id)
        else:
            if not form.employee_id.data:
                flash("Select an employee.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)
            employee = db.session.get(Employee, form.employee_id.data)
            if not employee:
                flash("Select a valid employee.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

        description_items = []
        if bt == BenefitType.OPTICAL.value:
            description_items = form.optical_description_items.data
        elif bt == BenefitType.DENTAL.value:
            description_items = form.dental_description_items.data

        od_charge_rows = []
        od_total_claim = Decimal("0")
        if bt in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value):
            # Provider is no longer a single claim-level field for these two
            # types -- it's captured per row in the Table of Claims instead
            # (_parse_od_charge_rows requires it there), since different
            # receipts on the same claim can come from different providers.
            if not form.service_date.data or not (description_items or form.description_other.data):
                flash(
                    "Optical/Dental claims require the standard form to be fully accomplished: "
                    "date and at least one description item.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            od_charge_rows, od_total_claim, od_error = _parse_od_charge_rows(request.form)
            if od_error:
                flash(od_error, "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

        if bt not in (
            BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value,
            BenefitType.OPTICAL.value, BenefitType.DENTAL.value,
        ) and not form.amount_claimed.data:
            flash("Amount Claimed is required.", "danger")
            context = _build_workspace_context("new", claim_form_override=form)
            return render_template("claims/workspace.html", **context)

        hospital_cash_advance_draws = []  # list of (CashAdvance, Decimal amount_drawn)
        hospital_gross_benefit = None
        hospital_charge_rows = []  # dicts: date, invoice_number, supplier_name, particulars, amount
        hospital_total_claim = Decimal("0")
        if bt == BenefitType.HOSPITAL.value:
            if not (form.patient_name.data and form.patient_name.data.strip()):
                flash("Name of Patient is required for a Hospitalization claim.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            item_dates = request.form.getlist("hospital_item_date")
            item_invoice_numbers = request.form.getlist("hospital_item_invoice_number")
            item_supplier_names = request.form.getlist("hospital_item_supplier_name")
            item_particulars = request.form.getlist("hospital_item_particulars")
            item_amounts = request.form.getlist("hospital_item_amount")

            for date_raw, inv_no, supplier_name, particulars, amt_raw in zip(
                item_dates, item_invoice_numbers, item_supplier_names, item_particulars, item_amounts
            ):
                particulars = (particulars or "").strip()
                amt_raw = (amt_raw or "").replace(",", "").strip()
                if not particulars and not amt_raw:
                    continue
                try:
                    amount = Decimal(amt_raw) if amt_raw else None
                except Exception:
                    amount = None
                # Decimal("NaN")/Decimal("Infinity") construct without
                # raising, but a later comparison (amount <= 0) raises
                # InvalidOperation uncaught -- normalize to the same
                # "invalid" path as a parse failure instead of a 500.
                if amount is not None and not amount.is_finite():
                    amount = None
                if not particulars or not amount or amount <= 0:
                    flash("Each row in the Table of Claims needs Particulars and a valid Amount of Claim.", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)

                row_date = None
                if (date_raw or "").strip():
                    try:
                        row_date = datetime.strptime(date_raw.strip(), "%Y-%m-%d").date()
                    except ValueError:
                        row_date = None

                hospital_charge_rows.append({
                    "date": row_date, "invoice_number": (inv_no or "").strip() or None,
                    "supplier_name": (supplier_name or "").strip() or None,
                    "particulars": particulars, "amount": amount,
                })
                hospital_total_claim += amount

            if not hospital_charge_rows:
                flash("Hospitalization claims require at least one row in the Table of Claims.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            # Chargeable to Office skips the ceiling and tax entirely (see
            # app/tax.py's carve-out) -- a direct company expense, not
            # something the employee is ultimately taxed on -- but it still
            # needs a Cash Advance like every other Hospital claim: every
            # Hospital claim must be tied to a specific CV before it can be
            # posted at all, whether or not it's also Chargeable to Office.
            # (is_chargeable_to_office itself is already resolved above --
            # employee resolution needed to know it first.)
            # Preparer's choice of whether this claim may draw on the shared
            # de-minimis pool at all -- unchecked forces the whole claim
            # taxable and leaves the pool untouched for other claims (see
            # app/tax.py's MEDICAL/HOSPITAL branch). Checkbox defaults to
            # checked in the form, so absence in POST data means unchecked.
            hospital_apply_deminimis = bool(request.form.get("hospital_apply_deminimis"))

            # A claim can draw from more than one open cash advance if a
            # single CV's remaining balance isn't enough to cover it -- the
            # split across whichever CV(s) the preparer selects is always
            # computed here by the system (never typed in by hand), so it
            # can never fail to sum to the claim total or overdraw any one
            # CV's own remaining balance (see ClaimCashAdvanceCharge).
            raw_cash_advance_ids = request.form.getlist("cash_advance_ids")
            if not raw_cash_advance_ids:
                flash("Hospital claims must be charged to a Cash Advance.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            selected_advances = []
            seen_advance_ids = set()
            for raw_id in raw_cash_advance_ids:
                raw_id = (raw_id or "").strip()
                advance = db.session.get(CashAdvance, int(raw_id)) if raw_id.isdigit() else None
                if not advance:
                    flash("Select valid cash advance(s), or leave it blank.", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)
                if not advance.is_open_for_charging:
                    flash(
                        f"CV {advance.control_number} is {advance.status.replace('_', ' ')} and can no longer "
                        "be charged -- deselect it, or ask Audit to revert its liquidation first.",
                        "danger",
                    )
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)
                if advance.id in seen_advance_ids:
                    continue  # same CV checked more than once -- harmless, just don't double it up
                seen_advance_ids.add(advance.id)
                selected_advances.append(advance)

            # A claim is allowed to exceed the selected CV(s)' combined
            # remaining balance -- a hospital bill often does run higher
            # than what was advanced. Every selected CV except the last
            # still only draws up to its own remaining balance (the normal
            # oldest-first split); the last one absorbs whatever's still
            # needed after that, even past its own remaining balance,
            # pushing that CV's own remaining_balance negative -- which the
            # Liquidation Form already shows correctly as "Additional
            # Reimbursement Due to Requestor".
            remaining_needed = hospital_total_claim
            for i, advance in enumerate(selected_advances):
                if remaining_needed <= 0:
                    break
                is_last = i == len(selected_advances) - 1
                draw = remaining_needed if is_last else min(remaining_needed, max(advance.remaining_balance, Decimal("0")))
                if draw > 0:
                    hospital_cash_advance_draws.append((advance, draw))
                    remaining_needed -= draw

            # Same gross-up treatment as a Medical prescription item's Amount ->
            # Gross Benefit (see compute_gross_benefit): the Total Claim is what
            # was actually invoiced/advanced, grossed back up to the
            # tax-inclusive figure the claim itself is recorded at, then fed
            # into the normal de-minimis waterfall like any other claim.
            # Chargeable to Office is fully tax-exempt (see app/tax.py's
            # carve-out), so there's no tax to gross up for -- amount_claimed
            # is just the raw invoiced total.
            if is_chargeable_to_office:
                hospital_gross_benefit = hospital_total_claim
            else:
                hospital_gross_benefit = compute_gross_benefit(hospital_total_claim, Decimal("0"), employee.tax_rate)

        rx_file = None
        rx_new_items = []
        rx_charges = []  # dicts: item, quantity_claimed, invoice fields, amount, discount, gross_benefit
        # (amount, discount) pairs for every actually-charged row (existing
        # and new items alike) -- the claim's Amount Claimed is grossed up
        # from their SUM once (compute_total_gross_benefit), not from
        # summing each row's own already-rounded gross_benefit.
        rx_net_pairs = []
        medical_apply_deminimis = bool(request.form.get("medical_apply_deminimis"))
        if bt == BenefitType.MEDICAL.value:
            employee_tax_rate = employee.tax_rate

            def _create_prescription_and_items():
                """Creates the Prescription + its PrescriptionItem rows from
                rx_new_items -- shared by the pure-registration short-circuit
                below and the normal claim-filing path further down, so a
                prescription is built identically either way. Appends a
                rx_charges entry for each item that DOES have an amount (i.e.
                is actually being charged as part of a claim right now); a
                register-only item (amount is None -- no invoice yet) gets
                only the item itself, no charge."""
                prescription = Prescription(
                    employee_id=employee.id,
                    control_number=assign_prescription_control_number(form.rx_date_issued.data),
                    doctor_name=form.rx_doctor_name.data.strip(),
                    date_issued=form.rx_date_issued.data,
                    created_by_id=current_user.id,
                )
                db.session.add(prescription)
                db.session.flush()  # assign prescription.id for file storage

                if rx_file and getattr(rx_file, "filename", ""):
                    rx_filename = secure_filename(rx_file.filename)
                    prescription.document_filename = rx_filename
                    prescription.document_filepath = storage.save(
                        rx_file, f"prescriptions/prescription_{prescription.id}", rx_filename
                    )

                for row in rx_new_items:
                    item = PrescriptionItem(
                        prescription_id=prescription.id,
                        particulars=row["particulars"], dosage_per_day=row["dosage_per_day"],
                        dosage_unit=row["dosage_unit"], prescribed_period_days=row["prescribed_period_days"],
                        is_maintenance=row["is_maintenance"], max_quantity=row["max_quantity"],
                        max_quantity_unit=row["max_quantity_unit"],
                        maintenance_days_granted=row["maintenance_days_granted"],
                    )
                    db.session.add(item)
                    db.session.flush()  # assign item.id
                    if row["amount"] is not None:
                        rx_charges.append({
                            "item": item, "quantity_claimed": row["quantity_claimed"],
                            "invoice_number": row["invoice_number"], "invoice_date": row["invoice_date"],
                            "brand": row["brand"], "amount": row["amount"], "discount": row["discount"],
                            "gross_benefit": row["gross_benefit"],
                        })
                return prescription

            existing_item_ids = request.form.getlist("rx_existing_item_ids")
            existing_quantities = request.form.getlist("rx_existing_quantities")
            existing_invoice_numbers = request.form.getlist("rx_existing_invoice_number")
            existing_invoice_dates = request.form.getlist("rx_existing_invoice_date")
            existing_brands = request.form.getlist("rx_existing_brand")
            existing_amounts = request.form.getlist("rx_existing_amount")
            # Real per-row Discount, like rx_item_discount below -- the
            # Supplier VAT-Registered?/Senior-PWD Discount checkboxes that
            # can auto-fill it are JS-only (see workspace.html's
            # applyScpwdDiscount): whatever value lands here is trusted as
            # the actual discount, the same way it already is for new items.
            existing_discounts = request.form.getlist("rx_existing_discount")

            # The same item can now appear across several rows -- multiple
            # receipts for the same medicine in one claim (e.g. bought 10
            # tablets on one date, 10 more on another, both against the same
            # 30-tablet Max Limit) -- so item.available_quantity (a snapshot
            # of what's already committed to the database) can't be checked
            # against each row in isolation anymore; it has to be checked
            # against the RUNNING total charged so far in this submission,
            # or two rows could each individually pass while together
            # over-claiming past the cap.
            qty_charged_so_far_by_item = {}

            for raw_id, raw_qty, inv_no, inv_date_raw, brand, amt_raw, disc_raw in zip(
                existing_item_ids, existing_quantities, existing_invoice_numbers,
                existing_invoice_dates, existing_brands, existing_amounts, existing_discounts
            ):
                raw_id = (raw_id or "").strip()
                if not raw_id or not raw_id.isdigit():
                    continue
                item = db.session.get(PrescriptionItem, int(raw_id))
                if not item or item.prescription.employee_id != employee.id:
                    flash("Select a valid prescription item for this employee.", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)

                amt_raw = (amt_raw or "").replace(",", "").strip()
                try:
                    amount = Decimal(amt_raw) if amt_raw else None
                except Exception:
                    amount = None
                if amount is not None and not amount.is_finite():
                    amount = None
                if amount is None:
                    # Leave Amount blank to skip charging this item in THIS
                    # claim -- same "leave blank to just register" convention
                    # as the new-items table below. A prescription with
                    # several medicines doesn't have to be charged in full
                    # every time; whatever's left blank here just stays
                    # available for a later claim. Guard against the likely-
                    # accidental case first, though: someone who filled in
                    # Qty/Invoice/Brand/Discount clearly meant to charge this
                    # row and simply lost the Amount.
                    stray_fields = []
                    if (raw_qty or "").strip():
                        stray_fields.append("Qty Claimed")
                    if (inv_no or "").strip():
                        stray_fields.append("Invoice No.")
                    if (inv_date_raw or "").strip():
                        stray_fields.append("Invoice Date")
                    if (brand or "").strip():
                        stray_fields.append("Brand")
                    try:
                        stray_discount = Decimal((disc_raw or "0").replace(",", "").strip() or "0")
                    except Exception:
                        stray_discount = Decimal("0")
                    if stray_discount > 0:
                        stray_fields.append("Discount")
                    if stray_fields:
                        flash(
                            f"Row for '{item.particulars}' has {', '.join(stray_fields)} filled in but no Amount -- "
                            "enter an Amount to charge this item now, or clear those field(s) to leave it unclaimed.",
                            "danger",
                        )
                        context = _build_workspace_context("new", claim_form_override=form)
                        return render_template("claims/workspace.html", **context)
                    continue
                if amount <= 0:
                    flash(f"Enter a valid invoice amount for '{item.particulars}'.", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)

                qty = None
                if item.max_quantity is not None:
                    raw_qty = (raw_qty or "").strip()
                    try:
                        qty = Decimal(raw_qty) if raw_qty else None
                    except Exception:
                        qty = None
                    if qty is not None and not qty.is_finite():
                        qty = None
                    already_charged_this_submission = qty_charged_so_far_by_item.get(item.id, Decimal("0"))
                    remaining_for_this_row = item.available_quantity - already_charged_this_submission
                    if not qty or qty <= 0 or qty > remaining_for_this_row:
                        flash(
                            f"Only {remaining_for_this_row} {item.max_quantity_unit}(s) remain available on "
                            f"{item.prescription.control_number} -- {item.particulars}"
                            + (f" (after {already_charged_this_submission} already charged to it earlier in this claim)"
                               if already_charged_this_submission else "")
                            + f"; {raw_qty or '0'} was requested.",
                            "danger",
                        )
                        context = _build_workspace_context("new", claim_form_override=form)
                        return render_template("claims/workspace.html", **context)
                    qty_charged_so_far_by_item[item.id] = already_charged_this_submission + qty

                inv_date = None
                if (inv_date_raw or "").strip():
                    try:
                        inv_date = datetime.strptime(inv_date_raw.strip(), "%Y-%m-%d").date()
                    except ValueError:
                        inv_date = None

                disc_raw = (disc_raw or "").replace(",", "").strip()
                try:
                    discount = Decimal(disc_raw) if disc_raw else Decimal("0")
                except Exception:
                    discount = Decimal("0")
                if not discount.is_finite():
                    discount = Decimal("0")
                if discount < 0:
                    discount = Decimal("0")
                if discount > amount:
                    flash(f"Discount for '{item.particulars}' ({discount}) cannot exceed its Amount ({amount}).", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)

                rx_charges.append({
                    "item": item, "quantity_claimed": qty, "invoice_number": (inv_no or "").strip() or None,
                    "invoice_date": inv_date, "brand": (brand or "").strip() or None,
                    "amount": amount, "discount": discount,
                    "gross_benefit": compute_gross_benefit(amount, discount, employee_tax_rate),
                })
                rx_net_pairs.append((amount, discount))

            particulars_list = request.form.getlist("rx_item_particulars")
            dosage_list = request.form.getlist("rx_item_dosage_per_day")
            unit_list = request.form.getlist("rx_item_dosage_unit")
            period_list = request.form.getlist("rx_item_prescribed_period_days")
            maintenance_list = request.form.getlist("rx_item_is_maintenance")
            quantity_list = request.form.getlist("rx_item_quantity_claimed")
            new_invoice_numbers = request.form.getlist("rx_item_invoice_number")
            new_invoice_dates = request.form.getlist("rx_item_invoice_date")
            new_brands = request.form.getlist("rx_item_brand")
            new_amounts = request.form.getlist("rx_item_amount")
            new_discounts = request.form.getlist("rx_item_discount")
            has_new_item_rows = any((p or "").strip() for p in particulars_list)

            if not rx_charges and not has_new_item_rows:
                flash(
                    "Medical claims require at least one prescription item -- charge an existing prescription "
                    "item, or add a new medicine/test row.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            if has_new_item_rows:
                if not (form.rx_doctor_name.data and form.rx_date_issued.data):
                    flash("New prescriptions require the doctor's name and date issued.", "danger")
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)

                rx_file = form.rx_document.data

                for particulars, dosage_raw, unit, period_raw, maint_raw, qty_raw, inv_no, inv_date_raw, brand, amt_raw, disc_raw in zip(
                    particulars_list, dosage_list, unit_list, period_list, maintenance_list, quantity_list,
                    new_invoice_numbers, new_invoice_dates, new_brands, new_amounts, new_discounts
                ):
                    particulars = (particulars or "").strip()
                    if not particulars:
                        continue
                    unit = (unit or "").strip()
                    is_maintenance_row = (maint_raw or "").strip().lower() == "yes"

                    try:
                        dosage_dec = Decimal(dosage_raw) if (dosage_raw or "").strip() else None
                    except Exception:
                        dosage_dec = None
                    if dosage_dec is not None and not dosage_dec.is_finite():
                        dosage_dec = None
                    try:
                        period_int = int(period_raw) if (period_raw or "").strip() else None
                    except Exception:
                        period_int = None

                    has_dosage_info = bool(dosage_dec or unit or period_int)
                    if has_dosage_info and not (dosage_dec and unit and period_int and dosage_dec > 0 and period_int > 0):
                        flash(
                            f"Row for '{particulars}' is incomplete -- Dosage/Day, Unit, and Medication Period are "
                            "all required together (leave all three blank for a plain lab test with no dosage tracking).",
                            "danger",
                        )
                        context = _build_workspace_context("new", claim_form_override=form)
                        return render_template("claims/workspace.html", **context)

                    amt_raw = (amt_raw or "").replace(",", "").strip()
                    try:
                        amount = Decimal(amt_raw) if amt_raw else None
                    except Exception:
                        amount = None
                    if amount is not None and not amount.is_finite():
                        amount = None
                    if amt_raw and (not amount or amount <= 0):
                        flash(f"Enter a valid invoice amount for '{particulars}'.", "danger")
                        context = _build_workspace_context("new", claim_form_override=form)
                        return render_template("claims/workspace.html", **context)
                    # No amount entered at all (as opposed to an invalid one,
                    # rejected above) -- register this medicine/test now
                    # without charging a claim against it yet, since there's
                    # no invoice on hand today. It still goes into the
                    # employee's prescription registry below, dosage limits
                    # and all, ready to be charged later once there's an
                    # invoice (see the "Charge an Existing Prescription" path
                    # above).
                    is_register_only = amount is None

                    if is_register_only:
                        # Guard against the likely-accidental case: a
                        # preparer who filled in Quantity/Invoice/Brand/
                        # Discount clearly meant to charge this row, and
                        # simply left (or lost) the Amount -- silently
                        # reinterpreting that as "just register it" would
                        # throw away everything they typed with no warning.
                        # Discount defaults to "0.00" in the row template
                        # even when untouched, so only a genuinely positive
                        # discount counts here.
                        stray_fields = []
                        if (qty_raw or "").strip():
                            stray_fields.append("Qty Claimed")
                        if (inv_no or "").strip():
                            stray_fields.append("Invoice No.")
                        if (inv_date_raw or "").strip():
                            stray_fields.append("Invoice Date")
                        if (brand or "").strip():
                            stray_fields.append("Brand")
                        try:
                            stray_discount = Decimal((disc_raw or "0").replace(",", "").strip() or "0")
                        except Exception:
                            stray_discount = Decimal("0")
                        if stray_discount > 0:
                            stray_fields.append("Discount")
                        if stray_fields:
                            flash(
                                f"Row for '{particulars}' has {', '.join(stray_fields)} filled in but no Amount -- "
                                "enter an Amount to charge this claim now, or clear those field(s) to just "
                                "register the medicine/test for a future claim.",
                                "danger",
                            )
                            context = _build_workspace_context("new", claim_form_override=form)
                            return render_template("claims/workspace.html", **context)

                    discount = None
                    invoice_number = None
                    brand_clean = None
                    inv_date = None
                    if not is_register_only:
                        disc_raw = (disc_raw or "").replace(",", "").strip()
                        try:
                            discount = Decimal(disc_raw) if disc_raw else Decimal("0")
                        except Exception:
                            discount = Decimal("0")
                        if not discount.is_finite():
                            discount = Decimal("0")
                        if discount < 0:
                            discount = Decimal("0")
                        if discount > amount:
                            flash(f"Discount for '{particulars}' ({discount}) cannot exceed its Amount ({amount}).", "danger")
                            context = _build_workspace_context("new", claim_form_override=form)
                            return render_template("claims/workspace.html", **context)
                        invoice_number = (inv_no or "").strip() or None
                        brand_clean = (brand or "").strip() or None
                        if (inv_date_raw or "").strip():
                            try:
                                inv_date = datetime.strptime(inv_date_raw.strip(), "%Y-%m-%d").date()
                            except ValueError:
                                inv_date = None

                    computed_max, computed_max_unit, granted_days = (None, None, None)
                    if has_dosage_info:
                        pool_days_used = 0
                        if is_maintenance_row:
                            pool_days_used = maintenance_pool_days_used(
                                employee.id, particulars, form.rx_date_issued.data.year,
                            )
                        computed_max, computed_max_unit, granted_days = compute_item_max(
                            dosage_dec, unit, period_int, is_maintenance_row, pool_days_used,
                        )

                        if is_maintenance_row:
                            overlap = find_overlapping_item(employee.id, particulars, form.rx_date_issued.data, period_int, True)
                            if overlap:
                                overlap_end = overlap.period_end
                                flash(
                                    f"'{particulars}' overlaps a maintenance prescription already on file for "
                                    f"{employee.full_name} ({overlap.prescription.control_number}, covers "
                                    f"{overlap.prescription.date_issued.strftime('%Y-%m-%d')} to "
                                    f"{overlap_end.strftime('%Y-%m-%d') if overlap_end else 'unknown'}). Charge to "
                                    "that prescription's item instead, or wait until its period ends.",
                                    "danger",
                                )
                                context = _build_workspace_context("new", claim_form_override=form)
                                return render_template("claims/workspace.html", **context)
                            if pool_days_used > 0:
                                flash(
                                    f"'{particulars}' is a maintenance medicine already registered for "
                                    f"{employee.full_name} in {form.rx_date_issued.data.year} ({pool_days_used} day(s) "
                                    f"already used from the shared 90-day/year pool for this medicine) -- this item "
                                    f"was granted {granted_days or 0} of its {period_int} prescribed day(s).",
                                    "warning",
                                )

                        # Soft nudge only -- doesn't block registering this as
                        # a genuinely new item, just flags that an earlier
                        # prescription for the same medicine still has
                        # balance the Preparer may have simply not noticed.
                        unutilized = find_unutilized_item(employee.id, particulars)
                        if unutilized:
                            flash(
                                f"'{particulars}' still has an unutilized balance of "
                                f"{unutilized.available_quantity} {unutilized.max_quantity_unit}(s) on prescription "
                                f"{unutilized.prescription.control_number} for {employee.full_name} -- consider "
                                "charging that existing item instead of registering a new one.",
                                "warning",
                            )

                    qty_dec = None
                    if has_dosage_info and not is_register_only:
                        qty_raw = (qty_raw or "").strip()
                        try:
                            qty_dec = Decimal(qty_raw) if qty_raw else None
                        except Exception:
                            qty_dec = None
                        if qty_dec is not None and not qty_dec.is_finite():
                            qty_dec = None
                        if not qty_dec or qty_dec <= 0:
                            flash(f"Enter the quantity claimed for '{particulars}'.", "danger")
                            context = _build_workspace_context("new", claim_form_override=form)
                            return render_template("claims/workspace.html", **context)
                        if computed_max is not None and qty_dec > computed_max:
                            flash(
                                f"Quantity claimed for '{particulars}' ({qty_dec}) exceeds its computed Max Limit "
                                f"({computed_max} {computed_max_unit}(s)).",
                                "danger",
                            )
                            context = _build_workspace_context("new", claim_form_override=form)
                            return render_template("claims/workspace.html", **context)

                    # Discount is genuinely per row now (the "Less Discount" box on the
                    # form is a client-side convenience that auto-fills these cells
                    # proportional to Amount, but the preparer can override any row
                    # directly -- see redistributeDiscount() in workspace.html) --
                    # so gross_benefit is computed straight from what was actually
                    # submitted for this row, no aggregate re-allocation needed.
                    gross_benefit = None
                    if not is_register_only:
                        gross_benefit = compute_gross_benefit(amount, discount, employee_tax_rate)
                        rx_net_pairs.append((amount, discount))

                    rx_new_items.append({
                        "particulars": particulars, "dosage_per_day": dosage_dec, "dosage_unit": unit or None,
                        "prescribed_period_days": period_int, "is_maintenance": is_maintenance_row,
                        "max_quantity": computed_max, "max_quantity_unit": computed_max_unit,
                        "maintenance_days_granted": granted_days if is_maintenance_row else None,
                        "quantity_claimed": qty_dec, "invoice_number": invoice_number,
                        "invoice_date": inv_date, "brand": brand_clean,
                        "amount": amount, "discount": discount, "gross_benefit": gross_benefit,
                    })

            # Pure prescription registration: no row (an existing item being
            # charged, or a new item row) had an invoice amount entered at
            # all, so nothing is actually being filed as a claim right now
            # -- register the prescription/items only, ready for a future
            # claim to charge against. Short-circuits everything below
            # (claim_year/BenefitConfig validation, available-benefit
            # checks, Claim creation) since none of it applies without a
            # claim. rx_new_items is guaranteed non-empty here: reaching
            # this point with rx_charges empty means the earlier "at least
            # one item" guard only passed because has_new_item_rows was
            # True, and every non-blank particulars row above either
            # returns early on a validation error or gets appended.
            #
            # Deliberately keyed on whether any row HAS an amount (not on
            # rx_net_pairs being non-empty): a fully-discounted row (Discount ==
            # Amount) is a genuine charge with a real invoice on file --
            # compute_gross_benefit correctly nets it to 0.00 -- and must
            # still become a real Claim, not be silently reinterpreted as
            # "never had an amount" and have its invoice/discount data
            # thrown away.
            any_row_charged = bool(rx_charges) or any(row["amount"] is not None for row in rx_new_items)
            if not any_row_charged:
                prescription = _create_prescription_and_items()
                db.session.commit()
                flash(
                    f"Prescription {prescription.control_number} registered for {employee.full_name} -- no claim "
                    "was filed since no item had an invoice amount yet. Charge it later, once there's an "
                    "invoice, from the New Claim form's Medical Reimbursement tab: set \"Is Prescription New?\" "
                    "to No and pick this control number under \"Charge to: Prescription Control Number.\"",
                    "success",
                )
                return redirect(url_for("employees.detail", employee_id=employee.id))

        year_error = _validate_claim_year(bt, form.claim_year.data)
        if year_error:
            flash(year_error, "danger")
            context = _build_workspace_context("new", claim_form_override=form)
            return render_template("claims/workspace.html", **context)

        config = _get_config(form.claim_year.data)
        if not config:
            flash(
                f"Benefit amounts are not configured for {form.claim_year.data} yet. "
                "Ask an Admin to set them under Settings first.",
                "danger",
            )
            context = _build_workspace_context("new", claim_form_override=form)
            return render_template("claims/workspace.html", **context)

        # Settings -> "Allow claims beyond the ceiling" for this year: an
        # exhausted ceiling no longer blocks posting, and the Preparer's
        # pop-up choice (excess_decision: "full" / "allowed") decides how
        # much is reimbursed -- see app/excess.py and app/tax.py.
        excess_on = excess_allowed(form.claim_year.data)
        excess_decision = (request.form.get("excess_decision") or "").strip()
        valid_decisions = (ClaimExcessDecision.FULL, ClaimExcessDecision.ALLOWED, ClaimExcessDecision.CUSTOM)
        if excess_decision not in valid_decisions or not excess_on:
            excess_decision = None
        excess_custom_amount = None
        if excess_decision == ClaimExcessDecision.CUSTOM:
            try:
                excess_custom_amount = Decimal((request.form.get("excess_custom_amount") or "").replace(",", "").strip())
            except InvalidOperation:
                excess_custom_amount = None
            if (excess_custom_amount is None or not excess_custom_amount.is_finite() or excess_custom_amount < 0
                    or not excess_custom_amount_supported()):
                flash("Enter a valid amount to reimburse (zero or more), or choose another option.", "danger")
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)
            excess_custom_amount = excess_custom_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if bt == BenefitType.HOSPITAL.value:
            # Hospital never uses the pop-up: its own Amount Actually
            # Reimbursed box is the choice (see the Hospital branch below).
            excess_decision = None
            excess_custom_amount = None

        # Don't post a claim whose available benefit is already exhausted
        # (zero) -- there'd be nothing to reimburse. A claim that's merely
        # bigger than what's left still posts normally, capped at the
        # available amount by the usual ceiling computation below.
        if bt == BenefitType.MEDICAL.value:
            medical_available = _available_benefit_before(employee, form.claim_year.data, config, BenefitType.MEDICAL.value)
            if medical_available <= 0 and not excess_on:
                flash(
                    f"The available Medical benefit for {employee.full_name} in {form.claim_year.data} is "
                    "already exhausted -- nothing left to reimburse, so this claim can't be posted.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)
        elif bt == BenefitType.HOSPITAL.value and not is_chargeable_to_office:
            # Chargeable to Office skips this whole pre-check -- it never
            # touches the ceiling (nothing to exhaust) and isn't a
            # reimbursement handed to the employee to confirm (see
            # app/tax.py's carve-out).
            # Computed the same way as recalc_employee_year's MEDICAL/HOSPITAL
            # branch (see app/tax.py's _medical_hospital_split) so this
            # pre-check always agrees with what the claim actually gets
            # recorded as once created.
            hospital_ledger = ledger_summary_for_employee(employee, form.claim_year.data, config)
            hospital_available_gross = Decimal(str(hospital_ledger["by_type"][BenefitType.HOSPITAL.value]["available"]))
            hospital_remaining_pool = Decimal(str(hospital_ledger["summary"]["deminimis_pool_remaining"]))
            if hospital_available_gross <= 0 and not excess_on:
                flash(
                    f"The available Hospitalization benefit for {employee.full_name} in {form.claim_year.data} "
                    "is already exhausted -- nothing left to reimburse, so this claim can't be posted.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

            hospital_rate = employee.tax_rate
            # Largest net claim (reimbursement + tax together) the ceiling
            # can still fully absorb, given how much pool room is left --
            # same g_max derivation as _medical_hospital_split.
            if hospital_available_gross <= hospital_remaining_pool:
                hospital_g_max = hospital_available_gross
            else:
                hospital_g_max = (hospital_available_gross + hospital_rate * hospital_remaining_pool) / (Decimal("1") + hospital_rate)
            hospital_g_max = hospital_g_max.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            hospital_reimbursable_net = min(hospital_total_claim, hospital_g_max)
            hospital_nontaxable = min(hospital_reimbursable_net, max(hospital_remaining_pool, Decimal("0")))
            hospital_taxable = hospital_reimbursable_net - hospital_nontaxable
            hospital_tax_amount = (hospital_taxable * hospital_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            confirmed_amount = form.confirmed_reimbursed_amount.data
            # WTForms' NumberRange(min=0) rejects NaN but not Infinity (an
            # Infinity Decimal compares as >= 0 just fine) -- normalize it to
            # the same "missing" path here, since .quantize() below raises
            # decimal.InvalidOperation uncaught on a non-finite value.
            if confirmed_amount is not None and not confirmed_amount.is_finite():
                confirmed_amount = None
            if confirmed_amount is None:
                flash(
                    "Enter the Amount Actually Reimbursed to confirm it matches the Reimbursable amount shown "
                    "before this claim can be posted.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)
            confirmed_amount = confirmed_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if excess_on and hospital_total_claim > hospital_reimbursable_net:
                # Claims beyond the ceiling are allowed for this year and this
                # claim goes over: Amount Actually Reimbursed may be anything
                # up to the whole claim, and it IS the choice -- the allowed
                # amount, the full claim, or another amount.
                if confirmed_amount > hospital_total_claim:
                    flash(
                        f"Amount Actually Reimbursed ({confirmed_amount:,.2f}) is more than the claim total "
                        f"({hospital_total_claim:,.2f}) -- this claim was NOT posted.", "danger",
                    )
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)
                if confirmed_amount == hospital_reimbursable_net:
                    excess_decision = ClaimExcessDecision.ALLOWED
                elif confirmed_amount == hospital_total_claim:
                    excess_decision = ClaimExcessDecision.FULL
                elif excess_custom_amount_supported():
                    excess_decision = ClaimExcessDecision.CUSTOM
                    excess_custom_amount = confirmed_amount
                else:
                    flash(
                        "To reimburse an amount other than the allowed amount or the full claim, an Admin first needs "
                        "to click Sync Database Schema (User Approvals page) -- this claim was NOT posted.", "danger",
                    )
                    context = _build_workspace_context("new", claim_form_override=form)
                    return render_template("claims/workspace.html", **context)
            elif confirmed_amount != hospital_reimbursable_net:
                flash(
                    f"Amount Actually Reimbursed ({confirmed_amount:,.2f}) does not match the computed "
                    f"Reimbursable amount ({hospital_reimbursable_net:,.2f}). Please verify the amount actually "
                    "given to the employee -- this claim was NOT posted.",
                    "danger",
                )
                context = _build_workspace_context("new", claim_form_override=form)
                return render_template("claims/workspace.html", **context)

        rx_register_only_count = 0
        if bt == BenefitType.MEDICAL.value and rx_new_items:
            # any_row_charged was True (the pure-registration branch above
            # already returned otherwise), so this always ends up creating a
            # real Claim below -- any register-only rows mixed in with
            # charged ones still get registered as items (no charge), same
            # as the pure-registration path. Counted here so the final
            # success flash can disclose them -- otherwise a preparer who
            # left one row's Amount blank by mistake would only find out by
            # later checking the Prescription Registry.
            rx_register_only_count = sum(1 for row in rx_new_items if row["amount"] is None)
            _create_prescription_and_items()

        is_optical_or_dental = bt in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value)
        is_hospital = bt == BenefitType.HOSPITAL.value
        # service_date/provider_name are reused for Hospital as Date of
        # Claim/Name of Hospital -- same pattern as their Optical/Dental
        # reuse. invoice_number/description_other are NOT reused for
        # Hospital -- those live per-row in ClaimHospitalCharge instead.
        if bt == BenefitType.MEDICAL.value:
            amount_claimed = compute_total_gross_benefit(rx_net_pairs, employee_tax_rate) if rx_net_pairs else Decimal("0")
        elif is_hospital:
            amount_claimed = hospital_gross_benefit
        elif is_optical_or_dental:
            amount_claimed = od_total_claim
        else:
            amount_claimed = form.amount_claimed.data
        claim = Claim(
            employee_id=employee.id,
            benefit_type=bt,
            claim_year=form.claim_year.data,
            cba_year=(form.cba_year.data or "").strip() or None,
            amount_claimed=amount_claimed,
            prepared_by_id=current_user.id,
            status=ClaimStatus.SUBMITTED.value,
            rv_number=form.rv_number.data if is_optical_or_dental else None,
            service_date=form.service_date.data if (is_optical_or_dental or is_hospital) else None,
            # provider_name is Hospital-only now ("Name of Hospital") -- a
            # new Optical/Dental claim's provider(s) live per-row in
            # ClaimOpticalDentalCharge instead, same treatment as
            # invoice_number/invoice_date below.
            provider_name=form.provider_name.data if is_hospital else None,
            # invoice_number/invoice_date are legacy single-invoice fields --
            # a new Optical/Dental claim's invoices live per-row in
            # ClaimOpticalDentalCharge instead (see below), same as Hospital
            # never populates these two at all. Left None going forward;
            # still read (as a fallback) on claims filed before this existed.
            invoice_number=None,
            invoice_date=None,
            is_chargeable_to_office=is_chargeable_to_office,
            apply_deminimis=(
                medical_apply_deminimis if bt == BenefitType.MEDICAL.value
                else hospital_apply_deminimis if is_hospital
                else True
            ),
            description_items=",".join(description_items) if description_items else None,
            description_other=form.description_other.data if is_optical_or_dental else None,
            notes=((form.notes.data or "").strip() or None),
            patient_name=form.patient_name.data.strip() if is_hospital else None,
            date_of_admission=form.date_of_admission.data if is_hospital else None,
            date_of_discharge=form.date_of_discharge.data if is_hospital else None,
            invoice_amount=hospital_total_claim if is_hospital else None,
            confirmed_reimbursed_amount=form.confirmed_reimbursed_amount.data if is_hospital else None,
        )
        db.session.add(claim)
        db.session.flush()  # assign claim.id for file storage / correction linking
        assign_form_number(claim)  # Benefit Claim Control Number, assigned once at creation

        for advance, draw_amount in hospital_cash_advance_draws:
            db.session.add(ClaimCashAdvanceCharge(claim_id=claim.id, cash_advance_id=advance.id, amount=draw_amount))

        for charge in rx_charges:
            db.session.add(ClaimPrescriptionCharge(
                claim_id=claim.id, prescription_item_id=charge["item"].id,
                quantity_claimed=charge["quantity_claimed"], invoice_number=charge["invoice_number"],
                invoice_date=charge["invoice_date"], brand=charge["brand"], amount=charge["amount"],
                discount=charge["discount"], gross_benefit=charge["gross_benefit"],
            ))

        for row in hospital_charge_rows:
            db.session.add(ClaimHospitalCharge(
                claim_id=claim.id, date=row["date"], invoice_number=row["invoice_number"],
                supplier_name=row["supplier_name"],
                particulars=row["particulars"], amount=row["amount"],
            ))

        for row in od_charge_rows:
            db.session.add(ClaimOpticalDentalCharge(claim_id=claim.id, **row))

        for f in form.documents.data or []:
            if f and getattr(f, "filename", ""):
                filename = secure_filename(f.filename)
                if not filename:
                    continue
                path = storage.save(f, f"claim_{claim.id}", filename)
                db.session.add(ClaimDocument(claim_id=claim.id, filename=filename, filepath=path))

        if excess_decision:
            record_excess_decision(claim, excess_decision, current_user.id, custom_amount=excess_custom_amount)
            db.session.flush()
        recalc_employee_year(employee, claim.effective_ceiling_year, config)
        if excess_decision:
            snap = claim.tax_snapshot or {}
            excess_amt = snap.get("excess_reimbursed") or snap.get("excess_over_ceiling") or 0
            record_excess_decision(claim, excess_decision, current_user.id, Decimal(str(excess_amt)),
                                   custom_amount=excess_custom_amount)
        db.session.commit()
        if excess_decision:
            snap = claim.tax_snapshot or {}
            if excess_decision == ClaimExcessDecision.FULL and snap.get("excess_reimbursed"):
                flash(f"Excess over the ceiling ({snap['excess_reimbursed']:,.2f}) reimbursed in full, as chosen.", "warning")
            elif excess_decision == ClaimExcessDecision.CUSTOM:
                flash(
                    f"Reimbursed the amount entered ({excess_custom_amount:,.2f})"
                    + (f", {snap['excess_reimbursed']:,.2f} of it beyond the ceiling" if snap.get("excess_reimbursed") else "")
                    + (f"; {snap['excess_over_ceiling']:,.2f} of the claim not reimbursed" if snap.get("excess_over_ceiling") else "")
                    + ".", "warning",
                )
            elif snap.get("excess_over_ceiling"):
                flash(f"Only the allowed amount is reimbursed; {snap['excess_over_ceiling']:,.2f} over the ceiling was not.", "info")
        if rx_register_only_count:
            flash(
                f"Claim submitted for audit. {rx_register_only_count} medicine/test row(s) on this prescription "
                "had no Amount, so they were registered but not charged/claimed -- see the employee's "
                "Prescription Registry to charge them later.",
                "success",
            )
        else:
            flash("Claim submitted for audit.", "success")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    context = _build_workspace_context("new", claim_form_override=form)
    return render_template("claims/workspace.html", **context)


# Hospitalization cash-advance workflow: the preparer registers a cash
# advance against a Check Voucher (CV) -- not tied to any one employee --
# then, as Hospital claims are filed (see the Hospital branch of new()
# below), each one can be charged against an open advance's remaining
# balance. See app/models.py:CashAdvance.

@claims_bp.route("/cash-advances/new", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def new_cash_advance():
    form = CashAdvanceForm()
    if not form.validate_on_submit():
        flash("Enter valid details for the cash advance -- requester, CV number, dates, and amount are all required.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    advance = CashAdvance(
        requested_by=form.requested_by.data.strip(),
        requested_by_position=(form.requested_by_position.data or "").strip() or None,
        control_number=form.control_number.data.strip(),
        cv_date=form.cv_date.data,
        date_advanced=form.date_advanced.data,
        amount=form.amount.data,
        prepared_by_id=current_user.id,
    )
    db.session.add(advance)
    db.session.commit()
    flash(f"Cash advance registered under CV {advance.control_number} for {advance.amount:,.2f}.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/return-info", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def update_cash_advance_return_info(advance_id):
    """Saves the OR Number/Date for the amount the requestor physically
    returns on an under-utilized advance -- independent of (and normally
    done before) actually marking the advance liquidated or printing its
    Liquidation Form, both of which require this filled in first whenever
    there's something to return. Can be re-saved any time before the CV is
    liquidated."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)
    if advance.status != CashAdvanceStatus.OPEN.value:
        flash(f"CV {advance.control_number} is no longer open -- its return info can't be changed.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    or_number = (request.form.get("return_or_number") or "").strip()
    or_date_raw = (request.form.get("return_or_date") or "").strip()
    amount_raw = (request.form.get("return_amount") or "").strip()
    or_date = None
    if or_date_raw:
        try:
            or_date = datetime.strptime(or_date_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Enter a valid OR Date.", "danger")
            return redirect(url_for("claims.index", tab="cash_advances"))
    amount = None
    if amount_raw:
        try:
            amount = Decimal(amount_raw)
        except InvalidOperation:
            amount = None
    # Decimal("NaN")/Decimal("Infinity") construct without raising, but the
    # amount <= 0 comparison below raises InvalidOperation uncaught on NaN --
    # normalize to the same "invalid" path as a parse failure instead of a 500.
    if amount is not None and not amount.is_finite():
        amount = None
    if not or_number or not or_date or amount is None or amount <= 0:
        flash("Enter the Amount Returned, OR Number, and OR Date.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    advance.return_or_number = or_number
    advance.return_or_date = or_date
    advance.return_amount = amount
    db.session.commit()
    flash(f"Return info saved for CV {advance.control_number}.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/delete", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def delete_cash_advance(advance_id):
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)

    if advance.charges:
        flash(
            f"CV {advance.control_number} has claims charged against it and can't be deleted. "
            "Remove or reassign those claims first.",
            "danger",
        )
        return redirect(url_for("claims.index", tab="cash_advances"))

    if advance.status != CashAdvanceStatus.OPEN.value:
        flash(
            f"CV {advance.control_number} has already been liquidated (or is pending liquidation) and can't be deleted.",
            "danger",
        )
        return redirect(url_for("claims.index", tab="cash_advances"))

    control_number = advance.control_number
    db.session.delete(advance)
    db.session.commit()
    flash(f"Cash advance CV {control_number} deleted.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/liquidation")
@login_required
def cash_advance_liquidation(advance_id):
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.CASH_ADVANCE)
    total_recoverable = advance.total_recoverable

    # The OR Number/Date/Amount for the money physically returned are
    # required before this form can be printed, whenever there's actually
    # something to return -- otherwise the printed form would show a blank
    # reference for money that's supposed to already be receipted.
    if total_recoverable > 0 and not (advance.return_or_number and advance.return_or_date and advance.return_amount):
        flash(
            f"Enter the OR Number, OR Date, and Amount Returned for the {total_recoverable:,.2f} to be returned "
            f"on CV {advance.control_number} before printing its Liquidation Form.", "danger",
        )
        return redirect(url_for("claims.index", tab="cash_advances"))

    assign_liquidation_number(advance, datetime.utcnow())
    db.session.commit()

    return render_template(
        "claims/cash_advance_liquidation.html", advance=advance, signatories=signatories,
        tax_ceiling_shortfall=advance.tax_ceiling_shortfall, total_recoverable=total_recoverable,
        printed_on=date.today(),
    )


@claims_bp.route("/cash-advances/<int:advance_id>/request-liquidation", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def request_cash_advance_liquidation(advance_id):
    """Preparer/Admin marks a cash advance ready to close out. From this
    point on it can no longer be charged against by any claim -- not just
    once Audit confirms below -- so a claim in progress can't sneak in
    against an advance that's already being wound down."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)

    if advance.status != CashAdvanceStatus.OPEN.value:
        flash(f"CV {advance.control_number} is not open (already {advance.status.replace('_', ' ')}).", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    total_recoverable = advance.total_recoverable
    if total_recoverable > 0 and not (advance.return_or_number and advance.return_or_date and advance.return_amount):
        flash(
            f"Enter the OR Number, OR Date, and Amount Returned for the {total_recoverable:,.2f} to be returned "
            f"on CV {advance.control_number} before marking it as liquidated.", "danger",
        )
        return redirect(url_for("claims.index", tab="cash_advances"))

    advance.status = CashAdvanceStatus.PENDING_LIQUIDATION.value
    advance.liquidation_requested_by_id = current_user.id
    advance.liquidation_requested_at = datetime.utcnow()
    db.session.commit()
    flash(f"CV {advance.control_number} marked as liquidated -- awaiting Audit confirmation. It can no longer be charged.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/confirm-liquidation", methods=["POST"])
@login_required
@roles_required(
    Role.AUDIT.value, Role.BOOKKEEPER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.CONFIRM_LIQUIDATION.value],
)
def confirm_cash_advance_liquidation(advance_id):
    """Audit/Bookkeeper/Admin confirms a pending liquidation -- permanently
    closed from this point on; cannot be reopened for charging again. This
    is also the point a Hospital claim charged to this CV is actually
    settled: Hospital claims never go through Payroll (see the
    payroll_claims query in _build_workspace_context) -- confirming
    liquidation here marks every still-AUDITED charge against this CV Paid
    and locked, the same way mark_paid() does for an ordinary payroll
    batch."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)

    if advance.status != CashAdvanceStatus.PENDING_LIQUIDATION.value:
        flash(f"CV {advance.control_number} is not pending liquidation.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    # Once liquidated, this CV can never be charged or reopened again --
    # including to record a shortfall discovered later. A charge still
    # earlier than AUDITED (SUBMITTED/CHECKED/RETURNED) hasn't had its
    # figures confirmed yet, so liquidating now would lock in whatever's on
    # file before Checker/Audit ever signed off on it. AUDITED and anything
    # already HARD_LOCKED (paid/closed some other way) are both fine to
    # proceed with -- AUDITED is the normal case this route itself settles
    # below.
    not_yet_audited = [
        c.claim for c in advance.active_charges
        if c.claim.status not in ({ClaimStatus.AUDITED.value} | HARD_LOCKED_STATUSES)
    ]
    if not_yet_audited:
        claim_list = ", ".join(f"#{c.id} ({c.status})" for c in not_yet_audited)
        flash(
            f"CV {advance.control_number} can't be liquidated yet -- claim(s) charged against it are still "
            f"not audited: {claim_list}. Wait until they've been audited before confirming liquidation.",
            "danger",
        )
        return redirect(url_for("claims.index", tab="cash_advances"))

    # The Bookkeeper must supply the actual Journal Voucher this
    # liquidation was booked against before it can be confirmed -- same
    # principle as mark_paid's CV requirement above.
    jv_number = (request.form.get("jv_number") or "").strip()
    jv_date_raw = (request.form.get("jv_date") or "").strip()
    if not jv_number or not jv_date_raw:
        flash("A JV Entry Number and Date are required before this liquidation can be confirmed.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))
    try:
        jv_date = datetime.strptime(jv_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid JV Entry Date.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    now = datetime.utcnow()
    settled_claim_ids = []
    for charge in advance.active_charges:
        claim = charge.claim
        if claim.status == ClaimStatus.AUDITED.value:
            claim.status = ClaimStatus.PAID.value
            claim.closed_at = now
            settled_claim_ids.append(claim.id)

    advance.liquidation_jv_number = jv_number
    advance.liquidation_jv_date = jv_date
    advance.status = CashAdvanceStatus.LIQUIDATED.value
    advance.liquidated_by_id = current_user.id
    advance.liquidated_at = now
    db.session.commit()
    message = f"CV {advance.control_number} liquidation confirmed -- permanently closed."
    if settled_claim_ids:
        message += f" Claim(s) {', '.join('#' + str(i) for i in settled_claim_ids)} marked Paid."
    flash(message, "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/sync-charge/<int:claim_id>", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def sync_cash_advance_charge(advance_id, claim_id):
    """Brings a claim's charge(s) back in line with its corrected Table of
    Claims total -- for mismatches left by corrections made before charges
    were kept in sync automatically (see _sync_cash_advance_draws)."""
    claim = db.session.get(Claim, claim_id)
    if not claim or not any(ch.cash_advance_id == advance_id for ch in claim.cash_advance_charges):
        abort(404)
    changes, error = _sync_cash_advance_draws(
        claim, current_user.id, "Charge updated to match the claim's corrected Table of Claims total.",
    )
    if error:
        flash(error, "danger")
    elif not changes:
        flash(f"Claim {claim.form_number or '#' + str(claim.id)}'s charge already matches its total.", "info")
    else:
        db.session.commit()
        flash(f"Claim {claim.form_number or '#' + str(claim.id)}'s cash advance charge updated to {claim.invoice_amount:,.2f}.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/unlock-liquidation", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def unlock_cash_advance_liquidation(advance_id):
    """Admin / Tax Compliance Officer-only escape hatch for a liquidation confirmed by mistake -- e.g.
    a claim charged to the wrong employee that's only noticed after the CV
    was liquidated. Exactly undoes confirm_cash_advance_liquidation: the CV
    goes back to Pending Liquidation, and every claim that confirmation
    marked Paid goes back to Audited, so the usual tools (Revert to Open,
    Revert, Delete, Admin Edit, re-filing) can correct it. Its JV Entry is
    kept so re-confirming can reuse it. Claims settled through a payroll
    batch are left alone -- they weren't paid by this liquidation. A reason
    is required and recorded on every reopened claim's correction history
    (which the Audit Trail reports)."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)
    if advance.status != CashAdvanceStatus.LIQUIDATED.value:
        flash(f"CV {advance.control_number} is not liquidated, so there's nothing to unlock.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to unlock a liquidated cash advance.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    note = f"Unlocked liquidation of CV {advance.control_number}: {reason}"
    reopened = []
    for charge in advance.active_charges:
        claim = charge.claim
        if claim.status in (ClaimStatus.PAID.value, ClaimStatus.CLOSED.value) and claim.payroll_batch_id is None:
            db.session.add(ClaimCorrection(
                claim_id=claim.id, field_changed="status",
                old_value=claim.status, new_value=ClaimStatus.AUDITED.value,
                reason=note, corrected_by_id=current_user.id,
            ))
            claim.status = ClaimStatus.AUDITED.value
            claim.closed_at = None
            reopened.append(claim.id)

    advance.status = CashAdvanceStatus.PENDING_LIQUIDATION.value
    advance.liquidated_by_id = None
    advance.liquidated_at = None
    db.session.commit()
    message = f"CV {advance.control_number} unlocked -- back to Pending Liquidation."
    if reopened:
        message += f" Claim(s) {', '.join('#' + str(i) for i in reopened)} returned to Audited."
    message += " Use Revert to Open if claims need to be changed or re-charged."
    flash(message, "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/jv-info", methods=["POST"])
@login_required
@roles_required(
    Role.AUDIT.value, Role.BOOKKEEPER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.CONFIRM_LIQUIDATION.value],
)
def update_cash_advance_jv_info(advance_id):
    """Corrects the JV Entry Number/Date recorded when this liquidation was
    confirmed -- independent of confirm_cash_advance_liquidation itself, so
    a typo made at confirmation time isn't permanent. Every save stamps
    who/when (liquidation_jv_updated_by/at) so a correction is never
    silent, same principle as claims.update_payroll_batch_cv_info. Only
    meaningful once this CV has actually been liquidated -- there's nothing
    to correct before that (the confirm step itself already requires and
    validates the JV entry)."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)
    if advance.status != CashAdvanceStatus.LIQUIDATED.value:
        flash(f"CV {advance.control_number} hasn't been liquidated yet -- there's no JV entry to correct.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    jv_number = (request.form.get("jv_number") or "").strip()
    jv_date_raw = (request.form.get("jv_date") or "").strip()
    if not jv_number or not jv_date_raw:
        flash("A JV Entry Number and Date are required.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))
    try:
        jv_date = datetime.strptime(jv_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid JV Entry Date.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    advance.liquidation_jv_number = jv_number
    advance.liquidation_jv_date = jv_date
    advance.liquidation_jv_updated_by_id = current_user.id
    advance.liquidation_jv_updated_at = datetime.utcnow()
    db.session.commit()
    flash("JV entry info saved.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


@claims_bp.route("/cash-advances/<int:advance_id>/revert-liquidation", methods=["POST"])
@login_required
@roles_required(
    Role.AUDIT.value, Role.BOOKKEEPER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.CONFIRM_LIQUIDATION.value],
)
def revert_cash_advance_liquidation(advance_id):
    """Audit/Admin sends a pending liquidation back to open -- e.g. Audit
    finds an issue and it needs more claims charged/corrected first."""
    advance = db.session.get(CashAdvance, advance_id)
    if not advance:
        abort(404)

    if advance.status != CashAdvanceStatus.PENDING_LIQUIDATION.value:
        flash(f"CV {advance.control_number} is not pending liquidation.", "danger")
        return redirect(url_for("claims.index", tab="cash_advances"))

    advance.status = CashAdvanceStatus.OPEN.value
    advance.liquidation_requested_by_id = None
    advance.liquidation_requested_at = None
    db.session.commit()
    flash(f"CV {advance.control_number} reverted to open -- it can be charged again.", "success")
    return redirect(url_for("claims.index", tab="cash_advances"))


# Medical Allowance and HMO Premium are processed identically: both are
# recurring allowances paid to many employees at once rather than one-off
# reimbursements of a documented purchase. They share the batch-entry
# screen, the payroll register/print form, and a control-number series --
# see app/form_numbering.py.
RECURRING_BENEFIT_TYPES = (BenefitType.MEDICAL_ALLOWANCE.value, BenefitType.HMO_PREMIUM.value)


@claims_bp.route("/recurring-benefit-batch", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def new_recurring_benefit_batch():
    """Payroll-style batch entry: submit a Medical Allowance or HMO Premium
    claim for many employees at once in a single run, each with its own
    (usually shared, but per-row editable) amount."""
    bt = request.form.get("benefit_type")
    if bt not in RECURRING_BENEFIT_TYPES:
        flash("Invalid benefit type for a batch claim.", "danger")
        return redirect(url_for("claims.index", tab="new"))
    benefit_label = dict(BenefitType.choices())[bt]

    claim_year = request.form.get("claim_year", type=int) or current_year()
    cba_year = (request.form.get("cba_year", "") or "").strip() or None
    selected_ids = request.form.getlist("selected_employee_ids", type=int)

    if not selected_ids:
        flash(f"Select at least one employee for the {benefit_label} batch.", "warning")
        return redirect(url_for("claims.index", tab="new"))

    year_error = _validate_claim_year(bt, claim_year)
    if year_error:
        flash(year_error, "danger")
        return redirect(url_for("claims.index", tab="new"))

    config = _get_config(claim_year)
    if not config:
        flash(
            f"Benefit amounts are not configured for {claim_year} yet. "
            "Ask an Admin to set them under Settings first.",
            "danger",
        )
        return redirect(url_for("claims.index", tab="new"))

    skipped = []
    prepared_at = datetime.utcnow()
    # The whole batch reads as one entry everywhere it's shown (Claims, Audit
    # Queue, Payroll -- see _group_claims_for_display), so it gets ONE shared
    # control number rather than one per employee.
    batch_form_number = assign_batch_form_number(bt, prepared_at)

    # One round trip for every employee in the batch instead of one per
    # employee -- with Vercel's per-request network latency to Neon, a
    # 10+-employee batch doing 3 round trips each (fetch, insert-flush,
    # re-fetch) was slow enough to hit the 60s function limit even though
    # nothing was actually stuck (see git history: this route timing out
    # for large batches while a 1-employee batch posted fine immediately).
    # Also excludes retired employees, same as every other employee picker --
    # this route used to trust selected_employee_ids (raw POST data, not
    # validated against a server-side choice list like a SelectField would
    # be) with no such check, so a stale page or a race with someone
    # retiring an employee mid-submission could create a claim for them.
    employees_by_id = {
        e.id: e for e in Employee.active_query().filter(Employee.id.in_(selected_ids)).all()
    }

    new_claims = []
    affected_employees = {}
    for employee_id in selected_ids:
        employee = employees_by_id.get(employee_id)
        if not employee:
            continue

        amount_raw = request.form.get(f"amount_{employee_id}", "").strip()
        try:
            amount = Decimal(amount_raw) if amount_raw else None
        except Exception:
            amount = None
        if amount is not None and not amount.is_finite():
            amount = None
        if not amount or amount <= 0:
            skipped.append(employee.full_name)
            continue

        claim = Claim(
            employee_id=employee.id,
            benefit_type=bt,
            claim_year=claim_year,
            cba_year=cba_year,
            amount_claimed=amount,
            prepared_by_id=current_user.id,
            prepared_at=prepared_at,
            status=ClaimStatus.SUBMITTED.value,
            form_number=batch_form_number,
        )
        db.session.add(claim)
        new_claims.append(claim)
        affected_employees[employee.id] = employee

    # One flush for the whole batch (not one per claim) so every claim.id
    # below is assigned in a single round trip.
    db.session.flush()
    created_ids = [claim.id for claim in new_claims]

    # One query for every affected employee's claims instead of one per
    # employee (recalc_employee_year's default path lazy-loads
    # employee.claims itself) -- this was the actual bottleneck: each
    # per-employee round trip only takes a few hundred ms, but that's ~50s+
    # across 100+ employees, which is what was hitting Vercel's 60s limit.
    all_claims = (
        Claim.query
        .filter(Claim.employee_id.in_(affected_employees.keys()), Claim.status != ClaimStatus.CANCELLED.value)
        .all()
    )
    claims_by_employee = {}
    for c in all_claims:
        claims_by_employee.setdefault(c.employee_id, []).append(c)

    for employee in affected_employees.values():
        recalc_employee_year(
            employee, claim_year, config,
            preloaded_claims=claims_by_employee.get(employee.id, []),
        )

    db.session.commit()

    if skipped:
        flash(f"Skipped (no valid amount entered): {', '.join(skipped)}.", "warning")
    if not created_ids:
        flash(f"No {benefit_label} claims were created.", "warning")
        return redirect(url_for("claims.index", tab="new"))

    flash(f"{len(created_ids)} {benefit_label} claim(s) submitted for audit.", "success")
    return redirect(url_for("claims.recurring_benefit_batch_result", ids=",".join(map(str, created_ids))))


@claims_bp.route("/recurring-benefit-batch/result")
@login_required
def recurring_benefit_batch_result():
    """Printable Medical Allowance / HMO Premium payroll register. Reachable
    three ways:
    - ids=1,2,3 -- right after a batch is submitted (the usual path).
    - date=YYYY-MM-DD -- reprint the register for any past batch later, by the
      calendar date it was prepared on, without needing to remember claim ids.
    - form_number=XXXX -- the batch's own shared control number; used after
      add_to_recurring_benefit_batch so a newly-added claim shows up without
      needing an updated ids list."""
    ids_param = request.args.get("ids", "")
    date_param = request.args.get("date", "")
    form_number_param = request.args.get("form_number", "")
    register_date = None

    if ids_param:
        self_url = url_for("claims.recurring_benefit_batch_result", ids=ids_param)
    elif date_param:
        self_url = url_for("claims.recurring_benefit_batch_result", date=date_param)
    elif form_number_param:
        self_url = url_for("claims.recurring_benefit_batch_result", form_number=form_number_param)
    else:
        self_url = url_for("claims.recurring_benefit_batch_result")

    if ids_param:
        ids = [int(part) for part in ids_param.split(",") if part.strip().isdigit()]
        claims = (
            Claim.query.filter(Claim.id.in_(ids)).order_by(Claim.employee_id).all()
            if ids else []
        )
    elif form_number_param:
        claims = Claim.query.filter_by(form_number=form_number_param).order_by(Claim.employee_id).all()
    elif date_param:
        try:
            register_date = datetime.strptime(date_param, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid date.", "danger")
            return redirect(url_for("claims.index", tab="payroll"))
        day_start = datetime.combine(register_date, datetime.min.time())
        day_end = day_start + timedelta(days=1)
        claims = Claim.query.filter(
            Claim.benefit_type.in_(RECURRING_BENEFIT_TYPES),
            Claim.prepared_at >= day_start,
            Claim.prepared_at < day_end,
            Claim.status != ClaimStatus.CANCELLED.value,
        ).order_by(Claim.employee_id).all()
    else:
        claims = []

    signatories = FormSignatories.get_or_create(FormSignatoryCategory.PAYROLL)

    benefit_types_present = {c.benefit_type for c in claims}
    if len(benefit_types_present) == 1:
        register_title = f"{dict(BenefitType.choices())[benefit_types_present.pop()]} Payroll Register".upper()
    else:
        register_title = "RECURRING BENEFIT PAYROLL REGISTER (MEDICAL ALLOWANCE / HMO PREMIUM)"

    claim_years = {c.claim_year for c in claims}
    prepared_dates = {c.prepared_at.date() for c in claims if c.prepared_at}
    prepared_by_names = {c.prepared_by.full_name for c in claims if c.prepared_by}
    control_numbers = {c.form_number for c in claims if c.form_number}
    register_claim_year = claim_years.pop() if len(claim_years) == 1 else "Various"
    if register_date is None:
        register_date = prepared_dates.pop() if len(prepared_dates) == 1 else None
    register_control_number = control_numbers.pop() if len(control_numbers) == 1 else "Various"

    # Prepared By / Checked By / Audited By each show the ONE actual person
    # who did the work, as long as this register's claims were all prepared/
    # checked/audited by the SAME person -- but a register consolidates many
    # employees' claims, so it's routine for different staff to have prepared
    # or reviewed different ones over time. When they don't agree, the form
    # still needs exactly one name to sign it: it falls back to whoever is
    # registered as that category's designated signer in Settings, rather
    # than printing an ambiguous "Various" as if that were a real name.
    register_prepared_by, register_prepared_by_position = _resolve_register_signatory(
        prepared_by_names, signatories.prepared_by_name, signatories.prepared_by_position,
    )

    # This is a printable payroll FORM, not just a live status view -- so, like
    # the Dental & Optical form's figures, it only becomes printable once the
    # numbers on it are final. Cancelled claims don't need auditing and are
    # excluded from that check; they still show up in the table (marked
    # Deleted/Void) for the record.
    active_claims = [c for c in claims if not c.is_cancelled]
    checked_count = sum(1 for c in active_claims if c.is_checked)
    all_checked = bool(active_claims) and checked_count == len(active_claims)
    checked_by_names = {c.checked_by.full_name for c in active_claims if c.checked_by}
    register_checked_by, register_checked_by_position = _resolve_register_signatory(
        checked_by_names, signatories.checked_by_name, signatories.checked_by_position,
    )
    checked_dates = [c.checked_at for c in active_claims if c.checked_at]
    register_checked_date = max(checked_dates) if all_checked and checked_dates else None

    audited_count = sum(1 for c in active_claims if c.is_audited)
    all_audited = bool(active_claims) and audited_count == len(active_claims)
    audited_by_names = {c.audited_by.full_name for c in active_claims if c.audited_by}
    register_audited_by, register_audited_by_position = _resolve_register_signatory(
        audited_by_names, signatories.audited_by_name, signatories.audited_by_position,
    )
    audited_dates = [c.audited_at for c in active_claims if c.audited_at]
    register_audited_date = max(audited_dates) if all_audited and audited_dates else None

    # Lets Checker/Audit/Admin confirm every still-pending claim on this
    # register in one click, right from this view, instead of going back to
    # the Checker Queue / Audit Queue and checking each row individually.
    pending_check_ids = [c.id for c in active_claims if not c.is_checked]
    pending_ids = [c.id for c in active_claims if c.is_checked and not c.is_audited]

    # Admin/TCO-only "Add Employee" / per-row "Edit" amount actions -- only
    # offered when this register resolves to one real shared control number
    # (not "Various", which spans multiple distinct batches and wouldn't
    # know which one to add a new claim under).
    can_admin_edit_batch = current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value) \
        or current_user.has_capability(Capability.ADMIN_EDIT_CLAIMS.value)
    addable_employees = []
    if can_admin_edit_batch and register_control_number and register_control_number != "Various":
        # Scoped to every claim sharing this control number, not just
        # whatever partial `claims` list this particular view happens to
        # have loaded (an ids= link can predate later additions to the same
        # batch) -- otherwise an employee already added a different way
        # could still show up here as "addable".
        already_in_batch_ids = {
            c.employee_id for c in Claim.query.filter_by(form_number=register_control_number).all()
            if not c.is_cancelled
        }
        addable_employees = [
            e for e in Employee.active_query().order_by(Employee.surname, Employee.first_name).all()
            if e.id not in already_in_batch_ids
        ]

    return render_template(
        "claims/recurring_benefit_batch_result.html",
        claims=claims, signatories=signatories, register_date=register_date,
        register_title=register_title,
        register_claim_year=register_claim_year, register_prepared_by=register_prepared_by,
        register_prepared_by_position=register_prepared_by_position,
        register_control_number=register_control_number,
        register_checked_by=register_checked_by, register_checked_by_position=register_checked_by_position,
        register_checked_date=register_checked_date,
        all_checked=all_checked, checked_count=checked_count,
        register_audited_by=register_audited_by, register_audited_by_position=register_audited_by_position,
        register_audited_date=register_audited_date,
        all_audited=all_audited, audited_count=audited_count, active_count=len(active_claims),
        self_url=self_url,
        pending_check_ids_csv=",".join(map(str, pending_check_ids)), pending_check_count=len(pending_check_ids),
        pending_ids_csv=",".join(map(str, pending_ids)), pending_count=len(pending_ids),
        can_admin_edit_batch=can_admin_edit_batch, addable_employees=addable_employees,
        batch_form_number=register_control_number,
    )


@claims_bp.route("/recurring-benefit-batch/<form_number>/add-employee", methods=["POST"])
@login_required
@roles_required(
    Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.ADMIN_EDIT_CLAIMS.value],
)
def add_to_recurring_benefit_batch(form_number):
    """Admin/TCO-only: add one more employee's claim to an already-created
    Medical Allowance / HMO Premium batch -- for someone missed the first
    time round. Shares the batch's own form_number so it prints on the same
    register and is checked/audited alongside the rest; uses the exact same
    recalc_employee_year computation as the original batch entry, so tax and
    any remaining de-minimis pool balance are applied automatically."""
    existing = Claim.query.filter_by(form_number=form_number).all()
    next_url = request.form.get("next") or url_for("claims.recurring_benefit_batch_result", form_number=form_number)
    if not existing:
        flash("No batch found with that control number.", "danger")
        return redirect(url_for("claims.index", tab="payroll"))

    bt = existing[0].benefit_type
    claim_year = existing[0].claim_year
    cba_year = existing[0].cba_year
    # A cancelled claim doesn't count as "already in the batch" -- the
    # employee is free to be re-added, same convention used everywhere else
    # a claim can be soft-cancelled.
    already_in_batch_ids = {c.employee_id for c in existing if not c.is_cancelled}

    employee_id = request.form.get("employee_id", type=int)
    employee = Employee.active_query().filter_by(id=employee_id).first() if employee_id else None
    if not employee:
        flash("Select a valid employee.", "danger")
        return redirect(next_url)
    if employee.id in already_in_batch_ids:
        flash(f"{employee.full_name} already has a claim on this batch.", "warning")
        return redirect(next_url)

    amount_raw = (request.form.get("amount") or "").strip()
    try:
        amount = Decimal(amount_raw) if amount_raw else None
    except Exception:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        flash("Enter a valid amount greater than zero.", "danger")
        return redirect(next_url)

    config = _get_config(claim_year)
    if not config:
        flash(f"Benefit amounts are not configured for {claim_year}; nothing added.", "danger")
        return redirect(next_url)

    claim = Claim(
        employee_id=employee.id,
        benefit_type=bt,
        claim_year=claim_year,
        cba_year=cba_year,
        amount_claimed=amount,
        prepared_by_id=current_user.id,
        prepared_at=datetime.utcnow(),
        status=ClaimStatus.SUBMITTED.value,
        form_number=form_number,
    )
    db.session.add(claim)
    db.session.flush()
    recalc_employee_year(employee, claim_year, config)
    db.session.commit()

    flash(f"{employee.full_name} added to the batch ({dict(BenefitType.choices())[bt]}, {amount:,.2f}).", "success")
    return redirect(url_for("claims.recurring_benefit_batch_result", form_number=form_number))


@claims_bp.route("/<int:claim_id>/recurring-benefit-batch/adjust-amount", methods=["POST"])
@login_required
@roles_required(
    Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.ADMIN_EDIT_CLAIMS.value],
)
def adjust_recurring_benefit_amount(claim_id):
    """Admin/TCO-only quick amount correction for a still-correctable Medical
    Allowance or HMO Premium claim. Deliberately separate from admin_edit:
    that route promotes a SUBMITTED claim straight to AUDITED as standing in
    for a full re-review, which is wrong here -- fixing an amount on a claim
    still sitting in this batch shouldn't skip Checker/Audit, it should just
    correct the figure and let the normal review pipeline continue. Recomputes
    via the same recalc_employee_year engine, so tax and any remaining
    de-minimis pool balance are applied automatically."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)
    next_url = request.form.get("next") or url_for("claims.detail", claim_id=claim.id)

    if claim.benefit_type not in RECURRING_BENEFIT_TYPES:
        flash("This action is only available for Medical Allowance or HMO Premium claims.", "danger")
        return redirect(next_url)
    if claim.is_cancelled or claim.status in HARD_LOCKED_STATUSES:
        flash("This claim's figures are locked and can no longer be adjusted here.", "danger")
        return redirect(next_url)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to adjust a claim's amount.", "danger")
        return redirect(next_url)

    amount_raw = (request.form.get("amount") or "").strip()
    try:
        amount = Decimal(amount_raw) if amount_raw else None
    except Exception:
        amount = None
    if amount is None or not amount.is_finite() or amount <= 0:
        flash("Enter a valid amount greater than zero.", "danger")
        return redirect(next_url)

    config = _get_config(claim.effective_ceiling_year)
    if not config:
        flash(f"Benefit amounts are not configured for {claim.effective_ceiling_year}; amount not changed.", "danger")
        return redirect(next_url)

    old_amount = claim.amount_claimed
    if amount != old_amount:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="amount_claimed",
            old_value=str(old_amount), new_value=str(amount),
            reason=reason, corrected_by_id=current_user.id,
        ))
        claim.amount_claimed = amount
        missing_years = _recalc_effective_years(claim.employee, {claim.effective_ceiling_year}, force_claim_ids={claim.id})
        for year in missing_years:
            flash(f"Warning: no Settings configured for {year}; tax not recalculated for that year.", "warning")
        db.session.commit()
        flash(f"{claim.employee.full_name}'s amount updated to {amount:,.2f} and recomputed.", "success")
    return redirect(next_url)


@claims_bp.route("/<int:claim_id>")
@login_required
def detail(claim_id):
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)
    return render_template(
        "claims/detail.html", claim=claim, linked_claim=_optical_dental_sibling(claim),
        excess_decision=excess_decision_for(claim.id),
        payroll_unlock=payroll_open_unlock(claim.id),
    )


@claims_bp.route("/<int:claim_id>/cancel", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def cancel_claim(claim_id):
    """Preparer 'delete' of their own still-unaudited claim, or Admin deleting
    any unaudited claim. Implemented as a soft cancel (not a hard DB delete) so
    the audit trail and any uploaded documents survive -- a cancelled claim is
    excluded from all tax computation, dashboard/ledger totals, and workflow
    queues, but remains visible on request for record-keeping."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if current_user.role == Role.PREPARER.value and claim.prepared_by_id != current_user.id:
        abort(403)

    if claim.status in (ClaimStatus.PAID.value, ClaimStatus.CLOSED.value):
        flash("Paid claims cannot be deleted.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    if claim.status not in (ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value, ClaimStatus.RETURNED.value):
        flash("Only unaudited claims can be deleted.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to delete a claim.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    now = datetime.utcnow()
    affected = set()  # (employee_id, effective_ceiling_year)

    def _cancel(c):
        db.session.add(ClaimCorrection(
            claim_id=c.id, field_changed="status",
            old_value=c.status, new_value=ClaimStatus.CANCELLED.value,
            reason=reason, corrected_by_id=current_user.id,
        ))
        removed_msg = remove_unlocked_claim(c, current_user.id)
        if removed_msg:
            flash(f"Claim #{c.id}: {removed_msg}", "warning")
        c.status = ClaimStatus.CANCELLED.value
        c.cancelled_by_id = current_user.id
        c.cancelled_at = now
        c.cancel_reason = reason
        c.tax_snapshot = None
        affected.add((c.employee_id, c.effective_ceiling_year))

    _cancel(claim)

    # Optical & Dental are filed together as one merged entry -- deleting one
    # side deletes the other too, as long as it's still in a deletable state
    # (an already-audited/paid sibling is left untouched rather than
    # blocking this deletion).
    sibling = _optical_dental_sibling(claim)
    sibling_cancelled = bool(
        sibling and sibling.status in (ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value, ClaimStatus.RETURNED.value)
    )
    if sibling_cancelled:
        _cancel(sibling)

    for employee_id, year in affected:
        employee = db.session.get(Employee, employee_id)
        config = _get_config(year)
        if config:
            recalc_employee_year(employee, year, config)

    db.session.commit()
    message = f"Claim #{claim.id} deleted."
    if sibling_cancelled:
        message += f" Its linked claim #{sibling.id} was deleted too."
    flash(message, "success")
    return redirect(url_for("claims.index"))


@claims_bp.route("/<int:claim_id>/revert", methods=["POST"])
@login_required
@roles_required(Role.CHECKER.value, Role.AUDIT.value, Role.PAYROLL.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def revert_claim(claim_id):
    """Steps a claim back exactly one stage in the Preparer -> Checker ->
    Audit -> Payroll pipeline: a PAYROLL_GENERATED claim reverts to CHECKED
    (pulled out of its still-draft batch AND Audit's own approval undone --
    treated as one action, not two separate reverts, since a batch
    inclusion and the audit stamp are undone by the same "send this back
    for re-audit" decision), and is the one transition Payroll can also
    trigger itself (in addition to Audit/Admin/Tax Compliance Officer),
    since Payroll is the one actually working the batch and may be first to
    spot something wrong with a claim in it; an AUDITED claim reverts to
    CHECKED (Audit's own approval undone, still Checker-confirmed); a
    CHECKED claim reverts to SUBMITTED (Checker's own confirmation undone).
    Each of those two still requires the role that owns that stage (or
    Admin/TCO) -- Audit can't undo a Checker's confirmation and vice versa,
    and Payroll can't touch either of them.

    PAYROLL_GENERATED is otherwise HARD_LOCKED (see app.tax) specifically so
    figures can't be casually recomputed once a claim is batched -- this is
    the one deliberate, logged, Audit-gated escape hatch, and only reaches
    that far because the batch is still 'draft' (mark_paid hasn't run, so
    no money has actually moved yet)."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    original_status = claim.status
    if original_status == ClaimStatus.PAYROLL_GENERATED.value:
        if current_user.role not in (Role.AUDIT.value, Role.PAYROLL.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            abort(403)
        new_status = ClaimStatus.CHECKED.value
        destination_label = "the Audit Queue, removed from its payroll batch"
        clear_fields = ("audited_by_id", "audited_at")
    elif original_status == ClaimStatus.AUDITED.value:
        if current_user.role not in (Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            abort(403)
        new_status = ClaimStatus.CHECKED.value
        destination_label = "the Audit Queue"
        clear_fields = ("audited_by_id", "audited_at")
    elif original_status == ClaimStatus.CHECKED.value:
        if current_user.role not in (Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            abort(403)
        new_status = ClaimStatus.SUBMITTED.value
        destination_label = "the Checker Queue"
        clear_fields = ("checked_by_id", "checked_at")
    else:
        flash("Only checked, audited, or payroll-generated (not yet paid) claims can be reverted.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to revert a claim.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    # Collected from whichever claim(s) actually get pulled out of
    # PAYROLL_GENERATED below -- a claim and its Optical/Dental sibling
    # could in principle sit in two different batches, so this tracks
    # every distinct one that needs its total recomputed afterward, not
    # just the primary claim's.
    vacated_batch_ids = set()

    def _revert(c):
        db.session.add(ClaimCorrection(
            claim_id=c.id, field_changed="status",
            old_value=c.status, new_value=new_status,
            reason=reason, corrected_by_id=current_user.id,
        ))
        if original_status == ClaimStatus.PAYROLL_GENERATED.value and c.payroll_batch_id is not None:
            vacated_batch_ids.add(c.payroll_batch_id)
            c.payroll_batch_id = None
        _bank_and_reenter_stage(c, c.status, new_status)
        c.status = new_status
        for field in clear_fields:
            setattr(c, field, None)

    _revert(claim)

    # Optical & Dental are filed together as one merged entry -- reverting
    # one side reverts the other too, as long as it's still in the same
    # revertable stage -- a sibling that's already moved past this stage (or
    # been paid) is left untouched rather than blocking this revert.
    sibling = _optical_dental_sibling(claim)
    sibling_reverted = bool(sibling and sibling.status == original_status)
    if sibling_reverted:
        _revert(sibling)

    # Whichever batch(es) just lost a claim need their total recomputed from
    # whoever's left, or deleted outright if that was the last one. Flush
    # first so the now-NULL payroll_batch_id is visible to the fresh query
    # the relationship issues below (it was never loaded earlier in this
    # request, so this isn't the stale-collection trap a raw FK write
    # usually is -- see this session's Admin Edit fixes).
    if vacated_batch_ids:
        db.session.flush()
        for batch_id in vacated_batch_ids:
            batch = db.session.get(PayrollBatch, batch_id)
            if not batch:
                continue
            remaining = batch.claims
            if remaining:
                batch.total_amount = sum(
                    (Decimal(str(c.payroll_due if c.payroll_due is not None else 0)) for c in remaining),
                    Decimal("0"),
                )
            else:
                db.session.delete(batch)

    db.session.commit()
    message = f"Claim #{claim.id} reverted; it's back in {destination_label}."
    if sibling_reverted:
        message += f" Its linked claim #{sibling.id} was reverted too."
    flash(message, "success")
    return redirect(url_for("claims.detail", claim_id=claim.id))


@claims_bp.route("/payroll/<int:batch_id>/revert", methods=["POST"])
@login_required
@roles_required(Role.AUDIT.value, Role.PAYROLL.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def revert_payroll_batch(batch_id):
    """Batch-level version of revert_claim's own PAYROLL_GENERATED branch --
    every claim in a still-draft batch goes back to CHECKED (Audit's
    approval undone, still Checker-confirmed) and out of the batch, in one
    action, instead of clicking Revert on each row in turn. Since every
    claim actually in the batch is removed, the batch itself always ends up
    empty -- marked "cancelled" and kept (not deleted), so its ID/period/
    original total stay on file as a record that it was generated and then
    reverted, rather than silently vanishing from the Payroll Batches list
    with no trace of why that number is missing.

    Same role gate as the single-claim revert's PAYROLL_GENERATED case
    (Audit/Payroll/Admin/TCO) -- Payroll is the one actually working the
    batch and may be first to spot something wrong with it as a whole (the
    wrong claims got swept in, the wrong period), not just one claim in it."""
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    if batch.status != "draft":
        flash("Only a still-draft payroll batch (not yet marked Paid) can be reverted.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))

    claims = list(batch.claims)
    if not claims:
        batch.status = "cancelled"
        db.session.commit()
        flash(f"Payroll Batch #{batch.id} was already empty and has been marked cancelled.", "success")
        return redirect(url_for("claims.index", tab="payroll"))

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to revert a payroll batch.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))

    # Optical & Dental are filed together -- a sibling still sitting in
    # PAYROLL_GENERATED (whether in THIS batch or, in principle, a
    # different one generated separately) is reverted alongside its pair,
    # same convention as revert_claim's own single-claim path. A sibling
    # already past this stage, or never batched at all, is left untouched.
    seen_ids = {c.id for c in claims}
    for claim in list(claims):
        sibling = _optical_dental_sibling(claim)
        if sibling and sibling.status == ClaimStatus.PAYROLL_GENERATED.value and sibling.id not in seen_ids:
            claims.append(sibling)
            seen_ids.add(sibling.id)

    # A sibling pulled in from another batch (see above) vacates THAT batch,
    # not this one -- tracked separately so its own total gets recomputed
    # (or the batch deleted if that was its last claim) same as
    # revert_claim already does for exactly this situation.
    other_vacated_batch_ids = set()
    for claim in claims:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status",
            old_value=claim.status, new_value=ClaimStatus.CHECKED.value,
            reason=reason, corrected_by_id=current_user.id,
        ))
        if claim.payroll_batch_id is not None and claim.payroll_batch_id != batch.id:
            other_vacated_batch_ids.add(claim.payroll_batch_id)
        claim.payroll_batch_id = None
        _bank_and_reenter_stage(claim, claim.status, ClaimStatus.CHECKED.value)
        claim.status = ClaimStatus.CHECKED.value
        claim.audited_by_id = None
        claim.audited_at = None

    batch.status = "cancelled"

    if other_vacated_batch_ids:
        db.session.flush()
        for other_id in other_vacated_batch_ids:
            other_batch = db.session.get(PayrollBatch, other_id)
            if not other_batch:
                continue
            remaining = other_batch.claims
            if remaining:
                other_batch.total_amount = sum(
                    (Decimal(str(c.payroll_due if c.payroll_due is not None else 0)) for c in remaining),
                    Decimal("0"),
                )
            else:
                other_batch.status = "cancelled"

    db.session.commit()
    flash(f"Payroll Batch #{batch.id} reverted -- {len(claims)} claim(s) sent back to the Audit Queue.", "success")
    return redirect(url_for("claims.index", tab="payroll"))


@claims_bp.route("/<int:claim_id>/return", methods=["POST"])
@login_required
@roles_required(Role.CHECKER.value, Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def return_to_preparer(claim_id):
    """Checker/Audit disapproves a claim currently in their own queue,
    sending it back to the Preparer for revision -- distinct from
    revert_claim's same-role undo (which drops a claim back into the
    ordinary queue, indistinguishable from a fresh submission). The
    Preparer sees it on their own Returned tab/dashboard card and fixes +
    resubmits it via resubmit_claim, which sends it back to whichever
    stage returned_from_status records."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if claim.status == ClaimStatus.SUBMITTED.value:
        if current_user.role not in (Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            abort(403)
    elif claim.status == ClaimStatus.CHECKED.value:
        if current_user.role not in (Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            abort(403)
    else:
        flash("Only a claim currently in the Checker or Audit Queue can be returned to the Preparer.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to return a claim to the Preparer.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    original_status = claim.status
    now = datetime.utcnow()

    def _return(c):
        db.session.add(ClaimCorrection(
            claim_id=c.id, field_changed="status",
            old_value=c.status, new_value=ClaimStatus.RETURNED.value,
            reason=reason, corrected_by_id=current_user.id,
        ))
        c.returned_from_status = c.status
        _bank_and_reenter_stage(c, c.status, ClaimStatus.RETURNED.value)
        c.status = ClaimStatus.RETURNED.value
        c.return_reason = reason
        c.returned_by_id = current_user.id
        c.returned_at = now

    _return(claim)

    # Same lockstep handling as revert_claim: an Optical & Dental pair only
    # moves together while both sides are still genuinely at the same stage.
    sibling = _optical_dental_sibling(claim)
    sibling_returned = bool(sibling and sibling.status == original_status)
    if sibling_returned:
        _return(sibling)

    db.session.commit()
    message = f"Claim #{claim.id} returned to the Preparer for revision."
    if sibling_returned:
        message += f" Its linked claim #{sibling.id} was returned too."
    flash(message, "success")
    return redirect(url_for("claims.detail", claim_id=claim.id))


REASSIGNABLE_BENEFIT_TYPES = (
    BenefitType.OPTICAL.value, BenefitType.DENTAL.value, BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value,
)


def _can_reassign_employee(claim):
    """Whether Resubmit offers the Employee field for this claim: one-off
    reimbursements only. Medical Allowance / HMO Premium are batch
    allowances with their own remove/add-employee tools on the batch
    screen, and a Chargeable to Office Hospital claim belongs to the
    reserved office record, not a person."""
    return claim.benefit_type in REASSIGNABLE_BENEFIT_TYPES and not claim.is_chargeable_to_office


def _reassign_claim_employee(claim, new_employee, reason, corrected_by_id, dry_run=False):
    """Moves a RETURNED claim (and its Optical & Dental sibling, if any) to
    new_employee during the Preparer's resubmission -- the fix for a claim
    filed under the wrong person. Validates everything first and only then
    mutates, so on error nothing has changed. Returns
    (moved_claims, old_employee, error_message).

    - Medical: the prescription(s) charged move with the claim, since they
      were registered under the same wrong person -- but only when no
      OTHER live claim also charges them (then the prescription genuinely
      belongs to the old employee too, and the claim has to be deleted and
      re-filed against the right person's prescription instead).
    - Medical / Hospital amounts are grossed up with the employee's tax
      rate at entry (see compute_gross_benefit), so they're re-grossed with
      the new employee's rate. Optical/Dental are entered tax-inclusive and
      don't change.
    - Cash advance charges and uploaded documents stay with the claim.
    The caller recalculates tax for both employees and records the status
    change; this records the employee change itself (and any amount change
    it causes) on each moved claim's correction history."""
    old_employee = claim.employee
    if not _can_reassign_employee(claim):
        return None, old_employee, "This claim's employee can't be changed here."
    if new_employee is None or new_employee.is_non_employee_placeholder or new_employee.retired_at is not None:
        return None, old_employee, "Choose an active employee to move this claim to."
    if new_employee.id == old_employee.id:
        return [], old_employee, None
    reason = (reason or "").strip()
    if not reason:
        return None, old_employee, "A response is required when changing the employee (it's recorded as the reason)."

    moving = [claim]
    sibling = _optical_dental_sibling(claim)
    if sibling and not sibling.is_cancelled:
        if sibling.status != ClaimStatus.RETURNED.value:
            return None, old_employee, (
                f"This claim's linked Optical/Dental claim #{sibling.id} is {sibling.status}, not returned -- "
                "both have to be returned to the Preparer before the employee can be changed."
            )
        moving.append(sibling)

    prescriptions = {}
    for c in moving:
        for charge in c.prescription_charges:
            rx = charge.prescription_item.prescription
            prescriptions[rx.id] = rx
    moving_ids = {c.id for c in moving}
    for rx in prescriptions.values():
        others = sorted({
            ch.claim_id for item in rx.items for ch in item.charges
            if ch.claim_id not in moving_ids and ch.claim is not None and not ch.claim.is_cancelled
        })
        if others:
            return None, old_employee, (
                f"Prescription {rx.control_number or '#' + str(rx.id)} is also charged by claim(s) "
                f"{', '.join('#' + str(i) for i in others)} of {old_employee.full_name}, so it can't move with this "
                "claim. Delete this claim and file it again under the correct employee instead."
            )

    if dry_run:
        return moving, old_employee, None

    # --- validated: apply ---
    new_rate = new_employee.tax_rate
    for c in moving:
        db.session.add(ClaimCorrection(
            claim_id=c.id, field_changed="employee",
            old_value=old_employee.full_name, new_value=new_employee.full_name,
            reason=reason, corrected_by_id=corrected_by_id,
        ))
        old_amount = c.amount_claimed
        if c.benefit_type == BenefitType.MEDICAL.value and c.prescription_charges:
            for charge in c.prescription_charges:
                charge.gross_benefit = compute_gross_benefit(charge.amount, charge.discount, new_rate)
            c.amount_claimed = compute_total_gross_benefit(
                [(ch.amount, ch.discount) for ch in c.prescription_charges], new_rate,
            )
        elif c.benefit_type == BenefitType.HOSPITAL.value and c.invoice_amount is not None:
            c.amount_claimed = compute_gross_benefit(c.invoice_amount, Decimal("0"), new_rate)
        if c.amount_claimed != old_amount:
            db.session.add(ClaimCorrection(
                claim_id=c.id, field_changed="amount_claimed",
                old_value=str(old_amount), new_value=str(c.amount_claimed),
                reason=f"Re-grossed at {new_employee.full_name}'s tax rate after moving the claim: {reason}",
                corrected_by_id=corrected_by_id,
            ))
        c.employee = new_employee
    for rx in prescriptions.values():
        rx.employee = new_employee
    db.session.flush()
    db.session.expire(old_employee, ["claims"])
    db.session.expire(new_employee, ["claims"])
    return moving, old_employee, None


@claims_bp.route("/<int:claim_id>/resubmit", methods=["GET", "POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def resubmit_claim(claim_id):
    """The Preparer's side of return_to_preparer: fix whatever the Checker/
    Audit remarks called out, add a response, and send it back to
    whichever stage it was returned from. Reuses the exact same field-
    correction machinery admin_edit() uses (_apply_corrections and the
    per-type dynamic-row helpers) rather than duplicating it -- only the
    surrounding permission and status-transition policy differs, since
    admin_edit's own SUBMITTED->AUDITED auto-promotion is specific to an
    Admin's edit standing in for a full re-review, not what a Preparer
    resubmission means."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if current_user.role == Role.PREPARER.value and claim.prepared_by_id != current_user.id:
        abort(403)

    if claim.status != ClaimStatus.RETURNED.value:
        flash("Only a claim currently returned for revision can be resubmitted.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    open_cash_advances = []
    if claim.benefit_type == BenefitType.HOSPITAL.value and not claim.cash_advance_charges:
        open_cash_advances = sorted(
            (a for a in CashAdvance.query.all() if a.is_open_for_charging and a.remaining_balance > 0),
            key=lambda a: a.date_advanced,
        )

    form = AdminEditForm(obj=claim)
    if request.method == "GET" and claim.benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value):
        if claim.benefit_type == BenefitType.DENTAL.value:
            form.dental_description_items.data = claim.description_items_list
        else:
            form.optical_description_items.data = claim.description_items_list

    can_reassign = _can_reassign_employee(claim)
    employee_choices = []
    if can_reassign:
        employee_choices = Employee.active_query().order_by(Employee.surname, Employee.first_name).all()
        if claim.employee not in employee_choices:
            employee_choices.insert(0, claim.employee)
    selected_employee_id = request.form.get("new_employee_id", type=int) or claim.employee_id

    def _render():
        return render_template(
            "claims/resubmit_claim.html", form=form, claim=claim, open_cash_advances=open_cash_advances,
            can_reassign=can_reassign, employee_choices=employee_choices,
            selected_employee_id=selected_employee_id,
        )

    if form.validate_on_submit():
        year_error = _validate_claim_year(form.benefit_type.data, form.claim_year.data)
        if year_error:
            flash(year_error, "danger")
            return _render()

        old_effective_year = claim.effective_ceiling_year
        original_benefit_type = claim.benefit_type
        new_employee = None
        if can_reassign and selected_employee_id != claim.employee_id:
            new_employee = db.session.get(Employee, selected_employee_id)
            if form.benefit_type.data != original_benefit_type:
                flash("Change the employee and the benefit type in separate resubmissions.", "danger")
                return _render()
            _m, _o, precheck_error = _reassign_claim_employee(
                claim, new_employee, form.correction_reason.data, current_user.id, dry_run=True,
            )
            if precheck_error:
                flash(precheck_error, "danger")
                return _render()
        changes = _apply_corrections(claim, form, current_user.id, include_original_fields=True)
        if changes is None:
            flash("A response is required (it's also the reason recorded against anything you changed).", "danger")
            return _render()

        if original_benefit_type == BenefitType.HOSPITAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_hospital_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return _render()
            changes = changes + row_changes

            ca_changes, ca_error = _apply_hospital_cash_advance_draw(claim, current_user.id, form.correction_reason.data)
            if ca_error:
                flash(ca_error, "danger")
                return _render()
            changes = changes + ca_changes
            sync_changes, sync_error = _sync_cash_advance_draws(claim, current_user.id, form.correction_reason.data)
            if sync_error:
                db.session.rollback()
                flash(sync_error, "danger")
                return redirect(url_for("claims.resubmit_claim", claim_id=claim.id))
            changes = changes + sync_changes
        elif original_benefit_type == BenefitType.MEDICAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_medical_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return _render()
            changes = changes + row_changes
        elif (
            original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value)
            and claim.benefit_type == original_benefit_type and claim.optical_dental_charges
        ):
            row_changes, error = _apply_optical_dental_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return _render()
            changes = changes + row_changes

        response_text = (form.correction_reason.data or "").strip()

        old_employee = claim.employee
        old_employee_years = {old_effective_year}
        moved_ids = set()
        if new_employee is not None:
            sibling_before = _optical_dental_sibling(claim)
            if sibling_before:
                old_employee_years.add(sibling_before.effective_ceiling_year)
            moved, old_employee, move_error = _reassign_claim_employee(
                claim, new_employee, response_text, current_user.id,
            )
            if move_error:
                db.session.rollback()
                flash(move_error, "danger")
                return redirect(url_for("claims.resubmit_claim", claim_id=claim.id))
            moved_ids = {c.id for c in moved}

        destination_status = claim.returned_from_status or ClaimStatus.SUBMITTED.value
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status",
            old_value=ClaimStatus.RETURNED.value, new_value=destination_status,
            reason=response_text or "(resubmitted without further comment)", corrected_by_id=current_user.id,
        ))
        _bank_and_reenter_stage(claim, ClaimStatus.RETURNED.value, destination_status)
        claim.status = destination_status

        # Same lockstep handling as return_to_preparer/revert_claim: a legacy
        # Optical & Dental pair (sharing one form_number) that was returned
        # together only moves back together while the sibling is still
        # genuinely at RETURNED too -- its own fields aren't touched here
        # (this form only carries the primary claim's data), just its status,
        # so it doesn't sit stuck in Returned after this side is fixed.
        sibling = _optical_dental_sibling(claim)
        sibling_resubmitted = bool(sibling and sibling.status == ClaimStatus.RETURNED.value)
        if sibling_resubmitted:
            sibling_destination = sibling.returned_from_status or ClaimStatus.SUBMITTED.value
            db.session.add(ClaimCorrection(
                claim_id=sibling.id, field_changed="status",
                old_value=ClaimStatus.RETURNED.value, new_value=sibling_destination,
                reason=response_text or "(resubmitted without further comment)", corrected_by_id=current_user.id,
            ))
            _bank_and_reenter_stage(sibling, ClaimStatus.RETURNED.value, sibling_destination)
            sibling.status = sibling_destination

        affected_years = {old_effective_year, claim.effective_ceiling_year}
        if sibling_resubmitted:
            affected_years.add(sibling.effective_ceiling_year)
        force_ids = {claim.id} | moved_ids
        missing_years = _recalc_effective_years(claim.employee, affected_years, force_claim_ids=force_ids)
        if moved_ids:
            # The employee the claim was wrongly filed under: recompute the
            # years it used to count against, freeing that ceiling/pool.
            missing_years += _recalc_effective_years(old_employee, old_employee_years)
        for year in sorted(set(missing_years)):
            flash(f"Warning: no Settings configured for {year}; tax not recalculated for that year.", "warning")

        db.session.commit()
        message = "Claim resubmitted."
        if moved_ids:
            message += f" Moved from {old_employee.full_name} to {claim.employee.full_name}."
        if sibling_resubmitted:
            message += f" Its linked claim #{sibling.id} was resubmitted too."
        flash(message, "success")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    return _render()


@claims_bp.route("/<int:claim_id>/print")
@login_required
def print_form(claim_id):
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)
    printable_types = (
        BenefitType.OPTICAL.value, BenefitType.DENTAL.value, BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value,
    )
    if claim.benefit_type not in printable_types:
        flash("There's no printable form for this benefit type yet.", "warning")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    if not claim.form_number:
        assign_form_number(claim)
        db.session.commit()

    signatories = FormSignatories.get_or_create(FormSignatoryCategory.BENEFIT_CLAIM)
    if claim.benefit_type == BenefitType.MEDICAL.value:
        return render_template("claims/print_form_medical.html", claim=claim, signatories=signatories)
    if claim.benefit_type == BenefitType.HOSPITAL.value:
        return render_template("claims/print_form_hospital.html", claim=claim, signatories=signatories)
    if claim.benefit_type == BenefitType.OPTICAL.value:
        return render_template("claims/print_form_optical.html", claim=claim, signatories=signatories)
    return render_template("claims/print_form_dental.html", claim=claim, signatories=signatories)


@claims_bp.route("/documents/<int:doc_id>/download")
@login_required
def download_document(doc_id):
    doc = db.session.get(ClaimDocument, doc_id)
    if not doc:
        abort(404)
    return storage.serve(doc.filepath, doc.filename)


@claims_bp.route("/prescriptions/<int:prescription_id>/download")
@login_required
def download_prescription(prescription_id):
    rx = db.session.get(Prescription, prescription_id)
    if not rx:
        abort(404)
    return storage.serve(rx.document_filepath, rx.document_filename)


@claims_bp.route("/prescription-items/<int:item_id>/update-dosage", methods=["GET", "POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def update_prescription_dosage(item_id):
    """A dosage change is a change in estimate for the item's whole period --
    the new Max Limit is old dosage x days elapsed up to the effective date
    plus new dosage x days remaining (in the new Medication Period, if that's
    being corrected too -- not just the dosage), independent of what's
    actually been claimed (see
    app/prescriptions.py:recompute_max_after_dosage_change). Always logged
    with a reason, old and new dosage, old and new period, and old and new
    Max Limit."""
    item = db.session.get(PrescriptionItem, item_id)
    if not item:
        abort(404)

    # Latest dosage-change entry logged for this item, deleted or not -- a
    # deletion doesn't erase the fact a change happened at that time.
    latest_update_at = max(
        (c.corrected_at for c in item.corrections if c.corrected_at), default=None
    )
    correction_breakdowns = {c.id: correction_computation_breakdown(c) for c in item.corrections}

    form = PrescriptionDosageForm(obj=item)
    if request.method == "GET":
        form.effective_date.data = date.today()

    if form.validate_on_submit():
        old_max = item.max_quantity
        old_period = item.prescribed_period_days
        old_is_maintenance = item.is_maintenance
        # recompute_max_after_dosage_change reads item.is_maintenance live
        # (see effective_period_days there), so the new setting has to be
        # on the object before calling it for the recompute to actually use
        # it -- same reasoning as why prescribed_period_days is passed in
        # rather than read from the (still-old) item.
        item.is_maintenance = form.is_maintenance.data
        new_max, new_max_unit = recompute_max_after_dosage_change(
            item, form.dosage_per_day.data, form.dosage_unit.data.strip(),
            new_prescribed_period_days=form.prescribed_period_days.data,
            effective_date=form.effective_date.data,
        )

        db.session.add(PrescriptionCorrection(
            prescription_item_id=item.id,
            old_dosage_per_day=item.dosage_per_day, old_dosage_unit=item.dosage_unit,
            new_dosage_per_day=form.dosage_per_day.data, new_dosage_unit=form.dosage_unit.data.strip(),
            old_prescribed_period_days=old_period, new_prescribed_period_days=form.prescribed_period_days.data,
            old_is_maintenance=old_is_maintenance, new_is_maintenance=form.is_maintenance.data,
            old_max_quantity=old_max or 0, new_max_quantity=new_max,
            effective_date=form.effective_date.data,
            reason=form.reason.data.strip(), corrected_by_id=current_user.id,
        ))
        item.dosage_per_day = form.dosage_per_day.data
        item.dosage_unit = form.dosage_unit.data.strip()
        item.prescribed_period_days = form.prescribed_period_days.data
        item.max_quantity = new_max
        item.max_quantity_unit = new_max_unit

        db.session.commit()
        maintenance_note = ""
        if old_is_maintenance != form.is_maintenance.data:
            maintenance_note = f" Marked as {'maintenance' if form.is_maintenance.data else 'non-maintenance'}."
        flash(
            f"Dosage updated for {item.prescription.control_number} -- {item.particulars}, effective "
            f"{form.effective_date.data.strftime('%Y-%m-%d')}. Max Limit adjusted to {new_max} {new_max_unit}(s)."
            f"{maintenance_note}",
            "success",
        )
        return redirect(url_for("employees.detail", employee_id=item.prescription.employee_id))

    delete_form = DeletePrescriptionCorrectionForm()
    return render_template(
        "claims/update_prescription_dosage.html", form=form, item=item,
        delete_form=delete_form, latest_update_at=latest_update_at,
        correction_breakdowns=correction_breakdowns,
    )


@claims_bp.route("/prescriptions/<int:prescription_id>/add-item", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def add_prescription_item(prescription_id):
    """Registers a new medicine/lab test item directly onto an EXISTING
    prescription, from the Employee Ledger's Prescription Registry. The
    only other way to add an item to a prescription is filing a whole new
    Medical claim against it -- New Claim's own "Charge to Prescription
    Control Number" flow only lets a Preparer charge items ALREADY on
    file, never add a new one, so a medicine the doctor listed but that
    hasn't been bought yet had nowhere to go except a brand new (and
    wrong) prescription entry.

    No charge/invoice/claim involved here -- pure registry management,
    the same "register only" concept new()'s own new-item rows already
    support (see _create_prescription_and_items in new()), just without a
    claim wrapped around it. Dosage/Unit/Period are optional but must all
    be given together (or all left blank for a plain lab test with no
    dosage tracking) -- same rule new()'s own rows enforce."""
    prescription = db.session.get(Prescription, prescription_id)
    if not prescription:
        abort(404)

    form = AddPrescriptionItemForm()
    if not form.validate_on_submit():
        flash("Could not add the item -- please try again.", "danger")
        return redirect(url_for("employees.detail", employee_id=prescription.employee_id))

    particulars = (request.form.get("particulars") or "").strip()
    if not particulars:
        flash("Particulars is required to add a new item.", "danger")
        return redirect(url_for("employees.detail", employee_id=prescription.employee_id))

    dosage_raw = (request.form.get("dosage_per_day") or "").strip()
    unit = (request.form.get("dosage_unit") or "").strip()
    period_raw = (request.form.get("prescribed_period_days") or "").strip()
    is_maintenance_row = bool(request.form.get("is_maintenance"))

    try:
        dosage_dec = Decimal(dosage_raw) if dosage_raw else None
    except Exception:
        dosage_dec = None
    if dosage_dec is not None and not dosage_dec.is_finite():
        dosage_dec = None
    try:
        period_int = int(period_raw) if period_raw else None
    except Exception:
        period_int = None

    has_dosage_info = bool(dosage_dec or unit or period_int)
    if has_dosage_info and not (dosage_dec and unit and period_int and dosage_dec > 0 and period_int > 0):
        flash(
            f"'{particulars}' is incomplete -- Dosage/Day, Unit, and Medication Period are all required "
            "together (leave all three blank for a plain lab test with no dosage tracking).",
            "danger",
        )
        return redirect(url_for("employees.detail", employee_id=prescription.employee_id))

    if is_maintenance_row and has_dosage_info:
        overlap = find_overlapping_item(prescription.employee_id, particulars, prescription.date_issued, period_int, True)
        if overlap:
            overlap_end = overlap.period_end
            flash(
                f"'{particulars}' overlaps a maintenance prescription already on file for "
                f"{prescription.employee.full_name} ({overlap.prescription.control_number}, covers "
                f"{overlap.prescription.date_issued.strftime('%Y-%m-%d')} to "
                f"{overlap_end.strftime('%Y-%m-%d') if overlap_end else 'unknown'}). Charge to "
                "that prescription's item instead, or wait until its period ends.",
                "danger",
            )
            return redirect(url_for("employees.detail", employee_id=prescription.employee_id))

    max_quantity, max_quantity_unit, granted_days = (None, None, None)
    pool_days_used = 0
    unutilized = None
    if has_dosage_info:
        if is_maintenance_row:
            pool_days_used = maintenance_pool_days_used(
                prescription.employee_id, particulars, prescription.date_issued.year,
            )
        max_quantity, max_quantity_unit, granted_days = compute_item_max(
            dosage_dec, unit, period_int, is_maintenance_row, pool_days_used,
        )
        # Soft nudge only -- checked before this new item exists, so it
        # can't match itself.
        unutilized = find_unutilized_item(prescription.employee_id, particulars)

    item = PrescriptionItem(
        prescription_id=prescription.id, particulars=particulars,
        dosage_per_day=dosage_dec, dosage_unit=unit or None,
        prescribed_period_days=period_int, is_maintenance=is_maintenance_row,
        max_quantity=max_quantity, max_quantity_unit=max_quantity_unit,
        maintenance_days_granted=granted_days if is_maintenance_row else None,
    )
    db.session.add(item)
    db.session.commit()
    if is_maintenance_row and pool_days_used > 0:
        flash(
            f"'{particulars}' is a maintenance medicine already registered for {prescription.employee.full_name} "
            f"in {prescription.date_issued.year} ({pool_days_used} day(s) already used from the shared "
            f"90-day/year pool for this medicine) -- this item was granted {granted_days or 0} of its "
            f"{period_int} prescribed day(s).",
            "warning",
        )
    if unutilized:
        flash(
            f"'{particulars}' still has an unutilized balance of {unutilized.available_quantity} "
            f"{unutilized.max_quantity_unit}(s) on prescription {unutilized.prescription.control_number} for "
            f"{prescription.employee.full_name} -- consider charging that existing item instead of registering "
            "a new one.",
            "warning",
        )
    flash(f"'{particulars}' added to prescription {prescription.control_number or ''}.", "success")
    return redirect(url_for("employees.detail", employee_id=prescription.employee_id))


@claims_bp.route("/prescriptions/<int:prescription_id>/delete", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def delete_prescription(prescription_id):
    """Permanently deletes a Prescription and every item on it -- only
    allowed when none of its items have an ACTIVE charge (one on a claim
    that isn't cancelled). An item can still carry a charge from an
    already-cancelled claim; that charge is deleted right along with
    everything else here, since a cancelled claim's own figures never
    depend on its charge rows still existing (see Claim.is_cancelled use
    throughout app/tax.py and app/prescriptions.py) -- exactly the
    "claim was cancelled but its prescription got left behind" case this
    exists to clean up. For correcting a still-live prescription, use
    Update Dosage instead; this is for removing one that should never
    have stuck around."""
    prescription = db.session.get(Prescription, prescription_id)
    if not prescription:
        flash("Prescription not found.", "danger")
        return redirect(url_for("employees.index"))

    if prescription.has_active_charge:
        flash(
            f"{prescription.control_number} can't be deleted -- one of its items still has an active charge "
            "on a non-cancelled claim. Cancel or correct that claim first.",
            "danger",
        )
        return redirect(url_for("employees.detail", employee_id=prescription.employee_id))

    employee_id = prescription.employee_id
    control_number = prescription.control_number
    for item in prescription.items:
        ClaimPrescriptionCharge.query.filter_by(prescription_item_id=item.id).delete()
    db.session.delete(prescription)  # cascades to its items, and each item's own dosage-change history
    db.session.commit()
    flash(f"Prescription {control_number} permanently deleted (no active charges were on file for it).", "success")
    return redirect(url_for("employees.detail", employee_id=employee_id))


@claims_bp.route("/prescription-corrections/<int:correction_id>/delete", methods=["POST"])
@login_required
def delete_prescription_correction(correction_id):
    """Soft-deletes a Dosage Change History entry -- any logged-in user can
    do this, but only with a reason. The row is never actually removed (see
    PrescriptionCorrection.is_deleted); it stays in the table marked deleted,
    same principle as claim cancellation elsewhere in this system.

    If this was the item's most recent (still-active) correction -- i.e. its
    "new" values are what's currently live on the item -- deleting it reverts
    the item's dosage/period/Max Limit back to this entry's "old" values,
    undoing its effect. If a later correction has since superseded it, the
    live item is left alone; unwinding a change buried in the middle of the
    chain would require replaying every correction after it, which isn't
    attempted here."""
    correction = db.session.get(PrescriptionCorrection, correction_id)
    if not correction:
        abort(404)
    item = correction.prescription_item

    form = DeletePrescriptionCorrectionForm()
    if form.validate_on_submit():
        active = [c for c in item.corrections if not c.is_deleted]
        active.sort(key=lambda c: (c.corrected_at or datetime.min, c.id))
        is_latest = bool(active) and active[-1].id == correction.id

        correction.is_deleted = True
        correction.delete_reason = form.delete_reason.data.strip()
        correction.deleted_by_id = current_user.id
        correction.deleted_at = datetime.utcnow()

        revert_note = ""
        if is_latest:
            item.dosage_per_day = correction.old_dosage_per_day
            item.dosage_unit = correction.old_dosage_unit
            # None means this entry predates Medication Period being
            # editable here -- it never touched the period, so undoing it
            # shouldn't either.
            if correction.old_prescribed_period_days is not None:
                item.prescribed_period_days = correction.old_prescribed_period_days
            item.max_quantity = correction.old_max_quantity
            item.max_quantity_unit = normalize_unit(correction.old_dosage_unit, correction.old_max_quantity)[0]
            revert_note = (
                f" Dosage and Max Limit reverted to {correction.old_dosage_per_day} "
                f"{correction.old_dosage_unit}(s)/day"
                f"{f', {correction.old_prescribed_period_days} days' if correction.old_prescribed_period_days is not None else ''}"
                f" / {correction.old_max_quantity} {item.max_quantity_unit}(s)."
            )
        else:
            revert_note = " This wasn't the most recent dosage change, so the item's current dosage/Max Limit were left as-is."

        db.session.commit()
        flash(f"Dosage Change History entry deleted for {item.prescription.control_number} -- {item.particulars}.{revert_note}", "success")
    else:
        flash("A reason is required to delete a Dosage Change History entry.", "danger")

    return redirect(url_for("claims.update_prescription_dosage", item_id=item.id))


def _save_uploaded_documents(claim, files):
    """Attaches each uploaded file to claim.documents -- the same
    save-and-record pattern new() uses at initial filing, reused here so
    Checker/Audit (and Admin Edit) can attach something the Preparer didn't
    provide (e.g. an invoice) without sending the claim back just for that."""
    for f in files or []:
        if f and getattr(f, "filename", ""):
            filename = secure_filename(f.filename)
            if not filename:
                continue
            path = storage.save(f, f"claim_{claim.id}", filename)
            db.session.add(ClaimDocument(claim_id=claim.id, filename=filename, filepath=path))


def _apply_corrections(claim, form, corrected_by_id, include_cash_advance=True, include_original_fields=False):
    """Compares form values to the claim's current values, records a
    ClaimCorrection per changed field, and applies the new values. Returns the
    list of changes made.

    include_cash_advance=False guards against callers (audit_review) whose
    form doesn't render cash_advanced_amount at all -- otherwise
    form.cash_advanced_amount.data would always read as None, wiping out a
    real value on every single audit of a Hospital claim. Admin Edit still
    renders and corrects that field normally.

    include_original_fields=True (Admin Edit only -- checker_review/
    audit_review use the plain AuditForm, which doesn't have these fields at
    all) also corrects the Optical & Dental Reimbursement Form fields the
    Preparer originally filled in (RV Number, Provider/Dentist, Invoice No.,
    Invoice Date, Description of Purchase/Service, Other description) and,
    for Hospital, the Hospitalization Details header fields (Name of
    Patient, Date of Claim, Name of Hospital, Date of Admission/Discharge)
    -- the Table of Claims and Medical prescription charges are handled by
    their own dedicated helpers in admin_edit() instead, since they're
    variable-length row data, not fixed fields."""
    changes = []
    # Captured BEFORE benefit_type is possibly changed below -- the template
    # only ever rendered (and the browser therefore only ever submitted) the
    # Optical/Dental-specific fields matching THIS type, so that's what must
    # decide whether/how to read them, not whatever benefit_type ends up
    # being after this same submission.
    original_benefit_type = claim.benefit_type

    def check(field_name, new_value):
        old_value = getattr(claim, field_name)
        if old_value != new_value:
            changes.append((field_name, old_value, new_value))
            setattr(claim, field_name, new_value)

    # Optical & Dental claims are paired by sharing one form_number, keyed
    # off benefit_type -- retyping either side away from optical/dental (or
    # into the other side's exact type) while still linked would either
    # orphan the sibling permanently or collide two claims onto the same
    # type under one control number. Left unchanged rather than blocking
    # the whole correction, so any other field on this same form (amount,
    # claim year, etc.) still goes through.
    if form.benefit_type.data != claim.benefit_type and _optical_dental_sibling(claim):
        flash(
            f"Claim #{claim.id}'s Benefit Type can't be changed while it's still paired with a linked "
            "Optical & Dental claim -- the rest of this correction was applied, but Benefit Type was left as-is.",
            "warning",
        )
    else:
        check("benefit_type", form.benefit_type.data)
    # Medical/Hospital's Amount Claimed is a hidden field on
    # checker_review/audit_review/admin_edit/resubmit_claim (it's
    # auto-computed from the itemized Doctor's Prescription / Table of
    # Claims rows, never typed in directly -- see those templates) --
    # applying it here would let a tampered hidden-input value stick
    # whenever the itemized rows themselves aren't also changed (the row-
    # correction helpers below only overwrite amount_claimed when a row
    # actually changed). Skipped for those two types; every other type
    # still has a real, directly-editable Amount Claimed field. An
    # Optical/Dental claim that already has itemized ClaimOpticalDentalCharge
    # rows gets the same hidden-field treatment (see claim_has_od_table in
    # the templates) -- checked against claim.optical_dental_charges as it
    # stands BEFORE this request's row corrections are applied below, same
    # state the template used to decide whether to render the hidden field.
    # One filed before itemized rows existed still has a real, directly-
    # editable field, exactly as before this existed.
    od_has_table = original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value) and claim.optical_dental_charges
    if original_benefit_type not in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value) and not od_has_table:
        check("amount_claimed", form.amount_claimed.data)
    check("claim_year", form.claim_year.data)
    check("cba_year", (form.cba_year.data or "").strip() or None)
    if include_cash_advance:
        check(
            "cash_advanced_amount",
            form.cash_advanced_amount.data if form.benefit_type.data == BenefitType.HOSPITAL.value else None,
        )

    # Optical/Dental only -- the template only renders (and the Preparer only
    # ever fills in) these fields for those two types; Hospital reuses
    # provider_name/service_date for its own "Name of Hospital"/"Date of
    # Claim" via its own dedicated (unrelated) editing surface, so applying
    # this block unconditionally would wipe those out on every Hospital save.
    # Gated on original_benefit_type (not claim.benefit_type, which may have
    # just been changed above): the form only ever rendered/submitted these
    # fields for whatever type the claim WAS when the page was loaded, so
    # reading them against a just-changed type would find every field empty
    # and silently blank out real data. If the type actually changed, this
    # block is skipped entirely -- Admin can reopen Admin Edit afterward to
    # fill in the new type's fields, now that the correct ones will render.
    if include_original_fields and original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value):
        if claim.benefit_type != original_benefit_type:
            flash(
                f"Claim #{claim.id}'s Benefit Type was changed -- RV Number/Provider/Invoice/Description "
                "fields were left as-is since this submission only had the old type's fields to read from. "
                "Reopen Admin Edit to fill in the new type's details.",
                "warning",
            )
        else:
            check("rv_number", (form.rv_number.data or "").strip() or None)
            check("provider_name", (form.provider_name.data or "").strip() or None)
            check("invoice_number", (form.invoice_number.data or "").strip() or None)
            check("invoice_date", form.invoice_date.data)
            # Whichever checklist matches original_benefit_type -- the only
            # one the template actually rendered/submitted a value for.
            selected_items = (
                form.dental_description_items.data if original_benefit_type == BenefitType.DENTAL.value
                else form.optical_description_items.data
            )
            check("description_items", ",".join(selected_items) if selected_items else None)
            check("description_other", (form.description_other.data or "").strip() or None)
            check("notes", (form.notes.data or "").strip() or None)

    # Hospital only -- same original-type gating as Optical/Dental above.
    # The Table of Claims itself (a variable-length set of ClaimHospitalCharge
    # rows) isn't a fixed WTForms field, so it's handled separately by
    # _apply_hospital_charge_corrections, called from admin_edit() after this
    # function returns.
    if include_original_fields and original_benefit_type == BenefitType.HOSPITAL.value:
        if claim.benefit_type != original_benefit_type:
            flash(
                f"Claim #{claim.id}'s Benefit Type was changed -- Patient/Hospital/Admission details and the "
                "Table of Claims were left as-is since this submission only had the old type's fields to read "
                "from. Reopen Admin Edit to fill in the new type's details.",
                "warning",
            )
        else:
            check("patient_name", (form.patient_name.data or "").strip() or None)
            check("service_date", form.service_date.data)
            check("provider_name", (form.provider_name.data or "").strip() or None)
            check("date_of_admission", form.date_of_admission.data)
            check("date_of_discharge", form.date_of_discharge.data)

    # Medical/Hospital only -- the checkbox is only ever rendered (and so
    # only meaningfully submitted) for these two types. Unlike the blocks
    # above, this one isn't gated on include_original_fields -- it's on the
    # base AuditForm, so Checker and Audit correct it here too, not just
    # Admin Edit/Resubmit.
    if original_benefit_type in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value) \
            and claim.benefit_type == original_benefit_type:
        check("apply_deminimis", form.apply_deminimis.data)

    if changes:
        reason = (form.correction_reason.data or "").strip()
        if not reason:
            return None  # signal: reason required
        for field_name, old_value, new_value in changes:
            db.session.add(ClaimCorrection(
                claim_id=claim.id, field_changed=field_name,
                old_value=str(old_value), new_value=str(new_value),
                reason=reason, corrected_by_id=corrected_by_id,
            ))
        claim.audit_correction_reason = reason
    return changes


@claims_bp.route("/<int:claim_id>/check", methods=["GET", "POST"])
@login_required
@roles_required(Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def checker_review(claim_id):
    """Checker's own review step, one stage before Audit: confirms computation
    accuracy, ceiling/limit compliance, and supporting documents on a
    freshly-submitted claim. Structurally mirrors audit_review -- same
    AuditForm, same Optical & Dental combined-approval pattern -- but moves
    the claim from SUBMITTED to CHECKED (into the Audit Queue) instead of
    from CHECKED to AUDITED."""
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if claim.status not in (ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value):
        flash("This claim is past the Checker stage -- use Revert first if it needs to come back here.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    linked_claim = _optical_dental_sibling(claim)
    # Optical & Dental are normally reviewed together in lock-step, but if
    # the pair ever desyncs (e.g. one side was corrected on its own via
    # Admin Edit) the sibling could be at a DIFFERENT stage -- possibly
    # already AUDITED or even paid. Combined review only makes sense when
    # both sides are still at the exact same stage; otherwise this claim is
    # reviewed alone rather than silently regressing/rewriting a sibling
    # that's moved on ahead of it.
    if linked_claim and linked_claim.status != claim.status:
        flash(
            f"Claim #{claim.id}'s linked Optical & Dental claim (#{linked_claim.id}) is currently "
            f"'{linked_claim.status}', not '{claim.status}' -- the pair is out of sync. Reviewing "
            "this claim on its own; ask Admin to reconcile the pair.", "warning",
        )
        linked_claim = None

    if linked_claim:
        form = AuditForm(obj=claim, prefix="primary")
        linked_form = AuditForm(obj=linked_claim, prefix="linked", meta={"csrf": False})
    else:
        form = AuditForm(obj=claim)
        linked_form = None

    if form.validate_on_submit() and (linked_form is None or linked_form.validate()):
        year_error = _validate_claim_year(form.benefit_type.data, form.claim_year.data)
        if year_error:
            flash(year_error, "danger")
            return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
        if linked_claim:
            linked_year_error = _validate_claim_year(linked_form.benefit_type.data, linked_form.claim_year.data)
            if linked_year_error:
                flash(linked_year_error, "danger")
                return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        old_effective_year = claim.effective_ceiling_year
        original_benefit_type = claim.benefit_type
        changes = _apply_corrections(claim, form, current_user.id, include_cash_advance=False)
        if changes is None:
            flash("A reason is required when you change any claim information.", "danger")
            return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        # Medical/Hospital's Amount Claimed is auto-computed from their own
        # itemized rows (Doctor's Prescription / Table of Claims), never
        # typed in directly -- see the hidden amount_claimed input in
        # checker_review.html's macro. Same original-type gating as
        # admin_edit()'s own equivalent block: the template only ever
        # rendered/submitted these rows for whatever type the claim WAS when
        # the page loaded. Never applies to the linked side -- Optical &
        # Dental's shared sibling is never Medical or Hospital.
        if original_benefit_type == BenefitType.HOSPITAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_hospital_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes
            sync_changes, sync_error = _sync_cash_advance_draws(claim, current_user.id, form.correction_reason.data)
            if sync_error:
                db.session.rollback()
                flash(sync_error, "danger")
                return redirect(url_for("claims.checker_review", claim_id=claim.id))
            changes = changes + sync_changes
        elif original_benefit_type == BenefitType.MEDICAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_medical_charge_corrections(claim, current_user.id, form.correction_reason.data, allow_removal=True)
            if error:
                flash(error, "danger")
                return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes
        elif (
            original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value)
            and claim.benefit_type == original_benefit_type and claim.optical_dental_charges
        ):
            row_changes, error = _apply_optical_dental_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes

        linked_old_effective_year = None
        if linked_claim:
            linked_old_effective_year = linked_claim.effective_ceiling_year
            linked_changes = _apply_corrections(linked_claim, linked_form, current_user.id, include_cash_advance=False)
            if linked_changes is None:
                flash("A reason is required when you change any information on the linked claim.", "danger")
                return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        # Supporting-documents checklist: a Checker confirmation, not a data
        # correction, so it's applied directly without requiring a reason.
        # Every benefit type except Medical Allowance/HMO Premium, which
        # have no supporting documents of this kind.
        if BenefitType(claim.benefit_type) not in (BenefitType.MEDICAL_ALLOWANCE, BenefitType.HMO_PREMIUM):
            claim.has_requisition_voucher = form.has_requisition_voucher.data
            claim.has_supporting_invoice = form.has_supporting_invoice.data
            claim.has_other_documents = form.has_other_documents.data
            claim.other_documents_description = (form.other_documents_description.data or "").strip() or None
        _save_uploaded_documents(claim, form.new_documents.data)

        _bank_and_reenter_stage(claim, claim.status, ClaimStatus.CHECKED.value)
        claim.status = ClaimStatus.CHECKED.value
        claim.checked_by_id = current_user.id
        claim.checked_at = datetime.utcnow()

        affected_years = {old_effective_year, claim.effective_ceiling_year}
        force_ids = {claim.id}

        if linked_claim:
            if BenefitType(linked_claim.benefit_type) not in (BenefitType.MEDICAL_ALLOWANCE, BenefitType.HMO_PREMIUM):
                linked_claim.has_requisition_voucher = linked_form.has_requisition_voucher.data
                linked_claim.has_supporting_invoice = linked_form.has_supporting_invoice.data
                linked_claim.has_other_documents = linked_form.has_other_documents.data
                linked_claim.other_documents_description = (linked_form.other_documents_description.data or "").strip() or None
            _save_uploaded_documents(linked_claim, linked_form.new_documents.data)
            _bank_and_reenter_stage(linked_claim, linked_claim.status, ClaimStatus.CHECKED.value)
            linked_claim.status = ClaimStatus.CHECKED.value
            linked_claim.checked_by_id = current_user.id
            linked_claim.checked_at = datetime.utcnow()
            affected_years.add(linked_old_effective_year)
            affected_years.add(linked_claim.effective_ceiling_year)
            force_ids.add(linked_claim.id)

        missing_years = _recalc_effective_years(claim.employee, affected_years, force_claim_ids=force_ids)
        for year in missing_years:
            flash(f"Warning: no Settings configured for {year}; tax not recalculated for that year.", "warning")

        db.session.commit()
        if linked_claim:
            flash(f"Claims #{claim.id} and #{linked_claim.id} (Optical & Dental) checked and sent to the Audit Queue.", "success")
        else:
            flash("Claim checked and sent to the Audit Queue.", "success")
        return redirect(url_for("claims.index", tab="checker"))

    return render_template("claims/checker_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)


@claims_bp.route("/<int:claim_id>/audit", methods=["GET", "POST"])
@login_required
@roles_required(Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def audit_review(claim_id):
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if claim.status in HARD_LOCKED_STATUSES:
        flash("This claim has already been through payroll/paid and its figures are locked -- it can no longer be edited.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))
    if claim.status == ClaimStatus.RETURNED.value:
        flash("This claim was returned to the Preparer -- it can't be audited again until they resubmit it.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    linked_claim = _optical_dental_sibling(claim)
    # Optical & Dental are normally reviewed and approved TOGETHER, one
    # click, from a single physical <form> -- but if the pair ever desyncs
    # (e.g. one side was corrected on its own via Admin Edit) the sibling
    # could be at a different stage entirely, possibly already AUDITED or
    # even paid/hard-locked. Combined approval only makes sense when both
    # sides are still at the exact same stage (CHECKED, per the guard
    # above); otherwise this claim is audited alone rather than silently
    # rewriting a sibling that's moved on ahead of it (or regressing one
    # that's already locked).
    if linked_claim and linked_claim.status != claim.status:
        flash(
            f"Claim #{claim.id}'s linked Optical & Dental claim (#{linked_claim.id}) is currently "
            f"'{linked_claim.status}', not '{claim.status}' -- the pair is out of sync. Auditing "
            "this claim on its own; ask Admin to reconcile the pair.", "warning",
        )
        linked_claim = None

    # The linked side's fields are namespaced with a "linked-" prefix so
    # they don't collide with the primary side's field names in that one
    # form's POST body. Only the primary form carries a CSRF token (one
    # physical <form> only needs one); the linked side is constructed with
    # CSRF checking off since its authenticity is already covered by the
    # primary form's token protecting the whole request.
    if linked_claim:
        form = AuditForm(obj=claim, prefix="primary")
        linked_form = AuditForm(obj=linked_claim, prefix="linked", meta={"csrf": False})
    else:
        form = AuditForm(obj=claim)
        linked_form = None

    if form.validate_on_submit() and (linked_form is None or linked_form.validate()):
        year_error = _validate_claim_year(form.benefit_type.data, form.claim_year.data)
        if year_error:
            flash(year_error, "danger")
            return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
        if linked_claim:
            linked_year_error = _validate_claim_year(linked_form.benefit_type.data, linked_form.claim_year.data)
            if linked_year_error:
                flash(linked_year_error, "danger")
                return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        old_effective_year = claim.effective_ceiling_year
        original_benefit_type = claim.benefit_type
        changes = _apply_corrections(claim, form, current_user.id, include_cash_advance=False)
        if changes is None:
            flash("A reason is required when you change any claim information.", "danger")
            return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        # Medical/Hospital's Amount Claimed is auto-computed from their own
        # itemized rows (Doctor's Prescription / Table of Claims), never
        # typed in directly -- see the hidden amount_claimed input in
        # audit_review.html's macro. Same original-type gating as
        # admin_edit()'s own equivalent block: the template only ever
        # rendered/submitted these rows for whatever type the claim WAS when
        # the page loaded. Never applies to the linked side -- Optical &
        # Dental's shared sibling is never Medical or Hospital.
        if original_benefit_type == BenefitType.HOSPITAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_hospital_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes
            sync_changes, sync_error = _sync_cash_advance_draws(claim, current_user.id, form.correction_reason.data)
            if sync_error:
                db.session.rollback()
                flash(sync_error, "danger")
                return redirect(url_for("claims.audit_review", claim_id=claim.id))
            changes = changes + sync_changes
        elif original_benefit_type == BenefitType.MEDICAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_medical_charge_corrections(claim, current_user.id, form.correction_reason.data, allow_removal=True)
            if error:
                flash(error, "danger")
                return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes
        elif (
            original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value)
            and claim.benefit_type == original_benefit_type and claim.optical_dental_charges
        ):
            row_changes, error = _apply_optical_dental_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)
            changes = changes + row_changes

        linked_old_effective_year = None
        if linked_claim:
            linked_old_effective_year = linked_claim.effective_ceiling_year
            linked_changes = _apply_corrections(linked_claim, linked_form, current_user.id, include_cash_advance=False)
            if linked_changes is None:
                flash("A reason is required when you change any information on the linked claim.", "danger")
                return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)

        # Supporting-documents checklist: an Audit confirmation, not a data
        # correction, so it's applied directly without requiring a reason.
        # Every benefit type except Medical Allowance/HMO Premium, which
        # have no supporting documents of this kind.
        if BenefitType(claim.benefit_type) not in (BenefitType.MEDICAL_ALLOWANCE, BenefitType.HMO_PREMIUM):
            claim.has_requisition_voucher = form.has_requisition_voucher.data
            claim.has_supporting_invoice = form.has_supporting_invoice.data
            claim.has_other_documents = form.has_other_documents.data
            claim.other_documents_description = (form.other_documents_description.data or "").strip() or None
        _save_uploaded_documents(claim, form.new_documents.data)

        _bank_and_reenter_stage(claim, claim.status, ClaimStatus.AUDITED.value)
        claim.status = ClaimStatus.AUDITED.value
        claim.audited_by_id = current_user.id
        claim.audited_at = datetime.utcnow()

        affected_years = {old_effective_year, claim.effective_ceiling_year}
        force_ids = {claim.id}

        if linked_claim:
            if BenefitType(linked_claim.benefit_type) not in (BenefitType.MEDICAL_ALLOWANCE, BenefitType.HMO_PREMIUM):
                linked_claim.has_requisition_voucher = linked_form.has_requisition_voucher.data
                linked_claim.has_supporting_invoice = linked_form.has_supporting_invoice.data
                linked_claim.has_other_documents = linked_form.has_other_documents.data
                linked_claim.other_documents_description = (linked_form.other_documents_description.data or "").strip() or None
            _save_uploaded_documents(linked_claim, linked_form.new_documents.data)
            _bank_and_reenter_stage(linked_claim, linked_claim.status, ClaimStatus.AUDITED.value)
            linked_claim.status = ClaimStatus.AUDITED.value
            linked_claim.audited_by_id = current_user.id
            linked_claim.audited_at = datetime.utcnow()
            affected_years.add(linked_old_effective_year)
            affected_years.add(linked_claim.effective_ceiling_year)
            force_ids.add(linked_claim.id)

        missing_years = _recalc_effective_years(claim.employee, affected_years, force_claim_ids=force_ids)
        for year in missing_years:
            flash(f"Warning: no Settings configured for {year}; tax not recalculated for that year.", "warning")

        reclose_messages = reclose_unlocked([claim, linked_claim], current_user.id)
        db.session.commit()
        for m in reclose_messages:
            flash(m, "info")
        if linked_claim:
            flash(f"Claims #{claim.id} and #{linked_claim.id} (Optical & Dental) audited and approved together.", "success")
        else:
            flash("Claim audited and approved.", "success")
        return redirect(url_for("claims.index", tab="audit"))

    return render_template("claims/audit_review.html", form=form, claim=claim, linked_claim=linked_claim, linked_form=linked_form)


@claims_bp.route("/checker/batch-check", methods=["POST"])
@login_required
@roles_required(Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def checker_batch_check():
    """Bulk-confirm several freshly-submitted claims at once, exactly as
    submitted -- the Checker Queue's counterpart to audit_batch_approve.
    Also reachable from the payroll register's own "Check This Batch"
    button, in which case `next` sends the Checker/Admin back to that
    register instead of the Checker Queue tab."""
    next_url = request.form.get("next")
    redirect_target = next_url if next_url and next_url.startswith("/claims/") else url_for("claims.index", tab="checker")

    claim_ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    if not claim_ids:
        flash("Select at least one claim to check.", "warning")
        return redirect(redirect_target)

    claims = Claim.query.filter(
        Claim.id.in_(claim_ids), Claim.status == ClaimStatus.SUBMITTED.value
    ).all()
    if not claims:
        flash("No eligible (unchecked) claims were selected.", "warning")
        return redirect(redirect_target)

    # Optical & Dental are filed together as one merged entry -- checking
    # one side checks the other too, even if only one side was actually
    # checked in the list.
    seen_ids = {c.id for c in claims}
    for claim in list(claims):
        sibling = _optical_dental_sibling(claim)
        if sibling and sibling.status == ClaimStatus.SUBMITTED.value and sibling.id not in seen_ids:
            claims.append(sibling)
            seen_ids.add(sibling.id)

    for claim in claims:
        _bank_and_reenter_stage(claim, ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value)
        claim.status = ClaimStatus.CHECKED.value
        claim.checked_by_id = current_user.id
        claim.checked_at = datetime.utcnow()

    db.session.commit()
    flash(f"{len(claims)} claim(s) checked and sent to the Audit Queue.", "success")
    return redirect(redirect_target)


@claims_bp.route("/audit/batch-approve", methods=["POST"])
@login_required
@roles_required(Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def audit_batch_approve():
    """Bulk-approve several checker-confirmed claims at once, exactly as
    submitted -- useful for a Medical Allowance batch where a Checker already
    confirmed many employees' claims in one run and none of them need a
    correction. Any claim that does need a correction still goes through the
    per-claim Review screen, which is untouched by this route. Also
    reachable from the payroll register's own "Audit This Batch" button, in
    which case `next` sends the Audit/Admin back to that register (with its
    stamp now flipped to AUDITED) instead of the Audit Queue tab."""
    next_url = request.form.get("next")
    redirect_target = next_url if next_url and next_url.startswith("/claims/") else url_for("claims.index", tab="audit")

    claim_ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    if not claim_ids:
        flash("Select at least one claim to audit.", "warning")
        return redirect(redirect_target)

    claims = Claim.query.filter(
        Claim.id.in_(claim_ids), Claim.status == ClaimStatus.CHECKED.value
    ).all()
    if not claims:
        flash("No eligible (checked, not yet audited) claims were selected.", "warning")
        return redirect(redirect_target)

    # Optical & Dental are filed together as one merged entry -- approving
    # one side approves the other too, even if only one side was actually
    # checked in the list.
    seen_ids = {c.id for c in claims}
    for claim in list(claims):
        sibling = _optical_dental_sibling(claim)
        if sibling and sibling.status == ClaimStatus.CHECKED.value and sibling.id not in seen_ids:
            claims.append(sibling)
            seen_ids.add(sibling.id)

    # No recompute here, deliberately: these claims are approved EXACTLY as
    # submitted (see docstring), so each one's tax_snapshot is already
    # final from when it was first computed -- forcing a recompute here
    # with no correction being made would violate the freeze policy
    # (app/tax.py) by silently rewriting an otherwise-frozen figure as a
    # side effect of nothing more than which other claims happened to be
    # selected in the same batch click.
    for claim in claims:
        _bank_and_reenter_stage(claim, ClaimStatus.CHECKED.value, ClaimStatus.AUDITED.value)
        claim.status = ClaimStatus.AUDITED.value
        claim.audited_by_id = current_user.id
        claim.audited_at = datetime.utcnow()

    reclose_messages = reclose_unlocked(claims, current_user.id)
    db.session.commit()
    flash(f"{len(claims)} claim(s) audited and approved.", "success")
    for m in reclose_messages:
        flash(m, "info")
    return redirect(redirect_target)


@claims_bp.route("/bulk-cancel", methods=["POST"])
@login_required
@roles_required(Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def bulk_cancel_claims():
    """Bulk version of cancel_claim -- deletes every checked claim that's
    still unaudited (a Preparer's selection is further narrowed to their own
    claims; Admin can delete any). Ineligible selections (already audited,
    paid, not theirs, etc.) are silently skipped rather than aborting the
    whole batch, same convention as audit_batch_approve; the flash reports
    how many actually went through."""
    next_url = request.form.get("next")
    redirect_target = next_url if next_url and next_url.startswith("/claims/") else url_for("claims.index")

    claim_ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    if not claim_ids:
        flash("Select at least one claim to delete.", "warning")
        return redirect(redirect_target)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to delete claims.", "danger")
        return redirect(redirect_target)

    candidates = Claim.query.filter(
        Claim.id.in_(claim_ids),
        Claim.status.in_([ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value, ClaimStatus.RETURNED.value]),
    ).all()
    if current_user.role == Role.PREPARER.value:
        candidates = [c for c in candidates if c.prepared_by_id == current_user.id]
    if not candidates:
        flash("No eligible (unaudited) claims were selected.", "warning")
        return redirect(redirect_target)

    # Optical & Dental are filed together as one merged entry -- deleting one
    # side deletes the other too, as long as it's still in a deletable state,
    # even if only one side was actually checked in the list.
    seen_ids = {c.id for c in candidates}
    for claim in list(candidates):
        sibling = _optical_dental_sibling(claim)
        if (
            sibling and sibling.status in (ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value, ClaimStatus.RETURNED.value)
            and sibling.id not in seen_ids
        ):
            candidates.append(sibling)
            seen_ids.add(sibling.id)

    affected = set()  # (employee_id, effective_ceiling_year)
    now = datetime.utcnow()
    for claim in candidates:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status",
            old_value=claim.status, new_value=ClaimStatus.CANCELLED.value,
            reason=reason, corrected_by_id=current_user.id,
        ))
        removed_msg = remove_unlocked_claim(claim, current_user.id)
        if removed_msg:
            flash(f"Claim #{claim.id}: {removed_msg}", "warning")
        claim.status = ClaimStatus.CANCELLED.value
        claim.cancelled_by_id = current_user.id
        claim.cancelled_at = now
        claim.cancel_reason = reason
        claim.tax_snapshot = None
        affected.add((claim.employee_id, claim.effective_ceiling_year))

    # Same batched pattern as the Medical Allowance/HMO Premium route (see
    # git history: an identical per-employee recalc loop there was the
    # confirmed cause of a real production timeout once a batch reached
    # 100+ employees) -- this route is reachable from the same "select all,
    # delete" register, so it's exposed to the same scale.
    affected_employee_ids = {employee_id for employee_id, _year in affected}
    employees_by_id = {e.id: e for e in Employee.query.filter(Employee.id.in_(affected_employee_ids)).all()}
    all_claims = (
        Claim.query
        .filter(Claim.employee_id.in_(affected_employee_ids), Claim.status != ClaimStatus.CANCELLED.value)
        .all()
    )
    claims_by_employee = {}
    for c in all_claims:
        claims_by_employee.setdefault(c.employee_id, []).append(c)

    missing_years = set()
    for employee_id, year in affected:
        employee = employees_by_id.get(employee_id)
        config = _get_config(year)
        if config:
            recalc_employee_year(
                employee, year, config,
                preloaded_claims=claims_by_employee.get(employee_id, []),
            )
        else:
            missing_years.add(year)

    db.session.commit()
    if missing_years:
        flash(f"Warning: no Settings configured for {', '.join(map(str, sorted(missing_years)))}; tax not recalculated for those years.", "warning")
    flash(f"{len(candidates)} claim(s) deleted.", "success")
    return redirect(redirect_target)


@claims_bp.route("/bulk-revert", methods=["POST"])
@login_required
@roles_required(Role.CHECKER.value, Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def bulk_revert_claims():
    """Bulk version of revert_claim -- steps every selected claim back exactly
    one stage (AUDITED->CHECKED for Audit/Admin, CHECKED->SUBMITTED for
    Checker/Admin). A Checker's selection only touches CHECKED claims and an
    Audit's selection only touches AUDITED ones; Admin can touch both.
    Ineligible selections are silently skipped, same convention as
    audit_batch_approve."""
    next_url = request.form.get("next")
    redirect_target = next_url if next_url and next_url.startswith("/claims/") else url_for("claims.index", tab="audit")

    claim_ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    if not claim_ids:
        flash("Select at least one claim to revert.", "warning")
        return redirect(redirect_target)

    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to revert claims.", "danger")
        return redirect(redirect_target)

    candidates = Claim.query.filter(
        Claim.id.in_(claim_ids), Claim.status.in_([ClaimStatus.CHECKED.value, ClaimStatus.AUDITED.value])
    ).all()
    if current_user.role == Role.AUDIT.value:
        candidates = [c for c in candidates if c.status == ClaimStatus.AUDITED.value]
    elif current_user.role == Role.CHECKER.value:
        candidates = [c for c in candidates if c.status == ClaimStatus.CHECKED.value]
    if not candidates:
        flash("No eligible (checked or audited, not yet paid) claims were selected.", "warning")
        return redirect(redirect_target)

    # Optical & Dental are filed together as one merged entry -- reverting
    # one side reverts the other too, as long as it's in the same stage,
    # even if only one side was checked in the list.
    seen_ids = {c.id for c in candidates}
    for claim in list(candidates):
        sibling = _optical_dental_sibling(claim)
        if sibling and sibling.status == claim.status and sibling.id not in seen_ids:
            candidates.append(sibling)
            seen_ids.add(sibling.id)

    for claim in candidates:
        if claim.status == ClaimStatus.AUDITED.value:
            new_status = ClaimStatus.CHECKED.value
            clear_fields = ("audited_by_id", "audited_at")
        else:
            new_status = ClaimStatus.SUBMITTED.value
            clear_fields = ("checked_by_id", "checked_at")
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status",
            old_value=claim.status, new_value=new_status,
            reason=reason, corrected_by_id=current_user.id,
        ))
        _bank_and_reenter_stage(claim, claim.status, new_status)
        claim.status = new_status
        for field in clear_fields:
            setattr(claim, field, None)

    db.session.commit()
    flash(f"{len(candidates)} claim(s) reverted.", "success")
    return redirect(redirect_target)


def _apply_hospital_charge_corrections(claim, corrected_by_id, reason):
    """Replaces claim's ClaimHospitalCharge rows with whatever Admin Edit's
    Table of Claims editor submitted -- same row parsing/validation as
    new()'s hospital_item_* block, since this is the same "form used by
    Preparer," just editing existing rows instead of creating a fresh
    claim. Delete-and-recreate rather than diffing row-by-row: simpler, and
    safe here because ClaimHospitalCharge rows belong to exactly one claim
    each (cascade delete-orphan) -- unlike a Medical prescription charge,
    nothing else references them.

    Recomputes claim.invoice_amount (raw total) and claim.amount_claimed
    (grossed up) from the new rows -- Admin Edit's top-level Amount Claimed
    field is a hidden input holding the OLD value for Hospital claims (see
    admin_edit.html) specifically so this is always what actually decides
    the claim's amount, exactly like new()'s own auto-computed total,
    rather than something Admin types independently of the itemized rows.

    Returns (changes, error_message) -- on error, nothing is mutated, and
    the caller should re-render the form with that message. changes is []
    (not None) when the rows submitted are identical to what was already on
    file, so callers can tell "nothing to do" apart from "invalid input."
    """
    item_dates = request.form.getlist("hospital_item_date")
    item_invoice_numbers = request.form.getlist("hospital_item_invoice_number")
    item_supplier_names = request.form.getlist("hospital_item_supplier_name")
    item_particulars = request.form.getlist("hospital_item_particulars")
    item_amounts = request.form.getlist("hospital_item_amount")

    new_rows = []
    total = Decimal("0")
    for date_raw, inv_no, supplier_name, particulars, amt_raw in zip(
        item_dates, item_invoice_numbers, item_supplier_names, item_particulars, item_amounts
    ):
        particulars = (particulars or "").strip()
        amt_raw = (amt_raw or "").replace(",", "").strip()
        if not particulars and not amt_raw:
            continue
        try:
            amount = Decimal(amt_raw) if amt_raw else None
        except Exception:
            amount = None
        # Decimal("NaN")/Decimal("Infinity") construct without raising, but
        # any later comparison (amount <= 0) raises InvalidOperation
        # uncaught -- normalize to the same "invalid" path as a parse
        # failure instead of a 500.
        if amount is not None and not amount.is_finite():
            amount = None
        if not particulars or not amount or amount <= 0:
            return None, "Each row in the Table of Claims needs Particulars and a valid Amount of Claim."

        row_date = None
        if (date_raw or "").strip():
            try:
                row_date = datetime.strptime(date_raw.strip(), "%Y-%m-%d").date()
            except ValueError:
                row_date = None

        new_rows.append({
            "date": row_date, "invoice_number": (inv_no or "").strip() or None,
            "supplier_name": (supplier_name or "").strip() or None,
            "particulars": particulars, "amount": amount,
        })
        total += amount

    if not new_rows:
        return None, "Hospitalization claims require at least one row in the Table of Claims."

    # date/invoice_number/supplier_name are all nullable per row, so a plain
    # sorted() on the raw tuples can crash comparing None to a date/str
    # whenever rows differ in which optional fields are filled in -- sort on
    # a (is_none, value) key per field instead so None only ever compares to
    # None.
    def _row_sort_key(row):
        return tuple((0, v) if v is not None else (1, None) for v in row)

    old_rows_signature = sorted(
        (
            (c.date, c.invoice_number, c.supplier_name, c.particulars, c.amount)
            for c in claim.hospital_charges
        ),
        key=_row_sort_key,
    )
    new_rows_signature = sorted(
        (
            (r["date"], r["invoice_number"], r["supplier_name"], r["particulars"], r["amount"])
            for r in new_rows
        ),
        key=_row_sort_key,
    )
    if old_rows_signature == new_rows_signature:
        return [], None

    reason = (reason or "").strip()
    if not reason:
        return None, "A reason is required to change the Table of Claims."

    old_total_claim = claim.invoice_amount
    old_amount_claimed = claim.amount_claimed
    # Chargeable to Office is fully tax-exempt (see app/tax.py's carve-out) --
    # amount_claimed is just the raw invoiced total, same as new()'s own
    # Hospital branch. Grossing it up here would silently re-tax a claim
    # that's supposed to be a face-value company expense.
    if claim.is_chargeable_to_office:
        new_gross_benefit = total
    else:
        new_gross_benefit = compute_gross_benefit(total, Decimal("0"), claim.employee.tax_rate)

    for old_charge in list(claim.hospital_charges):
        db.session.delete(old_charge)
    db.session.flush()
    for row in new_rows:
        db.session.add(ClaimHospitalCharge(claim_id=claim.id, **row))
    # New rows are attached via a raw claim_id FK, not claim.hospital_charges
    # .append(...), so SQLAlchemy's already-cached collection on claim won't
    # pick them up on its own -- expire it so any later read in this same
    # request (e.g. re-rendering the form after a subsequent correction
    # step errors out) re-queries instead of showing stale/deleted rows.
    db.session.flush()
    db.session.expire(claim, ["hospital_charges"])

    claim.invoice_amount = total
    claim.amount_claimed = new_gross_benefit

    db.session.add(ClaimCorrection(
        claim_id=claim.id, field_changed="hospital_table_of_claims",
        old_value=f"{len(old_rows_signature)} row(s), Total Claim {old_total_claim}",
        new_value=f"{len(new_rows)} row(s), Total Claim {total}",
        reason=reason, corrected_by_id=corrected_by_id,
    ))
    if old_amount_claimed != new_gross_benefit:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="amount_claimed",
            old_value=str(old_amount_claimed), new_value=str(new_gross_benefit),
            reason=reason, corrected_by_id=corrected_by_id,
        ))
    claim.audit_correction_reason = reason
    return [("hospital_table_of_claims", old_total_claim, total)], None


def _parse_od_charge_rows(form_data):
    """Parses Optical/Dental Table of Claims rows (od_item_provider_name/
    od_item_invoice_number/od_item_invoice_date/od_item_amount) out of a
    request's form data -- shared by new() and
    _apply_optical_dental_charge_corrections so both parse/validate
    identically. Provider is per-row (not a single claim-level field) since
    different receipts can genuinely come from different providers --
    required per row, same as Hospital's Particulars, alongside a valid,
    positive Amount. Returns (rows, total, error); rows/total are None on
    error."""
    item_provider_names = form_data.getlist("od_item_provider_name")
    item_invoice_numbers = form_data.getlist("od_item_invoice_number")
    item_invoice_dates = form_data.getlist("od_item_invoice_date")
    item_amounts = form_data.getlist("od_item_amount")

    rows = []
    total = Decimal("0")
    for provider_name, inv_no, date_raw, amt_raw in zip(
        item_provider_names, item_invoice_numbers, item_invoice_dates, item_amounts
    ):
        provider_name = (provider_name or "").strip()
        inv_no = (inv_no or "").strip()
        date_raw = (date_raw or "").strip()
        amt_raw = (amt_raw or "").replace(",", "").strip()
        if not provider_name and not inv_no and not date_raw and not amt_raw:
            continue
        try:
            amount = Decimal(amt_raw) if amt_raw else None
        except Exception:
            amount = None
        # Decimal("NaN")/Decimal("Infinity") construct without raising, but
        # a later comparison (amount <= 0) raises InvalidOperation uncaught --
        # normalize to the same "invalid" path as a parse failure.
        if amount is not None and not amount.is_finite():
            amount = None
        if not provider_name or not amount or amount <= 0:
            return None, None, "Each row in the Table of Claims needs a Provider and a valid Amount."

        row_date = None
        if date_raw:
            try:
                row_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
            except ValueError:
                row_date = None

        rows.append({
            "provider_name": provider_name, "invoice_number": inv_no or None,
            "invoice_date": row_date, "amount": amount,
        })
        total += amount

    if not rows:
        return None, None, "Optical/Dental claims require at least one row in the Table of Claims."

    return rows, total, None


def _apply_optical_dental_charge_corrections(claim, corrected_by_id, reason):
    """Replaces claim's ClaimOpticalDentalCharge rows with whatever Admin
    Edit's/Checker's/Audit's Table of Claims editor submitted -- same
    row parsing/validation (_parse_od_charge_rows) as new()'s own block, and
    the same delete-and-recreate approach as _apply_hospital_charge_corrections
    (safe here for the same reason: each row belongs to exactly one claim,
    cascade delete-orphan).

    Recomputes claim.amount_claimed as the new rows' sum -- Optical/Dental
    never grosses this up (see ClaimOpticalDentalCharge's docstring), unlike
    Hospital. Admin Edit's/Checker's/Audit's top-level Amount Claimed field
    is a hidden input holding the OLD value for Optical/Dental specifically
    so this is always what actually decides the claim's amount, exactly like
    new()'s own auto-computed total.

    Returns (changes, error_message) -- on error, nothing is mutated. changes
    is [] (not None) when the rows submitted are identical to what was
    already on file."""
    new_rows, total, error = _parse_od_charge_rows(request.form)
    if error:
        return None, error

    def _row_sort_key(row):
        return tuple((0, v) if v is not None else (1, None) for v in row)

    old_rows_signature = sorted(
        (
            (c.provider_name, c.invoice_number, c.invoice_date, c.amount)
            for c in claim.optical_dental_charges
        ),
        key=_row_sort_key,
    )
    new_rows_signature = sorted(
        (
            (r["provider_name"], r["invoice_number"], r["invoice_date"], r["amount"])
            for r in new_rows
        ),
        key=_row_sort_key,
    )
    if old_rows_signature == new_rows_signature:
        return [], None

    reason = (reason or "").strip()
    if not reason:
        return None, "A reason is required to change the Table of Claims."

    old_total = sum((c.amount for c in claim.optical_dental_charges), Decimal("0"))
    old_amount_claimed = claim.amount_claimed

    for old_charge in list(claim.optical_dental_charges):
        db.session.delete(old_charge)
    db.session.flush()
    for row in new_rows:
        db.session.add(ClaimOpticalDentalCharge(claim_id=claim.id, **row))
    # Same reasoning as _apply_hospital_charge_corrections: new rows are
    # attached via a raw claim_id FK, so the cached collection needs
    # expiring or a later read in this same request could show stale rows.
    db.session.flush()
    db.session.expire(claim, ["optical_dental_charges"])

    claim.amount_claimed = total

    db.session.add(ClaimCorrection(
        claim_id=claim.id, field_changed="optical_dental_table_of_claims",
        old_value=f"{len(old_rows_signature)} row(s), Total {old_total}",
        new_value=f"{len(new_rows)} row(s), Total {total}",
        reason=reason, corrected_by_id=corrected_by_id,
    ))
    if old_amount_claimed != total:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="amount_claimed",
            old_value=str(old_amount_claimed), new_value=str(total),
            reason=reason, corrected_by_id=corrected_by_id,
        ))
    claim.audit_correction_reason = reason
    return [("optical_dental_table_of_claims", old_total, total)], None


def _apply_medical_charge_corrections(claim, corrected_by_id, reason, allow_removal=False):
    """Corrects the Invoice No./Date, Brand, Amount, Discount, and Quantity
    Claimed on each of claim's EXISTING ClaimPrescriptionCharge rows,
    matched by charge id, from Admin Edit/Checker/Audit/Resubmit's Doctor's
    Prescription table -- and, when allow_removal is True and the reviewer
    used a row's "x" button before submitting, deletes that charge outright
    (it simply won't be among the submitted rx_charge_id values). Gated to
    Admin Edit/Checker/Audit specifically (not Resubmit -- see their
    respective call sites): those three are independent reviewers striking
    something they've judged invalid, not the Preparer editing their own
    claim, and Resubmit's template has no "x" button to begin with, so
    allow_removal=False there is just defense in depth against a tampered
    submission rather than something a normal user would ever hit.

    Never ADDS a charge row -- only correcting or, where allowed, striking
    an existing one -- and never touches the underlying PrescriptionItem's
    own particulars/dosage/period/maintenance
    flag -- those are shared across every claim that has ever charged (or
    will ever charge) this same item, so correcting them here would
    silently ripple into other claims' figures. Quantity Claimed itself
    lives on the charge, not the item, so it's safe to correct (or remove)
    per-claim here -- Max/Availed/Available (all PrescriptionItem
    properties computed live from every active charge's quantity_claimed)
    simply reflect the new figure the next time they're read, freeing up
    whatever a struck charge had drawn on the item's Max Limit for a future
    claim. A dosage/period correction still goes through
    claims.update_prescription_dosage instead (Employee Ledger's
    Prescription Registry), which is built specifically to handle that
    shared-item correction safely with its own audit trail.

    A claim must keep at least one prescription charge -- striking the last
    one is refused; cancel the whole claim instead if every item on it
    turned out invalid.

    Recomputes claim.amount_claimed as the sum of the surviving charges'
    gross_benefit -- same reasoning as the Hospital equivalent: Admin Edit's
    top-level Amount Claimed field is a hidden input for Medical claims
    specifically so this is always what actually decides the claim's
    amount. Quantity Claimed doesn't factor into that peso figure at all --
    it only gates how much of the item's Max Limit this claim may draw on.

    Returns (changes, error_message) -- on error, nothing is mutated."""
    charge_ids = request.form.getlist("rx_charge_id")
    invoice_numbers = request.form.getlist("rx_charge_invoice_number")
    invoice_dates = request.form.getlist("rx_charge_invoice_date")
    brands = request.form.getlist("rx_charge_brand")
    amounts = request.form.getlist("rx_charge_amount")
    discounts = request.form.getlist("rx_charge_discount")
    quantities = request.form.getlist("rx_charge_quantity_claimed")

    charges_by_id = {c.id: c for c in claim.prescription_charges}
    seen_ids = set()
    updates = []
    any_change = False

    for charge_id_raw, inv_no, inv_date_raw, brand, amt_raw, disc_raw, qty_raw in zip(
        charge_ids, invoice_numbers, invoice_dates, brands, amounts, discounts, quantities
    ):
        charge_id_raw = (charge_id_raw or "").strip()
        if not charge_id_raw.isdigit() or int(charge_id_raw) not in charges_by_id:
            # Every row this form renders carries its own charge's id -- an
            # unmatched id means the submission doesn't match what's on
            # file, so fail loudly rather than silently dropping that row's
            # edits.
            return None, "Could not match one of the prescription charge rows to this claim -- reload the page and try again."
        seen_ids.add(int(charge_id_raw))
        charge = charges_by_id[int(charge_id_raw)]
        item = charge.prescription_item

        amt_raw = (amt_raw or "").replace(",", "").strip()
        try:
            amount = Decimal(amt_raw) if amt_raw else None
        except Exception:
            amount = None
        # Decimal("NaN")/Decimal("Infinity") construct without raising, but
        # any later comparison raises InvalidOperation uncaught -- normalize
        # to the same "invalid" path as a parse failure instead of a 500.
        if amount is not None and not amount.is_finite():
            amount = None
        if not amount or amount <= 0:
            return None, f"Enter a valid Amount for '{charge.prescription_item.particulars}'."

        disc_raw = (disc_raw or "").replace(",", "").strip()
        try:
            discount = Decimal(disc_raw) if disc_raw else Decimal("0")
        except Exception:
            discount = Decimal("0")
        if not discount.is_finite():
            discount = Decimal("0")
        if discount < 0:
            discount = Decimal("0")
        if discount > amount:
            return None, f"Discount for '{charge.prescription_item.particulars}' ({discount}) cannot exceed its Amount ({amount})."

        # Quantity Claimed only gates the shared item's Max Limit -- items
        # with no dosage tracking (max_quantity is None) never carry a
        # quantity at all, so whatever was submitted for that row (a
        # read-only echo of the prior, always-None value) is ignored.
        if item.max_quantity is None:
            quantity_claimed = None
        else:
            qty_raw = (qty_raw or "").replace(",", "").strip()
            try:
                quantity_claimed = Decimal(qty_raw) if qty_raw else None
            except Exception:
                quantity_claimed = None
            if quantity_claimed is not None and not quantity_claimed.is_finite():
                quantity_claimed = None
            # This charge's own current quantity is already counted inside
            # available_quantity's subtraction, so it has to be added back
            # to get the true ceiling for what THIS charge alone may hold.
            max_allowed = item.available_quantity + (charge.quantity_claimed or Decimal("0"))
            if not quantity_claimed or quantity_claimed <= 0 or quantity_claimed > max_allowed:
                return None, (
                    f"Enter a valid Quantity Claimed for '{item.particulars}' -- only {max_allowed} "
                    f"{item.max_quantity_unit}(s) can be charged to this claim."
                )

        inv_date = None
        if (inv_date_raw or "").strip():
            try:
                inv_date = datetime.strptime(inv_date_raw.strip(), "%Y-%m-%d").date()
            except ValueError:
                inv_date = None

        new_invoice_number = (inv_no or "").strip() or None
        new_brand = (brand or "").strip() or None
        new_gross = compute_gross_benefit(amount, discount, claim.employee.tax_rate)

        if (charge.invoice_number, charge.invoice_date, charge.brand, charge.amount, charge.discount, charge.quantity_claimed) != \
           (new_invoice_number, inv_date, new_brand, amount, discount, quantity_claimed):
            any_change = True

        updates.append((charge, new_invoice_number, inv_date, new_brand, amount, discount, new_gross, quantity_claimed))

    removed_charges = [c for cid, c in charges_by_id.items() if cid not in seen_ids]

    if removed_charges and not allow_removal:
        # Same mismatch error as an unrecognized id above -- from
        # Resubmit's own template, this can only happen via a tampered
        # submission, since it never renders a way to drop a row.
        return None, "Could not match one of the prescription charge rows to this claim -- reload the page and try again."

    if not updates and not removed_charges:
        return None, "No prescription charges found to correct."
    if not updates and removed_charges:
        return None, (
            "A Medical claim must keep at least one prescription item charged -- cancel the whole claim "
            "instead if every item on it turned out invalid."
        )
    if removed_charges:
        any_change = True
    if not any_change:
        return [], None

    reason = (reason or "").strip()
    if not reason:
        return None, "A reason is required to change the prescription charge details."

    old_amount_claimed = claim.amount_claimed
    for charge, new_invoice_number, inv_date, new_brand, amount, discount, new_gross, quantity_claimed in updates:
        charge.invoice_number = new_invoice_number
        charge.invoice_date = inv_date
        charge.brand = new_brand
        charge.amount = amount
        charge.discount = discount
        charge.gross_benefit = new_gross
        charge.quantity_claimed = quantity_claimed

    for charge in removed_charges:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="prescription_charge_removed",
            old_value=f"{charge.prescription_item.particulars} -- amount {charge.amount}, "
                      f"prescription {charge.prescription_item.prescription.control_number}",
            new_value="removed",
            reason=reason, corrected_by_id=corrected_by_id,
        ))
        db.session.delete(charge)

    # Grossed up from the SUM of every charge's (amount - discount) once --
    # see compute_total_gross_benefit -- not from summing each charge's own
    # already-rounded gross_benefit, which can drift up to a cent from the
    # registration-time preview's total (workspace.html's
    # recomputeNewItemsTotals does the same sum-then-gross-once math).
    new_amount_claimed = compute_total_gross_benefit(
        ((amount, discount) for _, _, _, _, amount, discount, _, _ in updates), claim.employee.tax_rate
    )
    claim.amount_claimed = new_amount_claimed

    db.session.add(ClaimCorrection(
        claim_id=claim.id, field_changed="prescription_charges",
        old_value=str(old_amount_claimed), new_value=str(new_amount_claimed),
        reason=reason, corrected_by_id=corrected_by_id,
    ))
    claim.audit_correction_reason = reason
    return [("prescription_charges", old_amount_claimed, new_amount_claimed)], None


def _sync_cash_advance_draws(claim, corrected_by_id, reason):
    """Keeps a Hospital claim's EXISTING cash advance charge(s) equal to its
    Table of Claims total (claim.invoice_amount) -- the same invariant
    new() sets up at filing (the draws always add up to the claim total).
    Without this, correcting the Table of Claims afterwards (Checker, Audit,
    Resubmit or Admin Edit) left the CV still showing the old amount.

    A difference goes on the LAST charge (the one that absorbed the rest at
    filing); a reduction comes off the last charge(s) first, deleting any
    that reach zero. Refused if a CV involved is already liquidated -- that
    has to be unlocked first. Returns (changes, error); on error nothing is
    mutated."""
    charges = sorted(claim.cash_advance_charges, key=lambda ch: ch.id)
    if not charges or claim.invoice_amount is None:
        return [], None
    target = Decimal(str(claim.invoice_amount)).quantize(Decimal("0.01"))
    current = sum((Decimal(str(ch.amount)) for ch in charges), Decimal("0")).quantize(Decimal("0.01"))
    if target == current:
        return [], None
    locked = [ch.cash_advance for ch in charges if ch.cash_advance.status == CashAdvanceStatus.LIQUIDATED.value]
    if locked:
        return None, (
            f"The claim total changed to {target:,.2f}, but CV {locked[0].control_number} is already liquidated, so "
            "its charge can't be updated. Ask an Admin or Tax Compliance Officer to Unlock Liquidation first."
        )
    reason = (reason or "").strip() or "Charge updated to match the corrected claim total."
    diff = target - current
    changes = []
    if diff > 0:
        last = charges[-1]
        old = Decimal(str(last.amount))
        last.amount = old + diff
        changes.append((last, old, last.amount))
    else:
        to_remove = -diff
        for ch in reversed(charges):
            if to_remove <= 0:
                break
            old = Decimal(str(ch.amount))
            cut = min(old, to_remove)
            ch.amount = old - cut
            to_remove -= cut
            changes.append((ch, old, ch.amount))
    recorded = []
    for ch, old, new in changes:
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="cash_advance_charge",
            old_value=f"CV {ch.cash_advance.control_number}: {old:,.2f}",
            new_value=f"CV {ch.cash_advance.control_number}: {new:,.2f}",
            reason=reason, corrected_by_id=corrected_by_id,
        ))
        recorded.append(("cash_advance_charge", str(old), str(new)))
        if new <= 0:
            db.session.delete(ch)
    db.session.flush()
    db.session.expire(claim, ["cash_advance_charges"])
    return recorded, None


def _apply_hospital_cash_advance_draw(claim, corrected_by_id, reason):
    """Lets Admin retroactively charge a Hospital claim to one or more open
    Cash Advances via Admin Edit -- ONLY when the claim isn't already
    charged to any (claim.cash_advance_charges is empty). A claim already
    drawing from a CV has that draw tied to the CV's own remaining balance
    and the claim's already-confirmed Amount Actually Reimbursed; changing
    an EXISTING draw isn't what this does -- it's a one-time "attach a CV
    this claim should have been charged to at filing, but wasn't" action.
    Same oldest-first (in the order submitted, which the template renders
    oldest-advance-first), proportional-draw logic as new()'s own Hospital
    cash-advance handling.

    Returns (changes, error_message); on error nothing is mutated. Returns
    ([], None) if the claim is already charged to a CV, or if no
    cash_advance_ids were submitted -- both are "nothing to do," not
    errors."""
    if claim.cash_advance_charges:
        return [], None

    raw_cash_advance_ids = request.form.getlist("admin_cash_advance_ids")
    if not raw_cash_advance_ids:
        return [], None

    selected_advances = []
    seen_advance_ids = set()
    for raw_id in raw_cash_advance_ids:
        raw_id = (raw_id or "").strip()
        advance = db.session.get(CashAdvance, int(raw_id)) if raw_id.isdigit() else None
        if not advance:
            return None, "Select valid cash advance(s), or leave it blank."
        if not advance.is_open_for_charging:
            return None, (
                f"CV {advance.control_number} is {advance.status.replace('_', ' ')} and can no longer "
                "be charged -- deselect it, or ask Audit to revert its liquidation first."
            )
        if advance.id in seen_advance_ids:
            continue
        seen_advance_ids.add(advance.id)
        selected_advances.append(advance)

    if not selected_advances:
        return [], None

    claim_total = claim.invoice_amount if claim.invoice_amount is not None else Decimal("0")

    reason = (reason or "").strip()
    if not reason:
        return None, "A reason is required to charge this claim to a cash advance."

    # A claim is allowed to exceed the selected CV(s)' combined remaining
    # balance -- see the identical reasoning in new()'s own Hospital branch.
    # Every selected CV except the last still only draws up to its own
    # remaining balance; the last absorbs whatever's left, even past its
    # own remaining balance.
    remaining_needed = claim_total
    draws = []
    for i, advance in enumerate(selected_advances):
        if remaining_needed <= 0:
            break
        is_last = i == len(selected_advances) - 1
        draw = remaining_needed if is_last else min(remaining_needed, max(advance.remaining_balance, Decimal("0")))
        if draw > 0:
            draws.append((advance, draw))
            remaining_needed -= draw

    for advance, draw_amount in draws:
        db.session.add(ClaimCashAdvanceCharge(claim_id=claim.id, cash_advance_id=advance.id, amount=draw_amount))
    # Same raw-FK-add staleness as the Table of Claims helper above -- expire
    # so a later same-request read of claim.cash_advance_charges (e.g. this
    # function being reached again, or a template re-render) doesn't see a
    # stale empty collection.
    db.session.flush()
    db.session.expire(claim, ["cash_advance_charges"])

    cv_summary = ", ".join(f"CV {a.control_number} ({d:,.2f})" for a, d in draws)
    db.session.add(ClaimCorrection(
        claim_id=claim.id, field_changed="cash_advance_charges",
        old_value="none", new_value=cv_summary,
        reason=reason, corrected_by_id=corrected_by_id,
    ))
    claim.audit_correction_reason = reason
    return [("cash_advance_charges", "none", cv_summary)], None


EXCESS_EDITABLE_TYPES = (BenefitType.MEDICAL.value, BenefitType.OPTICAL.value, BenefitType.DENTAL.value)


def _excess_edit_context(claim):
    """What Admin Edit needs to offer the Amount Reimbursed choice (allowed
    amount / in full / another amount) on an existing Medical, Optical or
    Dental claim -- only while Settings -> Claims Beyond Ceiling is on for
    the claim's benefit year."""
    on = claim.benefit_type in EXCESS_EDITABLE_TYPES and excess_allowed(claim.effective_ceiling_year)
    decision = excess_decision_for(claim.id)
    return {
        "excess_edit_on": on,
        "excess_custom_supported": excess_custom_amount_supported() if on else False,
        "excess_current": decision.decision if decision else ClaimExcessDecision.ALLOWED,
        "excess_current_amount": getattr(decision, "custom_amount", None) if decision else None,
        "excess_full_amount": _claim_full_amount(claim),
    }


def _claim_full_amount(claim):
    """The whole claim in the same terms the Amount Reimbursed choice uses:
    the net claim for Medical (amount_claimed is grossed up at entry), the
    tax-inclusive amount claimed for Optical/Dental."""
    amount = Decimal(str(claim.amount_claimed or 0))
    if claim.benefit_type == BenefitType.MEDICAL.value:
        rate = Decimal(str(claim.employee.tax_rate or 0))
        return (amount / (Decimal("1") + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return amount


@claims_bp.route("/<int:claim_id>/admin-edit", methods=["GET", "POST"])
@login_required
@roles_required(
    Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.ADMIN_EDIT_CLAIMS.value],
)
def admin_edit(claim_id):
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)

    if claim.status in HARD_LOCKED_STATUSES:
        flash("This claim has already been through payroll/paid and its figures are locked -- it can no longer be edited.", "danger")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    # Only offered for a Hospital claim not already charged to a CV -- see
    # _apply_hospital_cash_advance_draw for why an already-charged claim
    # doesn't get this option at all.
    open_cash_advances = []
    if claim.benefit_type == BenefitType.HOSPITAL.value and not claim.cash_advance_charges:
        open_cash_advances = sorted(
            (a for a in CashAdvance.query.all() if a.is_open_for_charging and a.remaining_balance > 0),
            key=lambda a: a.date_advanced,
        )

    form = AdminEditForm(obj=claim)
    if request.method == "GET" and claim.benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value):
        # optical_description_items/dental_description_items don't map to a
        # real Claim column by name (unlike every other field on this form),
        # so AdminEditForm(obj=claim) above can't auto-populate them --
        # pre-check whichever list matches this claim's actual benefit type
        # from the comma-separated description_items column instead.
        if claim.benefit_type == BenefitType.DENTAL.value:
            form.dental_description_items.data = claim.description_items_list
        else:
            form.optical_description_items.data = claim.description_items_list

    if form.validate_on_submit():
        year_error = _validate_claim_year(form.benefit_type.data, form.claim_year.data)
        if year_error:
            flash(year_error, "danger")
            return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))

        old_effective_year = claim.effective_ceiling_year
        original_benefit_type = claim.benefit_type
        changes = _apply_corrections(claim, form, current_user.id, include_original_fields=True)
        if changes is None:
            flash("A reason is required when you change any claim information.", "danger")
            return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))

        # Table of Claims / prescription charges are variable-length row
        # data, not fixed WTForms fields, so they're parsed and corrected
        # here rather than inside _apply_corrections -- same original-type
        # gating as that function's own Optical/Dental/Hospital field
        # blocks (the template only renders/submits rows for whatever type
        # the claim WAS when the page loaded).
        if original_benefit_type == BenefitType.HOSPITAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_hospital_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))
            changes = changes + row_changes

            # Reads claim.invoice_amount, so it runs AFTER the Table of
            # Claims correction above -- if Admin also edited the total in
            # this same submission, the cash advance draw is checked/sized
            # against the corrected total, not the stale pre-edit one.
            ca_changes, ca_error = _apply_hospital_cash_advance_draw(claim, current_user.id, form.correction_reason.data)
            if ca_error:
                flash(ca_error, "danger")
                return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))
            changes = changes + ca_changes
            sync_changes, sync_error = _sync_cash_advance_draws(claim, current_user.id, form.correction_reason.data)
            if sync_error:
                db.session.rollback()
                flash(sync_error, "danger")
                return redirect(url_for("claims.admin_edit", claim_id=claim.id))
            changes = changes + sync_changes
        elif original_benefit_type == BenefitType.MEDICAL.value and claim.benefit_type == original_benefit_type:
            row_changes, error = _apply_medical_charge_corrections(claim, current_user.id, form.correction_reason.data, allow_removal=True)
            if error:
                flash(error, "danger")
                return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))
            changes = changes + row_changes
        elif (
            original_benefit_type in (BenefitType.OPTICAL.value, BenefitType.DENTAL.value)
            and claim.benefit_type == original_benefit_type and claim.optical_dental_charges
        ):
            row_changes, error = _apply_optical_dental_charge_corrections(claim, current_user.id, form.correction_reason.data)
            if error:
                flash(error, "danger")
                return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))
            changes = changes + row_changes

        # Amount Reimbursed (Settings -> Claims Beyond Ceiling on for this
        # year): allowed amount / in full / another amount. Recorded before
        # the recalculation below so the new figures follow it.
        excess_ctx = _excess_edit_context(claim)
        choice = (request.form.get("excess_choice") or "").strip()
        if excess_ctx["excess_edit_on"] and choice in (
            ClaimExcessDecision.ALLOWED, ClaimExcessDecision.FULL, ClaimExcessDecision.CUSTOM,
        ):
            custom = None
            if choice == ClaimExcessDecision.CUSTOM:
                if not excess_ctx["excess_custom_supported"]:
                    flash("Click Sync Database Schema (User Approvals page) once before entering another amount.", "danger")
                    return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **excess_ctx)
                try:
                    custom = Decimal((request.form.get("excess_custom_amount") or "").replace(",", "").strip())
                except InvalidOperation:
                    custom = None
                full_amount = excess_ctx["excess_full_amount"]
                if custom is None or not custom.is_finite() or custom < 0 or custom > full_amount:
                    flash(f"Enter an amount reimbursed from 0.00 up to {full_amount:,.2f} (the amount claimed).", "danger")
                    return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **excess_ctx)
                custom = custom.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            current_amount = excess_ctx["excess_current_amount"]
            changed = choice != excess_ctx["excess_current"] or (
                choice == ClaimExcessDecision.CUSTOM and (current_amount is None or Decimal(str(current_amount)) != custom)
            )
            if changed:
                reason_text = (form.correction_reason.data or "").strip()
                if not reason_text:
                    flash("A reason is required when you change the amount reimbursed.", "danger")
                    return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **excess_ctx)
                labels = {ClaimExcessDecision.ALLOWED: "allowed amount only", ClaimExcessDecision.FULL: "reimbursed in full"}
                old_label = labels.get(excess_ctx["excess_current"]) or f"other amount {Decimal(str(current_amount or 0)):,.2f}"
                new_label = labels.get(choice) or f"other amount {custom:,.2f}"
                db.session.add(ClaimCorrection(
                    claim_id=claim.id, field_changed="amount_reimbursed",
                    old_value=old_label, new_value=new_label, reason=reason_text, corrected_by_id=current_user.id,
                ))
                record_excess_decision(claim, choice, current_user.id, custom_amount=custom)
                db.session.flush()
                changes = changes + [("amount_reimbursed", old_label, new_label)]

        if BenefitType(claim.benefit_type) not in (BenefitType.MEDICAL_ALLOWANCE, BenefitType.HMO_PREMIUM):
            claim.has_requisition_voucher = form.has_requisition_voucher.data
            claim.has_supporting_invoice = form.has_supporting_invoice.data
            claim.has_other_documents = form.has_other_documents.data
            claim.other_documents_description = (form.other_documents_description.data or "").strip() or None
        _save_uploaded_documents(claim, form.new_documents.data)

        claim.admin_reviewed_by_id = current_user.id
        claim.admin_reviewed_at = datetime.utcnow()
        affected_years = {old_effective_year, claim.effective_ceiling_year}
        if changes and claim.status == ClaimStatus.SUBMITTED.value:
            _bank_and_reenter_stage(claim, ClaimStatus.SUBMITTED.value, ClaimStatus.AUDITED.value)
            claim.status = ClaimStatus.AUDITED.value
            claim.audited_by_id = current_user.id
            claim.audited_at = datetime.utcnow()
            # Admin Edit only ever edits THIS claim's own fields -- but
            # promoting it straight to AUDITED must still carry its Optical
            # & Dental sibling along (same as every other status-changing
            # route), or the pair desyncs: the sibling's own data isn't
            # being corrected here, so its already-frozen tax_snapshot is
            # left untouched, only its status/audited_by/audited_at move
            # in lockstep.
            sibling = _optical_dental_sibling(claim)
            if sibling and sibling.status == ClaimStatus.SUBMITTED.value:
                _bank_and_reenter_stage(sibling, ClaimStatus.SUBMITTED.value, ClaimStatus.AUDITED.value)
                sibling.status = ClaimStatus.AUDITED.value
                sibling.audited_by_id = current_user.id
                sibling.audited_at = datetime.utcnow()
                affected_years.add(sibling.effective_ceiling_year)

        missing_years = _recalc_effective_years(
            claim.employee, affected_years, force_claim_ids={claim.id}
        )
        for year in missing_years:
            flash(f"Warning: no Settings configured for {year}; tax not recalculated for that year.", "warning")

        reclose_messages = reclose_unlocked([claim, _optical_dental_sibling(claim)], current_user.id)
        db.session.commit()
        flash("Claim updated by Admin.", "success")
        for m in reclose_messages:
            flash(m, "info")
        return redirect(url_for("claims.detail", claim_id=claim.id))

    return render_template("claims/admin_edit.html", form=form, claim=claim, open_cash_advances=open_cash_advances, **_excess_edit_context(claim))


@claims_bp.route("/payroll/generate", methods=["POST"])
@login_required
@roles_required(
    Role.PAYROLL.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.GENERATE_PAYROLL.value],
)
def generate_payroll():
    claim_ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    if not claim_ids:
        flash("Select at least one audited claim.", "warning")
        return redirect(url_for("claims.index", tab="payroll"))

    # Hospital claims never reach a payroll batch -- see the payroll_claims
    # query in _build_workspace_context for why; this defends the route
    # itself against a crafted request bypassing that queue's own filtering.
    claims = Claim.query.filter(
        Claim.id.in_(claim_ids), Claim.status == ClaimStatus.AUDITED.value, Claim.payroll_batch_id.is_(None),
        Claim.benefit_type != BenefitType.HOSPITAL.value,
    ).all()
    if not claims:
        flash("No eligible claims selected.", "warning")
        return redirect(url_for("claims.index", tab="payroll"))

    period_label = (request.form.get("period_label") or date.today().strftime("%B %Y")).strip()
    # payroll_due, not net_reimbursable -- a Hospital claim already paid out
    # via a cash advance only has its shortfall (if any) still due through
    # Payroll; paying the full net_reimbursable again would double-pay it.
    total = sum((Decimal(str(c.payroll_due if c.payroll_due is not None else 0)) for c in claims), Decimal("0"))

    batch = PayrollBatch(period_label=period_label, generated_by_id=current_user.id, total_amount=total)
    db.session.add(batch)
    db.session.flush()

    for c in claims:
        c.payroll_batch_id = batch.id
        c.status = ClaimStatus.PAYROLL_GENERATED.value

    db.session.commit()
    flash(f"Payroll batch #{batch.id} generated with {len(claims)} claim(s), total {total}.", "success")
    return redirect(url_for("claims.payroll_detail", batch_id=batch.id))


@claims_bp.route("/payroll/<int:batch_id>")
@login_required
@roles_required(
    Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.GENERATE_PAYROLL.value],
)
def payroll_detail(batch_id):
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    entries = _group_claims_for_display(batch.claims)
    entry_groups = _group_entries_by_department(entries)
    unlocks = unlocks_for_batch(batch.id)
    return render_template(
        "claims/payroll_detail.html", batch=batch, entries=entries, entry_groups=entry_groups,
        unlock_ready=payroll_unlock_ready(),
        open_unlocks={u.claim_id: u for u in unlocks if u.is_open},
        removed_unlocks=[u for u in unlocks if u.resolution == "removed"],
        unlockable_ids={c.id for c in batch.claims if can_unlock_paid_claim(c, batch)},
    )


@claims_bp.route("/payroll/<int:batch_id>/unlock-claims", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def unlock_payroll_claims(batch_id):
    """Reopens selected Medical / Optical / Dental claims inside a paid
    (final) payroll batch for correction -- see app/payroll_unlock.py.
    Admin / Tax Compliance Officer only; a reason is required."""
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    if not payroll_unlock_ready():
        flash("Click Sync Database Schema (User Approvals page) once before unlocking paid claims.", "warning")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    if batch.status != "final":
        flash("Only claims in a payroll batch already marked Paid can be unlocked here.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to unlock paid claims.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    ids = _parse_claim_ids(request.form.getlist("claim_ids"))
    claims = [c for c in batch.claims if c.id in set(ids)]
    # An Optical & Dental pair filed together is unlocked together.
    for c in list(claims):
        sibling = _optical_dental_sibling(c)
        if sibling and sibling.payroll_batch_id == batch.id and sibling not in claims:
            claims.append(sibling)
    done = unlock_paid_claims(batch, claims, reason, current_user.id)
    if not done:
        flash("Nothing was unlocked -- select at least one paid Medical, Optical or Dental claim.", "warning")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    db.session.commit()
    flash(
        f"Unlocked claim(s) {', '.join('#' + str(c.id) for c in done)} for correction. They stay in this batch and "
        "are back at Audited: Revert and Return to Preparer to change them, or Admin Edit for a simple fix. Once Audit "
        "approves, they return to Paid here and any difference goes to the Adjustments tab.", "success",
    )
    return redirect(url_for("claims.payroll_detail", batch_id=batch.id))


@claims_bp.route("/payroll/<int:batch_id>/reclose/<int:claim_id>", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def reclose_payroll_claim(batch_id, claim_id):
    """Returns an unlocked claim that's Audited again straight to Paid in its
    batch -- for when it turned out nothing needed changing."""
    claim = db.session.get(Claim, claim_id)
    if not claim or claim.payroll_batch_id != batch_id:
        abort(404)
    messages = reclose_unlocked([claim], current_user.id)
    if not messages:
        flash("This claim isn't an unlocked claim at Audited, so it can't be returned to Paid yet.", "warning")
        return redirect(url_for("claims.payroll_detail", batch_id=batch_id))
    db.session.commit()
    for m in messages:
        flash(m, "success")
    return redirect(url_for("claims.payroll_detail", batch_id=batch_id))


@claims_bp.route("/payroll/<int:batch_id>/mark-paid", methods=["POST"])
@login_required
@roles_required(Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def mark_paid(batch_id):
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)

    # The Cashier must supply the actual Check Voucher this batch was
    # disbursed against before it can be finalized -- same requirement as
    # confirm_cash_advance_liquidation's JV entry.
    cv_number = (request.form.get("cv_number") or "").strip()
    cv_date_raw = (request.form.get("cv_date") or "").strip()
    disbursed_date_raw = (request.form.get("disbursed_date") or "").strip()
    if not cv_number or not cv_date_raw or not disbursed_date_raw:
        flash("A CV Number, CV Date, and Disbursed Date are required before this batch can be marked paid.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    try:
        cv_date = datetime.strptime(cv_date_raw, "%Y-%m-%d").date()
        disbursed_date = datetime.strptime(disbursed_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid CV Date or Disbursed Date.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))

    batch.cv_number = cv_number
    batch.cv_date = cv_date
    batch.disbursed_date = disbursed_date
    batch.status = "final"
    batch.paid_by_id = current_user.id
    batch.paid_at = datetime.utcnow()
    for c in batch.claims:
        c.status = ClaimStatus.PAID.value
        c.closed_at = datetime.utcnow()
    db.session.commit()
    flash("Payroll batch marked paid; claims closed.", "success")
    return redirect(url_for("claims.payroll_detail", batch_id=batch.id))


@claims_bp.route("/payroll/<int:batch_id>/cv-info", methods=["POST"])
@login_required
@roles_required(Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def update_payroll_batch_cv_info(batch_id):
    """Records (or corrects) the Check Voucher this batch was disbursed
    against -- independent of Mark Paid itself, which stays a single click
    with nothing required. A batch already marked paid without a CV on file
    yet isn't stuck, and a typo isn't permanent: this can be filled in or
    corrected any time afterward, no reversal to draft needed. Every save
    stamps who/when (cv_info_updated_by/at) so a correction is never
    silent -- the batch always shows who last touched this field and when,
    the same way the app already surfaces a correction trail elsewhere
    (e.g. Claim.check_correction_reason/audit_correction_reason). Only
    meaningful once the batch has actually been paid -- a still-draft batch
    has no disbursement to record yet."""
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    if batch.status != "final":
        flash("This batch hasn't been marked paid -- there's no disbursement to record.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))

    cv_number = (request.form.get("cv_number") or "").strip()
    cv_date_raw = (request.form.get("cv_date") or "").strip()
    disbursed_date_raw = (request.form.get("disbursed_date") or "").strip()
    cv_date = None
    if cv_date_raw:
        try:
            cv_date = datetime.strptime(cv_date_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Enter a valid CV Date.", "danger")
            return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    disbursed_date = None
    if disbursed_date_raw:
        try:
            disbursed_date = datetime.strptime(disbursed_date_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Enter a valid Disbursed Date.", "danger")
            return redirect(url_for("claims.payroll_detail", batch_id=batch.id))

    batch.cv_number = cv_number or None
    batch.cv_date = cv_date
    batch.disbursed_date = disbursed_date
    batch.cv_info_updated_by_id = current_user.id
    batch.cv_info_updated_at = datetime.utcnow()
    db.session.commit()
    flash("CV info saved.", "success")
    return redirect(url_for("claims.payroll_detail", batch_id=batch.id))


@claims_bp.route("/payroll/<int:batch_id>/period", methods=["POST"])
@login_required
@roles_required(
    Role.PAYROLL.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value,
    capabilities=[Capability.GENERATE_PAYROLL.value],
)
def update_payroll_batch_period(batch_id):
    """Renames a batch's period label -- purely a display/grouping label
    (see PayrollBatch.period_label), nothing is computed from it, so a typo
    (e.g. "medical" instead of a real period like "September 2026") can be
    fixed any time regardless of status, without needing to revert the
    whole batch just to relabel it."""
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    period_label = (request.form.get("period_label") or "").strip()
    if not period_label:
        flash("Period label cannot be blank.", "danger")
        return redirect(url_for("claims.payroll_detail", batch_id=batch.id))
    batch.period_label = period_label
    db.session.commit()
    flash("Period label updated.", "success")
    return redirect(url_for("claims.payroll_detail", batch_id=batch.id))


@claims_bp.route("/payroll/<int:batch_id>/print")
@login_required
@roles_required(Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def payroll_print(batch_id):
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)
    sections = _consolidate_payroll_by_benefit(batch.claims)
    grand_total = {
        key: sum((s["subtotal"][key] for s in sections), Decimal("0"))
        for key in ("benefit", "nontaxable", "taxable", "tax", "cash_advance", "net")
    }
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.PAYROLL)
    return render_template(
        "claims/payroll_print.html", batch=batch, sections=sections,
        grand_total=grand_total, signatories=signatories,
    )


@claims_bp.route("/payroll/<int:batch_id>/csv")
@login_required
@roles_required(Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def payroll_csv(batch_id):
    batch = db.session.get(PayrollBatch, batch_id)
    if not batch:
        abort(404)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Department", "Control No.", "Employee", "Benefit Type", "Gross Claimed", "Tax", "Net Reimbursable",
        "Less: Cash Advance", "Net Payable",
    ])
    def _dept(c):
        return (c.employee.department or "").strip() if c.employee else ""
    for c in sorted(batch.claims, key=lambda c: (_dept(c) == "", _dept(c).upper(), c.employee.full_name.upper() if c.employee else "")):
        snap = c.tax_snapshot or {}
        # Net Payable, not Net Reimbursable, is what's actually still owed
        # through this payroll batch -- see Claim.payroll_due.
        writer.writerow([
            _dept(c) or "No Department", c.form_number or "", c.employee.full_name, c.benefit_type_enum.name.title(),
            snap.get("gross_claimed", 0), snap.get("tax_amount", 0), snap.get("net_reimbursable", 0),
            float(c.cash_advance_drawn_total or 0), c.payroll_due if c.payroll_due is not None else 0,
        ])
    writer.writerow([])
    writer.writerow(["", "", "", "", "", "", "", "Total", float(batch.total_amount)])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=payroll_batch_{batch.id}.csv"},
    )


# ---------------------------------------------------------------------------
# Benefit/Tax Adjustments -- Admin (tax compliance officer) only. Since the
# tax engine freezes a claim's figures the moment they're first computed (see
# app/tax.py's freeze policy), a cancellation or correction elsewhere can
# leave a claim's on-file figures diverging from what they'd be if freely
# recomputed today. detect_all_adjustment_gaps() surfaces that divergence
# read-only, for ANY non-cancelled claim regardless of stage, so nothing
# gets missed -- but nothing below ever touches a Claim's own tax_snapshot,
# and an actual BenefitAdjustment can only be booked once a claim has
# actually been PAID (or CLOSED). Before that point, the claim can still be
# corrected directly and re-approved -- through Checker/Audit's own review
# (which can be reopened directly on an Audited claim to edit-and-approve),
# or by reverting it (Payroll can pull a Payroll-Generated claim back to
# Checked; Audit/Checker can send it further back to the Preparer via
# Disapprove/Return) -- so a fresh Check/Audit naturally re-freezes it with
# correct figures, with no separate Adjustment entry needed at all. Once
# actually paid, that redo is no longer possible (the money's already out),
# so a supplementary BenefitAdjustment -- paid out (or recovered from the
# employee) through its own Adjustment Payroll, mirroring the Claim ->
# PayrollBatch flow -- becomes the only way to true up the difference.
# ---------------------------------------------------------------------------

ADJUSTMENT_ELIGIBLE_STATUSES = {ClaimStatus.PAID.value, ClaimStatus.CLOSED.value}


@claims_bp.route("/adjustments/<int:claim_id>/create", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def create_adjustment(claim_id):
    claim = db.session.get(Claim, claim_id)
    if not claim:
        abort(404)
    if claim.status not in ADJUSTMENT_ELIGIBLE_STATUSES:
        if claim.status == ClaimStatus.PAYROLL_GENERATED.value:
            flash(
                f"Claim #{claim.id} is still Payroll Generated, not yet paid -- have Payroll revert it out of "
                "its batch, then have Audit correct and re-approve it (or return it to the Preparer) instead "
                "of booking a Benefit Adjustment. Adjustment entries are only for claims that have already "
                "been paid, once a straight correction is no longer possible.", "warning",
            )
        elif claim.status == ClaimStatus.AUDITED.value:
            flash(
                f"Claim #{claim.id} is still Audited, not yet paid -- reopen Audit/Correct to fix it directly "
                "and re-approve, or revert it and return it to the Preparer, instead of booking a Benefit "
                "Adjustment. Adjustment entries are only for claims that have already been paid, once a "
                "straight correction is no longer possible.", "warning",
            )
        else:
            flash(
                f"Claim #{claim.id} is still '{claim.status}', not yet audited -- correct it directly through "
                "the normal Checker/Audit review instead of booking a Benefit Adjustment.", "warning",
            )
        return redirect(url_for("claims.index", tab="adjustments"))

    config = _get_config(claim.effective_ceiling_year)
    if not config:
        flash(f"No Settings configured for {claim.effective_ceiling_year}; cannot compute an adjustment.", "danger")
        return redirect(url_for("claims.index", tab="adjustments"))

    # Recompute the gap fresh rather than trusting whatever the page last
    # rendered -- another Admin action (or this same one, moments ago) could
    # have changed the picture since that page load.
    gaps = detect_adjustment_gaps(claim.employee, claim.effective_ceiling_year, config)
    gap = next((g for g in gaps if g["claim"].id == claim.id), None)
    if not gap:
        flash(f"Claim #{claim.id} no longer shows a gap -- nothing to adjust.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    tax_only = bool(gap.get("tax_only"))
    # Cash and tax-only corrections are independent slots on the same claim --
    # a routine, zero-cash tax correction already on file must never block a
    # later, genuinely different cash gap on that same claim (and vice versa),
    # so the "already has an adjustment" check is scoped to the SAME kind.
    if BenefitAdjustment.query.filter(
        BenefitAdjustment.claim_id == claim.id,
        BenefitAdjustment.status != AdjustmentStatus.CANCELLED.value,
        BenefitAdjustment.is_tax_only == tax_only,
    ).first():
        kind = "tax correction" if tax_only else "adjustment entry"
        flash(f"Claim #{claim.id} already has a {kind} on file.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    reason = (request.form.get("reason") or "").strip() or (
        "Tax recomputed due to pool/ceiling reallocation; net pay unaffected. For BIR reconciliation."
        if tax_only else
        "De-minimis pool / ceiling allocation recomputed as of today differs from the frozen figure on file "
        "for this claim (see the employee's current claim history for what changed)."
    )
    adjustment = BenefitAdjustment(
        claim_id=claim.id, employee_id=claim.employee_id, claim_year=claim.effective_ceiling_year,
        frozen_net_reimbursable=gap["frozen"].get("net_reimbursable", 0),
        fresh_net_reimbursable=gap["fresh"]["net_reimbursable"],
        frozen_tax_amount=gap["frozen"].get("tax_amount", 0),
        fresh_tax_amount=gap["fresh"]["tax_amount"],
        adjustment_amount=0 if tax_only else gap["delta_net_reimbursable"],
        reason=reason, is_tax_only=tax_only,
        status=AdjustmentStatus.RECORDED.value if tax_only else AdjustmentStatus.PENDING.value,
        created_by_id=current_user.id,
    )
    db.session.add(adjustment)
    db.session.commit()
    if tax_only:
        flash(f"Tax correction recorded for Claim #{claim.id} (tax delta {gap['delta_tax_amount']:+.2f}) -- no payroll action needed.", "success")
    else:
        flash(f"Adjustment entry created for Claim #{claim.id} ({adjustment.adjustment_amount:+.2f}).", "success")
    return redirect(url_for("claims.index", tab="adjustments"))


@claims_bp.route("/adjustments/<int:adjustment_id>/cancel", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def cancel_adjustment(adjustment_id):
    adjustment = db.session.get(BenefitAdjustment, adjustment_id)
    if not adjustment:
        abort(404)
    if adjustment.status not in (AdjustmentStatus.PENDING.value, AdjustmentStatus.RECORDED.value):
        flash("Only a pending adjustment entry or recorded tax correction can be dismissed.", "danger")
        return redirect(url_for("claims.index", tab="adjustments"))
    reason = (request.form.get("reason") or "").strip()
    if not reason:
        flash("A reason is required to dismiss an adjustment entry.", "danger")
        return redirect(url_for("claims.index", tab="adjustments"))
    was_batched = adjustment.batch_id is not None
    adjustment.status = AdjustmentStatus.CANCELLED.value
    # A cash entry's status flips away from PENDING the moment it's batched
    # (see generate_adjustment_batch), which already blocks the guard above,
    # so this only ever fires for a tax-only entry -- it stays RECORDED even
    # after generate_tax_correction_batch groups it, since there's no payroll
    # lifecycle for it to advance through. Clearing batch_id here (rather
    # than leaving it dangling) is what actually makes "dismiss it" true:
    # the entry cleanly leaves the batch, so its detail page and Withholding
    # Tax Correction Summary print stop listing/summing it on their next
    # render, without needing a separate cancelled-status filter there.
    adjustment.batch_id = None
    adjustment.reason = f"{adjustment.reason}\n\nDismissed by {current_user.full_name}: {reason}"
    db.session.commit()
    if was_batched:
        flash(f"Adjustment entry #{adjustment.id} dismissed and removed from its batch.", "success")
    else:
        flash(f"Adjustment entry #{adjustment.id} dismissed.", "success")
    return redirect(url_for("claims.index", tab="adjustments"))


@claims_bp.route("/adjustments/batch-generate", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def generate_adjustment_batch():
    adjustment_ids = _parse_claim_ids(request.form.getlist("adjustment_ids"))
    if not adjustment_ids:
        flash("Select at least one pending adjustment entry.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    adjustments = BenefitAdjustment.query.filter(
        BenefitAdjustment.id.in_(adjustment_ids), BenefitAdjustment.status == AdjustmentStatus.PENDING.value
    ).all()
    if not adjustments:
        flash("No eligible (pending) adjustment entries were selected.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    period_label = (request.form.get("period_label") or date.today().strftime("%B %Y")).strip()

    # Reimbursable (additional pay) and Chargeable (a payroll deduction) are
    # opposite payroll actions -- never combined into one real payroll run,
    # same as a normal Payroll batch is never a mix of "pay" and "deduct"
    # claims. Split whatever was selected into up to two separate batches by
    # sign instead of one mixed batch.
    reimbursable = [a for a in adjustments if a.adjustment_amount > 0]
    chargeable = [a for a in adjustments if a.adjustment_amount < 0]

    created = []
    for group, label in ((reimbursable, "Reimbursable"), (chargeable, "Chargeable")):
        if not group:
            continue
        total = sum((Decimal(str(a.adjustment_amount or 0)) for a in group), Decimal("0"))
        batch = AdjustmentBatch(period_label=period_label, generated_by_id=current_user.id, total_amount=total)
        db.session.add(batch)
        db.session.flush()
        for a in group:
            a.batch_id = batch.id
            a.status = AdjustmentStatus.BATCHED.value
        created.append((batch, label, total, len(group)))

    db.session.commit()

    for batch, label, total, count in created:
        flash(f"{label} adjustment batch #{batch.id} generated with {count} entr{'y' if count == 1 else 'ies'}, total {total}.", "success")

    if len(created) == 1:
        return redirect(url_for("claims.adjustment_batch_detail", batch_id=created[0][0].id))
    return redirect(url_for("claims.index", tab="adjustments"))


@claims_bp.route("/adjustments/tax-correction-batch-generate", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def generate_tax_correction_batch():
    """Groups several recorded tax-only entries (no cash impact -- see
    create_adjustment's tax_only branch) into one AdjustmentBatch purely so
    many employees' withholding-tax corrections for the same period can be
    reviewed/printed together for BIR remittance reconciliation, rather than
    one at a time. Unlike generate_adjustment_batch, nothing here is ever
    "paid" -- the entries stay at RECORDED status, batch_id is only a
    grouping for the summary print (see adjustment_batch_print)."""
    adjustment_ids = _parse_claim_ids(request.form.getlist("adjustment_ids"))
    if not adjustment_ids:
        flash("Select at least one recorded tax correction.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    entries = BenefitAdjustment.query.filter(
        BenefitAdjustment.id.in_(adjustment_ids),
        BenefitAdjustment.status == AdjustmentStatus.RECORDED.value,
        BenefitAdjustment.batch_id.is_(None),
    ).all()
    if not entries:
        flash("No eligible (recorded, ungrouped) tax corrections were selected.", "warning")
        return redirect(url_for("claims.index", tab="adjustments"))

    period_label = (request.form.get("period_label") or date.today().strftime("%B %Y")).strip()
    batch = AdjustmentBatch(period_label=period_label, generated_by_id=current_user.id, total_amount=Decimal("0"))
    db.session.add(batch)
    db.session.flush()
    for a in entries:
        a.batch_id = batch.id
    db.session.commit()

    flash(
        f"Tax correction batch #{batch.id} generated with {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} "
        "-- no cash impact, nothing to pay; grouped for BIR remittance reconciliation only.", "success",
    )
    return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))


@claims_bp.route("/adjustments/batch/<int:batch_id>")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustment_batch_detail(batch_id):
    batch = db.session.get(AdjustmentBatch, batch_id)
    if not batch:
        abort(404)
    return render_template("claims/adjustment_detail.html", batch=batch, is_tax_only_batch=batch.is_tax_only)


@claims_bp.route("/adjustments/batch/<int:batch_id>/mark-paid", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def mark_adjustment_batch_paid(batch_id):
    batch = db.session.get(AdjustmentBatch, batch_id)
    if not batch:
        abort(404)
    # any(), not all() -- this must block on a single tax-only entry being
    # present, not require the whole batch to be tax-only, so a batch that
    # somehow ended up mixed still can't have its tax-only entries silently
    # force-marked PAID by the loop below.
    if any(a.is_tax_only for a in batch.adjustments):
        flash("This batch contains tax-only corrections -- nothing was actually paid, so there's nothing to mark paid.", "warning")
        return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))

    is_collected = batch.total_amount < 0
    # A Reimbursable batch pays the employee out via a Check Voucher; a
    # Chargeable batch recovers from the employee via a Journal Voucher
    # entry instead -- the Tax Compliance Officer must supply that actual
    # accounting reference before either can be finalized, same principle
    # as a tax-only correction requiring its own JV entry before it can
    # Close (see close_tax_only_adjustment).
    if is_collected:
        jv_number = (request.form.get("jv_number") or "").strip()
        jv_date_raw = (request.form.get("jv_date") or "").strip()
        if not jv_number or not jv_date_raw:
            flash("A JV Entry Number and Date are required before this batch can be marked collected.", "danger")
            return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))
        try:
            jv_date = datetime.strptime(jv_date_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid JV Entry Date.", "danger")
            return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))
        batch.jv_number = jv_number
        batch.jv_date = jv_date
    else:
        cv_number = (request.form.get("cv_number") or "").strip()
        disbursement_date_raw = (request.form.get("disbursement_date") or "").strip()
        if not cv_number or not disbursement_date_raw:
            flash("A CV Number and Disbursement Date are required before this batch can be marked paid.", "danger")
            return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))
        try:
            disbursement_date = datetime.strptime(disbursement_date_raw, "%Y-%m-%d").date()
        except ValueError:
            flash("Invalid Disbursement Date.", "danger")
            return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))
        batch.cv_number = cv_number
        batch.disbursement_date = disbursement_date

    batch.status = "final"
    batch.paid_by_id = current_user.id
    batch.paid_at = datetime.utcnow()
    for a in batch.adjustments:
        a.status = AdjustmentStatus.PAID.value
    db.session.commit()
    flash(f"Adjustment batch marked {'collected' if is_collected else 'paid'}.", "success")
    return redirect(url_for("claims.adjustment_batch_detail", batch_id=batch.id))


@claims_bp.route("/adjustments/<int:adjustment_id>/close", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def close_tax_only_adjustment(adjustment_id):
    """Finalizes a tax-only correction once its JV entry has actually been
    posted in the books -- the Tax Compliance Officer supplies the JV Entry
    Number and Date here; only then does it leave Recorded for the terminal
    Closed status. Distinct from Dismiss (cancel_adjustment), which is for
    an entry that turns out not to need recording at all -- Close is for one
    that's genuinely done, kept (not cancelled) with its reference on file."""
    adjustment = db.session.get(BenefitAdjustment, adjustment_id)
    if not adjustment:
        abort(404)
    next_url = request.form.get("next") or url_for("claims.index", tab="adjustments")
    if not adjustment.is_tax_only or adjustment.status != AdjustmentStatus.RECORDED.value:
        flash("Only a recorded tax-only correction can be closed.", "danger")
        return redirect(next_url)

    jv_number = (request.form.get("jv_number") or "").strip()
    jv_date_raw = (request.form.get("jv_date") or "").strip()
    if not jv_number or not jv_date_raw:
        flash("A JV Entry Number and Date are required to close this correction.", "danger")
        return redirect(next_url)
    try:
        jv_date = datetime.strptime(jv_date_raw, "%Y-%m-%d").date()
    except ValueError:
        flash("Invalid JV Entry Date.", "danger")
        return redirect(next_url)

    adjustment.jv_number = jv_number
    adjustment.jv_date = jv_date
    adjustment.status = AdjustmentStatus.CLOSED.value
    db.session.commit()
    flash(f"Tax correction #{adjustment.id} closed.", "success")
    return redirect(next_url)


@claims_bp.route("/adjustments/batch/<int:batch_id>/print")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustment_batch_print(batch_id):
    batch = db.session.get(AdjustmentBatch, batch_id)
    if not batch:
        abort(404)
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.ADJUSTMENT)
    if batch.is_tax_only:
        return render_template("claims/adjustment_tax_correction_print.html", batch=batch, signatories=signatories)
    # A cash batch is homogeneous by construction going forward (see
    # generate_adjustment_batch), but this stays defensive for any batch
    # generated before that split existed -- each section only renders if it
    # actually has entries.
    reimbursable = [a for a in batch.adjustments if a.adjustment_amount > 0]
    chargeable = [a for a in batch.adjustments if a.adjustment_amount < 0]
    return render_template(
        "claims/adjustment_print.html", batch=batch, signatories=signatories,
        reimbursable=reimbursable, chargeable=chargeable,
    )


@claims_bp.route("/adjustments/<int:adjustment_id>/print")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustment_entry_print(adjustment_id):
    """Single-entry supporting form for one BenefitAdjustment -- the frozen
    vs. recomputed figures and how it was settled (or, for a tax_only entry,
    recorded with no cash impact), meant to be attached to the entry as its
    own paper trail alongside (not instead of) the batch-level print for
    entries that do get paid through an Adjustment Payroll."""
    adjustment = db.session.get(BenefitAdjustment, adjustment_id)
    if not adjustment:
        abort(404)
    return render_template("claims/adjustment_entry_print.html", adjustment=adjustment)
