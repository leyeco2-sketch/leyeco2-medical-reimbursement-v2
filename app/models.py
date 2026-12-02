import enum
import json
from datetime import datetime, date
from decimal import Decimal

from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

from app.extensions import db


class Role(str, enum.Enum):
    PREPARER = "preparer"
    # Sits between Preparer and Audit in the workflow: verifies computation
    # accuracy, ceiling/limit compliance, and supporting documents on a
    # freshly-submitted claim before it reaches Audit for final approval.
    CHECKER = "checker"
    AUDIT = "audit"
    # Was ACCOUNTING = "accounting" -- renamed. schema_sync.ROLE_RENAMES
    # keeps a permanent, idempotent UPDATE that catches any row still
    # holding the old value (a stray late registration, etc.), the same way
    # ADDITIVE_COLUMNS entries are never removed once shipped.
    PAYROLL = "payroll"
    # Marks a payroll batch Paid (see claims.mark_paid) -- Payroll itself
    # only generates the batch now. Hospital claims never reach a batch at
    # all (see BOOKKEEPER below), so there's nothing to exclude here.
    CASHIER = "cashier"
    # Confirms a Cash Advance liquidation (see claims.confirm_cash_advance_liquidation),
    # which is also the point a Hospital claim charged to that CV is marked
    # Paid -- Hospital claims skip Payroll/Cashier entirely, settling here
    # instead once their CV is liquidated.
    BOOKKEEPER = "bookkeeper"
    ADMIN = "admin"
    # Full Admin-equivalent privileges (see schema_sync.USER_ROLE_ASSIGNMENTS
    # for the one-time assignment of this role to its first holder). Stored
    # value is deliberately short -- "tax_compliance_officer" (22 chars)
    # doesn't fit users.role's VARCHAR(20), and widening that column via
    # ALTER TABLE hung/timed out against production Postgres (see git
    # history). _ROLE_DISPLAY_LABELS below carries the full display name
    # instead of trying to fit it into the stored value.
    TAX_COMPLIANCE_OFFICER = "tax_compliance"

    @classmethod
    def choices(cls):
        return [(r.value, _ROLE_DISPLAY_LABELS.get(r.value, r.value.replace("_", " ").title())) for r in cls]


# Explicit display names for roles whose stored value doesn't already read
# naturally once title-cased (see Role.TAX_COMPLIANCE_OFFICER's comment for
# why the value itself is kept short). Used by Role.choices() and the
# role_label template filter -- any role not listed here falls back to
# auto-generating a label from its value.
_ROLE_DISPLAY_LABELS = {
    Role.TAX_COMPLIANCE_OFFICER.value: "Tax Compliance Officer",
}


def role_label(value):
    """Display name for a stored role value -- use this (or the `role_label`
    Jinja filter) anywhere a role is shown to a user, instead of rendering
    the raw stored string directly."""
    return _ROLE_DISPLAY_LABELS.get(value, (value or "").replace("_", " ").title())


class Capability(str, enum.Enum):
    """An extra ability the Tax Compliance Officer can grant a specific user
    on top of their normal role, via Edit User -- e.g. a Preparer who should
    also be able to generate payroll, without becoming a full Payroll user
    (and losing the ability to prepare claims). Checked ALONGSIDE, never
    instead of, the normal role check -- see roles_required's `capabilities`
    kwarg in app/utils.py: a route/template stays gated to its usual
    role(s), OR any user separately granted the matching capability.

    Deliberately a short, fixed list of the specific actions this has
    actually been asked for, not a generic role-replacement scheme --
    adding a new one just means: a new member here, one roles_required(...,
    capabilities=[...]) call at the guarded route, and the matching template
    visibility check."""
    GENERATE_PAYROLL = "generate_payroll"
    ADMIN_EDIT_CLAIMS = "admin_edit_claims"
    CONFIRM_LIQUIDATION = "confirm_liquidation"

    @classmethod
    def choices(cls):
        return [(c.value, _CAPABILITY_LABELS.get(c.value, c.value.replace("_", " ").title())) for c in cls]


_CAPABILITY_LABELS = {
    Capability.GENERATE_PAYROLL.value: "Generate Payroll",
    Capability.ADMIN_EDIT_CLAIMS.value: "Admin Edit Claims",
    Capability.CONFIRM_LIQUIDATION.value: "Confirm Cash Advance Liquidation",
}


class UserStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class BenefitType(str, enum.Enum):
    """Note: there is deliberately no 'Prior Year' entry here. A claim chargeable
    to a prior year is still an Optical / Dental / Medical / Hospital claim --
    "prior year" just means Claim.claim_year is earlier than the year the claim
    was actually filed (see Claim.is_prior_year_charge), not a benefit type of
    its own."""
    MEDICAL_ALLOWANCE = "medical_allowance"
    OPTICAL = "optical"
    DENTAL = "dental"
    MEDICAL = "medical"
    HOSPITAL = "hospital"
    HMO_PREMIUM = "hmo_premium"

    @classmethod
    def choices(cls):
        labels = {
            cls.MEDICAL_ALLOWANCE: "Medical Allowance",
            cls.OPTICAL: "Optical Benefit",
            cls.DENTAL: "Dental Benefit",
            cls.MEDICAL: "Medical Reimbursement",
            cls.HOSPITAL: "Hospital Reimbursement",
            cls.HMO_PREMIUM: "HMO Premium",
        }
        return [(bt.value, labels[bt]) for bt in cls]

    @property
    def allows_prior_year_charge(self):
        """Only these four can be filed late against a prior year's ceiling/pool,
        per the office's actual practice -- Medical Allowance and HMO Premium
        (recurring allowances, not one-off reimbursed purchases) cannot."""
        return self in (BenefitType.OPTICAL, BenefitType.DENTAL, BenefitType.MEDICAL, BenefitType.HOSPITAL)

    @property
    def display_mode(self):
        """'gross' shows gross/tax/net; 'net_only' shows just the net reimbursable amount."""
        if self in (BenefitType.OPTICAL, BenefitType.DENTAL):
            return "gross"
        return "net_only"


OPTICAL_DESCRIPTION_CHOICES = [
    ("eyeglasses", "Eyeglasses"),
    ("prescription_lenses", "Prescription Lenses"),
    ("frames", "Frames"),
]

DENTAL_DESCRIPTION_CHOICES = [
    ("consultation", "Dental Consultation"),
    ("cleaning", "Cleaning / Prophylaxis"),
    ("extraction", "Tooth Extraction"),
    ("filling", "Dental Filling"),
    ("root_canal", "Root Canal"),
]


class ClaimStatus(str, enum.Enum):
    SUBMITTED = "submitted"
    # Checker has verified computation accuracy, ceiling/limit compliance,
    # and supporting documents -- claim is now visible in the Audit Queue.
    CHECKED = "checked"
    AUDITED = "audited"
    PAYROLL_GENERATED = "payroll_generated"
    PAID = "paid"
    CLOSED = "closed"
    CANCELLED = "cancelled"  # Preparer/Admin "delete" of an unaudited claim -- a
    # soft delete so the audit trail (corrections, uploaded documents) survives;
    # excluded from all tax/ceiling computation and from dashboard/ledger totals.
    RETURNED = "returned"  # Checker/Audit disapproved it -- back with the Preparer
    # for revision (see Claim.return_reason/returned_from_status below), distinct
    # from revert_claim()'s same-role undo which drops a claim back into the
    # ordinary queue indistinguishable from a fresh submission.


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    surname = db.Column(db.String(100), nullable=False)
    first_name = db.Column(db.String(100), nullable=False)
    middle_name = db.Column(db.String(100), nullable=True)
    position = db.Column(db.String(100), nullable=False)
    department = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(20), nullable=False, default=UserStatus.PENDING.value)
    # Comma-separated Capability values -- extra abilities granted on top of
    # role, editable via Admin/TCO's Edit User. See Capability's own
    # docstring and roles_required's `capabilities` kwarg (app/utils.py).
    extra_capabilities = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    approved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)

    approved_by = db.relationship("User", remote_side=[id])

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def full_name(self):
        given = self.first_name if not self.middle_name else f"{self.first_name} {self.middle_name}"
        return f"{self.surname}, {given}"

    @property
    def is_active(self):
        return self.status == UserStatus.APPROVED.value

    def has_role(self, *roles):
        return self.role in roles

    @property
    def capabilities_list(self):
        return self.extra_capabilities.split(",") if self.extra_capabilities else []

    def has_capability(self, *capabilities):
        return any(c in self.capabilities_list for c in capabilities)

    def __repr__(self):
        return f"<User {self.username} ({self.role})>"


