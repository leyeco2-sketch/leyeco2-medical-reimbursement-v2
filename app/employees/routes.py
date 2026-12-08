from datetime import datetime

from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user

from sqlalchemy import or_

from app.extensions import db
from app.models import Employee, BenefitConfig, Role, Prescription, BenefitAdjustment, AdjustmentStatus, BenefitType, ClaimStatus
from app.employees.forms import EmployeeForm
from app.claims.forms import AddPrescriptionItemForm
from app.utils import roles_required, current_year
from app.tax import ledger_summary_for_employee, SHARED_GROUP
from app.claims.routes import _net_of_tax_available

employees_bp = Blueprint("employees", __name__, url_prefix="/employees")


@employees_bp.route("/")
@login_required
def index():
    # Deliberately plain Employee.query, not active_query() -- this roster
    # still needs to include retired employees (shown with a Retired
    # status badge), just never the reserved Charge to Office placeholder,
    # which isn't a person at all. Reached instead through its own link --
    # see charge_to_office below.
    employees = Employee.query.filter_by(is_non_employee_placeholder=False).all()
    # Grouped by department (alphabetical, "No Department" last), then by
    # name -- same order as the per-employee reports.
    def dept(e):
        return (e.department or "").strip()
    employees.sort(key=lambda e: (dept(e) == "", dept(e).upper(), (e.surname or "").upper(), (e.first_name or "").upper()))
    department_groups = []
    for e in employees:
        name = dept(e) or "No Department"
        if not department_groups or department_groups[-1]["name"] != name:
            department_groups.append({"name": name, "key": dept(e), "employees": []})
        department_groups[-1]["employees"].append(e)
    return render_template("employees/list.html", employees=employees, department_groups=department_groups)


@employees_bp.route("/charge-to-office")
@login_required
def charge_to_office():
    """Entry point for the reserved non-employee record every Chargeable to
    Office Hospital claim posts under (see Employee.get_office_placeholder)
    -- deliberately not reachable through the roster above, since it isn't
    a real employee. Redirects into the same detail() view every other
    employee's ledger uses; get_office_placeholder creates the record on
    first use, so this works even before any office-charged claim has ever
    been filed."""
    placeholder = Employee.get_office_placeholder(created_by_id=current_user.id)
    db.session.commit()
    return redirect(url_for("employees.detail", employee_id=placeholder.id))


def _find_possible_duplicates(form, exclude_id=None):
    """Same person, name-matched (surname/first name/middle initial are
    already uppercased by the form) -- the only identity this system tracks
    for an employee. Retired employees are excluded: re-enrolling someone
    who left and came back isn't a duplicate, it's normal. exclude_id skips
    the record being edited itself, so editing an employee without changing
    their name doesn't flag them as a duplicate of themselves."""
    middle_initial = form.middle_initial.data or ""
    query = Employee.active_query().filter(
        Employee.surname == form.surname.data,
        Employee.first_name == form.first_name.data,
        # Stored as "" for "no middle initial" (see EmployeeForm), but treat
        # a NULL the same way in case a row ever got there some other way.
        or_(Employee.middle_initial == middle_initial, Employee.middle_initial.is_(None)) if not middle_initial
        else Employee.middle_initial == middle_initial,
    )
    if exclude_id is not None:
        query = query.filter(Employee.id != exclude_id)
    return query.all()


@employees_bp.route("/new", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PREPARER.value)
def new():
    form = EmployeeForm()
    duplicates = []
    if form.validate_on_submit():
        duplicates = _find_possible_duplicates(form)
        if duplicates and request.form.get("confirm_duplicate") != "1":
            flash(
                "An active employee with this exact name is already enrolled -- check the list below. "
                "If this is genuinely a different person, submit again to enroll anyway.",
                "warning",
            )
        else:
            employee = Employee(created_by_id=current_user.id)
            form.populate_obj(employee)
            db.session.add(employee)
            db.session.commit()
            flash(f"{employee.full_name} enrolled.", "success")
            return redirect(url_for("employees.detail", employee_id=employee.id))
    return render_template("employees/new.html", form=form, duplicates=duplicates)


