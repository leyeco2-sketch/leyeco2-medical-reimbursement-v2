from flask_wtf import FlaskForm
from wtforms import IntegerField, DecimalField, StringField, SelectField, SelectMultipleField, PasswordField, widgets
from wtforms.validators import DataRequired, NumberRange, Optional, Length

from app.models import Role, Capability
from app.utils import upper_filter


class MultiCheckboxField(SelectMultipleField):
    widget = widgets.ListWidget(prefix_label=False)
    option_widget = widgets.CheckboxInput()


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


class EditUserForm(FlaskForm):
    """Admin-only editing of an existing user account -- Position, Department,
    Role, and an optional Password reset. Both password fields are Optional()
    at the WTForms level and left blank normally; the route (not this form)
    requires them to match and enforces the minimum length only when Admin
    actually typed something, since leaving both blank means "keep the
    current password" and should never fail validation."""
    position = StringField("Position", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    department = StringField("Department", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    role = SelectField("Role", choices=Role.choices(), validators=[DataRequired()])
    capabilities = MultiCheckboxField(
        "Additional Capabilities", choices=Capability.choices(), validators=[Optional()]
    )
    new_password = PasswordField("New Password (leave blank to keep current)", validators=[Optional()])
    confirm_password = PasswordField("Confirm New Password", validators=[Optional()])


class ConfirmForm(FlaskForm):
    """No fields of its own -- exists purely to give a plain confirm-action
    POST (delete a user, merge a user, approve/reject an update request)
    the same CSRF-token coverage every other form-backed route already gets
    via validate_on_submit(). This app has no app-wide CSRFProtect; a route
    that reads request.form directly instead of validating a FlaskForm gets
    no CSRF check at all."""
