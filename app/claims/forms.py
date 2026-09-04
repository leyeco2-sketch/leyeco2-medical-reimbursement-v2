from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileAllowed, MultipleFileField
from wtforms import (
    SelectField, SelectMultipleField, DecimalField, BooleanField, TextAreaField,
    IntegerField, StringField, DateField, widgets
)
from wtforms.validators import DataRequired, NumberRange, Optional, Length

from app.models import BenefitType, OPTICAL_DESCRIPTION_CHOICES, DENTAL_DESCRIPTION_CHOICES
from app.config import Config

ALLOWED = list(Config.ALLOWED_UPLOAD_EXTENSIONS)


class MultiCheckboxField(SelectMultipleField):
    widget = widgets.ListWidget(prefix_label=False)
    option_widget = widgets.CheckboxInput()


class ClaimForm(FlaskForm):
    employee_id = SelectField("Employee", coerce=int, validators=[DataRequired()])
    benefit_type = SelectField("Benefit Type", choices=BenefitType.choices(), validators=[DataRequired()])
    claim_year = IntegerField(
        "Claim Year", validators=[DataRequired(), NumberRange(min=2000, max=2100)],
    )
    # Optional at the WTForms level -- required for every benefit type except
    # Medical, where it's computed automatically from the prescription items'
    # Gross Benefit (see claims/routes.py) rather than typed in directly.
    amount_claimed = DecimalField("Amount Claimed", validators=[Optional(), NumberRange(min=0.01)], places=2)
    cash_advanced_amount = DecimalField(
        "Immediate Cash Reimbursement Paid (Hospitalization only)",
        validators=[Optional(), NumberRange(min=0)],
        places=2,
    )
    documents = MultipleFileField("Supporting Documents", validators=[FileAllowed(ALLOWED)])

    # Standard Dental & Optical Reimbursement Form fields
    rv_number = StringField("RV Number and Date", validators=[Optional(), Length(max=100)])
    service_date = DateField("Date of Purchase / Date of Service", validators=[Optional()])
    provider_name = StringField("Optical Provider / Dentist / Dental Clinic", validators=[Optional(), Length(max=150)])
    invoice_number = StringField("Invoice No.", validators=[Optional(), Length(max=100)])
    invoice_date = DateField("Invoice Date", validators=[Optional()])
    optical_description_items = MultiCheckboxField("Description of Purchase", choices=OPTICAL_DESCRIPTION_CHOICES)
    dental_description_items = MultiCheckboxField("Description of Service", choices=DENTAL_DESCRIPTION_CHOICES)
    description_other = StringField("Other (please specify)", validators=[Optional(), Length(max=150)])

    # Hospitalization claims only. service_date/provider_name above are
    # reused here (Date of Claim / Name of Hospital) -- same pattern as
    # their Optical/Dental reuse. patient_name is deliberately free text,
    # not an Employee picker: the patient can be the employee's dependent,
    # and the claim still charges the EMPLOYEE's own ceiling/pool
    # regardless of who was actually treated. The itemized Table of Claims
    # (date/invoice number/particulars/amount per row) is parsed from raw
    # request data in claims/routes.py -- hospital_item_date[], etc -- same
    # dynamic-row pattern as the Medical prescription items table.
    patient_name = StringField("Name of Patient", validators=[Optional(), Length(max=150)])
    date_of_admission = DateField("Date of Admission", validators=[Optional()])
    date_of_discharge = DateField("Date of Discharge", validators=[Optional()])
    # Cash advance selection is now a raw multi-checkbox (cash_advance_ids[])
    # parsed directly from request.form in claims/routes.py -- a claim can
    # draw from more than one open advance, so this isn't a single-value
    # WTForms field anymore. See ClaimCashAdvanceCharge.

    # Required in practice for Hospital only (enforced in claims/routes.py,
    # not here, since this form is shared across every benefit type) -- the
    # preparer's confirmation of the amount actually handed to the employee,
    # cross-checked against the computed Reimbursable figure before the
    # claim is allowed to post at all.
    confirmed_reimbursed_amount = DecimalField(
        "Amount Actually Reimbursed", validators=[Optional(), NumberRange(min=0)], places=2,
    )

    # Doctor's prescription (Medical claims only). "Is Prescription new?" /
    # "Charge to: <control number>" and every per-medicine table row (new or
    # existing) are parsed from raw request data in claims/routes.py --
    # rx_is_new_prescription, rx_existing_control_number, rx_item_particulars[],
    # rx_item_dosage_per_day[], rx_existing_item_ids[], etc -- since the row
    # count is dynamic and dosage/period/maintenance are per medicine, not
    # per prescription. Only the header fields below (doctor + date, shared
    # by every new item) are true WTForms fields.
    rx_doctor_name = StringField("Doctor's Name", validators=[Optional(), Length(max=150)])
    rx_date_issued = DateField("Date Prescription Issued", validators=[Optional()])
    rx_document = FileField("Doctor's Prescription (scan/photo)", validators=[FileAllowed(ALLOWED)])


