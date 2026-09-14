import calendar
import csv
import io
from datetime import datetime

from flask import Blueprint, render_template, request, Response
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload

from app.models import (
    Role, Employee, BenefitConfig, BenefitType, Claim, ClaimStatus,
    BenefitAdjustment, AdjustmentStatus, FormSignatories, FormSignatoryCategory,
)
from app.utils import roles_required, current_year
from app.audit_trail import build_audit_trail
from app.tax import ledger_summary_for_employee

reports_bp = Blueprint("reports", __name__, url_prefix="/reports")

MONTH_NAMES = [calendar.month_name[i] for i in range(1, 13)]

# Per-benefit-type sub-metrics shown as columns, split into the two blocks the
# printable form lays out as separate tables so each one stays narrow enough
# to actually fit a physical sheet -- see employee_benefit_summary_print.html.
SNAPSHOT_METRICS = ("claimed", "remaining_balance", "tax")
PERIOD_METRICS = ("month_benefit", "month_tax", "ytd_benefit", "ytd_tax")

# Medical, Hospital, and HMO Premium draw on ONE combined reimbursement
# ceiling (app/tax.py's SHARED_GROUP) -- unlike Optical/Dental (each with
# their own ceiling) or Medical Allowance (no ceiling at all), a per-type
# "Remaining Balance" for any one of these three is not independently
# meaningful, since capping happens against the shared pool in posting
# order regardless of which of the three actually consumed it. So this
# trio gets its own Benefit/Tax-only column pair each, plus ONE combined
# summary block (Total Benefit / Total Ceiling / Total Tax) instead of a
# per-type Remaining Balance -- see the Section 1 tables below.
SHARED_GROUP_TYPES = ("medical", "hospital", "hmo_premium")


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _build_employee_benefit_matrix(year, month):
    """Pivoted version of the benefit summary: one row per employee, with
    every benefit type getting its own column group -- rather than one row
    per (employee, benefit type). Every type is always a column, whether or
    not anyone actually used it in `year`, the same "always show" treatment
    already applied to employee rows below (a zero-activity employee still
    gets a row of dashes rather than being left off entirely).

    Claimed/Remaining Balance/Tax are the whole-year snapshot (same figures
    as the Employee Ledger, via ledger_summary_for_employee's frozen
    per-claim tax_snapshot data); Ceiling is constant per benefit type/year
    (a policy figure, not employee-specific) so it's returned once per
    active type rather than repeated on every row. Month/Year-to-Date
    figures are summed straight from each claim's own frozen tax_snapshot,
    filtered by the calendar month it was actually filed in (prepared_at) --
    'To Date' means January through the selected month, inclusive.

    Returns (active_types, employee_rows, grand_total, config, shared_ceiling):
    - active_types: ordered list of {value, label, ceiling} dicts, in the
      app's usual benefit-priority order. Medical Allowance has no ceiling
      of its own in this model (ceiling is None), so it carries no
      Remaining Balance at all -- callers should skip that column for any
      type where ceiling is None rather than showing an always-empty one.
    - employee_rows: list of {employee, by_type: {value: {metric: number}},
      overall: {period metric: number}, shared_group: {benefit, tax}} -- a
      benefit type absent from an employee's by_type dict means no activity
      for them that year, render as an em dash. `overall` is the Month/
      Tax/YTD figures summed ACROSS every benefit type for that employee;
      `shared_group` is just Medical+Hospital+HMO Premium's Benefit/Tax
      combined (see SHARED_GROUP_TYPES above).
    - grand_total: {value: {metric: sum}} across all employees, plus an
      "_overall" key summing every type together per metric (matches each
      row's own `overall`, just company-wide), and a "_shared_group" key
      matching each row's own `shared_group`, company-wide.
    - shared_ceiling: the one combined Medical+Hospital+HMO Premium ceiling
      for this year (config.shared_medical_hospital_hmo_ceiling), or None
      if none of the three had any activity this year at all.
    """
    config = BenefitConfig.query.filter_by(effective_year=year).first()
    if not config:
        return [], [], {}, config, None

    # Every real employee is listed, whether or not they claimed anything
    # this year -- a zero-activity row is still useful for a company-wide
    # headcount view, and is exactly as informative as a populated one for
    # spotting who hasn't filed. The reserved "Charge to Office" placeholder
    # isn't a real employee and never carries personal benefit activity (see
    # Employee.get_office_placeholder), so it's excluded here the same way
    # every other employee picker in the app excludes it.
    employees = Employee.query.filter(
        Employee.is_non_employee_placeholder.is_(False)
    ).order_by(Employee.surname, Employee.first_name).all()
    labels = dict(BenefitType.choices())
    # Every benefit type is always a column, whether or not anyone actually
    # used it this year -- same "always show" philosophy already applied to
    # employee rows below, so the report's shape stays predictable year over
    # year instead of a type like HMO Premium quietly vanishing the moment
    # nobody happens to have claimed it. A per-employee cell still reads as
    # "--" for a type that specific employee has no activity in (see
    # type_row["count"] == 0 below) -- this only affects whether the type
    # gets a column at all, not whether any one row's cell is populated.
    active_type_values = {bt.value for bt in BenefitType}
    employee_rows = []

    for employee in employees:
        summary = ledger_summary_for_employee(employee, year, config)
        by_type_summary = summary["by_type"]
        year_claims = [
            c for c in employee.claims
            if c.reporting_year == year and c.status != ClaimStatus.CANCELLED.value and c.prepared_at
        ]

        employee_by_type = {}
        for bt in BenefitType:
            type_row = by_type_summary[bt.value]
            if type_row["count"] == 0:
                continue

            month_benefit = month_tax = 0.0
            ytd_benefit = ytd_tax = 0.0
            for c in year_claims:
                if c.benefit_type != bt.value:
                    continue
                snap = c.tax_snapshot or {}
                net = snap.get("net_reimbursable", 0.0)
                tax = snap.get("tax_amount", 0.0)
                if c.prepared_at.month == month:
                    month_benefit += net
                    month_tax += tax
                if c.prepared_at.month <= month:
                    ytd_benefit += net
                    ytd_tax += tax

            employee_by_type[bt.value] = {
                "claim_count": type_row["count"],
                "claimed": type_row["ceiling_consumed"],
                "remaining_balance": type_row["available"],
                "tax": type_row["tax"],
                "month_benefit": month_benefit,
                "month_tax": month_tax,
                "ytd_benefit": ytd_benefit,
                "ytd_tax": ytd_tax,
            }

        # Always append a row, even with zero activity (an empty by_type
        # dict) -- sum() over an empty dict's values is just 0.0, so overall/
        # shared_group naturally come out zeroed rather than needing a
        # special case. Every active_types column already renders an em
        # dash for a benefit type absent from by_type, so a no-activity
        # employee just reads as a row of dashes, exactly as intended.
        overall = {m: sum((v.get(m) or 0.0) for v in employee_by_type.values()) for m in PERIOD_METRICS}
        shared_group = {
            "benefit": sum(employee_by_type[bt]["claimed"] for bt in SHARED_GROUP_TYPES if bt in employee_by_type),
            "tax": sum(employee_by_type[bt]["tax"] for bt in SHARED_GROUP_TYPES if bt in employee_by_type),
        }
        employee_rows.append({
            "employee": employee, "by_type": employee_by_type, "overall": overall, "shared_group": shared_group,
        })

    # Ceiling is a policy figure straight off BenefitConfig, not
    # employee-specific -- same mapping tax.py's ledger_summary_for_employee
    # uses internally, computed once here rather than per employee.
    type_ceilings = {
        BenefitType.OPTICAL.value: config.optical_ceiling,
        BenefitType.DENTAL.value: config.dental_ceiling,
        BenefitType.MEDICAL.value: config.shared_medical_hospital_hmo_ceiling,
        BenefitType.HOSPITAL.value: config.shared_medical_hospital_hmo_ceiling,
        BenefitType.HMO_PREMIUM.value: config.shared_medical_hospital_hmo_ceiling,
    }
    active_types = [
        {"value": bt.value, "label": labels[bt.value], "ceiling": type_ceilings.get(bt.value)}
        for bt in BenefitType if bt.value in active_type_values
    ]

    all_metrics = SNAPSHOT_METRICS + PERIOD_METRICS
    grand_total = {t["value"]: {m: 0.0 for m in all_metrics} for t in active_types}
    grand_total["_overall"] = {m: 0.0 for m in all_metrics}
    grand_total["_shared_group"] = {"benefit": 0.0, "tax": 0.0}
    for row in employee_rows:
        for bt_value, metrics in row["by_type"].items():
            for m in all_metrics:
                val = metrics.get(m) or 0.0
                grand_total[bt_value][m] += val
                grand_total["_overall"][m] += val
        grand_total["_shared_group"]["benefit"] += row["shared_group"]["benefit"]
        grand_total["_shared_group"]["tax"] += row["shared_group"]["tax"]

    shared_active = any(t["value"] in SHARED_GROUP_TYPES for t in active_types)
    shared_ceiling = float(config.shared_medical_hospital_hmo_ceiling) if shared_active else None

    return active_types, employee_rows, grand_total, config, shared_ceiling


