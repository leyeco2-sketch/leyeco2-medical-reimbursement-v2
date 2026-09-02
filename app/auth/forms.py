from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SelectField
from wtforms.validators import DataRequired, Length, EqualTo, Regexp, Optional

from app.models import Role


def _upper(value):
    return value.upper() if value else value


class LoginForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired()])
    password = PasswordField("Password", validators=[DataRequired()])


class SetupAdminForm(FlaskForm):
    surname = StringField("Surname", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    first_name = StringField("First Name", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    middle_name = StringField("Middle Name", validators=[Optional(), Length(max=100)], filters=[_upper])
    position = StringField("Position", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    department = StringField("Department", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    username = StringField(
        "Username",
        validators=[
            DataRequired(),
            Length(min=3, max=80),
            Regexp(r"^[A-Za-z0-9_.]+$", message="Letters, numbers, underscore and dot only."),
        ],
    )
    password = PasswordField("Password", validators=[DataRequired(), Length(min=6)])
    confirm_password = PasswordField(
        "Confirm Password", validators=[DataRequired(), EqualTo("password", message="Passwords must match.")]
    )


class ProfileUpdateRequestForm(FlaskForm):
    """Submitted by someone who isn't logged in (or can't log in -- this is
    also the "forgot password" path) to request a change to their own
    account. No current password is asked for -- Admin approval is what
    stands between this and actually taking effect, see
    admin.approve_update_request."""
    username = StringField("Your Username", validators=[DataRequired(), Length(max=80)])
    position = StringField("New Position (leave blank to keep current)", validators=[Optional(), Length(max=100)], filters=[_upper])
    department = StringField("New Department (leave blank to keep current)", validators=[Optional(), Length(max=100)], filters=[_upper])
    new_password = PasswordField("New Password (leave blank to keep current)", validators=[Optional()])
    confirm_password = PasswordField("Confirm New Password", validators=[Optional()])


class RegisterForm(FlaskForm):
    surname = StringField("Surname", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    first_name = StringField("First Name", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    middle_name = StringField("Middle Name", validators=[Optional(), Length(max=100)], filters=[_upper])
    position = StringField("Position", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    department = StringField("Department", validators=[DataRequired(), Length(max=100)], filters=[_upper])
    role = SelectField("Role", choices=Role.choices(), validators=[DataRequired()])
    username = StringField(
        "Username",
        validators=[
            DataRequired(),
            Length(min=3, max=80),
            Regexp(r"^[A-Za-z0-9_.]+$", message="Letters, numbers, underscore and dot only."),
        ],
    )
    password = PasswordField("Password", validators=[DataRequired(), Length(min=6)])
    confirm_password = PasswordField(
        "Confirm Password", validators=[DataRequired(), EqualTo("password", message="Passwords must match.")]
    )
