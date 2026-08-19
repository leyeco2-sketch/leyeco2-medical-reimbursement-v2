from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user

from app.extensions import db
from app.models import Employee, BenefitConfig, Role, Prescription
from app.employees.forms import EmployeeForm
from app.utils import roles_required, current_year
from app.tax import ledger_summary_for_employee

employees_bp = Blueprint("employees", __name__, url_prefix="/employees")


@employees_bp.route("/")
@login_required
def index():
    employees = Employee.query.order_by(Employee.surname, Employee.first_name).all()
    return render_template("employees/list.html", employees=employees)


@employees_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.PREPARER.value)
def new():
    form = EmployeeForm()
    if form.validate_on_submit():
        employee = Employee(created_by_id=current_user.id)
        form.populate_obj(employee)
        db.session.add(employee)
        db.session.commit()
        flash(f"{employee.full_name} enrolled.", "success")
        return redirect(url_for("employees.detail", employee_id=employee.id))
    return render_template("employees/new.html", form=form)


@employees_bp.route("/<int:employee_id>")
@login_required
def detail(employee_id):
    employee = db.session.get(Employee, employee_id)
    if not employee:
        flash("Employee not found.", "danger")
        return redirect(url_for("employees.index"))

    year = request.args.get("year", type=int) or current_year()
    config = BenefitConfig.query.filter_by(effective_year=year).first()
    ledger = ledger_summary_for_employee(employee, year, config) if config else None

    # Year selector and Claim History both use reporting_year (year actually
    # filed), not claim_year (the benefit year) -- a claim filed late against a
    # prior year still shows up under the year it was filed.
    claim_years = sorted({c.reporting_year for c in employee.claims}, reverse=True)
    if year not in claim_years:
        claim_years.insert(0, year)

    history = [c for c in employee.claims if c.reporting_year == year]
    history.sort(key=lambda c: c.prepared_at or 0, reverse=True)

    # Grouped by prescription (control number) rather than a flat list, so the
    # template can lump items from the same prescription under one rowspan'd
    # Control No. cell instead of repeating it on every line -- ordered by
    # Prescription.id as a tiebreaker so items never split across groups when
    # two prescriptions share a date_issued.
    prescriptions = (
        Prescription.query
        .filter(Prescription.employee_id == employee.id)
        .order_by(Prescription.date_issued.desc(), Prescription.id)
        .all()
    )
    prescription_groups = [(rx, rx.items) for rx in prescriptions if rx.items]

    return render_template(
        "employees/detail.html",
        employee=employee,
        ledger=ledger,
        year=year,
        claim_years=claim_years,
        history=history,
        config=config,
        prescription_groups=prescription_groups,
    )
