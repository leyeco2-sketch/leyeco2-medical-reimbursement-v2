"""Pre-numbering for claims: YYYYMM + a 2-letter form-group code + a 3-digit
sequence that resets each month, scoped per group. This is the claim's
Benefit Claim Control Number -- shown throughout the app (claim lists, claim
detail) and doubles as the number on that benefit's printable form. Assigned
once, at claim creation, for every benefit type; stored on the claim so it
never changes afterward.

The control number is grouped by which printable form the claim actually
belongs to, so each form's series reads as its own clean, reconcilable count
instead of being interleaved with unrelated claims filed the same month:
    OD -- Optical & Dental Reimbursement Form
    RA -- Recurring Allowance Payroll Register (Medical Allowance & HMO
          Premium -- processed identically, so they share one series)
    GN -- everything else (Medical, Hospital) -- no dedicated printable form
          yet, so they still share one general series.

A CashAdvance (the hospitalization cash-advance workflow) is a different
kind of record entirely -- not a Claim -- and doesn't get an auto-assigned
number at all: CashAdvance.control_number holds the Check Voucher (CV)
number, entered directly by the preparer, since that's the actual paper
record the registration is reconciled against. Hospital claims charged
against a cash advance still get an ordinary GN-series form_number of
their own, same as any other claim.
"""
from app.models import Claim, BenefitType

FORM_GROUP_CODES = {
    BenefitType.OPTICAL.value: "OD",
    BenefitType.DENTAL.value: "OD",
    BenefitType.MEDICAL_ALLOWANCE.value: "RA",
    BenefitType.HMO_PREMIUM.value: "RA",
}
DEFAULT_GROUP_CODE = "GN"


def _group_code_for(benefit_type):
    return FORM_GROUP_CODES.get(benefit_type, DEFAULT_GROUP_CODE)


def _next_number(benefit_type, base_date):
    date_prefix = base_date.strftime("%Y%m") if base_date else "000000"
    prefix = f"{date_prefix}{_group_code_for(benefit_type)}"

    existing = (
        Claim.query.filter(Claim.form_number.like(f"{prefix}%"))
        .order_by(Claim.form_number.desc())
        .first()
    )
    next_seq = 1
    if existing and existing.form_number:
        try:
            next_seq = int(existing.form_number[-3:]) + 1
        except ValueError:
            next_seq = 1

    return f"{prefix}{next_seq:03d}"


def assign_form_number(claim):
    if claim.form_number:
        return claim.form_number
    claim.form_number = _next_number(claim.benefit_type, claim.prepared_at or claim.audited_at)
    return claim.form_number


def assign_batch_form_number(benefit_type, base_date):
    """Reserve ONE control number for an entire batch entry (e.g. a Medical
    Allowance / HMO Premium payroll-style submission covering many employees)
    -- every claim created in that batch shares this single number, so the
    whole entry reads and prints as one control number, not one per employee.
    Caller assigns the returned string directly onto each claim's form_number."""
    return _next_number(benefit_type, base_date)