class OpticalDentalForm(FlaskForm):
    """Optical and Dental are filed together as one entry (matching the
    combined Dental & Optical Reimbursement print form's two-column layout),
    but remain two separate Claim records underneath -- each keeps its own
    ceiling and de-minimis pool computation, they just share one control
    number and are shown/printed together (see claims.new_optical_dental).
    Either side can be left entirely blank (an employee might only have an
    optical purchase this time, no dental) -- at least one side must be
    filled in, and whichever side has any data in it must be complete. That
    business rule lives in the route, not here, since it depends on
    comparing both sides together -- these fields are all Optional() at the
    WTForms level."""
    employee_id = SelectField("Employee", coerce=int, validators=[DataRequired()])
    claim_year = IntegerField("Claim Year", validators=[DataRequired(), NumberRange(min=2000, max=2100)])
    rv_number = StringField("RV Number and Date", validators=[Optional(), Length(max=100)])
    documents = MultipleFileField("Supporting Documents", validators=[FileAllowed(ALLOWED)])

    optical_amount_claimed = DecimalField("Optical Amount Claimed", validators=[Optional(), NumberRange(min=0.01)], places=2)
    optical_provider_name = StringField("Optical Provider", validators=[Optional(), Length(max=150)])
    optical_invoice_number = StringField("Invoice No.", validators=[Optional(), Length(max=100)])
    optical_invoice_date = DateField("Invoice Date", validators=[Optional()])
    optical_description_items = MultiCheckboxField("Description of Purchase", choices=OPTICAL_DESCRIPTION_CHOICES)
    optical_description_other = StringField("Other (please specify)", validators=[Optional(), Length(max=150)])

    dental_amount_claimed = DecimalField("Dental Amount Claimed", validators=[Optional(), NumberRange(min=0.01)], places=2)
    dental_provider_name = StringField("Dentist / Dental Clinic", validators=[Optional(), Length(max=150)])
    dental_invoice_number = StringField("Invoice No.", validators=[Optional(), Length(max=100)])
    dental_invoice_date = DateField("Invoice Date", validators=[Optional()])
    dental_description_items = MultiCheckboxField("Description of Service", choices=DENTAL_DESCRIPTION_CHOICES)
    dental_description_other = StringField("Other (please specify)", validators=[Optional(), Length(max=150)])


class PrescriptionDosageForm(FlaskForm):
    dosage_per_day = DecimalField("Dosage per Day", validators=[DataRequired(), NumberRange(min=0.01)], places=2)
    dosage_unit = StringField("Unit (tablet, ml, capsule, ...)", validators=[DataRequired(), Length(max=30)])
    effective_date = DateField(
        "Effective Date", validators=[DataRequired()],
        description="The date the new dosage actually applies -- splits the period into old dosage before "
                    "this date and new dosage after it for the new Max Limit calculation.",
    )
    reason = TextAreaField("Reason for Dosage Change", validators=[DataRequired()])


