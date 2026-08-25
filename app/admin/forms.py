from datetime import date

from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileAllowed, FileRequired
from wtforms import IntegerField, DecimalField, StringField, DateField
from wtforms.validators import DataRequired, NumberRange, Optional, Length

from app.utils import upper_filter


class BenefitConfigForm(FlaskForm):
    effective_year = IntegerField("Effective Year", validators=[DataRequired(), NumberRange(min=2000, max=2100)])
    optical_ceiling = DecimalField("Optical Ceiling", validators=[DataRequired(), NumberRange(min=0)], places=2)
    dental_ceiling = DecimalField("Dental Ceiling", validators=[DataRequired(), NumberRange(min=0)], places=2)
    shared_medical_hospital_hmo_ceiling = DecimalField(
        "Shared Medical + Hospital + HMO Ceiling (tax-inclusive)",
        validators=[DataRequired(), NumberRange(min=0)],
        places=2,
    )
    deminimis_pool_ceiling = DecimalField(
        "De-minimis / Non-taxable Pool Ceiling (per employee, per year)",
        validators=[DataRequired(), NumberRange(min=0)],
        places=2,
    )


class BeginningClaimsImportForm(FlaskForm):
    claim_year = IntegerField("Claim Year", validators=[DataRequired(), NumberRange(min=2000, max=2100)], default=lambda: date.today().year)
    as_of_date = DateField(
        "Dated As Of (the cutover date -- e.g. the day before go-live)",
        validators=[DataRequired()], default=date.today,
    )
    file = FileField(
        "Excel (.xlsx) or CSV file",
        validators=[FileRequired(), FileAllowed(["xlsx", "csv"], "Only .xlsx or .csv files.")],
    )


class SignatoriesForm(FlaskForm):
    prepared_by_name = StringField(
        "Prepared By - Name", validators=[Optional(), Length(max=150)], filters=[upper_filter]
    )
    prepared_by_position = StringField(
        "Prepared By - Position", validators=[Optional(), Length(max=100)], filters=[upper_filter]
    )
    checked_by_name = StringField(
        "Checked By - Name", validators=[Optional(), Length(max=150)], filters=[upper_filter]
    )
    checked_by_position = StringField(
        "Checked By - Position", validators=[Optional(), Length(max=100)], filters=[upper_filter]
    )
    audited_by_name = StringField(
        "Audited By - Name", validators=[Optional(), Length(max=150)], filters=[upper_filter]
    )
    audited_by_position = StringField(
        "Audited By - Position", validators=[Optional(), Length(max=100)], filters=[upper_filter]
    )
    noted_by_name = StringField(
        "Noted By - Name", validators=[Optional(), Length(max=150)], filters=[upper_filter]
    )
    noted_by_position = StringField(
        "Noted By - Position", validators=[Optional(), Length(max=100)], filters=[upper_filter]
    )
