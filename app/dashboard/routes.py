from collections import defaultdict
from datetime import datetime

from flask import Blueprint, render_template, request
from flask_login import login_required, current_user

from app.models import (
    Claim, BenefitType, ClaimStatus, CashAdvance, CashAdvanceStatus, Role, BenefitConfig,
    BenefitAdjustment, AdjustmentStatus, User, PayrollBatch,
)
from app.tax import ledger_summary_for_employee, detect_all_adjustment_gaps
from app.utils import current_year
from app.claims.routes import _group_claims_for_display

dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/dashboard")


@dashboard_bp.route("/")
@login_required
def index():
    year = request.args.get("year", type=int) or current_year()
    # Claims are grouped here by the year they were actually filed (reporting
    # year), not by claim_year (the benefit year) -- a claim filed late against
    # a prior year's ceiling still shows up under the year it was filed.
    # Cancelled (deleted) claims are excluded from totals entirely.
    claims = Claim.query.filter(
        Claim.prepared_at >= datetime(year, 1, 1),
        Claim.prepared_at < datetime(year + 1, 1, 1),
        Claim.status != ClaimStatus.CANCELLED.value,
    ).all()

    totals = {}
    for value, label in BenefitType.choices():
        totals[value] = {"label": label, "gross": 0.0, "tax": 0.0, "net": 0.0, "count": 0}

    for c in claims:
        gross = float(c.amount_claimed)
        snap = c.tax_snapshot
        tax = snap["tax_amount"] if snap else 0.0
        net = snap["net_reimbursable"] if snap else 0.0
        row = totals[c.benefit_type]
        row["gross"] += gross
        row["tax"] += tax
        row["net"] += net
        row["count"] += 1

    # Share of the "Benefit Category Breakdown" donut each category
    # represents -- computed off the same "gross" figure the donut's own
    # slices are sized by, so the percentage shown next to a slice always
    # matches its visual weight.
    total_gross_for_pct = sum(row["gross"] for row in totals.values())
    for row in totals.values():
        row["pct"] = (row["gross"] / total_gross_for_pct * 100) if total_gross_for_pct else 0.0

    # Same claims list as the yearly totals above, filtered down to one
    # calendar month at a time (by prepared_at, same reporting-month basis)
    # instead of collapsed into one yearly figure -- lets a monthly filing
    # pattern (e.g. a spike right before a deadline) show up without a
    # 12-columns-wide table. No month selected shows the whole year, same
    # figures as the totals table above.
    month_names = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ]
    selected_month = request.args.get("month", type=int)
    if selected_month not in range(1, 13):
        selected_month = None

    monthly = {}
    for value, label in BenefitType.choices():
        monthly[value] = {"label": label, "gross": 0.0, "tax": 0.0, "net": 0.0, "count": 0}

    for c in claims:
        if selected_month and c.prepared_at.month != selected_month:
            continue
        gross = float(c.amount_claimed)
        snap = c.tax_snapshot
        tax = snap["tax_amount"] if snap else 0.0
        net = snap["net_reimbursable"] if snap else 0.0
        row = monthly[c.benefit_type]
        row["gross"] += gross
        row["tax"] += tax
        row["net"] += net
        row["count"] += 1

    # Chart-ready aggregates for the KPI/chart row -- all derived from the
    # same `claims` list already fetched above, no extra queries.
    total_claims_count = sum(row["count"] for row in totals.values())
    total_net_reimbursed = sum(row["net"] for row in totals.values())

    # 4 broad status buckets (not the full workflow-stage list) for the
    # "Claims by Status" donut -- fine-grained per-queue counts still live
    # in needs_attention below for the actionable queue cards.
    status_breakdown = {"in_review": 0, "audited": 0, "payroll": 0, "paid": 0}
    for c in claims:
        # RETURNED (disapproved, sent back to the Preparer) folds into
        # "in_review" -- it's still awaiting further action, not paid or
        # locked, same as SUBMITTED/CHECKED. Without this, a returned claim
        # (counted in total_claims_count above) fell through every bucket
        # here, undercounting this donut chart against that KPI card.
        if c.status in (ClaimStatus.SUBMITTED.value, ClaimStatus.CHECKED.value, ClaimStatus.RETURNED.value):
            status_breakdown["in_review"] += 1
        elif c.status == ClaimStatus.AUDITED.value:
            status_breakdown["audited"] += 1
        elif c.status == ClaimStatus.PAYROLL_GENERATED.value:
            status_breakdown["payroll"] += 1
        elif c.status in (ClaimStatus.PAID.value, ClaimStatus.CLOSED.value):
            status_breakdown["paid"] += 1

    # Average total processing time (filing to paid/closed), and average
    # per-reviewer turnaround once a claim actually reaches their queue --
    # Checker: from when it most recently entered their queue to their
    # check; Auditor: from when it most recently entered CHECKED to their
    # audit approval. "Most recently entered" (not always
    # prepared_at/checked_at) matters because checker_review/audit_review
    # unconditionally re-stamp checked_at/audited_at on every submission,
    # including a re-check after a revert -- using the raw timestamp would
    # then measure "time since original filing" instead of "this
    # reviewer's actual turnaround on this visit".
    # submitted_stage_reentered_at/checked_stage_reentered_at (see
    # _bank_and_reenter_stage in app/claims/routes.py) already track
    # exactly that re-entry point for the same reason _ClaimEntry.
    # stage_days needs it, so reuse them here.
    closed_claims = [
        c for c in claims
        if c.status in (ClaimStatus.PAID.value, ClaimStatus.CLOSED.value) and c.prepared_at and c.closed_at
    ]
    avg_processing_days = (
        round(sum(max(0, (c.closed_at - c.prepared_at).days) for c in closed_claims) / len(closed_claims), 1)
        if closed_claims else None
    )

    # Same "filing to paid" idea as avg_processing_days above, but for a
    # payroll batch's own Mark Paid step (generated_at -> paid_at). Filtered
    # by the same reporting year as everything else on this page, keyed off
    # generated_at (when the clock started) so a batch generated late one
    # year but paid early the next still counts toward the year it began
    # in. Broken down per Cashier below (who actually marked it paid),
    # folded into the same Average Days per Reviewer table as an extra
    # column rather than its own separate card.
    payroll_batches = PayrollBatch.query.filter(
        PayrollBatch.generated_at >= datetime(year, 1, 1),
        PayrollBatch.generated_at < datetime(year + 1, 1, 1),
        PayrollBatch.status == "final",
    ).all()
    paid_batches = [b for b in payroll_batches if b.generated_at and b.paid_at]

    cash_advances = CashAdvance.query.filter(
        CashAdvance.prepared_at >= datetime(year, 1, 1),
        CashAdvance.prepared_at < datetime(year + 1, 1, 1),
        CashAdvance.status == CashAdvanceStatus.LIQUIDATED.value,
    ).all()
    liquidated_advances = [a for a in cash_advances if a.prepared_at and a.liquidated_at]
    avg_liquidation_turnaround_days = (
        round(
            sum(max(0, (a.liquidated_at - a.prepared_at).days) for a in liquidated_advances)
            / len(liquidated_advances), 1,
        )
        if liquidated_advances else None
    )

    # Keyed by id (not the User object) and resolved via one bulk query
    # below -- avoids an extra query per distinct reviewer (there's no
    # eager-loading on this claims query) and sidesteps relying on ORM
    # instance identity/hashing to dedupe reviewers.
    checker_totals = defaultdict(lambda: [0, 0])  # user id -> [total_days, count]
    auditor_totals = defaultdict(lambda: [0, 0])
    for c in claims:
        if c.checked_by_id and c.checked_at and c.prepared_at:
            start = c.submitted_stage_reentered_at or c.prepared_at
            entry = checker_totals[c.checked_by_id]
            entry[0] += max(0, (c.checked_at - start).days)
            entry[1] += 1
        if c.audited_by_id and c.audited_at and c.checked_at:
            start = c.checked_stage_reentered_at or c.checked_at
            entry = auditor_totals[c.audited_by_id]
            entry[0] += max(0, (c.audited_at - start).days)
            entry[1] += 1

    payroll_totals = defaultdict(lambda: [0, 0])  # paid_by user id -> [total_days, count]
    for b in paid_batches:
        entry = payroll_totals[b.paid_by_id]
        entry[0] += max(0, (b.paid_at - b.generated_at).days)
        entry[1] += 1

    # Preparer resubmission turnaround: for each return -> resubmit round
    # trip logged in a claim's own correction history (return_to_preparer
    # writes a status correction to "returned", resubmit_claim writes one
    # FROM "returned"), the gap between the two is how long the Preparer
    # sat on it before fixing and resending. Paired up in claim-history
    # order (claim.corrections is already ordered by corrected_at) rather
    # than reading Claim.returned_at directly, since that single field only
    # ever holds the MOST RECENT return -- a claim returned/resubmitted
    # more than once, or reverted after resubmission, would misattribute
    # or drop earlier round trips if read that way instead.
    resubmit_totals = defaultdict(lambda: [0, 0])  # resubmitter user id -> [total_days, count]
    for c in claims:
        pending_return_at = None
        for corr in c.corrections:
            if corr.field_changed != "status":
                continue
            if corr.new_value == ClaimStatus.RETURNED.value:
                pending_return_at = corr.corrected_at
            elif corr.old_value == ClaimStatus.RETURNED.value and pending_return_at:
                entry = resubmit_totals[corr.corrected_by_id]
                entry[0] += max(0, (corr.corrected_at - pending_return_at).days)
                entry[1] += 1
                pending_return_at = None

    reviewer_ids = set(checker_totals) | set(auditor_totals) | set(payroll_totals) | set(resubmit_totals)
    reviewers_by_id = {u.id: u for u in User.query.filter(User.id.in_(reviewer_ids)).all()} if reviewer_ids else {}

    reviewer_processing_stats = []
    for user_id in reviewer_ids:
        user = reviewers_by_id.get(user_id)
        if not user:
            continue  # shouldn't happen (deleting a reviewer is blocked while they have checked/audited claims), but skip rather than crash on a stale reference
        checker_entry = checker_totals.get(user_id)
        auditor_entry = auditor_totals.get(user_id)
        payroll_entry = payroll_totals.get(user_id)
        resubmit_entry = resubmit_totals.get(user_id)
        reviewer_processing_stats.append({
            "user": user,
            "payroll_avg_days": round(payroll_entry[0] / payroll_entry[1], 1) if payroll_entry else None,
            "payroll_count": payroll_entry[1] if payroll_entry else 0,
            "checker_avg_days": round(checker_entry[0] / checker_entry[1], 1) if checker_entry else None,
            "checker_count": checker_entry[1] if checker_entry else 0,
            "auditor_avg_days": round(auditor_entry[0] / auditor_entry[1], 1) if auditor_entry else None,
            "auditor_count": auditor_entry[1] if auditor_entry else 0,
            "resubmit_avg_days": round(resubmit_entry[0] / resubmit_entry[1], 1) if resubmit_entry else None,
            "resubmit_count": resubmit_entry[1] if resubmit_entry else 0,
        })
    reviewer_processing_stats.sort(key=lambda row: row["user"].full_name)

    # "Employees Whose Benefits Exceed Limit" -- deliberately NOT "any claim
    # that got capped at the ceiling" (that's the ceiling working as
    # intended, not an error) but genuine overpayment: an employee whose
    # AGGREGATE ceiling-consumed total for a category actually exceeds that
    # category's ceiling. Under the normal posting-order engine this can't
    # happen for a fresh claim (it's always capped at whatever room is left)
    # -- it only shows up when a LOCKED (audited/paid) claim's frozen
    # tax_snapshot predates a since-fixed computation bug, or was hand-
    # overridden by Admin Edit, so it's a real audit flag, not routine
    # capping. Checked against claim_year (effective ceiling year), which
    # may differ from the reporting-year claims list used for the totals
    # table above.
    over_limit = []
    config = BenefitConfig.query.filter_by(effective_year=year).first()
    if config:
        employee_ids_this_year = {
            c.employee_id for c in Claim.query.filter(
                Claim.claim_year == year, Claim.status != ClaimStatus.CANCELLED.value,
            ).all()
        }
        category_labels = {"optical": "Optical", "dental": "Dental", "shared": "Medical/Hospital/HMO (shared)"}
        for employee_id in employee_ids_this_year:
            claim = Claim.query.filter_by(employee_id=employee_id).first()
            employee = claim.employee if claim else None
            if not employee:
                continue
            summary = ledger_summary_for_employee(employee, year, config)["summary"]
            breaches = []
            for key, ceiling_key, label in (
                ("optical_used", "optical_ceiling", category_labels["optical"]),
                ("dental_used", "dental_ceiling", category_labels["dental"]),
                ("shared_used", "shared_ceiling", category_labels["shared"]),
            ):
                over = summary[key] - summary[ceiling_key]
                if over > 0.005:
                    breaches.append({"label": label, "excess": over})
            if breaches:
                affected_claims = [
                    c for c in Claim.query.filter(
                        Claim.employee_id == employee_id, Claim.claim_year == year,
                        Claim.status != ClaimStatus.CANCELLED.value,
                    ).all()
                    if (
                        (c.benefit_type == "optical" and category_labels["optical"] in [b["label"] for b in breaches])
                        or (c.benefit_type == "dental" and category_labels["dental"] in [b["label"] for b in breaches])
                        or (c.benefit_type in ("medical", "hospital", "hmo_premium") and category_labels["shared"] in [b["label"] for b in breaches])
                    )
                ]
                over_limit.append({
                    "employee": employee,
                    "excess": sum(b["excess"] for b in breaches),
                    "breaches": breaches,
                    "claims": affected_claims,
                })
    over_limit.sort(key=lambda e: e["excess"], reverse=True)

    all_years = sorted({c.reporting_year for c in Claim.query.all()}, reverse=True)
    if year not in all_years:
        all_years.insert(0, year)

    # "Needs Attention" queue counts -- not year-scoped (a claim sitting in
    # the Audit Queue or ready for Payroll needs action regardless of which
    # year's totals happen to be selected above), and only shown to the
    # role that would actually act on each one, same gating as the tabs on
    # the Claims Workspace itself.
    needs_attention = {}
    if current_user.role in (Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        needs_attention["checker_queue_count"] = Claim.query.filter_by(status=ClaimStatus.SUBMITTED.value).count()
    if current_user.role in (Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        needs_attention["audit_queue_count"] = Claim.query.filter_by(status=ClaimStatus.CHECKED.value).count()
        needs_attention["pending_liquidation_count"] = CashAdvance.query.filter_by(
            status=CashAdvanceStatus.PENDING_LIQUIDATION.value
        ).count()
    if current_user.role in (Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        # Hospital claims never reach Payroll -- see the payroll_claims query
        # in claims.routes._build_workspace_context.
        needs_attention["payroll_ready_count"] = Claim.query.filter(
            Claim.status == ClaimStatus.AUDITED.value, Claim.benefit_type != BenefitType.HOSPITAL.value,
        ).count()
    # None (not just an empty list) for a role that shouldn't see this card
    # at all -- dashboard/index.html's "Returned / For Revision" section
    # gates on `is not none`, since it's always passed to the template
    # either way and an empty list would otherwise look identical to "no
    # role check applies here."
    returned_claims = None
    if current_user.role in (Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        # A Preparer only needs to know about THEIR OWN returned claims;
        # Admin/TCO see every one, for oversight -- same scoping as the
        # Returned tab itself (claims.routes._build_workspace_context).
        returned_query = Claim.query.filter_by(status=ClaimStatus.RETURNED.value)
        if current_user.role == Role.PREPARER.value:
            returned_query = returned_query.filter_by(prepared_by_id=current_user.id)
        returned_claims = sorted(
            _group_claims_for_display(returned_query.all()), key=lambda e: e.first.returned_at or datetime.min
        )
        needs_attention["returned_for_revision_count"] = len(returned_claims)
    if current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
        # Keyed by (claim_id, is_tax_only) -- see claims.routes._build_workspace_context.
        already_booked_pairs = {
            (a.claim_id, a.is_tax_only) for a in BenefitAdjustment.query.filter(
                BenefitAdjustment.status != AdjustmentStatus.CANCELLED.value
            ).all()
        }
        # Matches claims.routes._build_workspace_context's Adjustments tab --
        # surfaced regardless of the claim's stage (a still-editable claim
        # is fixed directly, a paid one needs an actual adjustment entry,
        # but both are worth this KPI flagging for review).
        needs_attention["adjustment_gaps_count"] = len(
            detect_all_adjustment_gaps(exclude_pairs=already_booked_pairs)
        )

    return render_template(
        "dashboard/index.html",
        totals=totals,
        monthly=monthly,
        month_names=month_names,
        selected_month=selected_month,
        over_limit=over_limit,
        year=year,
        years=all_years,
        needs_attention=needs_attention,
        total_claims_count=total_claims_count,
        total_net_reimbursed=total_net_reimbursed,
        status_breakdown=status_breakdown,
        returned_claims=returned_claims,
        avg_processing_days=avg_processing_days,
        closed_claims_count=len(closed_claims),
        avg_liquidation_turnaround_days=avg_liquidation_turnaround_days,
        liquidated_advances_count=len(liquidated_advances),
        reviewer_processing_stats=reviewer_processing_stats,
    )
