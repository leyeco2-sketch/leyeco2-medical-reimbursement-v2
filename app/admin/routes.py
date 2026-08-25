import json
import uuid
from datetime import datetime

from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app
from flask_login import login_required, current_user

from app.extensions import db
from app.models import User, UserStatus, Role, BenefitConfig, FormSignatories, FormSignatoryCategory, \
    Claim, ClaimStatus, Employee, BenefitType, ClaimCorrection, BenefitAdjustment
from app.admin.forms import BenefitConfigForm, SignatoriesForm, BeginningClaimsImportForm
from app.admin.beginning_claims_import import parse_and_validate
from app.utils import roles_required, current_year
from app.tax import recalc_employee_year
from app.form_numbering import assign_form_number

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/import-beginning-claims", methods=["GET", "POST"])
@login_required
@roles_required(Role.ADMIN.value)
def import_beginning_claims():
    """Step 1 of 2: upload an Excel/CSV of pre-system-migration totals (one
    row per employee per benefit type -- see beginning_claims_import.py's
    docstring for the expected columns), matches each row to an active
    employee, and shows a preview. Nothing is written to the database here
    -- see import_beginning_claims_confirm for that."""
    form = BeginningClaimsImportForm()
    if form.validate_on_submit():
        rows, missing = parse_and_validate(form.file.data, form.claim_year.data)
        if missing:
            flash(
                "The file is missing required column(s): " + ", ".join(missing) +
                ". Expected columns: Surname, First Name, Middle Initial (optional), Benefit Type, Amount.",
                "danger",
            )
            return render_template("admin/import_beginning_claims.html", form=form)
        if not rows:
            flash("No data rows found in that file.", "warning")
            return render_template("admin/import_beginning_claims.html", form=form)

        valid_rows = [r for r in rows if r.is_valid]
        payload = json.dumps([
            {"employee_id": r.employee.id, "benefit_type": r.benefit_type, "amount": r.amount}
            for r in valid_rows
        ])
        return render_template(
            "admin/import_beginning_claims_preview.html",
            rows=rows, valid_count=len(valid_rows),
            claim_year=form.claim_year.data, as_of_date=form.as_of_date.data,
            payload=payload,
        )
    return render_template("admin/import_beginning_claims.html", form=form)


@admin_bp.route("/import-beginning-claims/confirm", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value)
def import_beginning_claims_confirm():
    """Step 2: actually creates the claims from the preview step's payload.
    Each becomes a real Claim, dated as of the chosen cutover date, status
    PAID (hard-locked -- these represent money already disbursed before the
    system existed, so nothing about them should ever change again)."""
    claim_year = request.form.get("claim_year", type=int)
    as_of_date = request.form.get("as_of_date")
    try:
        rows = json.loads(request.form.get("payload", "[]"))
    except (ValueError, TypeError):
        rows = []
    if not claim_year or not as_of_date or not rows:
        flash("Nothing to import -- start over.", "warning")
        return redirect(url_for("admin.import_beginning_claims"))

    as_of = datetime.strptime(as_of_date, "%Y-%m-%d")
    config = BenefitConfig.query.filter_by(effective_year=claim_year).first()
    if not config:
        flash(f"Benefit amounts are not configured for {claim_year} -- set them under Settings first.", "danger")
        return redirect(url_for("admin.import_beginning_claims"))

    employee_ids = {r["employee_id"] for r in rows}
    employees_by_id = {e.id: e for e in Employee.query.filter(Employee.id.in_(employee_ids)).all()}

    # Shared by every claim in this one import run, and only this run -- see
    # import_beginning_claims_undo, which uses it to cleanly reverse exactly
    # this batch if it turns out wrong, without touching anything else.
    batch_id = uuid.uuid4().hex

    new_claims = []
    affected_employees = {}
    for r in rows:
        employee = employees_by_id.get(r["employee_id"])
        if not employee:
            continue
        claim = Claim(
            employee_id=employee.id,
            benefit_type=r["benefit_type"],
            claim_year=claim_year,
            amount_claimed=r["amount"],
            prepared_by_id=current_user.id,
            prepared_at=as_of,
            checked_by_id=current_user.id,
            checked_at=as_of,
            audited_by_id=current_user.id,
            audited_at=as_of,
            import_batch_id=batch_id,
            # Starts SUBMITTED, not PAID -- a HARD_LOCKED_STATUSES claim
            # (see app/tax.py's freeze policy) is always treated as already
            # having a real tax_snapshot to replay, never something to
            # compute fresh. Jumping straight to PAID here would permanently
            # skip its one and only computation. Bumped to PAID below, after
            # recalc has actually given it a snapshot.
            status=ClaimStatus.SUBMITTED.value,
        )
        db.session.add(claim)
        new_claims.append(claim)
        affected_employees[employee.id] = employee

    db.session.flush()
    for claim in new_claims:
        assign_form_number(claim)

    # Same batched-recalc pattern as the Medical Allowance/HMO Premium
    # route: one query for every affected employee's claims instead of one
    # per employee (see git history for why that matters at any real scale).
    all_claims = (
        Claim.query
        .filter(Claim.employee_id.in_(affected_employees.keys()), Claim.status != ClaimStatus.CANCELLED.value)
        .all()
    )
    claims_by_employee = {}
    for c in all_claims:
        claims_by_employee.setdefault(c.employee_id, []).append(c)

    for employee in affected_employees.values():
        recalc_employee_year(
            employee, claim_year, config,
            preloaded_claims=claims_by_employee.get(employee.id, []),
        )

    for claim in new_claims:
        claim.status = ClaimStatus.PAID.value

    db.session.commit()
    flash(f"{len(new_claims)} beginning claim(s) imported and marked Paid as of {as_of_date}.", "success")
    return redirect(url_for("admin.import_beginning_claims_result", batch_id=batch_id))


