"""Aggregates a chronological audit trail from existing records (user approvals,
claim submissions/corrections/audits, payroll actions) rather than a separate log
table -- every action already carries an actor + timestamp on its own row, so this
just collects and sorts them for reporting."""
from datetime import datetime, time

from app.models import User, Claim, ClaimCorrection, PayrollBatch, role_label


def _as_originally_submitted(claim, field_name):
    """Claim.amount_claimed / benefit_type are mutated in place by corrections, so
    reading them live for a "Claim Submitted" event would show the corrected value,
    not what was actually submitted. Reconstruct the pre-correction value from the
    earliest correction's old_value for that field, if any."""
    field_corrections = [c for c in claim.corrections if c.field_changed == field_name]
    if field_corrections:
        earliest = min(field_corrections, key=lambda c: c.corrected_at)
        return earliest.old_value
    return getattr(claim, field_name)


def _event(timestamp, actor, action, entity, details, category):
    return {
        "timestamp": timestamp,
        "actor": f"{actor.full_name} ({actor.username})" if actor else "(system)",
        "actor_role": role_label(actor.role) if actor else "",
        "action": action,
        "entity": entity,
        "details": details,
        "category": category,
    }


def build_audit_trail(start_date=None, end_date=None):
    events = []

    for user in User.query.all():
        if user.created_at:
            events.append(_event(
                user.created_at, user, "User Registered",
                f"User: {user.full_name} ({user.username})",
                f"Requested role: {user.role}", "user",
            ))
        if user.approved_at:
            action = "User Approved" if user.status == "approved" else "User Rejected"
            events.append(_event(
                user.approved_at, user.approved_by, action,
                f"User: {user.full_name} ({user.username})",
                f"Role: {user.role}", "user",
            ))

    for claim in Claim.query.all():
        employee_label = f"Claim #{claim.id} - {claim.employee.full_name}"

        if claim.prepared_at:
            original_benefit_type = _as_originally_submitted(claim, "benefit_type")
            original_amount = _as_originally_submitted(claim, "amount_claimed")
            events.append(_event(
                claim.prepared_at, claim.prepared_by, "Claim Submitted",
                employee_label,
                f"{str(original_benefit_type).replace('_', ' ').title()} - "
                f"amount claimed {original_amount}",
                "claim",
            ))

        for corr in claim.corrections:
            events.append(_event(
                corr.corrected_at, corr.corrected_by, "Claim Corrected",
                employee_label,
                f"{corr.field_changed}: '{corr.old_value}' -> '{corr.new_value}' | Reason: {corr.reason}",
                "correction",
            ))

        if claim.audited_at:
            events.append(_event(
                claim.audited_at, claim.audited_by, "Claim Audited / Approved",
                employee_label,
                f"Status set to {claim.status}" + (
                    f" | {claim.audit_correction_reason}" if claim.audit_correction_reason else ""
                ),
                "claim",
            ))

        if claim.admin_reviewed_at:
            events.append(_event(
                claim.admin_reviewed_at, claim.admin_reviewed_by, "Admin Reviewed / Adjusted",
                employee_label,
                claim.admin_adjustment_note or "Reviewed by Admin",
                "claim",
            ))

        if claim.closed_at:
            events.append(_event(
                claim.closed_at, claim.payroll_batch.paid_by if claim.payroll_batch else None,
                "Claim Closed (Paid)", employee_label,
                f"Payroll batch #{claim.payroll_batch_id}", "claim",
            ))

    for batch in PayrollBatch.query.all():
        if batch.generated_at:
            events.append(_event(
                batch.generated_at, batch.generated_by, "Payroll Batch Generated",
                f"Payroll Batch #{batch.id} ({batch.period_label})",
                f"{len(batch.claims)} claim(s), total {batch.total_amount}", "payroll",
            ))
        if batch.paid_at:
            events.append(_event(
                batch.paid_at, batch.paid_by, "Payroll Batch Marked Paid",
                f"Payroll Batch #{batch.id} ({batch.period_label})",
                f"Total {batch.total_amount}", "payroll",
            ))

    if start_date:
        start_dt = datetime.combine(start_date, time.min)
        events = [e for e in events if e["timestamp"] and e["timestamp"] >= start_dt]
    if end_date:
        end_dt = datetime.combine(end_date, time.max)
        events = [e for e in events if e["timestamp"] and e["timestamp"] <= end_dt]

    events.sort(key=lambda e: e["timestamp"], reverse=True)
    return events