@employees_bp.route("/<int:employee_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def edit(employee_id):
    employee = db.session.get(Employee, employee_id)
    if not employee:
        flash("Employee not found.", "danger")
        return redirect(url_for("employees.index"))
    if employee.is_non_employee_placeholder:
        flash("The Charge to Office record is system-managed and can't be edited.", "danger")
        return redirect(url_for("employees.detail", employee_id=employee.id))

    form = EmployeeForm(obj=employee)
    duplicates = []
    if form.validate_on_submit():
        duplicates = _find_possible_duplicates(form, exclude_id=employee.id)
        if duplicates and request.form.get("confirm_duplicate") != "1":
            flash(
                "Another active employee with this exact name already exists -- check the list below. "
                "If this is genuinely correct, submit again to save anyway.",
                "warning",
            )
        else:
            # A rate/name/position change here never touches any existing
            # claim's frozen tax_snapshot -- see app/tax.py's freeze policy.
            # It only changes what recalc_employee_year uses for this
            # employee's next NEW claim onward.
            form.populate_obj(employee)
            db.session.commit()
            flash(f"{employee.full_name}'s record was updated.", "success")
            return redirect(url_for("employees.detail", employee_id=employee.id))
    return render_template("employees/edit.html", form=form, employee=employee, duplicates=duplicates)


@employees_bp.route("/<int:employee_id>/retire", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def retire(employee_id):
    employee = db.session.get(Employee, employee_id)
    if not employee:
        flash("Employee not found.", "danger")
        return redirect(url_for("employees.index"))
    if employee.is_non_employee_placeholder:
        # Retiring wouldn't actually stop anything -- get_office_placeholder
        # looks this record up directly by its own flag, bypassing the
        # retired/active check active_query() applies to everyone else.
        flash("The Charge to Office record can't be retired -- it's excluded from every employee picker already.", "danger")
        return redirect(url_for("employees.detail", employee_id=employee.id))
    employee.retired_at = datetime.utcnow()
    employee.retired_by_id = current_user.id
    db.session.commit()
    flash(f"{employee.full_name} has been retired. Their history stays intact, but they can no longer be selected on new claims.", "success")
    return redirect(url_for("employees.detail", employee_id=employee.id))


@employees_bp.route("/<int:employee_id>/reactivate", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def reactivate(employee_id):
    employee = db.session.get(Employee, employee_id)
    if not employee:
        flash("Employee not found.", "danger")
        return redirect(url_for("employees.index"))
    employee.retired_at = None
    employee.retired_by_id = None
    db.session.commit()
    flash(f"{employee.full_name} has been reactivated.", "success")
    return redirect(url_for("employees.detail", employee_id=employee.id))


def _employee_history_counts(employee, prescriptions=None):
    """(claim_count, rx_count, adjustment_count) -- any of these being
    nonzero means permanently deleting this employee would corrupt
    historical records (see the 3 FK references onto employees.id: Claim,
    Prescription, BenefitAdjustment), so delete() must refuse and
    detail.html must not even offer the button. Pass prescriptions (a
    pre-fetched list) when the caller already has one -- detail() loads the
    employee's full prescription list anyway, so re-counting it with a
    second query would be a pure wasted round trip."""
    return (
        len(employee.claims),
        len(prescriptions) if prescriptions is not None
        else Prescription.query.filter_by(employee_id=employee.id).count(),
        BenefitAdjustment.query.filter_by(employee_id=employee.id).count(),
    )


@employees_bp.route("/<int:employee_id>/delete", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def delete(employee_id):
    employee = db.session.get(Employee, employee_id)
    if not employee:
        flash("Employee not found.", "danger")
        return redirect(url_for("employees.index"))
    if employee.is_non_employee_placeholder:
        # Deleting it while empty wouldn't corrupt anything (get_office_placeholder
        # just creates a fresh one on the next Chargeable to Office claim), but
        # there's no legitimate reason to delete a system-managed reserved record.
        flash("The Charge to Office record is system-managed and can't be deleted.", "danger")
        return redirect(url_for("employees.detail", employee_id=employee.id))

    claim_count, rx_count, adjustment_count = _employee_history_counts(employee)
    if claim_count or rx_count or adjustment_count:
        # Named individually rather than always saying "claim(s)" -- a
        # Medical prescription can now exist with zero claims against it
        # (registered for a future claim, never actually charged), so
        # rx_count alone can be the only nonzero figure here.
        parts = []
        if claim_count:
            parts.append(f"{claim_count} claim(s)")
        if rx_count:
            parts.append(f"{rx_count} prescription(s)")
        if adjustment_count:
            parts.append(f"{adjustment_count} benefit adjustment(s)")
        flash(
            f"{employee.full_name} can't be permanently deleted -- they have {', '.join(parts)} on file, "
            "which would corrupt those historical records. Retire them instead to block future use while "
            "keeping their history intact.",
            "danger",
        )
        return redirect(url_for("employees.detail", employee_id=employee.id))

    name = employee.full_name
    db.session.delete(employee)
    db.session.commit()
    flash(f"{name} was permanently deleted (had no claims on file).", "success")
    return redirect(url_for("employees.index"))


def _apply_adjustments_to_ledger(ledger, adjustments):
    """Layers each row's booked (non-cancelled) adjustment deltas on top of
    ledger_summary_for_employee's frozen figures, as '..._adjusted' keys
    added alongside (never replacing) the originals -- see app/tax.py's
    freeze policy for why the underlying figures themselves stay untouched.

    available_adjusted (top-level, alongside the existing top-level
    ceiling/available) DOES move, unlike tax_adjusted/net_adjusted:
    Ceiling minus this year's adjusted Net+Tax, i.e. a posted adjustment IS
    treated as having actually consumed (or freed up) ceiling room, on top
    of whatever the claim's own frozen figures already consumed. Only a
    CURRENT-year-bucket claim's delta counts -- a prior-year-charged claim's
    adjustment affects an EARLIER year's ceiling, not this row's, matching
    how Ceiling/Available already only reflect this year's own consumption.
    None wherever ceiling itself is None (Medical Allowance has none).

    adjustments must be the same list already scoped to this employee/year
    (see detail() below) -- a cancelled entry is skipped here same as it's
    excluded from detect_adjustment_gaps' exclude_pairs elsewhere.

    A claim can carry at most one non-cancelled adjustment PER KIND (cash,
    tax-only) -- see create_adjustment's same-kind duplicate check -- so a
    single claim can have two live adjustments at once. Both always measure
    frozen_* from the claim's one-time, never-rewritten tax_snapshot, NOT
    from each other, because detect_adjustment_gaps always does a complete
    fresh recompute of the whole shared pool/ceiling group every time it
    runs -- so whichever adjustment was booked LATEST already fully
    supersedes any earlier one for the same claim (its fresh_* reflects
    everything the earlier one captured, plus whatever changed since).
    Summing every adjustment's delta would double-count that overlap, so
    only the latest non-cancelled adjustment per claim is ever applied."""
    if not ledger:
        return
    for bucket_name in ("current_year", "prior_year"):
        for row in ledger["by_type"].values():
            row[bucket_name]["tax_adjusted"] = row[bucket_name]["tax"]
            row[bucket_name]["net_adjusted"] = row[bucket_name]["net"]
        sg_bucket = ledger["shared_group_totals"][bucket_name]
        sg_bucket["tax_adjusted"] = sg_bucket["tax"]
        sg_bucket["net_adjusted"] = sg_bucket["net"]

    # Running total of this-year ceiling consumption ADDED by adjustments
    # (net delta + tax delta together, i.e. the full gross swing) -- kept
    # apart from tax_adjusted/net_adjusted above since only a CURRENT-year
    # claim's delta belongs here (see available_adjusted below).
    ceiling_deltas = {value: 0.0 for value in ledger["by_type"]}
    sg_ceiling_delta = 0.0

    latest_by_claim = {}
    for a in adjustments:
        if a.status == AdjustmentStatus.CANCELLED.value:
            continue
        existing = latest_by_claim.get(a.claim_id)
        if existing is None or a.created_at > existing.created_at:
            latest_by_claim[a.claim_id] = a

    for a in latest_by_claim.values():
        claim = a.claim
        row = ledger["by_type"].get(claim.benefit_type)
        if not row:
            continue
        bucket_name = "prior_year" if claim.is_prior_year_charge else "current_year"
        # Rounded to the centavo before being added -- otherwise summing
        # several claims' float deltas can leave a ~1e-11 residual that
        # makes an unchanged row's adjusted_cell (workspace.html) spuriously
        # compare as "different" and highlight even though nothing changed.
        tax_delta = round(float(a.fresh_tax_amount) - float(a.frozen_tax_amount), 2)
        net_delta = round(float(a.fresh_net_reimbursable) - float(a.frozen_net_reimbursable), 2)
        row[bucket_name]["tax_adjusted"] = round(row[bucket_name]["tax_adjusted"] + tax_delta, 2)
        row[bucket_name]["net_adjusted"] = round(row[bucket_name]["net_adjusted"] + net_delta, 2)
        if claim.benefit_type in SHARED_GROUP:
            sg_bucket = ledger["shared_group_totals"][bucket_name]
            sg_bucket["tax_adjusted"] = round(sg_bucket["tax_adjusted"] + tax_delta, 2)
            sg_bucket["net_adjusted"] = round(sg_bucket["net_adjusted"] + net_delta, 2)
        if bucket_name == "current_year":
            ceiling_deltas[claim.benefit_type] += tax_delta + net_delta
            if claim.benefit_type in SHARED_GROUP:
                sg_ceiling_delta += tax_delta + net_delta

    for value, row in ledger["by_type"].items():
        row["available_adjusted"] = (
            round(row["available"] - ceiling_deltas[value], 2) if row["available"] is not None else None
        )
    sg = ledger["shared_group_totals"]
    sg["available_adjusted"] = round(sg["available"] - sg_ceiling_delta, 2) if sg["available"] is not None else None


def _money(value):
    return f"{value:,.2f}" if value is not None else ""


def _medicine_search_data(prescription_groups):
    """One plain dict per prescription item (with every charge ever made
    against it) for the Prescription Registry's Search Medicine box, which
    filters and groups them client-side by medicine name. Available/Fully
    Claimed come straight from PrescriptionItem (charges on a cancelled
    claim never count, same as everywhere else); cancelled claims' charges
    are still listed in the history, flagged by their claim status, so the
    full trail is visible. Only display strings/URLs -- the page builds its
    markup with textContent, never innerHTML."""
    data = []
    for rx, items in prescription_groups:
        for item in items:
            charges = []
            for charge in sorted(item.charges, key=lambda c: (c.claim.prepared_at or datetime.min, c.id), reverse=True):
                claim = charge.claim
                charges.append({
                    "claim_url": url_for("claims.detail", claim_id=claim.id),
                    "form_number": claim.form_number or f"#{claim.id}",
                    "status": claim.status,
                    "filed": claim.prepared_at.strftime("%Y-%m-%d") if claim.prepared_at else "",
                    "invoice_number": charge.invoice_number or "",
                    "invoice_date": charge.invoice_date.strftime("%Y-%m-%d") if charge.invoice_date else "",
                    "brand": charge.brand or "",
                    "quantity": str(charge.quantity_claimed) if charge.quantity_claimed is not None else "",
                    "amount": _money(charge.amount),
                })
            available = item.available_quantity
            data.append({
                "particulars": item.particulars,
                "control_number": rx.control_number or "",
                "date_issued": rx.date_issued.strftime("%Y-%m-%d") if rx.date_issued else "",
                "dosage": (f"{item.dosage_per_day} {item.dosage_unit}(s)/day" if item.dosage_per_day is not None else ""),
                "period": (f"{item.prescribed_period_days} days" if item.prescribed_period_days else ""),
                "is_maintenance": bool(item.is_maintenance),
                "unit": item.max_quantity_unit or "",
                "max_quantity": _money(item.max_quantity),
                "availed": _money(item.availed_quantity),
                "available": _money(available),
                "has_limit": item.max_quantity is not None,
                "fully_claimed": item.max_quantity is not None and available is not None and available <= 0,
                "charges": charges,
            })
    return data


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

    # Chargeable-to-Office Hospital claims never touch the ceiling/pool (see
    # app/tax.py's carve-out), so they're deliberately excluded from `ledger`
    # above and shown here instead, in their own table.
    office_charged_claims = [
        c for c in history
        if c.benefit_type == BenefitType.HOSPITAL.value and c.is_chargeable_to_office and c.status != ClaimStatus.CANCELLED.value
    ]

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
    medicine_search_data = _medicine_search_data(prescription_groups)
    can_delete = not any(_employee_history_counts(employee, prescriptions=prescriptions))

    # Scoped to whatever claims are already showing in Claim History above
    # (same year); never rewrites those claims' own figures (see app/tax.py's
    # freeze policy). Layered onto `ledger`'s Tax/Net as a parallel
    # "..._adjusted" figure instead (see _apply_adjustments_to_ledger) so
    # both the originally-frozen and the corrected totals stay visible --
    # Ceiling/Available above are untouched by this, they still read the
    # original frozen chain.
    #
    # Restricted to Admin/Tax Compliance Officer, same as every other
    # adjustment-related surface (the Claims Workspace Adjustments tab, the
    # Dashboard KPI, and every adjustment print/batch route) -- built only
    # for those roles so the reason text/figures never reach this page's
    # context (and therefore its rendered HTML) for anyone else, not just
    # hidden by the template.
    can_view_adjustments = current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
    adjustments = (
        BenefitAdjustment.query
        .filter(BenefitAdjustment.claim_id.in_([c.id for c in history]))
        .order_by(BenefitAdjustment.created_at.desc())
        .all()
    ) if history and can_view_adjustments else []
    if can_view_adjustments:
        _apply_adjustments_to_ledger(ledger, adjustments)

    # Medical/Hospital/HMO Premium's shared "Available" figure is tax-
    # inclusive (net + tax together, see app.tax's MEDICAL/HOSPITAL branch),
    # so it overstates what a claim against it would actually net the
    # employee. Converted here via the same g_max derivation the New Claim
    # form's own reference box uses, so both places agree. Optical/Dental/
    # Medical Allowance aren't converted -- their own ceilings are already
    # shown in the same gross/tax/net terms their claims themselves use
    # (see _available_balance_for_employee_year), and no equivalent
    # net-of-tax transform exists for them elsewhere in the app either.
    shared_available_net_of_tax = None
    if ledger:
        sg = ledger["shared_group_totals"]
        shared_available_gross = sg.get("available_adjusted", sg["available"])
        shared_available_net_of_tax = _net_of_tax_available(
            shared_available_gross,
            ledger["summary"]["deminimis_pool_remaining"],
            employee.tax_rate,
        )

    return render_template(
        "employees/detail.html",
        employee=employee,
        ledger=ledger,
        shared_available_net_of_tax=shared_available_net_of_tax,
        year=year,
        can_view_adjustments=can_view_adjustments,
        claim_years=claim_years,
        history=history,
        config=config,
        prescription_groups=prescription_groups,
        medicine_search_data=medicine_search_data,
        can_delete=can_delete,
        office_charged_claims=office_charged_claims,
        adjustments=adjustments,
        add_item_form=AddPrescriptionItemForm(),
    )