@admin_bp.route("/import-beginning-claims/result/<batch_id>")
@login_required
@roles_required(Role.ADMIN.value)
def import_beginning_claims_result(batch_id):
    claims = (
        Claim.query.filter_by(import_batch_id=batch_id)
        .order_by(Claim.id)
        .all()
    )
    if not claims:
        flash("That import batch was not found (or has already been undone).", "warning")
        return redirect(url_for("employees.index"))
    return render_template(
        "admin/import_beginning_claims_result.html", claims=claims, batch_id=batch_id,
        benefit_type_labels=dict(BenefitType.choices()),
    )


@admin_bp.route("/import-beginning-claims/undo/<batch_id>", methods=["POST"])
@login_required
@roles_required(Role.ADMIN.value)
def import_beginning_claims_undo(batch_id):
    """Cleanly reverses one import run -- and only that run -- shortly after
    it happened, before anything else has been built on top of it. Refuses
    if any claim in the batch already has a correction or a booked
    BenefitAdjustment against it, since those represent real work that
    would be silently orphaned by deleting the claim out from under them."""
    claims = Claim.query.filter_by(import_batch_id=batch_id).all()
    if not claims:
        flash("That import batch was not found (or has already been undone).", "warning")
        return redirect(url_for("employees.index"))

    claim_ids = [c.id for c in claims]
    blocking_corrections = ClaimCorrection.query.filter(ClaimCorrection.claim_id.in_(claim_ids)).count()
    blocking_adjustments = BenefitAdjustment.query.filter(BenefitAdjustment.claim_id.in_(claim_ids)).count()
    if blocking_corrections or blocking_adjustments:
        flash(
            "Can't undo this import -- one or more of its claims already has a correction or a booked "
            "adjustment against it, which would be left pointing at nothing. Reach out for a manual fix instead.",
            "danger",
        )
        return redirect(url_for("admin.import_beginning_claims_result", batch_id=batch_id))

    claim_year = claims[0].claim_year
    affected_employee_ids = {c.employee_id for c in claims}
    for c in claims:
        db.session.delete(c)
    db.session.flush()

    # Same batched pattern as the import itself -- recompute whatever
    # non-cancelled claims these employees still have for the year, in case
    # any of them were counting on ceiling/pool room this batch had
    # consumed (mirrors how a cancellation always frees room elsewhere).
    config = BenefitConfig.query.filter_by(effective_year=claim_year).first()
    remaining = (
        Claim.query
        .filter(Claim.employee_id.in_(affected_employee_ids), Claim.status != ClaimStatus.CANCELLED.value)
        .all()
    )
    claims_by_employee = {}
    for c in remaining:
        claims_by_employee.setdefault(c.employee_id, []).append(c)
    if config:
        for employee in Employee.query.filter(Employee.id.in_(affected_employee_ids)).all():
            recalc_employee_year(
                employee, claim_year, config,
                preloaded_claims=claims_by_employee.get(employee.id, []),
            )

    db.session.commit()
    flash(f"Import batch undone -- {len(claims)} claim(s) permanently removed.", "success")
    return redirect(url_for("employees.index"))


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