def _build_adjustments_and_excess_report(year):
    """Two related but distinct pictures for `year`:

    excess_claims -- every non-cancelled claim whose frozen tax_snapshot
    posted MORE than the employee's ceiling actually allowed (see
    excess_over_ceiling, computed in app.tax and already surfaced on the
    Employee Ledger). Each one is tagged with what's actually been done
    about it: a booked, non-cancelled cash adjustment means the excess was
    genuinely paid out ("Reimbursed" -- only possible for Optical/Dental,
    per app.tax's Rule A); a booked tax-only adjustment means the
    withholding tax was corrected but no cash moved ("Tax-Corrected", the
    Medical/Hospital/HMO Rule B case); no adjustment at all yet means it's
    still an open gap ("Unreimbursed / Pending"). A claim can in principle
    have both kinds booked (they're independent per create_adjustment's own
    duplicate check) -- Reimbursed takes priority in that case, since it's
    the more complete outcome.

    adjustments -- every BenefitAdjustment actually booked against `year`
    (BenefitAdjustment.claim_year, not the claim's filing date), cash and
    tax-only alike, whatever their current status -- the flip side of the
    same picture: not just which claims still have open gaps, but what's
    already been recorded to close them.

    Returns (excess_claims, excess_total, adjustments, adjustment_totals).
    """
    # claim_year (the benefit year the claim is charged against, i.e.
    # effective_ceiling_year), not reporting_year (filing date) -- excess_over_ceiling
    # is a property of which year's ceiling governed the claim, matching how
    # this report's own "Benefit Year" label and Section 1's snapshot (via
    # ledger_summary_for_employee) are both scoped.
    year_claims = (
        Claim.query.options(joinedload(Claim.employee))
        .filter(Claim.claim_year == year, Claim.status != ClaimStatus.CANCELLED.value)
        .all()
    )
    labels = dict(BenefitType.choices())

    claim_ids = [c.id for c in year_claims]
    adjustments_by_claim = {}
    if claim_ids:
        for a in BenefitAdjustment.query.filter(
            BenefitAdjustment.claim_id.in_(claim_ids),
            BenefitAdjustment.status != AdjustmentStatus.CANCELLED.value,
        ).all():
            adjustments_by_claim.setdefault(a.claim_id, []).append(a)

    excess_claims = []
    excess_total = 0.0
    for claim in year_claims:
        snap = claim.tax_snapshot or {}
        excess = snap.get("excess_over_ceiling") or 0.0
        if excess <= 0:
            continue
        claim_adjustments = adjustments_by_claim.get(claim.id, [])
        cash_adj = next((a for a in claim_adjustments if not a.is_tax_only), None)
        tax_only_adj = next((a for a in claim_adjustments if a.is_tax_only), None)
        if cash_adj:
            status_label = f"Reimbursed ({cash_adj.display_status})"
            status_class = "good"
        elif tax_only_adj:
            status_label = f"Tax-Corrected — Not Reimbursed ({tax_only_adj.display_status})"
            status_class = "gold"
        else:
            status_label = "Unreimbursed / Pending"
            status_class = "warn"
        excess_claims.append({
            "claim": claim,
            "employee": claim.employee,
            "benefit_label": labels.get(claim.benefit_type, claim.benefit_type),
            "gross_claimed": snap.get("gross_claimed") or 0.0,
            "net_reimbursable": snap.get("net_reimbursable") or 0.0,
            "excess_over_ceiling": excess,
            "status_label": status_label,
            "status_class": status_class,
        })
        excess_total += excess
    excess_claims.sort(key=lambda r: (r["employee"].surname, r["employee"].first_name))

    adjustments = (
        BenefitAdjustment.query.options(joinedload(BenefitAdjustment.employee), joinedload(BenefitAdjustment.claim))
        .filter_by(claim_year=year)
        .order_by(BenefitAdjustment.created_at.desc())
        .all()
    )
    adjustment_totals = {
        "reimbursable": sum(float(a.adjustment_amount) for a in adjustments if not a.is_tax_only and a.adjustment_amount > 0 and a.status != AdjustmentStatus.CANCELLED.value),
        "chargeable": sum(-float(a.adjustment_amount) for a in adjustments if not a.is_tax_only and a.adjustment_amount < 0 and a.status != AdjustmentStatus.CANCELLED.value),
        "tax_only_count": sum(1 for a in adjustments if a.is_tax_only and a.status != AdjustmentStatus.CANCELLED.value),
        "cancelled_count": sum(1 for a in adjustments if a.status == AdjustmentStatus.CANCELLED.value),
    }

    return excess_claims, excess_total, adjustments, adjustment_totals


