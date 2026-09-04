from datetime import datetime

from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, abort
from flask_login import login_required, current_user
from sqlalchemy.exc import SQLAlchemyError

from app import storage
from app.extensions import db
from app.models import (
    User, UserStatus, Role, BenefitConfig, FormSignatories, FormSignatoryCategory, Employee,
    Claim, ClaimCorrection, ClaimHospitalCharge, ClaimPrescriptionCharge, ClaimDocument,
    ClaimCashAdvanceCharge, Prescription, PrescriptionItem, PrescriptionCorrection,
    BenefitAdjustment, AdjustmentBatch, PayrollBatch, CashAdvance,
    ProfileUpdateRequest, ProfileUpdateRequestStatus,
)
from app.admin.forms import BenefitConfigForm, SignatoriesForm, EditUserForm, ConfirmForm
from app.utils import roles_required, current_year

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

RESET_CLAIMS_CONFIRMATION_PHRASE = "DELETE ALL CLAIMS"


@admin_bp.route("/reset-claims-data", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def reset_claims_data():
    """Permanently wipes every claim and everything built on top of one
    (corrections, payroll batches, cash advances, adjustment batches,
    prescriptions) -- e.g. to clear out test data before real go-live.
    Employees, Users, and Settings (benefit ceilings, signatories) are left
    untouched. The Audit Trail Report has no storage of its own -- it's
    generated live from Claims/Corrections/PayrollBatches (see
    app/audit_trail.py), so clearing those empties it automatically.

    Gated on typing an exact confirmation phrase (checked server-side, not
    just via a JS confirm()) given how irreversible this is -- there is no
    in-app undo for this one. Back up first if there's any doubt."""
    if request.method == "POST":
        if request.form.get("confirmation") != RESET_CLAIMS_CONFIRMATION_PHRASE:
            flash(f'You must type "{RESET_CLAIMS_CONFIRMATION_PHRASE}" exactly to confirm.', "danger")
            return redirect(url_for("admin.reset_claims_data"))

        for doc in ClaimDocument.query.all():
            storage.delete(doc.filepath)
        for rx in Prescription.query.filter(Prescription.document_filepath.isnot(None)).all():
            storage.delete(rx.document_filepath)

        # Order matters: a child must be deleted before anything it holds a
        # foreign key into, transitively. Claim itself is both a child (of
        # PayrollBatch via payroll_batch_id, and of CashAdvance via the
        # legacy cash_advance_id) AND a parent (of ClaimCorrection,
        # ClaimHospitalCharge, ClaimDocument, ClaimCashAdvanceCharge,
        # BenefitAdjustment, ClaimPrescriptionCharge) -- so it has to be
        # deleted after all of the latter but before the former. Getting
        # this wrong is invisible on local SQLite (FK constraints aren't
        # enforced there by default) and only surfaces as a foreign-key
        # violation against production Postgres.
        counts = {}
        for model in [
            ClaimCorrection, ClaimHospitalCharge, ClaimDocument, ClaimCashAdvanceCharge,
            BenefitAdjustment, ClaimPrescriptionCharge, Claim,
            PrescriptionCorrection, PrescriptionItem, Prescription,
            AdjustmentBatch, PayrollBatch, CashAdvance,
        ]:
            counts[model.__name__] = model.query.delete()

        db.session.commit()
        flash(
            "All claims and related records deleted: " +
            ", ".join(f"{name} ({n})" for name, n in counts.items() if n),
            "success",
        )
        return redirect(url_for("employees.index"))

    return render_template(
        "admin/reset_claims_data.html",
        confirmation_phrase=RESET_CLAIMS_CONFIRMATION_PHRASE,
        claim_count=Claim.query.count(),
    )


@admin_bp.route("/sync-schema", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def sync_schema():
    """Applies any pending entries in app/schema_sync.py's ADDITIVE_COLUMNS
    list to whatever database is connected. Deliberately a manual,
    Admin-triggered action rather than something that runs on every app
    boot -- see schema_sync.py's docstring for why that used to be the case
    and caused an outage. Click this only when told a deploy added a new
    entry there; it's a no-op otherwise."""
    from app.schema_sync import ensure_schema
    added, role_changes = ensure_schema(current_app, db)
    if added:
        flash("Schema updated: " + ", ".join(f"{t}.{c}" for t, c in added), "success")
    if role_changes:
        flash("Role changes applied: " + "; ".join(role_changes), "success")
    if not added and not role_changes:
        flash("Already up to date -- nothing to add.", "info")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users")
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def users():
    pending = User.query.filter_by(status=UserStatus.PENDING.value).order_by(User.created_at).all()
    approved = User.query.filter_by(status=UserStatus.APPROVED.value).order_by(User.surname, User.first_name).all()
    try:
        pending_updates = ProfileUpdateRequest.query.filter_by(
            status=ProfileUpdateRequestStatus.PENDING.value
        ).order_by(ProfileUpdateRequest.requested_at).all()
    except SQLAlchemyError:
        # profile_update_requests is a brand-new table -- on a freshly
        # deployed environment that hasn't clicked "Sync Database Schema"
        # yet, it doesn't exist. This page is the only place that button
        # lives, so it must never itself 500 while waiting on that click.
        db.session.rollback()
        pending_updates = []
        flash(
            'Update requests aren\'t available yet -- click "Sync Database Schema" below once to enable them.',
            "warning",
        )
    return render_template(
        "admin/users.html", pending=pending, approved=approved, pending_updates=pending_updates,
        confirm_form=ConfirmForm(),
    )


@admin_bp.route("/users/update-requests/<int:request_id>/approve", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def approve_update_request(request_id):
    if not ConfirmForm().validate_on_submit():
        abort(400)
    req = db.session.get(ProfileUpdateRequest, request_id)
    if not req or req.status != ProfileUpdateRequestStatus.PENDING.value:
        flash("Update request not found or already reviewed.", "danger")
        return redirect(url_for("admin.users"))

    user = req.user
    if req.requested_position:
        user.position = req.requested_position
    if req.requested_department:
        user.department = req.requested_department
    if req.new_password_hash:
        # Already hashed at submission time (see ProfileUpdateRequestForm's
        # handling in auth.login) -- copied over directly rather than through
        # set_password() since we never have the plaintext to hash here.
        user.password_hash = req.new_password_hash

    req.status = ProfileUpdateRequestStatus.APPROVED.value
    req.reviewed_by_id = current_user.id
    req.reviewed_at = datetime.utcnow()
    db.session.commit()
    flash(f"{user.full_name}'s update request was approved and applied.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/update-requests/<int:request_id>/reject", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def reject_update_request(request_id):
    if not ConfirmForm().validate_on_submit():
        abort(400)
    req = db.session.get(ProfileUpdateRequest, request_id)
    if not req or req.status != ProfileUpdateRequestStatus.PENDING.value:
        flash("Update request not found or already reviewed.", "danger")
        return redirect(url_for("admin.users"))

    req.status = ProfileUpdateRequestStatus.REJECTED.value
    req.reviewed_by_id = current_user.id
    req.reviewed_at = datetime.utcnow()
    db.session.commit()
    flash(f"{req.user.full_name}'s update request was rejected.", "info")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/approve", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def approve_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))
    user.status = UserStatus.APPROVED.value
    user.approved_by_id = current_user.id
    user.approved_at = datetime.utcnow()
    db.session.commit()
    flash(f"{user.full_name} approved as {user.role}.", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/reject", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def reject_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))
    user.status = UserStatus.REJECTED.value
    user.approved_by_id = current_user.id
    user.approved_at = datetime.utcnow()
    db.session.commit()
    flash(f"{user.full_name}'s registration was rejected.", "info")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def edit_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))

    form = EditUserForm(obj=user)
    if request.method == "GET":
        form.capabilities.data = user.capabilities_list
    if form.validate_on_submit():
        new_password = (form.new_password.data or "").strip()
        confirm_password = (form.confirm_password.data or "").strip()
        if new_password or confirm_password:
            if new_password != confirm_password:
                flash("New Password and Confirm New Password must match.", "danger")
                return render_template("admin/edit_user.html", form=form, user=user)
            if len(new_password) < 6:
                flash("New Password must be at least 6 characters.", "danger")
                return render_template("admin/edit_user.html", form=form, user=user)

        user.position = form.position.data
        user.department = form.department.data
        user.role = form.role.data
        user.extra_capabilities = ",".join(form.capabilities.data) if form.capabilities.data else None
        if new_password:
            user.set_password(new_password)

        db.session.commit()
        flash(f"{user.full_name}'s account was updated" + (" (password changed)." if new_password else "."), "success")
        return redirect(url_for("admin.users"))

    return render_template("admin/edit_user.html", form=form, user=user)


# Every place a user could be attributed across the schema -- (label, model,
# FK column name). Shared by _user_reference_counts (read-only, blocks a
# hard delete with a clear message instead of a raw foreign-key violation in
# production) and _reassign_user_references (the actual bulk move used by
# admin.merge_user to consolidate a duplicate/typo'd account's history into
# the correct one before deleting the duplicate).
_USER_REFERENCE_FIELDS = [
    ("registration(s) they approved/rejected", User, "approved_by_id"),
    ("employee(s) they registered", Employee, "created_by_id"),
    ("employee(s) they retired", Employee, "retired_by_id"),
    ("benefit config(s) they created", BenefitConfig, "created_by_id"),
    ("form signatory setting(s) they updated", FormSignatories, "updated_by_id"),
    ("prescription(s) they registered", Prescription, "created_by_id"),
    ("prescription correction(s) they made", PrescriptionCorrection, "corrected_by_id"),
    ("prescription correction(s) they deleted", PrescriptionCorrection, "deleted_by_id"),
    ("claim(s) they prepared", Claim, "prepared_by_id"),
    ("claim(s) they checked", Claim, "checked_by_id"),
    ("claim(s) they audited", Claim, "audited_by_id"),
    ("claim(s) they reviewed as Admin", Claim, "admin_reviewed_by_id"),
    ("claim(s) they cancelled", Claim, "cancelled_by_id"),
    ("claim correction(s) they made", ClaimCorrection, "corrected_by_id"),
    ("payroll batch(es) they generated", PayrollBatch, "generated_by_id"),
    ("payroll batch(es) they marked paid", PayrollBatch, "paid_by_id"),
    ("benefit adjustment(s) they created", BenefitAdjustment, "created_by_id"),
    ("adjustment batch(es) they generated", AdjustmentBatch, "generated_by_id"),
    ("adjustment batch(es) they marked paid", AdjustmentBatch, "paid_by_id"),
    ("cash advance(s) they prepared", CashAdvance, "prepared_by_id"),
    ("cash advance liquidation(s) they requested", CashAdvance, "liquidation_requested_by_id"),
    ("cash advance liquidation(s) they processed", CashAdvance, "liquidated_by_id"),
    ("account update request(s) they submitted", ProfileUpdateRequest, "user_id"),
    ("account update request(s) they reviewed", ProfileUpdateRequest, "reviewed_by_id"),
]


def _user_reference_counts(user):
    """Read-only: how many rows point at this user in each place, so a hard
    delete can be blocked with a clear message. Mirrors
    employees._employee_history_counts."""
    counts = []
    for label, model, column in _USER_REFERENCE_FIELDS:
        n = model.query.filter_by(**{column: user.id}).count()
        if n:
            counts.append((label, n))
    return counts


def _reassign_user_references(source, target):
    """Bulk-reassigns every FK reference to source over to target. Used by
    admin.merge_user to consolidate a duplicate/typo'd account's history
    into the correct one -- run this before deleting the duplicate, since
    _user_reference_counts would otherwise keep blocking that delete."""
    moved = []
    for label, model, column in _USER_REFERENCE_FIELDS:
        n = model.query.filter_by(**{column: source.id}).update({column: target.id})
        if n:
            moved.append((label, n))
    return moved


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def delete_user(user_id):
    if not ConfirmForm().validate_on_submit():
        abort(400)
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))

    if user.id == current_user.id:
        flash("You can't delete the account you're currently logged in as.", "danger")
        return redirect(url_for("admin.users"))

    refs = _user_reference_counts(user)
    if refs:
        parts = ", ".join(f"{n} {label}" for label, n in refs)
        flash(
            f"{user.full_name}'s account can't be permanently deleted -- they have {parts} on file, which "
            "would corrupt those historical records. Reject them instead to block login while keeping their "
            "history intact.",
            "danger",
        )
        return redirect(url_for("admin.users"))

    name, username = user.full_name, user.username
    db.session.delete(user)
    db.session.commit()
    flash(f"{name}'s account ({username}) was permanently deleted (had no history on file).", "success")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users/<int:user_id>/merge", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def merge_user(user_id):
    """Moves every claim/employee/payroll/etc. record attributed to `source`
    over to another user -- for consolidating a duplicate or typo'd account
    (e.g. a self-registration typo) into the correct one before permanently
    deleting the duplicate via admin.delete_user, which would otherwise stay
    blocked by _user_reference_counts forever."""
    source = db.session.get(User, user_id)
    if not source:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))

    # Approved only -- merging a legitimate account's history into a
    # still-pending or rejected registration would attribute that history
    # to an account that may never be usable, with no way to tell those
    # apart in the dropdown otherwise.
    other_users = User.query.filter(
        User.id != source.id, User.status == UserStatus.APPROVED.value
    ).order_by(User.surname, User.first_name).all()
    refs = _user_reference_counts(source)
    confirm_form = ConfirmForm()

    if request.method == "POST":
        if not confirm_form.validate_on_submit():
            abort(400)
        target_id = request.form.get("target_user_id", "")
        target = db.session.get(User, int(target_id)) if target_id.isdigit() else None
        if not target or target.id == source.id or target.status != UserStatus.APPROVED.value:
            flash("Select a different, valid (approved) user to merge into.", "danger")
            return redirect(url_for("admin.merge_user", user_id=source.id))

        moved = _reassign_user_references(source, target)
        db.session.commit()
        if moved:
            flash(
                f"Moved {', '.join(f'{n} {label}' for label, n in moved)} from {source.full_name} "
                f"({source.username}) to {target.full_name} ({target.username}).",
                "success",
            )
        else:
            flash(f"{source.full_name} had no attributed records to move.", "info")
        return redirect(url_for("admin.users"))

    return render_template(
        "admin/merge_user.html", source=source, other_users=other_users, refs=refs, confirm_form=confirm_form,
    )


