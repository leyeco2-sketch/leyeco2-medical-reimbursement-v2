"""Excess-claim option (Settings -> "Allow claims beyond the ceiling").

Every read here is defensive: the two tables behind it
(benefit_year_options, claim_excess_decisions) are new, and are only created
when an Admin clicks Sync Database Schema after the deploy. Until then each
lookup runs inside a SAVEPOINT, so a missing table only rolls back that
probe -- never the surrounding request's own pending changes -- and simply
reads as "option off / no decisions".
"""
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from app.extensions import db
from app.models import BenefitYearOption, ClaimExcessDecision


def _probe(fn, default):
    from flask import has_app_context
    if not has_app_context():
        # Pure tax-engine calls (e.g. tests/test_tax.py) run without a
        # database at all -- nothing can have been decided there.
        return default
    try:
        with db.session.begin_nested():
            return fn()
    except SQLAlchemyError:
        return default


def tables_ready():
    """Whether Sync Database Schema has created this feature's tables."""
    return _probe(lambda: (BenefitYearOption.query.limit(1).all(), True)[1], False)


def excess_allowed(year):
    if year is None:
        return False
    row = _probe(lambda: BenefitYearOption.query.filter_by(year=year).first(), None)
    return bool(row and row.allow_excess_claims)


def excess_allowed_years():
    rows = _probe(lambda: BenefitYearOption.query.filter_by(allow_excess_claims=True).all(), [])
    return sorted(r.year for r in rows)


def set_excess_allowed(year, allowed, user_id):
    from datetime import datetime
    row = BenefitYearOption.query.filter_by(year=year).first()
    if row is None:
        row = BenefitYearOption(year=year)
        db.session.add(row)
    row.allow_excess_claims = bool(allowed)
    row.updated_by_id = user_id
    row.updated_at = datetime.utcnow()


def full_reimbursement_ids(claim_ids):
    """The subset of claim_ids whose excess the Preparer chose to reimburse
    in full."""
    return {cid for cid, amount in reimbursement_overrides(claim_ids).items() if amount is None}


def reimbursement_overrides(claim_ids):
    """{claim_id: amount} for claims whose Preparer chose something other
    than the normal ceiling cap: None means reimburse in full, a Decimal
    means reimburse exactly that amount ("other amount"). Reads only the
    columns that exist before AND after the custom_amount column is added,
    so "full" decisions keep working even before Sync adds that column."""
    claim_ids = [i for i in claim_ids if i is not None]
    if not claim_ids:
        return {}
    rows = _probe(
        lambda: db.session.query(ClaimExcessDecision.claim_id, ClaimExcessDecision.decision).filter(
            ClaimExcessDecision.claim_id.in_(claim_ids),
            ClaimExcessDecision.decision.in_((ClaimExcessDecision.FULL, ClaimExcessDecision.CUSTOM)),
        ).all(),
        [],
    )
    overrides = {cid: None for cid, decision in rows if decision == ClaimExcessDecision.FULL}
    custom_ids = [cid for cid, decision in rows if decision == ClaimExcessDecision.CUSTOM]
    if custom_ids:
        amounts = _probe(
            lambda: db.session.query(ClaimExcessDecision.claim_id, ClaimExcessDecision.custom_amount).filter(
                ClaimExcessDecision.claim_id.in_(custom_ids),
            ).all(),
            [],
        )
        for cid, amount in amounts:
            if amount is not None:
                overrides[cid] = amount
    return overrides


def custom_amount_supported():
    """Whether Sync has added claim_excess_decisions.custom_amount (needed
    for the pop-up's "other amount" choice)."""
    return _probe(lambda: (db.session.query(ClaimExcessDecision.custom_amount).limit(1).all(), True)[1], False)


def decision_for(claim_id):
    """The decision row for display. Falls back to the columns that exist
    before Sync adds custom_amount."""
    row = _probe(lambda: ClaimExcessDecision.query.filter_by(claim_id=claim_id).first(), None)
    if row is not None:
        return row
    return _probe(
        lambda: db.session.query(ClaimExcessDecision).options(
            load_only(ClaimExcessDecision.claim_id, ClaimExcessDecision.decision,
                         ClaimExcessDecision.decided_by_id, ClaimExcessDecision.decided_at)
        ).filter_by(claim_id=claim_id).first(),
        None,
    )


def record_decision(claim, decision, user_id, excess_amount=None, custom_amount=None):
    row = ClaimExcessDecision.query.filter_by(claim_id=claim.id).first()
    if row is None:
        row = ClaimExcessDecision(claim_id=claim.id)
        db.session.add(row)
    row.decision = decision
    row.decided_by_id = user_id
    row.excess_amount_at_filing = excess_amount
    if decision == ClaimExcessDecision.CUSTOM:
        row.custom_amount = custom_amount