@reports_bp.route("/audit-trail")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.AUDIT.value)
def audit_trail():
    start_date = _parse_date(request.args.get("start_date"))
    end_date = _parse_date(request.args.get("end_date"))
    events = build_audit_trail(start_date, end_date)
    return render_template(
        "reports/audit_trail.html", events=events,
        start_date=request.args.get("start_date", ""),
        end_date=request.args.get("end_date", ""),
    )


@reports_bp.route("/audit-trail/csv")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.AUDIT.value)
def audit_trail_csv():
    start_date = _parse_date(request.args.get("start_date"))
    end_date = _parse_date(request.args.get("end_date"))
    events = build_audit_trail(start_date, end_date)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Timestamp", "Actor", "Role", "Action", "Entity", "Details"])
    for e in events:
        writer.writerow([
            e["timestamp"].strftime("%Y-%m-%d %H:%M:%S") if e["timestamp"] else "",
            e["actor"], e["actor_role"], e["action"], e["entity"], e["details"],
        ])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=audit_trail.csv"},
    )


def _report_year_month():
    year = request.args.get("year", type=int) or current_year()
    month = request.args.get("month", type=int) or datetime.utcnow().month
    if month not in range(1, 13):
        month = datetime.utcnow().month
    return year, month


REPORT_TYPES = {
    "summary": "Benefit Summary Report",
    "activity": "Benefit Activity Report",
    "adjustments": "Adjustments & Excess Benefit Claims Report",
}
REPORT_TYPE_DESCRIPTIONS = {
    "summary": (
        "One row per employee, one column group per benefit type actually used that year -- claimed amount, "
        "remaining balance, and tax. A year-end balance sheet, not an activity log."
    ),
    "activity": (
        "The selected month's and year-to-date totals, combined across every benefit type, one row per employee -- "
        "this month's transactions plus a running year-to-date total."
    ),
    "adjustments": (
        "Every claim that posted more than its ceiling allowed for the year, tagged Reimbursed / Tax-Corrected / "
        "Unreimbursed, plus every Adjustment booked that year. Admin/Tax Compliance Officer only."
    ),
}


