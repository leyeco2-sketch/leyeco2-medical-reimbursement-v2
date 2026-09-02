from datetime import datetime

from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app
from flask_login import login_required, current_user

from app import storage
from app.extensions import db
from app.models import (
    User, UserStatus, Role, BenefitConfig, FormSignatories, FormSignatoryCategory, Employee,
    Claim, ClaimCorrection, ClaimHospitalCharge, ClaimPrescriptionCharge, ClaimDocument,
    ClaimCashAdvanceCharge, Prescription, PrescriptionItem, PrescriptionCorrection,
    BenefitAdjustment, AdjustmentBatch, PayrollBatch, CashAdvance,
)
from app.admin.forms import BenefitConfigForm, SignatoriesForm, EditUserForm
from app.utils import roles_required, current_year

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

RESET_CLAIMS_CONFIRMATION_PHRASE = "DELETE ALL CLAIMS"


@admin_bp.route("/reset-claims-data", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value)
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
@roles_required(Role.ADMIN.value)
def sync_schema():
    """Applies any pending entries in app/schema_sync.py's ADDITIVE_COLUMNS
    list to whatever database is connected. Deliberately a manual,
    Admin-triggered action rather than something that runs on every app
    boot -- see schema_sync.py's docstring for why that used to be the case
    and caused an outage. Click this only when told a deploy added a new
    entry there; it's a no-op otherwise."""
    from app.schema_sync import ensure_schema
    added = ensure_schema(current_app, db)
    if added:
        flash("Schema updated: " + ", ".join(f"{t}.{c}" for t, c in added), "success")
    else:
        flash("Already up to date -- nothing to add.", "info")
    return redirect(url_for("admin.users"))


@admin_bp.route("/users")
@login_required
@roles_required(Role.ADMIN.value)
def users():
    pending = User.query.filter_by(status=UserStatus.PENDING.value).order_by(User.created_at).all()
    approved = User.query.filter_by(status=UserStatus.APPROVED.value).order_by(User.surname, User.first_name).all()
    return render_template("admin/users.html", pending=pending, approved=approved)


@admin_bp.route("/users/<int:user_id>/approve", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value)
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
@roles_required(Role.ADMIN.value)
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
@roles_required(Role.ADMIN.value)
def edit_user(user_id):
    user = db.session.get(User, user_id)
    if not user:
        flash("User not found.", "danger")
        return redirect(url_for("admin.users"))

    form = EditUserForm(obj=user)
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
        if new_password:
            user.set_password(new_password)

        db.session.commit()
        flash(f"{user.full_name}'s account was updated" + (" (password changed)." if new_password else "."), "success")
        return redirect(url_for("admin.users"))

    return render_template("admin/edit_user.html", form=form, user=user)


def _user_reference_counts(user):
    """Every place this user could be attributed across the schema, so a
    hard delete can be blocked with a clear message instead of failing with
    a raw foreign-key violation in production (none of these columns have
    ON DELETE SET NULL configured, so even one row pointing at this user
    blocks the delete). Mirrors employees._employee_history_counts."""
    checks = [
        ("registration(s) they approved/rejected", User.query.filter_by(approved_by_id=user.id).count()),
        ("employee(s) they registered", Employee.query.filter_by(created_by_id=user.id).count()),
        ("employee(s) they retired", Employee.query.filter_by(retired_by_id=user.id).count()),
        ("benefit config(s) they created", BenefitConfig.query.filter_by(created_by_id=user.id).count()),
        ("form signatory setting(s) they updated", FormSignatories.query.filter_by(updated_by_id=user.id).count()),
        ("prescription(s) they registered", Prescription.query.filter_by(created_by_id=user.id).count()),
        ("prescription correction(s) they made", PrescriptionCorrection.query.filter_by(corrected_by_id=user.id).count()),
        ("prescription correction(s) they deleted", PrescriptionCorrection.query.filter_by(deleted_by_id=user.id).count()),
        ("claim(s) they prepared", Claim.query.filter_by(prepared_by_id=user.id).count()),
        ("claim(s) they checked", Claim.query.filter_by(checked_by_id=user.id).count()),
        ("claim(s) they audited", Claim.query.filter_by(audited_by_id=user.id).count()),
        ("claim(s) they reviewed as Admin", Claim.query.filter_by(admin_reviewed_by_id=user.id).count()),
        ("claim(s) they cancelled", Claim.query.filter_by(cancelled_by_id=user.id).count()),
        ("claim correction(s) they made", ClaimCorrection.query.filter_by(corrected_by_id=user.id).count()),
        ("payroll batch(es) they generated", PayrollBatch.query.filter_by(generated_by_id=user.id).count()),
        ("payroll batch(es) they marked paid", PayrollBatch.query.filter_by(paid_by_id=user.id).count()),
        ("benefit adjustment(s) they created", BenefitAdjustment.query.filter_by(created_by_id=user.id).count()),
        ("adjustment batch(es) they generated", AdjustmentBatch.query.filter_by(generated_by_id=user.id).count()),
        ("adjustment batch(es) they marked paid", AdjustmentBatch.query.filter_by(paid_by_id=user.id).count()),
        ("cash advance(s) they prepared", CashAdvance.query.filter_by(prepared_by_id=user.id).count()),
        ("cash advance liquidation(s) they requested", CashAdvance.query.filter_by(liquidation_requested_by_id=user.id).count()),
        ("cash advance liquidation(s) they processed", CashAdvance.query.filter_by(liquidated_by_id=user.id).count()),
    ]
    return [(label, n) for label, n in checks if n]


@admin_bp.route("/users/<int:user_id>/delete", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value)
def delete_user(user_id):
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
@roles_required(Role.ADMIN.value)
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
@roles_required(Role.ADMIN.value)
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