class Employee(db.Model):
    __tablename__ = "employees"

    id = db.Column(db.Integer, primary_key=True)
    surname = db.Column(db.String(100), nullable=False)
    first_name = db.Column(db.String(100), nullable=False)
    middle_initial = db.Column(db.String(10), nullable=True)
    position = db.Column(db.String(100), nullable=False)
    department = db.Column(db.String(100), nullable=False)
    tax_rate = db.Column(db.Numeric(5, 4), nullable=False, default=0)  # e.g. 0.2000 = 20%
    date_of_enrollment = db.Column(db.Date, nullable=False, default=date.today)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Retiring is the safe way to remove an employee from active use --
    # blocks them from being picked on any new claim while leaving every
    # historical claim/ledger figure untouched and reversible. Permanent
    # deletion (see employees.delete) is only offered when there's no
    # history to lose in the first place.
    retired_at = db.Column(db.DateTime, nullable=True)
    retired_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    # The one reserved, non-person Employee row a Hospital claim marked
    # Chargeable to Office posts under when there's no real employee to
    # charge it to (an irregular/non-employee patient -- a board member, a
    # dependent with no employee link, etc). See get_office_placeholder.
    # Never a real person, so it's excluded from active_query() (every
    # employee-picker) and from employees.index()'s roster, and reached
    # only through its own "Charge to Office" ledger link.
    is_non_employee_placeholder = db.Column(db.Boolean, nullable=False, default=False)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    retired_by = db.relationship("User", foreign_keys=[retired_by_id])
    claims = db.relationship("Claim", back_populates="employee", order_by="Claim.prepared_at")

    @property
    def full_name(self):
        if self.middle_initial:
            return f"{self.surname}, {self.first_name} {self.middle_initial.rstrip('.')}."
        return f"{self.surname}, {self.first_name}"

    @property
    def is_retired(self):
        return self.retired_at is not None

    @classmethod
    def active_query(cls):
        """Every employee-picker query (new claim, batch entry, duplicate
        detection, ...) needs to exclude retired employees the same way --
        route through this instead of repeating `Employee.retired_at.is_(None)`
        by hand, which is easy to forget on a new call site (it was missed
        once already on the recurring-benefit batch route). Also excludes
        the reserved Charge to Office placeholder (see
        is_non_employee_placeholder) -- it's never a real employee to pick
        for anything, including a normal (non-office) Hospital claim."""
        return cls.query.filter(cls.retired_at.is_(None), cls.is_non_employee_placeholder.is_(False))

    @classmethod
    def get_office_placeholder(cls, created_by_id=None):
        """Fetches the single reserved non-employee record a Chargeable to
        Office Hospital claim posts under instead of a real employee (see
        claims.new's Hospital branch) -- created on first use rather than
        seeded up front, so a fresh database never carries it until it's
        actually needed. Position/department/tax_rate are all placeholders
        themselves: this record is never charged anything tax- or
        ceiling-relevant (see app/tax.py's is_chargeable_to_office
        carve-out), so none of those fields do any real work."""
        placeholder = cls.query.filter_by(is_non_employee_placeholder=True).first()
        if placeholder:
            return placeholder
        placeholder = cls(
            surname="NON-EMPLOYEE", first_name="CHARGED TO OFFICE", middle_initial="",
            position="N/A", department="N/A", tax_rate=Decimal("0"),
            date_of_enrollment=date.today(), is_non_employee_placeholder=True,
            created_by_id=created_by_id,
        )
        db.session.add(placeholder)
        db.session.flush()
        return placeholder

    def __repr__(self):
        return f"<Employee {self.full_name}>"


class BenefitConfig(db.Model):
    __tablename__ = "benefit_configs"

    id = db.Column(db.Integer, primary_key=True)
    effective_year = db.Column(db.Integer, nullable=False, unique=True, index=True)

    optical_ceiling = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    dental_ceiling = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    # Shared by Medical, Hospital, and HMO Premium -- all three are charged
    # against this one tax-inclusive ceiling. Medical Allowance has no
    # reimbursement ceiling of its own in this model.
    shared_medical_hospital_hmo_ceiling = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    deminimis_pool_ceiling = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    created_by = db.relationship("User")

    def __repr__(self):
        return f"<BenefitConfig {self.effective_year}>"


class BenefitYearOption(db.Model):
    """Per-benefit-year switches kept OUT of benefit_configs on purpose: a
    brand-new table is created by Sync Database Schema without touching any
    existing table, and app/excess.py reads it defensively, so until the
    sync is clicked the app simply behaves as if every option is off.

    allow_excess_claims: when on for a year, a claim posted against that
    year's ceiling may go beyond it -- the Preparer is asked, per claim,
    whether to reimburse in full or only the allowed amount (see
    ClaimExcessDecision)."""
    __tablename__ = "benefit_year_options"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False, unique=True, index=True)
    allow_excess_claims = db.Column(db.Boolean, nullable=False, default=False)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)

    updated_by = db.relationship("User")


class ClaimExcessDecision(db.Model):
    """The Preparer's choice for a claim that went beyond its ceiling while
    the year's allow_excess_claims option was on: "full" (reimburse the
    whole claim, the excess taxed the same way as the allowed part) or
    "allowed" (reimburse only up to the ceiling -- the normal behavior).
    Only "full" changes anything in app/tax.py. Separate table for the same
    reason as BenefitYearOption."""
    __tablename__ = "claim_excess_decisions"

    FULL = "full"
    ALLOWED = "allowed"
    CUSTOM = "custom"  # reimburse custom_amount -- neither the full claim nor the ceiling cap

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False, unique=True, index=True)
    decision = db.Column(db.String(10), nullable=False)
    excess_amount_at_filing = db.Column(db.Numeric(12, 2), nullable=True)
    # CUSTOM only: the exact amount reimbursed, in the same terms as the
    # claim's "Amount claimed" on the pop-up -- the net claim for Medical/
    # Hospital (tax is added on top), the tax-inclusive claim for Optical/
    # Dental (tax is deducted from it).
    custom_amount = db.Column(db.Numeric(12, 2), nullable=True)
    decided_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    decided_at = db.Column(db.DateTime, default=datetime.utcnow)

    decided_by = db.relationship("User")


class ClaimPayrollUnlock(db.Model):
    """One reopening of an already-PAID claim inside a final payroll batch
    (see app/payroll_unlock.py) so it can be corrected. The claim keeps its
    payroll_batch_id the whole time -- the batch still records what its CV
    actually paid -- and goes back to Paid in the same batch once Audit
    approves the correction, at which point any difference from what was
    paid (paid_net / paid_tax, captured here at unlock) is booked as a
    BenefitAdjustment. Separate table so the rest of the app is unaffected
    until Sync Database Schema creates it."""
    __tablename__ = "claim_payroll_unlocks"

    RECLOSED = "reclosed"  # corrected and returned to Paid in its batch
    REMOVED = "removed"    # deleted while unlocked: taken out of the batch, paid amount to recover

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False, index=True)
    payroll_batch_id = db.Column(db.Integer, db.ForeignKey("payroll_batches.id"), nullable=False, index=True)
    employee_id_at_unlock = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False)
    claim_year_at_unlock = db.Column(db.Integer, nullable=False)
    paid_net = db.Column(db.Numeric(12, 2), nullable=False)
    paid_tax = db.Column(db.Numeric(12, 2), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    unlocked_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    unlocked_at = db.Column(db.DateTime, default=datetime.utcnow)
    resolution = db.Column(db.String(20), nullable=True)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    claim = db.relationship("Claim")
    employee_at_unlock = db.relationship("Employee")
    unlocked_by = db.relationship("User", foreign_keys=[unlocked_by_id])
    resolved_by = db.relationship("User", foreign_keys=[resolved_by_id])

    @property
    def is_open(self):
        return self.resolved_at is None


class FormSignatoryCategory(str, enum.Enum):
    """The kinds of printable form that carry their own 'Checked By' /
    'Noted By' (or contextually-relabeled equivalent) signature block --
    each kind is signed by different people in practice, so each gets its
    own registered set rather than sharing one system-wide pair."""
    BENEFIT_CLAIM = "benefit_claim"    # Optical & Dental, Medical, and Hospital Reimbursement Forms
    PAYROLL = "payroll"                # Payroll Batch form and the recurring-benefit (Medical Allowance/HMO) register
    ADJUSTMENT = "adjustment"          # Adjustment Payroll form
    CASH_ADVANCE = "cash_advance"      # Cash Advance Liquidation Form -- its own category, not Benefit Claim's,
                                        # since it's signed by whoever actually handles the advance, not a claim

    @property
    def label(self):
        return {
            "benefit_claim": "Benefit Claim Forms",
            "payroll": "Payroll Forms",
            "adjustment": "Adjustment Forms",
            "cash_advance": "Cash Advance Forms",
        }[self.value]


class FormSignatories(db.Model):
    """One row per FormSignatoryCategory, holding the registered names for
    that category's print forms' 'Prepared By', 'Checked By', 'Audited By',
    and 'Noted By' signature blocks.

    Prepared By / Audited By are normally auto-filled from the actual
    Preparer/Checker/Audit user who handled a given claim -- these
    registered names are only a FALLBACK, used on a consolidated form that
    aggregates several claims (e.g. the Medical Allowance/HMO Premium
    payroll register) when those claims were prepared or audited by more
    than one different person: the form still needs exactly one name to
    sign it, so it falls back to whichever person is registered here as the
    designated signer for that role, rather than printing an ambiguous list
    of names. Checked By / Noted By have no such per-claim actor at all
    (roles this system doesn't otherwise model), so they always show the
    registered name. Different kinds of form (a benefit claim, a payroll
    run, a tax adjustment) are signed off by different people in practice,
    so each category is set independently -- see get_or_create(category)."""
    __tablename__ = "form_signatories"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(20), nullable=False, unique=True)
    prepared_by_name = db.Column(db.String(150), nullable=True)
    prepared_by_position = db.Column(db.String(100), nullable=True)
    checked_by_name = db.Column(db.String(150), nullable=True)
    checked_by_position = db.Column(db.String(100), nullable=True)
    audited_by_name = db.Column(db.String(150), nullable=True)
    audited_by_position = db.Column(db.String(100), nullable=True)
    noted_by_name = db.Column(db.String(150), nullable=True)
    noted_by_position = db.Column(db.String(100), nullable=True)

    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    updated_by = db.relationship("User")

    @classmethod
    def get_or_create(cls, category):
        category = category.value if isinstance(category, FormSignatoryCategory) else category
        instance = cls.query.filter_by(category=category).first()
        if not instance:
            instance = cls(category=category)
            db.session.add(instance)
        return instance


