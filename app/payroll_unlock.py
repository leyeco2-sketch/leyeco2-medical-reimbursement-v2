"""Unlocking individual Medical / Optical / Dental claims inside a payroll
batch that's already been marked Paid (final), so a mistake can be corrected
without paying anyone twice.

- unlock_claims(): Admin / Tax Compliance Officer only (enforced by the
  route). Each claim goes Paid -> Audited but KEEPS its payroll_batch_id, so
  the batch still shows it and it can never be swept into a new payroll
  batch (the payroll queue only takes Audited claims with no batch). The
  amount actually paid is captured on a ClaimPayrollUnlock row.
- reclose_unlocked(): called wherever Audit (or Admin Edit) approves a claim.
  An unlocked claim that's Audited again goes straight back to Paid in its
  original batch -- no new payment -- and any difference from what was paid
  becomes a pending BenefitAdjustment on the Adjustments tab (two of them if
  the claim moved to another employee: recover from the wrong person, pay
  the right one).
- remove_unlocked(): called when an unlocked claim is deleted instead. It
  leaves the batch, and the amount paid becomes an adjustment to recover.

Reads are defensive (SAVEPOINT probes) so nothing breaks before Sync
Database Schema creates claim_payroll_unlocks.
"""
from datetime import datetime
from decimal import Decimal

from flask import has_app_context
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.models import (
    AdjustmentStatus, BenefitAdjustment, BenefitType, Claim, ClaimCorrection, ClaimPayrollUnlock, ClaimStatus,
)

UNLOCKABLE_TYPES = (BenefitType.MEDICAL.value, BenefitType.OPTICAL.value, BenefitType.DENTAL.value)


def _probe(fn, default):
    if not has_app_context():
        return default
    try:
        with db.session.begin_nested():
            return fn()
    except SQLAlchemyError:
        return default


def tables_ready():
    return _probe(lambda: (ClaimPayrollUnlock.query.limit(1).all(), True)[1], False)


def open_unlock(claim_id):
    return _probe(
        lambda: ClaimPayrollUnlock.query.filter_by(claim_id=claim_id, resolved_at=None)
        .order_by(ClaimPayrollUnlock.id.desc()).first(),
        None,
    )


def unlocks_for_batch(batch_id):
    return _probe(
        lambda: ClaimPayrollUnlock.query.filter_by(payroll_batch_id=batch_id)
        .order_by(ClaimPayrollUnlock.unlocked_at).all(),
        [],
    )


def can_unlock(claim, batch):
    return (
        batch.status == "final"
        and claim.payroll_batch_id == batch.id
        and claim.benefit_type in UNLOCKABLE_TYPES
        and claim.status in (ClaimStatus.PAID.value, ClaimStatus.CLOSED.value)
    )


def unlock_claims(batch, claims, reason, user_id):
    """Returns the list of claims actually unlocked."""
    now = datetime.utcnow()
    done = []
    for claim in claims:
        if not can_unlock(claim, batch) or open_unlock(claim.id):
            continue
        snap = claim.tax_snapshot or {}
        db.session.add(ClaimPayrollUnlock(
            claim_id=claim.id, payroll_batch_id=batch.id,
            employee_id_at_unlock=claim.employee_id, claim_year_at_unlock=claim.effective_ceiling_year,
            paid_net=Decimal(str(snap.get("net_reimbursable", 0) or 0)),
            paid_tax=Decimal(str(snap.get("tax_amount", 0) or 0)),
            reason=reason, unlocked_by_id=user_id, unlocked_at=now,
        ))
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status", old_value=claim.status, new_value=ClaimStatus.AUDITED.value,
            reason=f"Unlocked from paid Payroll Batch #{batch.id} for correction: {reason}", corrected_by_id=user_id,
        ))
        claim.status = ClaimStatus.AUDITED.value
        claim.closed_at = None
        done.append(claim)
    return done


