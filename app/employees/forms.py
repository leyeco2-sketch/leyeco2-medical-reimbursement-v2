from flask_wtf import FlaskForm
from wtforms import StringField, DecimalField, DateField
from wtforms.validators import DataRequired, NumberRange, Length, Optional

from datetime import date

from app.utils import upper_filter


class EmployeeForm(FlaskForm):
    surname = StringField("Surname", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    first_name = StringField("First Name", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    middle_initial = StringField(
        "Middle Initial", validators=[Optional(), Length(max=10)], filters=[upper_filter]
    )
    position = StringField("Position", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    department = StringField("Department", validators=[DataRequired(), Length(max=100)], filters=[upper_filter])
    tax_rate = DecimalField(
        "Tax Rate (e.g. 0.20 for 20%)", validators=[DataRequired(), NumberRange(min=0, max=1)], places=4
    )
    date_of_enrollment = DateField("Date of Enrollment", validators=[DataRequired()], default=date.today)