@reports_bp.route("/employee-benefits")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_summary():
    """Doubles as the Reports hub: a Report Type selector lets Preparer/
    Audit/Payroll/Admin/TCO switch between the three benefit reports
    without leaving this page, generating whichever one's selected into
    the Report Preview below -- Year (and, for Activity only, Month) drive
    it the same way each report's own standalone page always has.
    Adjustments & Excess stays Admin/TCO-only regardless of what's
    requested here, same restriction as its own direct route."""
    year, month = _report_year_month()
    is_admin_or_tco = current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
    report_type = request.args.get("report_type", "summary")
    if report_type not in REPORT_TYPES or (report_type == "adjustments" and not is_admin_or_tco):
        report_type = "summary"

    context = {
        "report_type": report_type, "report_types": REPORT_TYPES,
        "report_description": REPORT_TYPE_DESCRIPTIONS[report_type],
        "is_admin_or_tco": is_admin_or_tco,
        "year": year, "month": month, "month_names": MONTH_NAMES,
    }
    if report_type == "adjustments":
        excess_claims, excess_total, adjustments, adjustment_totals = _build_adjustments_and_excess_report(year)
        context.update(
            excess_claims=excess_claims, excess_total=excess_total,
            adjustments=adjustments, adjustment_totals=adjustment_totals,
        )
    else:
        active_types, employee_rows, grand_total, config, shared_ceiling = _build_employee_benefit_matrix(year, month)
        context.update(
            active_types=active_types, employee_rows=employee_rows, grand_total=grand_total, config=config,
            shared_ceiling=shared_ceiling, shared_group_types=SHARED_GROUP_TYPES,
        )
    return render_template("reports/employee_benefit_summary.html", **context)