class Prescription(db.Model):
    """One doctor's prescription (one visit / one paper), registered once on
    the Employee Ledger. Holds only the shared header info -- doctor, date
    issued, and the scanned document -- while dosage, period, and whether
    it's maintenance medicine are all PER LINE ITEM (see PrescriptionItem),
    since different medicines on the same prescription can have completely
    different regimens (e.g. a 30-day antibiotic alongside a 90-day
    maintenance medicine).

    One control number per prescription (not per item) -- it identifies the
    doctor's visit, and every item on it shares that number.
    """
    __tablename__ = "prescriptions"

    id = db.Column(db.Integer, primary_key=True)
    control_number = db.Column(db.String(20), nullable=True, index=True)  # assigned once, at creation
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False)
    doctor_name = db.Column(db.String(150), nullable=False)
    date_issued = db.Column(db.Date, nullable=False)

    document_filename = db.Column(db.String(255), nullable=True)
    document_filepath = db.Column(db.String(500), nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    employee = db.relationship("Employee")
    created_by = db.relationship("User")
    items = db.relationship(
        "PrescriptionItem", back_populates="prescription",
        cascade="all, delete-orphan", order_by="PrescriptionItem.id",
    )

    @property
    def has_active_charge(self):
        """True if any item on this prescription has a charge on a
        non-cancelled claim -- gates whether it can be permanently deleted
        (see claims.delete_prescription) and whether that action is even
        offered in the Employee Ledger."""
        return any(not c.claim.is_cancelled for item in self.items for c in item.charges)

    def __repr__(self):
        return f"<Prescription {self.id} employee={self.employee_id} issued={self.date_issued}>"


class PrescriptionItem(db.Model):
    """One medicine or lab test line on a Prescription. dosage_per_day is a
    single daily quantity (e.g. "2 tablets/day", already combining amount x
    frequency); prescribed_period_days is how many days it's for, as written
    on the prescription. Maintenance-medicine items are capped at 90 days
    regardless of what's written (effective_period_days) -- everything else
    uses the raw prescribed_period_days at face value.

    Max Limit = dosage_per_day x effective_period_days, normalized to a
    standard unit where relevant (e.g. teaspoon -> ml, see
    app/prescriptions.py:normalize_unit) -- purely arithmetic, no peso amount
    involved. A pure lab test with no dosage/period has no quantity limit at
    all (max_quantity stays None) -- it's reimbursed on invoice amount only.

    Availed = the sum of ClaimPrescriptionCharge.quantity_claimed across
    every charge on a non-cancelled claim; Available = Max - Availed, both
    computed live so they always match the claims actually on file.

    A dosage change (see PrescriptionCorrection) recomputes Max going
    forward only: whatever's already been availed is left untouched, and the
    new dosage applies to the days still remaining in the item's own period
    -- see app/prescriptions.py:recompute_max_after_dosage_change.
    """
    __tablename__ = "prescription_items"

    id = db.Column(db.Integer, primary_key=True)
    prescription_id = db.Column(db.Integer, db.ForeignKey("prescriptions.id"), nullable=False)
    particulars = db.Column(db.String(255), nullable=False)  # medicine / test name

    dosage_per_day = db.Column(db.Numeric(10, 2), nullable=True)  # e.g. 2 -- null for a pure lab test
    dosage_unit = db.Column(db.String(30), nullable=True)  # e.g. "tablet", "teaspoon", "ml", "capsule"
    prescribed_period_days = db.Column(db.Integer, nullable=True)  # as written on the prescription
    is_maintenance = db.Column(db.Boolean, default=False, nullable=False)

    max_quantity = db.Column(db.Numeric(12, 2), nullable=True)  # stored, in max_quantity_unit -- null = no limit tracked
    max_quantity_unit = db.Column(db.String(30), nullable=True)  # may differ from dosage_unit (unit conversion)
    # Maintenance items only: how many of the employee's shared 90-days/year
    # pool for THIS medicine (see app/prescriptions.py:maintenance_pool_days_used)
    # were actually granted to this specific item -- distinct from
    # prescribed_period_days (what the doctor wrote) once an earlier
    # prescription for the same medicine, same year, already consumed part
    # of the pool. Stored explicitly (rather than re-derived from
    # prescribed_period_days) so a later item's pool lookup sums exactly
    # what was granted, not what would be re-capped at a flat 90 again. None
    # for a non-maintenance item, or one that predates this pool (falls back
    # to min(prescribed_period_days, 90) in the pool lookup for those).
    maintenance_days_granted = db.Column(db.Integer, nullable=True)

    prescription = db.relationship("Prescription", back_populates="items")
    charges = db.relationship("ClaimPrescriptionCharge", back_populates="prescription_item")
    corrections = db.relationship(
        "PrescriptionCorrection", back_populates="prescription_item",
        cascade="all, delete-orphan", order_by="PrescriptionCorrection.corrected_at",
    )

    @property
    def effective_period_days(self):
        if not self.prescribed_period_days:
            return None
        return min(self.prescribed_period_days, 90) if self.is_maintenance else self.prescribed_period_days

    @property
    def period_end(self):
        if not self.prescription.date_issued or not self.effective_period_days:
            return None
        from datetime import timedelta
        return self.prescription.date_issued + timedelta(days=self.effective_period_days)

    @property
    def quantity_uncapped(self):
        """Informational: what the full prescribed_period_days would allow,
        before the 90-day maintenance cap -- for comparison against Max Limit."""
        if not self.dosage_per_day or not self.prescribed_period_days:
            return None
        return self.dosage_per_day * self.prescribed_period_days

    @property
    def availed_quantity(self):
        active = [c for c in self.charges if not c.claim.is_cancelled]
        return sum((c.quantity_claimed or 0) for c in active)

    @property
    def available_quantity(self):
        if self.max_quantity is None:
            return None
        return self.max_quantity - self.availed_quantity

    def __repr__(self):
        return f"<PrescriptionItem {self.id} {self.particulars}>"


class ClaimPrescriptionCharge(db.Model):
    """Links a Claim to one PrescriptionItem it's charging quantity and an
    invoice/purchase against. A claim can charge several items at once (e.g.
    the first claim on a new prescription covering everything bought from
    that one doctor's visit); later refill claims typically charge just one
    item.

    amount/discount are the raw invoice figures; gross_benefit is computed
    once at creation (net_amount grossed up by the employee's tax rate at
    that time, since amounts in this system are entered tax-inclusive) and
    stored so it never silently drifts if the employee's tax rate changes
    later. It's the per-line-item figure shown on the itemized "Table of
    Claims" -- the claim's own Claim.amount_claimed is grossed up from the
    SUM of every charge's (amount - discount) once (see
    app.prescriptions.compute_total_gross_benefit), not from summing these
    already-rounded per-charge gross_benefit values, which can drift up to
    a cent from that total."""
    __tablename__ = "claim_prescription_charges"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    prescription_item_id = db.Column(db.Integer, db.ForeignKey("prescription_items.id"), nullable=False)
    quantity_claimed = db.Column(db.Numeric(10, 2), nullable=True)  # null for a pure lab test (no dosage tracking)

    invoice_number = db.Column(db.String(100), nullable=True)
    invoice_date = db.Column(db.Date, nullable=True)
    brand = db.Column(db.String(100), nullable=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    discount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    gross_benefit = db.Column(db.Numeric(12, 2), nullable=False)  # stored -- see class docstring

    claim = db.relationship("Claim", back_populates="prescription_charges")
    prescription_item = db.relationship("PrescriptionItem", back_populates="charges")

    @property
    def net_amount(self):
        return self.amount - self.discount

    @property
    def tax(self):
        return self.gross_benefit - self.net_amount


class PrescriptionCorrection(db.Model):
    """Audit trail for dosage changes -- a Preparer can update an item's
    dosage, but only with a reason, and the old/new dosage and the resulting
    old/new Max Limit are both preserved here rather than overwritten
    silently."""
    __tablename__ = "prescription_corrections"

    id = db.Column(db.Integer, primary_key=True)
    prescription_item_id = db.Column(db.Integer, db.ForeignKey("prescription_items.id"), nullable=False)

    old_dosage_per_day = db.Column(db.Numeric(10, 2), nullable=False)
    old_dosage_unit = db.Column(db.String(30), nullable=False)
    new_dosage_per_day = db.Column(db.Numeric(10, 2), nullable=False)
    new_dosage_unit = db.Column(db.String(30), nullable=False)

    # Nullable: entries logged before the Medication Period became editable
    # here have neither -- correction_computation_breakdown falls back to
    # the item's own (unchanged-since) prescribed_period_days for both when
    # this is None, same as it already does for a missing effective_date.
    old_prescribed_period_days = db.Column(db.Integer, nullable=True)
    new_prescribed_period_days = db.Column(db.Integer, nullable=True)

    # Nullable for the same reason as old/new_prescribed_period_days above --
    # entries logged before Maintenance became correctable here have
    # neither. Correcting this re-evaluates the WHOLE period (elapsed and
    # remaining alike) under the new setting, same principle as correcting
    # the Medication Period itself (see recompute_max_after_dosage_change).
    old_is_maintenance = db.Column(db.Boolean, nullable=True)
    new_is_maintenance = db.Column(db.Boolean, nullable=True)

    old_max_quantity = db.Column(db.Numeric(12, 2), nullable=False)
    new_max_quantity = db.Column(db.Numeric(12, 2), nullable=False)

    # The date the new dosage actually takes effect -- the basis for
    # recompute_max_after_dosage_change's "days still remaining in the
    # period" calculation (see app/prescriptions.py). Distinct from
    # corrected_at (when this entry was logged/entered into the system),
    # which may not be the same day. Nullable because entries logged before
    # this field existed default to corrected_at's date at recompute time.
    effective_date = db.Column(db.Date, nullable=True)

    reason = db.Column(db.Text, nullable=False)
    corrected_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    corrected_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Soft-delete, matching how Claims are cancelled elsewhere in this system
    # rather than erased: any logged-in user can delete an entry, but only
    # with a reason, and the row stays in the table (marked deleted) instead
    # of disappearing from the audit trail.
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    deleted_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    delete_reason = db.Column(db.Text, nullable=True)

    prescription_item = db.relationship("PrescriptionItem", back_populates="corrections")
    corrected_by = db.relationship("User", foreign_keys=[corrected_by_id])
    deleted_by = db.relationship("User", foreign_keys=[deleted_by_id])


class Claim(db.Model):
    __tablename__ = "claims"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False)
    benefit_type = db.Column(db.String(30), nullable=False)
    # The benefit year: which year's ceiling/de-minimis pool this claim is checked
    # against. Defaults to the current year; a Preparer can set it to an earlier
    # year to file a claim late against that prior year (see is_prior_year_charge
    # below) -- it can never be set later than the current year.
    claim_year = db.Column(db.Integer, nullable=False, default=lambda: date.today().year)

    amount_claimed = db.Column(db.Numeric(12, 2), nullable=False)
    cash_advanced_amount = db.Column(db.Numeric(12, 2), nullable=True)  # hospitalization immediate payout
    form_number = db.Column(db.String(20), nullable=True, index=True)  # YYYYMM+group code+XXX, assigned at claim creation -- see app/form_numbering.py

    # Hospitalization claims only. The patient need not be the employee
    # themselves (an employee's benefit can cover a dependent's
    # hospitalization) -- the claim still charges the EMPLOYEE's own ceiling
    # and de-minimis pool, patient_name just records who was actually
    # treated. invoice_amount is the raw, as-invoiced amount (what the cash
    # advance below was/would be drawn down by); amount_claimed holds the
    # grossed-up, tax-inclusive figure actually fed into the de-minimis
    # waterfall (see compute_gross_benefit in app/prescriptions.py) -- same
    # relationship as a medical prescription item's Amount vs Gross Benefit.
    patient_name = db.Column(db.String(150), nullable=True)
    date_of_admission = db.Column(db.Date, nullable=True)
    date_of_discharge = db.Column(db.Date, nullable=True)
    invoice_amount = db.Column(db.Numeric(12, 2), nullable=True)
    # Hospital claims only -- fully tax-exempt and excluded from the
    # employee's shared ceiling entirely (see app/tax.py's carve-out in
    # recalc_employee_year/ledger_summary_for_employee/detect_adjustment_gaps).
    # Still requires a Cash Advance like every other Hospital claim, though --
    # see new()'s validation.
    is_chargeable_to_office = db.Column(db.Boolean, default=False)
    # Medical/Hospital only -- the Preparer's choice, at filing, of whether
    # this claim may draw on the shared de-minimis pool at all. True (the
    # default) is the normal case: app/tax.py's MEDICAL/HOSPITAL branch
    # exempts whatever portion fits in the pool, same as always. False opts
    # this specific claim OUT entirely -- the whole claim is treated as
    # taxable and it draws nothing from the pool, leaving that room for
    # other claims. Meaningless for every other benefit type (Optical/
    # Dental/Medical Allowance never draw on this pool the same way; HMO
    # Premium is exempt from it outright) -- left True there, unused.
    apply_deminimis = db.Column(db.Boolean, nullable=False, default=True)
    # Legacy single-CV reference, superseded by ClaimCashAdvanceCharge (a
    # claim can now draw from more than one cash advance). Left in place,
    # unread by current code, purely so old rows keep their original value.
    cash_advance_id = db.Column(db.Integer, db.ForeignKey("cash_advances.id"), nullable=True)
    # Hospitalization only: the preparer's typed confirmation of the amount
    # actually handed to the employee, cross-checked at submission time
    # against the computed Reimbursable figure (see claims/routes.py new())
    # -- a mismatch blocks the claim from being posted at all. Nullable
    # because it predates claims filed before this check existed.
    confirmed_reimbursed_amount = db.Column(db.Numeric(12, 2), nullable=True)

    # Medical claims only -- charged against one or more PrescriptionItems
    # from the employee's registry (new or existing; see Prescription /
    # PrescriptionItem / ClaimPrescriptionCharge above). Several claims can
    # share one item over time, each drawing down its quantity up to
    # PrescriptionItem.max_quantity.

    # Standard Dental & Optical Reimbursement Form fields (optical/dental claims only)
    rv_number = db.Column(db.String(100), nullable=True)
    service_date = db.Column(db.Date, nullable=True)  # Date of Purchase (optical) / Date of Service (dental)
    provider_name = db.Column(db.String(150), nullable=True)  # Optical Provider / Dentist-Dental Clinic
    invoice_number = db.Column(db.String(100), nullable=True)
    invoice_date = db.Column(db.Date, nullable=True)
    description_items = db.Column(db.String(255), nullable=True)  # comma-separated choice keys
    description_other = db.Column(db.String(150), nullable=True)
    # Optical/Dental only -- free-text notes the Preparer adds about the
    # claim, shown alongside the rest of the claim's own details. Generic
    # enough to reuse for another benefit type later, but only exposed on
    # Optical/Dental for now, per how it was requested.
    notes = db.Column(db.Text, nullable=True)

    # Plain informational label for which Collective Bargaining Agreement
    # period this claim falls under -- never read by any ceiling/pool/tax
    # computation, purely a reference field shown alongside the claim.
    cba_year = db.Column(db.String(20), nullable=True)

    # Audit-confirmed supporting-documents checklist (every benefit type
    # except Medical Allowance/HMO Premium, which have no supporting
    # documents of this kind): Audit checks these off during review, and the
    # printed form reflects them.
    has_requisition_voucher = db.Column(db.Boolean, default=False)
    has_supporting_invoice = db.Column(db.Boolean, default=False)
    has_other_documents = db.Column(db.Boolean, default=False)
    other_documents_description = db.Column(db.String(255), nullable=True)

    status = db.Column(db.String(20), nullable=False, default=ClaimStatus.SUBMITTED.value)

    prepared_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    prepared_at = db.Column(db.DateTime, default=datetime.utcnow)

    checked_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    checked_at = db.Column(db.DateTime, nullable=True)
    check_correction_reason = db.Column(db.Text, nullable=True)

    # Cumulative-days bookkeeping for _ClaimEntry.stage_days (app/claims/routes.py),
    # so "how long has this claim been sitting in SUBMITTED/CHECKED" stays
    # accurate across a revert/return that sends it back into a stage it's
    # already visited before. prepared_at/checked_at are each set exactly
    # once (by new()/checker_review()) and never touched again by a revert,
    # so re-entering a stage via revert_claim() or resubmit_claim() (neither
    # of which re-runs the route that would naturally refresh those fields)
    # would otherwise make stage_days compute from the ORIGINAL, now-stale
    # timestamp instead of the moment of re-entry. Whenever a claim leaves
    # SUBMITTED or CHECKED (forward or backward), the elapsed time since it
    # last entered that stage is added to the matching *_stage_days_banked
    # total; whenever it re-enters SUBMITTED or CHECKED via a non-natural
    # path, *_stage_reentered_at is set to that moment, becoming the new
    # reference point until the next departure. See
    # app/claims/routes.py's _bank_and_reenter_stage.
    submitted_stage_days_banked = db.Column(db.Integer, nullable=False, default=0)
    submitted_stage_reentered_at = db.Column(db.DateTime, nullable=True)
    checked_stage_days_banked = db.Column(db.Integer, nullable=False, default=0)
    checked_stage_reentered_at = db.Column(db.DateTime, nullable=True)

    audited_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    audited_at = db.Column(db.DateTime, nullable=True)
    audit_correction_reason = db.Column(db.Text, nullable=True)

    tax_snapshot_json = db.Column(db.Text, nullable=True)  # JSON: allowable_claim, nontaxable_portion, taxable_portion, tax_amount, net_reimbursable

    payroll_batch_id = db.Column(db.Integer, db.ForeignKey("payroll_batches.id"), nullable=True)

    admin_reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    admin_reviewed_at = db.Column(db.DateTime, nullable=True)
    admin_adjustment_note = db.Column(db.Text, nullable=True)

    closed_at = db.Column(db.DateTime, nullable=True)

    cancelled_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancel_reason = db.Column(db.Text, nullable=True)

    # Set when Checker/Audit disapproves a claim (status -> RETURNED, see
    # claims.return_to_preparer) -- returned_from_status ('submitted' or
    # 'checked') is which queue resubmit_claim() sends it back into. Not
    # cleared on resubmission -- they stay as "this claim was returned once,
    # here's why/when"; the full back-and-forth (this reason, then the
    # Preparer's response) is what ClaimCorrection already records.
    return_reason = db.Column(db.Text, nullable=True)
    returned_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    returned_at = db.Column(db.DateTime, nullable=True)
    returned_from_status = db.Column(db.String(20), nullable=True)

    employee = db.relationship("Employee", back_populates="claims")
    # Superseded by cash_advance_charges below (a Hospital claim can now
    # draw from more than one cash advance) -- this single FK/relationship
    # is kept only so old rows retain their original data; new code should
    # not read or write it. See ClaimCashAdvanceCharge.
    cash_advance_charges = db.relationship(
        "ClaimCashAdvanceCharge", back_populates="claim", cascade="all, delete-orphan",
        order_by="ClaimCashAdvanceCharge.id",
    )
    prescription_charges = db.relationship(
        "ClaimPrescriptionCharge", back_populates="claim", cascade="all, delete-orphan"
    )
    hospital_charges = db.relationship(
        "ClaimHospitalCharge", back_populates="claim", cascade="all, delete-orphan", order_by="ClaimHospitalCharge.id"
    )
    optical_dental_charges = db.relationship(
        "ClaimOpticalDentalCharge", back_populates="claim", cascade="all, delete-orphan",
        order_by="ClaimOpticalDentalCharge.id",
    )
    prepared_by = db.relationship("User", foreign_keys=[prepared_by_id])
    checked_by = db.relationship("User", foreign_keys=[checked_by_id])
    audited_by = db.relationship("User", foreign_keys=[audited_by_id])
    admin_reviewed_by = db.relationship("User", foreign_keys=[admin_reviewed_by_id])
    cancelled_by = db.relationship("User", foreign_keys=[cancelled_by_id])
    returned_by = db.relationship("User", foreign_keys=[returned_by_id])
    documents = db.relationship("ClaimDocument", back_populates="claim", cascade="all, delete-orphan")
    corrections = db.relationship("ClaimCorrection", back_populates="claim", cascade="all, delete-orphan",
                                   order_by="ClaimCorrection.corrected_at")
    payroll_batch = db.relationship("PayrollBatch", back_populates="claims")

    @property
    def benefit_type_enum(self):
        return BenefitType(self.benefit_type)

    @property
    def reporting_year(self):
        """The year this claim is actually recorded/processed in the system --
        always the calendar year it was filed (prepared_at), regardless of which
        benefit year (claim_year) it's for. This is what dashboard/employee-ledger
        screens group claims by, so a late prior-year claim still shows up under
        the year it was actually filed, per office practice."""
        if self.prepared_at:
            return self.prepared_at.year
        return self.claim_year

    @property
    def is_prior_year_charge(self):
        return self.claim_year < self.reporting_year

    @property
    def effective_ceiling_year(self):
        """The year whose BenefitConfig (ceilings + de-minimis pool) actually
        governs this claim's tax computation -- simply claim_year. Kept as its
        own property (rather than using claim_year directly everywhere) so the
        tax engine's intent reads clearly at each call site."""
        return self.claim_year

    @property
    def description_items_list(self):
        return self.description_items.split(",") if self.description_items else []

    @property
    def remarks_timeline(self):
        """Every distinct correction "event" recorded against this claim,
        formatted as "(Role: Date) Reason" in the order they actually
        happened -- e.g. what the Checker flagged, then what Audit flagged.
        Replaces the old single audit_correction_reason field (still kept,
        and still updated by _apply_corrections for audit_trail.py's own
        use) for display purposes, since that field only ever held the
        LATEST reason and silently discarded every earlier stage's remark.

        One correction event often touches several fields at once, each
        getting its own ClaimCorrection row sharing the same corrector/
        reason -- those are collapsed into a single entry here by grouping
        on (corrected_by, reason, day), since corrected_at is set per-row
        by an independent datetime.utcnow() default and can differ by a
        few microseconds within the same event; day-level grouping also
        matches the date-only granularity actually shown."""
        entries = []
        seen = set()
        for c in self.corrections:
            if not c.reason:
                continue
            day = c.corrected_at.date() if c.corrected_at else None
            key = (c.corrected_by_id, c.reason, day)
            if key in seen:
                continue
            seen.add(key)
            role = role_label(c.corrected_by.role) if c.corrected_by else "Unknown"
            date_str = c.corrected_at.strftime("%m/%d/%Y") if c.corrected_at else ""
            entries.append(f"({role}: {date_str}) {c.reason}")
        return entries

    @property
    def remarks_summary(self):
        return "; ".join(self.remarks_timeline)

    @property
    def description_choices(self):
        if self.benefit_type == BenefitType.OPTICAL.value:
            return OPTICAL_DESCRIPTION_CHOICES
        if self.benefit_type == BenefitType.DENTAL.value:
            return DENTAL_DESCRIPTION_CHOICES
        return []

    @property
    def tax_snapshot(self):
        if not self.tax_snapshot_json:
            return None
        return json.loads(self.tax_snapshot_json)

    @tax_snapshot.setter
    def tax_snapshot(self, value):
        self.tax_snapshot_json = json.dumps(value) if value is not None else None

    @property
    def net_reimbursable(self):
        snap = self.tax_snapshot
        return snap["net_reimbursable"] if snap else None

    @property
    def amount_net_of_tax(self):
        """The claim's amount net of tax, for display. Medical, Hospital and
        HMO Premium are taxed ON TOP of the claim (their tax is charged to
        the shared ceiling alongside it), so their net-of-tax amount is the
        tax-exclusive claim itself -- net_reimbursable plus any excess over
        the ceiling, i.e. Amount Claimed with the entry-time gross-up
        unwound for Medical/Hospital. Optical, Dental and Medical Allowance
        have their tax extracted FROM the claim, so theirs is Amount Claimed
        minus tax. Chargeable-to-Office claims are tax-exempt."""
        snap = self.tax_snapshot
        if not snap:
            return None
        if self.benefit_type in (BenefitType.MEDICAL.value, BenefitType.HOSPITAL.value, BenefitType.HMO_PREMIUM.value):
            return round(snap.get("net_reimbursable", 0.0) + snap.get("excess_over_ceiling", 0.0), 2)
        return round(float(self.amount_claimed or 0) - snap.get("tax_amount", 0.0), 2)

    @property
    def is_audited(self):
        return self.status in (
            ClaimStatus.AUDITED.value, ClaimStatus.PAYROLL_GENERATED.value,
            ClaimStatus.PAID.value, ClaimStatus.CLOSED.value,
        )

    @property
    def is_checked(self):
        return self.status in (
            ClaimStatus.CHECKED.value, ClaimStatus.AUDITED.value, ClaimStatus.PAYROLL_GENERATED.value,
            ClaimStatus.PAID.value, ClaimStatus.CLOSED.value,
        )

    @property
    def is_cancelled(self):
        return self.status == ClaimStatus.CANCELLED.value

    @property
    def cash_advance_drawn_total(self):
        """Total actually drawn from cash advance(s) to cover this claim --
        None if it was never charged to any (a straight reimbursement has
        nothing to reconcile against). NOT the same as invoice_amount, which
        is set on every Hospital claim regardless of whether a cash advance
        was involved at all."""
        if not self.cash_advance_charges:
            return None
        return sum((ch.amount for ch in self.cash_advance_charges), Decimal("0"))

    @property
    def cash_adjustment(self):
        """Final net entitlement minus what was actually drawn from cash
        advance(s) for this claim. The cash advance pays out the raw
        hospital bill up front; if this claim later gets ceiling-capped,
        the employee's final (tax/ceiling-adjusted) benefit comes in lower
        than what was already handed to them in cash -- negative means that
        gap is recoverable from the employee/requestor, positive means
        they're still owed more. None if this claim was never charged to
        any cash advance (nothing to reconcile for a straight reimbursement)."""
        advanced = self.cash_advance_drawn_total
        if advanced is None:
            return None
        net = self.net_reimbursable
        if net is None:
            return None
        return float(net) - float(advanced)

    @property
    def payroll_due(self):
        """The amount that still needs to move through Payroll for this
        claim -- net_reimbursable for an ordinary claim, but only the
        shortfall (if any) for one already paid out via a Hospital cash
        advance, since the advance already covered part or all of it up
        front; paying the full net_reimbursable again through Payroll on
        top of that would double-pay the employee. Floors at 0 rather than
        going negative when the advance covered MORE than the final
        entitlement -- that excess is a separate recovery matter (see
        cash_advance_liquidation's tax_ceiling_shortfall), not something
        Payroll disburses."""
        adjustment = self.cash_adjustment
        if adjustment is None:
            return self.net_reimbursable
        return max(adjustment, 0.0)

    def __repr__(self):
        return f"<Claim {self.id} {self.benefit_type} {self.amount_claimed}>"


class ClaimHospitalCharge(db.Model):
    """One itemized invoice/charge on a Hospitalization claim's Table of
    Claims (room, doctor's fee, medicines, lab tests, ...) -- unlike a
    Medical PrescriptionItem, these aren't reusable across claims, so they
    live directly on the claim, one row per invoice. Claim.invoice_amount
    is their sum (Total Claim); Claim.amount_claimed is that total grossed
    up by the employee's tax rate (Total Benefit), same relationship as a
    Medical prescription item's Amount vs Gross Benefit."""
    __tablename__ = "claim_hospital_charges"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    date = db.Column(db.Date, nullable=True)
    invoice_number = db.Column(db.String(100), nullable=True)
    supplier_name = db.Column(db.String(255), nullable=True)
    particulars = db.Column(db.String(255), nullable=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)

    claim = db.relationship("Claim", back_populates="hospital_charges")

    def __repr__(self):
        return f"<ClaimHospitalCharge {self.id} claim={self.claim_id} amount={self.amount}>"


class ClaimOpticalDentalCharge(db.Model):
    """One itemized invoice on an Optical/Dental claim -- lets a single claim
    cover several receipts (e.g. frames from one optical shop, lenses from
    another, or two dental visits at different clinics) instead of forcing
    one claim per receipt. RV Number/Date of Purchase stay single fields on
    the claim itself (one requisition, one purchase date per claim, per the
    standard form); the Provider and per-invoice detail are itemized here
    instead, since different rows can genuinely come from different
    providers. Claim.amount_claimed is their sum -- Optical/Dental doesn't
    gross up like Hospital/Medical (see app/tax.py), so there's no separate
    raw-vs-grossed pair to track, unlike ClaimHospitalCharge."""
    __tablename__ = "claim_optical_dental_charges"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    provider_name = db.Column(db.String(150), nullable=True)
    invoice_number = db.Column(db.String(100), nullable=True)
    invoice_date = db.Column(db.Date, nullable=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)

    claim = db.relationship("Claim", back_populates="optical_dental_charges")

    def __repr__(self):
        return f"<ClaimOpticalDentalCharge {self.id} claim={self.claim_id} amount={self.amount}>"


class ClaimDocument(db.Model):
    __tablename__ = "claim_documents"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    filepath = db.Column(db.String(500), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

    claim = db.relationship("Claim", back_populates="documents")


class ClaimCorrection(db.Model):
    __tablename__ = "claim_corrections"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    field_changed = db.Column(db.String(100), nullable=False)
    old_value = db.Column(db.String(255), nullable=True)
    new_value = db.Column(db.String(255), nullable=True)
    reason = db.Column(db.Text, nullable=False)

    corrected_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    corrected_at = db.Column(db.DateTime, default=datetime.utcnow)

    claim = db.relationship("Claim", back_populates="corrections")
    corrected_by = db.relationship("User")


class PayrollBatch(db.Model):
    __tablename__ = "payroll_batches"

    id = db.Column(db.Integer, primary_key=True)
    period_label = db.Column(db.String(50), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="draft")
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    generated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    generated_at = db.Column(db.DateTime, default=datetime.utcnow)
    paid_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)

    # The actual Check Voucher this batch was disbursed against -- optional,
    # filled in (or corrected) separately from Mark Paid itself (see
    # claims.update_payroll_batch_cv_info) so Mark Paid stays a single click
    # with nothing required, but the CV reference can still be recorded, or
    # fixed if a mistake was made, any time after the batch was paid.
    # cv_info_updated_by/at is never silent -- a correction always leaves a
    # visible "last edited by/on" trail rather than just overwriting the
    # value with no record of the change.
    cv_number = db.Column(db.String(50), nullable=True)
    cv_date = db.Column(db.Date, nullable=True)
    disbursed_date = db.Column(db.Date, nullable=True)
    cv_info_updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    cv_info_updated_at = db.Column(db.DateTime, nullable=True)

    generated_by = db.relationship("User", foreign_keys=[generated_by_id])
    paid_by = db.relationship("User", foreign_keys=[paid_by_id])
    cv_info_updated_by = db.relationship("User", foreign_keys=[cv_info_updated_by_id])
    claims = db.relationship("Claim", back_populates="payroll_batch")

    def __repr__(self):
        return f"<PayrollBatch {self.id} {self.period_label}>"


class AdjustmentStatus(str, enum.Enum):
    PENDING = "pending"      # Admin created it from a detected gap, not yet in a batch
    BATCHED = "batched"      # picked up into an AdjustmentBatch, awaiting pay-out
    PAID = "paid"            # the batch it's in has been marked paid
    CANCELLED = "cancelled"  # Admin dismissed it without paying (e.g. handled elsewhere)
    RECORDED = "recorded"    # tax-only entry: no cash impact, never batched/paid -- logged for BIR withholding reconciliation only
    CLOSED = "closed"        # a RECORDED tax-only entry, formally finalized once its JV entry (see
                              # BenefitAdjustment.jv_number/jv_date) has actually been posted in the books


class BenefitAdjustment(db.Model):
    """A booked correcting entry for exactly one Claim whose frozen
    tax_snapshot no longer matches what app.tax.detect_adjustment_gaps()
    says the de-minimis/ceiling allocation would be if freely recomputed
    today -- created deliberately by Admin (the tax compliance officer) from
    a detected gap, never automatically. The original claim's own snapshot
    is never rewritten; this is the adjusting entry instead, paid out (or
    recovered from the employee) through its own Adjustment Payroll, same
    two-step pattern as Claim -> PayrollBatch."""
    __tablename__ = "benefit_adjustments"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False)
    claim_year = db.Column(db.Integer, nullable=False)

    frozen_net_reimbursable = db.Column(db.Numeric(12, 2), nullable=False)
    fresh_net_reimbursable = db.Column(db.Numeric(12, 2), nullable=False)
    frozen_tax_amount = db.Column(db.Numeric(12, 2), nullable=False)
    fresh_tax_amount = db.Column(db.Numeric(12, 2), nullable=False)
    # Signed: positive = additional reimbursement due to the employee,
    # negative = excess benefit/uncollected tax to recover from the
    # employee's payroll. Equal to fresh_net_reimbursable minus
    # frozen_net_reimbursable at the moment this entry was created -- see
    # detect_adjustment_gaps for why this single figure fully captures the
    # cash impact.
    adjustment_amount = db.Column(db.Numeric(12, 2), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default=AdjustmentStatus.PENDING.value)
    # True for a tax_only gap (see detect_adjustment_gaps) -- adjustment_amount
    # is always 0 and status goes straight to RECORDED, never PENDING, so it
    # can never be picked up by generate_adjustment_batch's Adjustment Payroll
    # (there's nothing to pay or recover). It CAN still be grouped into an
    # AdjustmentBatch via generate_tax_correction_batch -- purely so several
    # employees' corrections can be reviewed/printed together as one
    # Withholding Tax Correction Summary -- but that batch never reaches the
    # paid lifecycle (see AdjustmentBatch.is_tax_only).
    is_tax_only = db.Column(db.Boolean, nullable=False, default=False)

    # JV Entry Number/Date for a tax-only entry once its correction has
    # actually been posted in the books -- required before it can move from
    # RECORDED to CLOSED (see claims.close_tax_only_adjustment). Only ever
    # set for is_tax_only entries; a cash entry's own reference number lives
    # on its AdjustmentBatch instead (see AdjustmentBatch.cv_number/
    # jv_number below), since Mark Paid/Collected is a whole-batch action,
    # not a per-entry one.
    jv_number = db.Column(db.String(50), nullable=True)
    jv_date = db.Column(db.Date, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    batch_id = db.Column(db.Integer, db.ForeignKey("adjustment_batches.id"), nullable=True)

    claim = db.relationship("Claim")
    employee = db.relationship("Employee")
    created_by = db.relationship("User")
    batch = db.relationship("AdjustmentBatch", back_populates="adjustments")

    @property
    def display_status(self):
        """Same as `status`, except the word "Paid" reads as "Collected" for
        a finalized Chargeable entry -- money recovered FROM the employee,
        not paid to them. mark_adjustment_batch_paid sets every entry in a
        batch to the one AdjustmentStatus.PAID value regardless of sign
        (there's no separate "collected" status), so every place that
        displays an entry's status needs this instead of the raw value to
        avoid reading as if the company paid the employee."""
        if self.status == AdjustmentStatus.PAID.value and not self.is_tax_only and self.adjustment_amount < 0:
            return "Collected"
        return self.status.replace("_", " ").title()

    def __repr__(self):
        return f"<BenefitAdjustment {self.id} claim={self.claim_id} amount={self.adjustment_amount}>"


class AdjustmentBatch(db.Model):
    """The Adjustment Payroll -- mirrors PayrollBatch (same fields, same
    draft -> paid lifecycle) but carries BenefitAdjustment entries instead
    of Claims, since an adjustment has no benefit_type or employee
    submission of its own and doesn't belong on the regular payroll form.
    A batch generated by generate_tax_correction_batch is the one exception
    to the draft -> paid lifecycle: status/total_amount/paid_by/paid_at stay
    at their defaults forever, since a tax-only batch has no cash to pay out
    -- see is_tax_only below."""
    __tablename__ = "adjustment_batches"

    id = db.Column(db.Integer, primary_key=True)
    period_label = db.Column(db.String(50), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="draft")
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    generated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    generated_at = db.Column(db.DateTime, default=datetime.utcnow)
    paid_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)

    # The actual accounting reference for this batch's disbursement/
    # collection, entered by the Tax Compliance Officer as a required part
    # of marking it paid/collected (see claims.mark_adjustment_batch_paid) --
    # a Reimbursable batch (paying the employee) gets a CV Number +
    # Disbursement Date; a Chargeable batch (recovering from the employee)
    # gets a JV Entry Number + Date instead. Only the pair matching the
    # batch's own direction (see is_collected) is ever populated.
    cv_number = db.Column(db.String(50), nullable=True)
    disbursement_date = db.Column(db.Date, nullable=True)
    jv_number = db.Column(db.String(50), nullable=True)
    jv_date = db.Column(db.Date, nullable=True)

    generated_by = db.relationship("User", foreign_keys=[generated_by_id])
    paid_by = db.relationship("User", foreign_keys=[paid_by_id])
    adjustments = db.relationship("BenefitAdjustment", back_populates="batch")

    @property
    def is_tax_only(self):
        """True only when every entry is a tax-only correction (see
        BenefitAdjustment.is_tax_only) -- an empty batch is never tax-only.
        A batch is homogeneous by construction (generate_adjustment_batch
        and generate_tax_correction_batch are the only two places that ever
        set BenefitAdjustment.batch_id, and neither mixes kinds), but this
        checks ANY-tax-only-present would be the safer direction for a
        caller deciding whether cash actions (Mark Paid) are allowed --
        see mark_adjustment_batch_paid, which uses that stricter form
        directly rather than this property, precisely so a batch that
        somehow ended up mixed still gets blocked."""
        return bool(self.adjustments) and all(a.is_tax_only for a in self.adjustments)

    @property
    def is_collected(self):
        """True for a Chargeable-natured batch (negative total -- excess
        benefit recovered FROM employees) vs. a Reimbursable one (positive
        total -- paid out TO them). A batch is homogeneous by construction
        (see is_tax_only above), so total_amount's sign alone tells the
        whole batch's nature; drives the Mark Paid/Mark Collected wording
        everywhere it appears instead of each call site re-deriving it."""
        return self.total_amount < 0

    def __repr__(self):
        return f"<AdjustmentBatch {self.id} {self.period_label}>"