def _adjustment(claim, employee_id, year, frozen_net, fresh_net, frozen_tax, fresh_tax, reason, user_id):
    delta_net = (Decimal(str(fresh_net)) - Decimal(str(frozen_net))).quantize(Decimal("0.01"))
    delta_tax = (Decimal(str(fresh_tax)) - Decimal(str(frozen_tax))).quantize(Decimal("0.01"))
    if abs(delta_net) < Decimal("0.01") and abs(delta_tax) < Decimal("0.01"):
        return None
    tax_only = abs(delta_net) < Decimal("0.01")
    adj = BenefitAdjustment(
        claim_id=claim.id, employee_id=employee_id, claim_year=year,
        frozen_net_reimbursable=frozen_net, fresh_net_reimbursable=fresh_net,
        frozen_tax_amount=frozen_tax, fresh_tax_amount=fresh_tax,
        adjustment_amount=Decimal("0") if tax_only else delta_net,
        reason=reason, is_tax_only=tax_only,
        status=AdjustmentStatus.RECORDED.value if tax_only else AdjustmentStatus.PENDING.value,
        created_by_id=user_id,
    )
    db.session.add(adj)
    return adj


def reclose_unlocked(claims, user_id):
    """For each claim that's Audited again with an open unlock: back to Paid
    in its original batch, plus adjustments for any difference. Returns
    human-readable messages."""
    messages = []
    now = datetime.utcnow()
    for claim in claims:
        if claim is None or claim.status != ClaimStatus.AUDITED.value:
            continue
        unlock = open_unlock(claim.id)
        if not unlock:
            continue
        snap = claim.tax_snapshot or {}
        new_net = Decimal(str(snap.get("net_reimbursable", 0) or 0))
        new_tax = Decimal(str(snap.get("tax_amount", 0) or 0))
        claim.status = ClaimStatus.PAID.value
        claim.closed_at = now
        claim.payroll_batch_id = unlock.payroll_batch_id
        db.session.add(ClaimCorrection(
            claim_id=claim.id, field_changed="status", old_value=ClaimStatus.AUDITED.value,
            new_value=ClaimStatus.PAID.value,
            reason=f"Correction approved -- returned to Paid in Payroll Batch #{unlock.payroll_batch_id} (no new payment).",
            corrected_by_id=user_id,
        ))
        unlock.resolution = ClaimPayrollUnlock.RECLOSED
        unlock.resolved_by_id = user_id
        unlock.resolved_at = now

        made = []
        if claim.employee_id == unlock.employee_id_at_unlock:
            adj = _adjustment(
                claim, claim.employee_id, claim.effective_ceiling_year,
                unlock.paid_net, new_net, unlock.paid_tax, new_tax,
                f"Corrected after Payroll Batch #{unlock.payroll_batch_id} was paid: {unlock.reason}", user_id,
            )
            if adj:
                made.append(adj)
        else:
            wrong = _adjustment(
                claim, unlock.employee_id_at_unlock, unlock.claim_year_at_unlock,
                unlock.paid_net, Decimal("0"), unlock.paid_tax, Decimal("0"),
                f"Paid in Payroll Batch #{unlock.payroll_batch_id} to the wrong employee -- to recover: {unlock.reason}",
                user_id,
            )
            right = _adjustment(
                claim, claim.employee_id, claim.effective_ceiling_year,
                Decimal("0"), new_net, Decimal("0"), new_tax,
                f"Belongs to this employee; paid to another in Payroll Batch #{unlock.payroll_batch_id}: {unlock.reason}",
                user_id,
            )
            made += [a for a in (wrong, right) if a]
        msg = f"Claim #{claim.id} returned to Paid in Payroll Batch #{unlock.payroll_batch_id}."
        if made:
            msg += " Adjustment(s) created: " + ", ".join(
                ("tax correction" if a.is_tax_only else f"{a.adjustment_amount:+,.2f}") for a in made
            ) + " -- see the Adjustments tab."
        messages.append(msg)
    return messages


def remove_unlocked(claim, user_id):
    """An unlocked claim being deleted: it leaves its batch, and what was
    paid becomes an adjustment to recover. Returns a message or None."""
    unlock = open_unlock(claim.id)
    if not unlock:
        return None
    now = datetime.utcnow()
    claim.payroll_batch_id = None
    unlock.resolution = ClaimPayrollUnlock.REMOVED
    unlock.resolved_by_id = user_id
    unlock.resolved_at = now
    adj = _adjustment(
        claim, unlock.employee_id_at_unlock, unlock.claim_year_at_unlock,
        unlock.paid_net, Decimal("0"), unlock.paid_tax, Decimal("0"),
        f"Deleted after being paid in Payroll Batch #{unlock.payroll_batch_id} -- to recover: {unlock.reason}",
        user_id,
    )
    msg = f"Removed from Payroll Batch #{unlock.payroll_batch_id}."
    if adj:
        msg += f" {abs(adj.adjustment_amount):,.2f} already paid is now an adjustment to recover (Adjustments tab)."
    return msg