@reports_bp.route("/employee-benefits/print")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_summary_print():
    year, month = _report_year_month()
    active_types, employee_rows, grand_total, config, shared_ceiling = _build_employee_benefit_matrix(year, month)
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.PAYROLL)
    return render_template(
        "reports/employee_benefit_summary_print.html",
        active_types=active_types, employee_rows=employee_rows, grand_total=grand_total, config=config,
        shared_ceiling=shared_ceiling, shared_group_types=SHARED_GROUP_TYPES,
        year=year, month=month, month_names=MONTH_NAMES, signatories=signatories,
    )


@reports_bp.route("/employee-benefits/activity")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_activity():
    """Split out from the Benefit Summary Report's old combined "Section 2" --
    the selected month's and year-to-date totals across every benefit type
    combined, one row per employee, as its own focused report rather than a
    second table stacked under the by-type snapshot."""
    year, month = _report_year_month()
    active_types, employee_rows, grand_total, config, shared_ceiling = _build_employee_benefit_matrix(year, month)
    return render_template(
        "reports/employee_benefit_activity.html",
        employee_rows=employee_rows, grand_total=grand_total, config=config,
        year=year, month=month, month_names=MONTH_NAMES,
    )


@reports_bp.route("/employee-benefits/activity/print")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_activity_print():
    year, month = _report_year_month()
    active_types, employee_rows, grand_total, config, shared_ceiling = _build_employee_benefit_matrix(year, month)
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.PAYROLL)
    return render_template(
        "reports/employee_benefit_activity_print.html",
        employee_rows=employee_rows, grand_total=grand_total, config=config,
        year=year, month=month, month_names=MONTH_NAMES, signatories=signatories,
    )