class CashAdvanceStatus(str, enum.Enum):
    OPEN = "open"
    # Preparer/Admin has marked the advance ready to close out -- can no
    # longer be charged against, but Audit hasn't confirmed it yet.
    PENDING_LIQUIDATION = "pending_liquidation"
    # Audit/Admin has confirmed the liquidation -- permanently closed, can
    # never be charged against or reopened for charging again.
    LIQUIDATED = "liquidated"


class CashAdvance(db.Model):
    """A cash advance registered against a Check Voucher (CV) -- not tied to
    one employee up front. As Hospital claims are filed (see Claim below),
    the preparer can charge each one's invoice_amount against one or more
    OPEN advances' remaining balance instead of (or ahead of) a straight
    reimbursement -- a single claim can now span multiple advances if one
    alone doesn't have enough remaining balance (see ClaimCashAdvanceCharge).
    control_number holds the CV number itself -- entered by the preparer,
    not auto-assigned -- since that's the paper record this registration is
    reconciled against.

    Liquidation is a two-step close-out (see CashAdvanceStatus): the
    preparer marks it pending once they're done charging claims to it, then
    Audit confirms. Both the pending and confirmed states block any further
    claim from charging against it -- the "pending" step exists precisely
    to freeze it before Audit reviews it, not just after."""
    __tablename__ = "cash_advances"

    id = db.Column(db.Integer, primary_key=True)
    control_number = db.Column(db.String(30), nullable=True, index=True)  # the Check Voucher (CV) number
    requested_by = db.Column(db.String(150), nullable=True)  # name of the person who requested the advance
    # The requestor's position/job title -- shown on the Liquidation Form's
    # sign-off row next to their name (see cash_advance_liquidation.html's
    # "Liquidated By (Requestor)" column), same as every other signatory
    # already shows their position there.
    requested_by_position = db.Column(db.String(150), nullable=True)
    cv_date = db.Column(db.Date, nullable=True)  # date of the Check Voucher
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    date_advanced = db.Column(db.Date, nullable=False)  # disbursed date of the Check Voucher

    # The Liquidation Form's own control number -- distinct from control_number
    # (the CV itself) -- assigned once, on that form's first print (see
    # form_numbering.assign_liquidation_number), never changed afterward.
    liquidation_number = db.Column(db.String(20), nullable=True, index=True)
    # OR Number/Date for the cash the requestor physically returns when the
    # advance wasn't fully utilized -- required (see claims.routes) before
    # the Liquidation Form can be printed or the advance marked liquidated
    # whenever there's still a positive amount to return.
    return_or_number = db.Column(db.String(100), nullable=True)
    return_or_date = db.Column(db.Date, nullable=True)
    # The actual amount the requestor's OR evidences as returned -- captured
    # alongside the OR Number/Date since the OR is proof of a specific
    # received amount, not assumed to always equal total_recoverable below
    # (e.g. rounding, or a partial return).
    return_amount = db.Column(db.Numeric(12, 2), nullable=True)

    status = db.Column(db.String(20), nullable=False, default=CashAdvanceStatus.OPEN.value)
    liquidation_requested_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    liquidation_requested_at = db.Column(db.DateTime, nullable=True)
    liquidated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    liquidated_at = db.Column(db.DateTime, nullable=True)
    # The Journal Voucher entry this liquidation was actually booked
    # against -- entered by the Bookkeeper as a required part of confirming
    # it (see claims.confirm_cash_advance_liquidation). Distinct from
    # control_number/cv_date above, which are the advance's OWN Check
    # Voucher, not this closing entry's reference.
    liquidation_jv_number = db.Column(db.String(50), nullable=True)
    liquidation_jv_date = db.Column(db.Date, nullable=True)
    # Never silent -- a correction to the JV entry after confirmation always
    # leaves a visible "last edited by/on" trail, same principle as
    # PayrollBatch.cv_info_updated_by/at.
    liquidation_jv_updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    liquidation_jv_updated_at = db.Column(db.DateTime, nullable=True)

    prepared_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    prepared_at = db.Column(db.DateTime, default=datetime.utcnow)

    prepared_by = db.relationship("User", foreign_keys=[prepared_by_id])
    liquidation_requested_by = db.relationship("User", foreign_keys=[liquidation_requested_by_id])
    liquidated_by = db.relationship("User", foreign_keys=[liquidated_by_id])
    liquidation_jv_updated_by = db.relationship("User", foreign_keys=[liquidation_jv_updated_by_id])
    charges = db.relationship(
        "ClaimCashAdvanceCharge", back_populates="cash_advance", cascade="all, delete-orphan",
        order_by="ClaimCashAdvanceCharge.id",
    )

    @property
    def is_open_for_charging(self):
        return self.status == CashAdvanceStatus.OPEN.value

    @property
    def active_charges(self):
        # ch.claim should never actually be None (claims are only ever soft-
        # cancelled, never hard-deleted, and the FK is non-nullable) -- but a
        # single historical orphan (e.g. from a bulk Query.delete() that
        # skipped ORM cascade) would otherwise crash this property, and with
        # it every page that lists Cash Advances (including the New Claim
        # form for every user), so it's skipped defensively instead.
        return [ch for ch in self.charges if ch.claim is not None and not ch.claim.is_cancelled]

    @property
    def charged_total(self):
        return sum((ch.amount for ch in self.active_charges), Decimal("0"))

    @property
    def remaining_balance(self):
        return self.amount - self.charged_total

    @property
    def tax_ceiling_shortfall(self):
        """A claim charged here later got ceiling-capped, so this advance
        already paid the full hospital bill but the employee's final net
        entitlement came in lower -- this CV's proportional share of that
        shortfall, on top of any unused balance, is what the requestor must
        additionally return (see total_recoverable)."""
        shortfall = Decimal("0")
        for charge in self.active_charges:
            claim = charge.claim
            if claim.cash_adjustment is not None and claim.cash_adjustment < 0:
                drawn_total = claim.cash_advance_drawn_total
                share = (charge.amount / drawn_total) if drawn_total else Decimal("0")
                shortfall += Decimal(str(-claim.cash_adjustment)) * share
        return shortfall.quantize(Decimal("0.01"))

    @property
    def tax_ceiling_shortfall_breakdown(self):
        """Which claim(s) make up tax_ceiling_shortfall: one dict per capped
        claim -- claim, drawn (from this CV), entitled (its net
        reimbursable, this CV's share), recoverable (this CV's share of the
        gap) -- so the liquidation form can say whose benefit was capped."""
        rows = []
        for charge in self.active_charges:
            claim = charge.claim
            if claim.cash_adjustment is not None and claim.cash_adjustment < 0:
                drawn_total = claim.cash_advance_drawn_total
                share = (charge.amount / drawn_total) if drawn_total else Decimal("0")
                recoverable = (Decimal(str(-claim.cash_adjustment)) * share).quantize(Decimal("0.01"))
                rows.append({
                    "claim": claim,
                    "drawn": Decimal(str(charge.amount)),
                    "entitled": (Decimal(str(charge.amount)) - recoverable).quantize(Decimal("0.01")),
                    "recoverable": recoverable,
                })
        return rows

    @property
    def total_recoverable(self):
        """Total amount the requestor must physically return -- unused
        balance (never charged to any claim) plus any tax_ceiling_shortfall.
        Zero or negative means nothing to return (fully- or over-utilized --
        see remaining_balance for the additional-reimbursement-due case
        instead)."""
        unused_balance = self.remaining_balance if self.remaining_balance > 0 else Decimal("0")
        return unused_balance + self.tax_ceiling_shortfall

    def __repr__(self):
        return f"<CashAdvance {self.id} {self.control_number} {self.amount}>"