SIGNATORY_FIELD_NAMES = (
    "prepared_by_name", "prepared_by_position",
    "checked_by_name", "checked_by_position",
    "audited_by_name", "audited_by_position",
    "noted_by_name", "noted_by_position",
)


def _load_signatories_forms():
    """One SignatoriesForm per FormSignatoryCategory, each prefixed with its
    category value so all three can post to the same page without their
    field names colliding, and each pre-populated from that category's own
    FormSignatories row (auto-created empty on first visit)."""
    forms = {}
    for category in FormSignatoryCategory:
        form = SignatoriesForm(prefix=f"signatories_{category.value}")
        settings_row = FormSignatories.get_or_create(category)
        for field_name in SIGNATORY_FIELD_NAMES:
            getattr(form, field_name).data = getattr(settings_row, field_name)
        forms[category.value] = form
    return forms


@admin_bp.route("/settings", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def settings():
    benefit_form = BenefitConfigForm(prefix="benefit")

    if request.method == "GET":
        benefit_form.effective_year.data = current_year()

    if request.method == "POST" and request.form.get("form_name") == "benefit":
        if benefit_form.validate_on_submit():
            existing = BenefitConfig.query.filter_by(effective_year=benefit_form.effective_year.data).first()
            if existing:
                benefit_form.populate_obj(existing)
                existing.created_by_id = current_user.id
                flash(f"Benefit amounts for {existing.effective_year} updated.", "success")
            else:
                config = BenefitConfig(created_by_id=current_user.id)
                benefit_form.populate_obj(config)
                db.session.add(config)
                flash(f"Benefit amounts for {config.effective_year} created.", "success")
            db.session.commit()
            return redirect(url_for("admin.settings"))

    submitted_category = request.form.get("signatories_category")
    if request.method == "POST" and submitted_category in [c.value for c in FormSignatoryCategory]:
        submitted_form = SignatoriesForm(prefix=f"signatories_{submitted_category}")
        if submitted_form.validate_on_submit():
            signatory_settings = FormSignatories.get_or_create(submitted_category)
            for field_name in SIGNATORY_FIELD_NAMES:
                setattr(signatory_settings, field_name, getattr(submitted_form, field_name).data)
            signatory_settings.updated_by_id = current_user.id
            signatory_settings.updated_at = datetime.utcnow()
            db.session.commit()
            flash(f"{FormSignatoryCategory(submitted_category).label} signatories updated.", "success")
            return redirect(url_for("admin.settings"))
        # Re-render with this category's validation errors visible, other two untouched.
        signatories_forms = _load_signatories_forms()
        signatories_forms[submitted_category] = submitted_form
    else:
        signatories_forms = _load_signatories_forms()

    configs = BenefitConfig.query.order_by(BenefitConfig.effective_year.desc()).all()
    return render_template("admin/settings.html", benefit_form=benefit_form,
                            signatories_forms=signatories_forms, configs=configs)


@admin_bp.route("/settings/benefits/<int:config_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
def edit_benefit(config_id):
    config = db.session.get(BenefitConfig, config_id)
    if not config:
        flash("Benefit configuration not found.", "danger")
        return redirect(url_for("admin.settings"))

    benefit_form = BenefitConfigForm(obj=config, prefix="benefit")
    signatories_forms = _load_signatories_forms()

    if benefit_form.validate_on_submit():
        benefit_form.populate_obj(config)
        db.session.commit()
        flash(f"Benefit amounts for {config.effective_year} updated.", "success")
        return redirect(url_for("admin.settings"))

    configs = BenefitConfig.query.order_by(BenefitConfig.effective_year.desc()).all()
    return render_template("admin/settings.html", benefit_form=benefit_form,
                            signatories_forms=signatories_forms, configs=configs, editing=config)