@reports_bp.route("/employee-benefits/activity/csv")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_activity_csv():
    year, month = _report_year_month()
    _active_types, employee_rows, grand_total, _config, _shared_ceiling = _build_employee_benefit_matrix(year, month)
    month_label = MONTH_NAMES[month - 1]

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "Employee", f"{month_label} Total Benefit Claimed", f"{month_label} Total Tax Charged",
        "Year to Date Total Benefit Claimed", "Year to Date Total Tax Charged",
    ])
    for row in employee_rows:
        overall = row["overall"]
        writer.writerow([
            row["employee"].full_name,
            overall["month_benefit"], overall["month_tax"], overall["ytd_benefit"], overall["ytd_tax"],
        ])
    overall_total = grand_total.get("_overall", {})
    writer.writerow([
        "GRAND TOTAL",
        overall_total.get("month_benefit", 0), overall_total.get("month_tax", 0),
        overall_total.get("ytd_benefit", 0), overall_total.get("ytd_tax", 0),
    ])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=employee_benefit_activity_{year}_{month:02d}.csv"},
    )


@reports_bp.route("/employee-benefits/csv")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value, Role.PAYROLL.value, Role.AUDIT.value)
def employee_benefit_summary_csv():
    year, month = _report_year_month()
    active_types, employee_rows, grand_total, _config, shared_ceiling = _build_employee_benefit_matrix(year, month)
    month_label = MONTH_NAMES[month - 1]

    buffer = io.StringIO()
    writer = csv.writer(buffer)

    header = ["Employee"]
    for t in active_types:
        if t["value"] in SHARED_GROUP_TYPES:
            # Medical/Hospital/HMO Premium share one ceiling -- a per-type
            # Remaining Balance isn't independently meaningful, so this
            # trio gets Benefit/Tax only; the shared ceiling and combined
            # totals are appended once after the whole type loop instead.
            header.append(f"{t['label']} - Benefit")
            header.append(f"{t['label']} - Tax")
            continue
        ceiling_note = f" (Ceiling {t['ceiling']})" if t["ceiling"] is not None else " (No Ceiling)"
        base = t["label"] + ceiling_note
        header.append(f"{base} - Claimed")
        if t["ceiling"] is not None:
            header.append(f"{base} - Remaining Balance")
        header.append(f"{base} - Tax")
    if shared_ceiling is not None:
        header += [
            "Total Medical and Hospital Reimbursement and HMO Premium - Benefit",
            "Total Ceiling", "Total Tax",
        ]
    header += [
        f"{month_label} Total Benefit Claimed", f"{month_label} Total Tax Charged",
        "Year to Date Total Benefit Claimed", "Year to Date Total Tax Charged",
    ]
    writer.writerow(header)

    for row in employee_rows:
        line = [row["employee"].full_name]
        for t in active_types:
            m = row["by_type"].get(t["value"])
            if t["value"] in SHARED_GROUP_TYPES:
                line.append(m["claimed"] if m else "")
                line.append(m["tax"] if m else "")
                continue
            if not m:
                line.append("")
                if t["ceiling"] is not None:
                    line.append("")
                line.append("")
                continue
            line.append(m["claimed"])
            if t["ceiling"] is not None:
                line.append(m["remaining_balance"] if m["remaining_balance"] is not None else "")
            line.append(m["tax"])
        if shared_ceiling is not None:
            sg = row["shared_group"]
            line += [sg["benefit"], shared_ceiling, sg["tax"]]
        overall = row["overall"]
        line += [overall["month_benefit"], overall["month_tax"], overall["ytd_benefit"], overall["ytd_tax"]]
        writer.writerow(line)

    total_line = ["GRAND TOTAL"]
    for t in active_types:
        gt = grand_total.get(t["value"], {})
        if t["value"] in SHARED_GROUP_TYPES:
            total_line.append(gt.get("claimed", 0))
            total_line.append(gt.get("tax", 0))
            continue
        total_line.append(gt.get("claimed", 0))
        if t["ceiling"] is not None:
            total_line.append("")
        total_line.append(gt.get("tax", 0))
    if shared_ceiling is not None:
        sg_total = grand_total.get("_shared_group", {})
        total_line += [sg_total.get("benefit", 0), shared_ceiling, sg_total.get("tax", 0)]
    overall_total = grand_total.get("_overall", {})
    total_line += [
        overall_total.get("month_benefit", 0), overall_total.get("month_tax", 0),
        overall_total.get("ytd_benefit", 0), overall_total.get("ytd_tax", 0),
    ]
    writer.writerow(total_line)

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=employee_benefit_summary_{year}_{month:02d}.csv"},
    )