class ClaimCashAdvanceCharge(db.Model):
    """One slice of a Hospital claim's invoice_amount charged against a
    specific cash advance. A claim can draw from more than one advance if a
    single CV's remaining balance isn't enough to cover it -- the split is
    always computed by the system (see claims.new()'s Hospital branch),
    never typed in by a preparer, so it can never fail to sum to the
    claim's own invoice_amount or exceed any one CV's own remaining
    balance."""
    __tablename__ = "claim_cash_advance_charges"

    id = db.Column(db.Integer, primary_key=True)
    claim_id = db.Column(db.Integer, db.ForeignKey("claims.id"), nullable=False)
    cash_advance_id = db.Column(db.Integer, db.ForeignKey("cash_advances.id"), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)

    claim = db.relationship("Claim", back_populates="cash_advance_charges")
    cash_advance = db.relationship("CashAdvance", back_populates="charges")

    def __repr__(self):
        return f"<ClaimCashAdvanceCharge claim={self.claim_id} advance={self.cash_advance_id} amount={self.amount}>"


class ProfileUpdateRequestStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ProfileUpdateRequest(db.Model):
    """A self-service request to change one's own Position, Department,
    and/or Password -- submitted from the login page (next to Register) by
    anyone who can type their own username, no current password needed
    (this is also how someone who forgot their password gets a new one).
    Never applied on submission: Admin reviews and approves or rejects it,
    same as a new registration -- see admin.approve_update_request. Only
    reaching the actual account after Admin approval is the safety net for
    the weak "just knows the username" identity check.

    new_password_hash is hashed at submission time via generate_password_hash,
    exactly like a normal password ever is in this system -- never stored or
    displayed in plaintext anywhere, so an Admin approving a password change
    can see THAT one was requested but never what the new password actually
    is."""
    __tablename__ = "profile_update_requests"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)

    requested_position = db.Column(db.String(100), nullable=True)
    requested_department = db.Column(db.String(100), nullable=True)
    new_password_hash = db.Column(db.String(255), nullable=True)

    status = db.Column(db.String(20), nullable=False, default=ProfileUpdateRequestStatus.PENDING.value)
    requested_at = db.Column(db.DateTime, default=datetime.utcnow)
    reviewed_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)

    user = db.relationship("User", foreign_keys=[user_id])
    reviewed_by = db.relationship("User", foreign_keys=[reviewed_by_id])

    @property
    def requests_password_change(self):
        return self.new_password_hash is not None

    def __repr__(self):
        return f"<ProfileUpdateRequest user={self.user_id} status={self.status}>"
