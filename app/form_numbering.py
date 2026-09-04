"""Pre-numbering for claims: YYMM + a per-benefit-type letter code + a
3-digit sequence that resets each month, scoped per benefit type. This is
the claim's Benefit Claim Control Number -- shown throughout the app (claim
lists, claim detail) and doubles as the number on that benefit's printable
form. Assigned once, at claim creation, for every benefit type; stored on
the claim so it never changes afterward.

Every benefit type gets its own dedicated series (e.g. 2609MA001 for the
first Medical Allowance claim filed in September 2026), so each type's
count reads as its own clean, reconcilable series instead of being
interleaved with other types filed the same month. Optical and Dental in
particular each get their own series -- even a claim filed through the
combined Optical & Dental workflow (historical data; that combined filing
path has since been removed) gets counted separately per side, not as one
shared number.

A CashAdvance (the hospitalization cash-advance workflow) is a different
kind of record entirely -- not a Claim -- and doesn't get an auto-assigned
number at all: CashAdvance.control_number holds the Check Voucher (CV)
number, entered directly by the preparer, since that's the actual paper
record the registration is reconciled against.

This is a prospective-only scheme: claims filed before this format shipped
keep their original YYYYMM+group-code numbers exactly as printed/reconciled
-- the new YYMM prefix's digit count never collides with the old one, so no
backfill/renumbering is needed or attempted.
"""
from app.models import Claim, BenefitType, CashAdvance

FORM_GROUP_CODES = {
    BenefitType.MEDICAL_ALLOWANCE.value: "MA",
    BenefitType.OPTICAL.value: "O",
    BenefitType.DENTAL.value: "D",
    BenefitType.MEDICAL.value: "MR",
    BenefitType.HOSPITAL.value: "HR",
    BenefitType.HMO_PREMIUM.value: "HP",
}
DEFAULT_GROUP_CODE = "GN"


def _group_code_for(benefit_type):
    return FORM_GROUP_CODES.get(benefit_type, DEFAULT_GROUP_CODE)


def _next_number(benefit_type, base_date):
    date_prefix = base_date.strftime("%y%m") if base_date else "0000"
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


LIQUIDATION_GROUP_CODE = "L"


def assign_liquidation_number(advance, base_date):
    """Same YYMM + code + 3-digit-sequence scheme as a claim's own Benefit
    Claim Control Number, but its own dedicated "L" series on CashAdvance --
    the Liquidation Form's own control number (e.g. 2609L001), distinct from
    control_number (the CV itself, entered by the preparer). Assigned once,
    on the Liquidation Form's first print, and never changed afterward."""
    if advance.liquidation_number:
        return advance.liquidation_number
    date_prefix = base_date.strftime("%y%m") if base_date else "0000"
    prefix = f"{date_prefix}{LIQUIDATION_GROUP_CODE}"

    existing = (
        CashAdvance.query.filter(CashAdvance.liquidation_number.like(f"{prefix}%"))
        .order_by(CashAdvance.liquidation_number.desc())
        .first()
    )
    next_seq = 1
    if existing and existing.liquidation_number:
        try:
            next_seq = int(existing.liquidation_number[-3:]) + 1
        except ValueError:
            next_seq = 1

    advance.liquidation_number = f"{prefix}{next_seq:03d}"
    return advance.liquidation_number