@reports_bp.route("/adjustments-and-excess")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustments_and_excess():
    """New report, same Admin/TCO-only scope as the Adjustments workspace
    tab itself: which claims posted more than their ceiling allowed and
    whether that excess was ever actually reimbursed or tax-corrected, plus
    every Adjustment entry booked for the year, cash and tax-only alike."""
    year = request.args.get("year", type=int) or current_year()
    excess_claims, excess_total, adjustments, adjustment_totals = _build_adjustments_and_excess_report(year)
    return render_template(
        "reports/adjustments_and_excess.html",
        year=year, excess_claims=excess_claims, excess_total=excess_total,
        adjustments=adjustments, adjustment_totals=adjustment_totals,
    )


@reports_bp.route("/adjustments-and-excess/print")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustments_and_excess_print():
    year = request.args.get("year", type=int) or current_year()
    excess_claims, excess_total, adjustments, adjustment_totals = _build_adjustments_and_excess_report(year)
    signatories = FormSignatories.get_or_create(FormSignatoryCategory.PAYROLL)
    return render_template(
        "reports/adjustments_and_excess_print.html",
        year=year, excess_claims=excess_claims, excess_total=excess_total,
        adjustments=adjustments, adjustment_totals=adjustment_totals, signatories=signatories,
    )


@reports_bp.route("/adjustments-and-excess/csv")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def adjustments_and_excess_csv():
    year = request.args.get("year", type=int) or current_year()
    excess_claims, excess_total, adjustments, adjustment_totals = _build_adjustments_and_excess_report(year)

    buffer = io.StringIO()
    writer = csv.writer(buffer)

    writer.writerow([f"EXCESS OVER CEILING CLAIMS -- {year}"])
    writer.writerow([
        "Employee", "Benefit Type", "Control No.", "Gross Claimed", "Net Reimbursable",
        "Excess Over Ceiling", "Status",
    ])
    for row in excess_claims:
        writer.writerow([
            row["employee"].full_name, row["benefit_label"], row["claim"].form_number or "",
            row["gross_claimed"], row["net_reimbursable"], row["excess_over_ceiling"], row["status_label"],
        ])
    writer.writerow(["", "", "", "", "TOTAL EXCESS", excess_total, ""])
    writer.writerow([])

    writer.writerow([f"ADJUSTMENTS BOOKED -- {year}"])
    writer.writerow([
        "Date", "Employee", "Claim ID", "Kind", "Amount", "Status", "Reason",
    ])
    for a in adjustments:
        writer.writerow([
            a.created_at.strftime("%Y-%m-%d") if a.created_at else "",
            a.employee.full_name if a.employee else "",
            a.claim_id,
            "Tax-Only" if a.is_tax_only else "Cash",
            a.adjustment_amount,
            a.display_status,
            a.reason,
        ])
    writer.writerow([
        "", "", "", "Totals", "", f"Reimbursable {adjustment_totals['reimbursable']:.2f} / "
        f"Chargeable {adjustment_totals['chargeable']:.2f} / Tax-Only {adjustment_totals['tax_only_count']} / "
        f"Cancelled {adjustment_totals['cancelled_count']}", "",
    ])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=adjustments_and_excess_{year}.csv"},
    )