class DeletePrescriptionCorrectionForm(FlaskForm):
    """Any logged-in user can delete a Dosage Change History entry, but only
    with a reason -- it's a soft delete (see PrescriptionCorrection.is_deleted),
    so the entry stays in the audit trail, just marked deleted."""
    delete_reason = TextAreaField("Reason for Deleting This Entry", validators=[DataRequired()])


class CashAdvanceForm(FlaskForm):
    """Registers a cash advance against a Check Voucher (CV) -- not tied to
    any one employee yet, see CashAdvance. The CV Number is the reference/
    control number for this record."""
    requested_by = StringField("Name Who Requested the Cash Advance", validators=[DataRequired(), Length(max=150)])
    control_number = StringField("Check Voucher Number", validators=[DataRequired(), Length(max=30)])
    cv_date = DateField("Date of Check Voucher", validators=[DataRequired()])
    date_advanced = DateField("Disbursed Date of the Check Voucher", validators=[DataRequired()])
    amount = DecimalField("Amount of Cash Advance", validators=[DataRequired(), NumberRange(min=0.01)], places=2)


class AuditForm(FlaskForm):
    benefit_type = SelectField("Benefit Type", choices=BenefitType.choices(), validators=[DataRequired()])
    amount_claimed = DecimalField("Amount Claimed", validators=[DataRequired(), NumberRange(min=0.01)], places=2)
    cash_advanced_amount = DecimalField(
        "Immediate Cash Reimbursement Paid", validators=[Optional(), NumberRange(min=0)], places=2
    )
    claim_year = IntegerField(
        "Claim Year", validators=[DataRequired(), NumberRange(min=2000, max=2100)],
    )
    has_requisition_voucher = BooleanField("Requisition Voucher")
    has_supporting_invoice = BooleanField("Supporting Invoice")
    has_other_documents = BooleanField("Others")
    other_documents_description = StringField("Please specify", validators=[Optional(), Length(max=255)])
    correction_reason = TextAreaField("Reason for Correction (required if you change anything above)")


class AdminEditForm(AuditForm):
    """Admin Edit's own form -- everything AuditForm has (used by
    checker_review/audit_review too, left untouched), plus the actual
    Reimbursement Form fields the Preparer filled in at submission (see
    ClaimForm/OpticalDentalForm) but that checker/audit review never
    exposed. The goal is for Admin Edit to present the claim exactly as the
    Preparer originally entered it, not just the abbreviated tax-relevant
    fields -- Optical/Dental fields below, Hospital fields below that; the
    Hospital Table of Claims and Medical prescription charges are dynamic
    per-row data with no fixed field count, so those are parsed straight
    from request.form in claims/routes.py, the same way new()'s own
    dynamic rows are (see _apply_hospital_charge_corrections /
    _apply_medical_charge_corrections)."""
    rv_number = StringField("RV Number and Date", validators=[Optional(), Length(max=100)])
    provider_name = StringField("Optical Provider / Dentist / Dental Clinic / Name of Hospital", validators=[Optional(), Length(max=150)])
    invoice_number = StringField("Invoice No.", validators=[Optional(), Length(max=100)])
    invoice_date = DateField("Invoice Date", validators=[Optional()])
    optical_description_items = MultiCheckboxField("Description of Purchase", choices=OPTICAL_DESCRIPTION_CHOICES)
    dental_description_items = MultiCheckboxField("Description of Service", choices=DENTAL_DESCRIPTION_CHOICES)
    description_other = StringField("Other (please specify)", validators=[Optional(), Length(max=150)])

    # Hospitalization Details (Hospital claims only)
    patient_name = StringField("Name of Patient", validators=[Optional(), Length(max=150)])
    service_date = DateField("Date of Claim", validators=[Optional()])
    date_of_admission = DateField("Date of Admission", validators=[Optional()])
    date_of_discharge = DateField("Date of Discharge", validators=[Optional()])
