import hmac

from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, abort
from flask_login import login_user, logout_user, login_required, current_user

from app.extensions import db
from app.models import User, UserStatus, Role
from app.auth.forms import LoginForm, RegisterForm, SetupAdminForm

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


def _setup_token_valid(submitted):
    """Constant-time comparison against SETUP_TOKEN so this can't be brute
    forced by timing. Never valid if SETUP_TOKEN isn't configured at all --
    that's what keeps this route a no-op on local dev and disables it for
    good once you unset the env var after using it."""
    expected = current_app.config.get("SETUP_TOKEN")
    return bool(expected) and bool(submitted) and hmac.compare_digest(submitted, expected)


@auth_bp.route("/setup", methods=["GET", "POST"])
def setup():
    """One-time bootstrap for a brand-new deployment: creates the database
    schema (safe to call even if it already exists) and the first Admin
    account, entirely through the browser so nobody needs to hand over
    database credentials to set this up. Requires ?token=<SETUP_TOKEN> (set
    in Vercel's environment variables) and refuses to do anything once any
    user already exists -- so it's safe to leave the route in place even
    after go-live, though removing the SETUP_TOKEN env var afterward is the
    cleanest way to retire it."""
    token = request.args.get("token") or request.form.get("token")
    if not _setup_token_valid(token):
        abort(404)

    db.create_all()
    if User.query.first() is not None:
        flash("Setup has already been completed -- an account already exists. Log in below.", "info")
        return redirect(url_for("auth.login"))

    form = SetupAdminForm()
    if form.validate_on_submit():
        # Belt-and-suspenders: the "no user exists yet" check above already
        # makes a collision very unlikely, but without this a race between
        # two simultaneous first-time submissions would surface as a raw
        # IntegrityError (User.username is unique) instead of a clean
        # message -- same check register() already does for the same reason.
        if User.query.filter_by(username=form.username.data.strip()).first():
            flash("That username is already taken.", "danger")
            return render_template("auth/setup.html", form=form, token=token)
        user = User(
            surname=form.surname.data.strip(),
            first_name=form.first_name.data.strip(),
            middle_name=(form.middle_name.data or "").strip() or None,
            position=form.position.data.strip(),
            department=form.department.data.strip(),
            role=Role.ADMIN.value,
            username=form.username.data.strip(),
            status=UserStatus.APPROVED.value,
        )
        user.set_password(form.password.data)
        db.session.add(user)
        db.session.commit()
        flash(f"Admin account '{user.username}' created. You can log in now.", "success")
        return redirect(url_for("auth.login"))

    return render_template("auth/setup.html", form=form, token=token)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard.index"))

    login_form = LoginForm(prefix="login")
    register_form = RegisterForm(prefix="register")
    open_register_modal = False

    if request.method == "POST" and request.form.get("form_name") == "login":
        if login_form.validate_on_submit():
            user = User.query.filter_by(username=login_form.username.data.strip()).first()
            if user is None or not user.check_password(login_form.password.data):
                flash("Invalid username or password.", "danger")
            elif user.status == UserStatus.PENDING.value:
                flash("Your registration is still awaiting Admin approval.", "warning")
            elif user.status == UserStatus.REJECTED.value:
                flash("Your registration was not approved. Contact an Admin.", "danger")
            else:
                login_user(user)
                next_page = request.args.get("next")
                return redirect(next_page or url_for("dashboard.index"))

    if request.method == "POST" and request.form.get("form_name") == "register":
        open_register_modal = True
        if register_form.validate_on_submit():
            if User.query.filter_by(username=register_form.username.data.strip()).first():
                flash("That username is already taken.", "danger")
            else:
                user = User(
                    surname=register_form.surname.data.strip(),
                    first_name=register_form.first_name.data.strip(),
                    middle_name=(register_form.middle_name.data or "").strip() or None,
                    position=register_form.position.data.strip(),
                    department=register_form.department.data.strip(),
                    role=register_form.role.data,
                    username=register_form.username.data.strip(),
                    status=UserStatus.PENDING.value,
                )
                user.set_password(register_form.password.data)
                db.session.add(user)
                db.session.commit()
                flash("Registration submitted. An Admin must approve your account before you can log in.", "success")
                return redirect(url_for("auth.login"))

    return render_template(
        "auth/login.html",
        login_form=login_form,
        register_form=register_form,
        open_register_modal=open_register_modal,
    )


@auth_bp.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("auth.login"))
