from flask import Blueprint, render_template, redirect, url_for, flash, request
from flask_login import login_user, logout_user, login_required, current_user

from app.extensions import db
from app.models import User, UserStatus
from app.auth.forms import LoginForm, RegisterForm

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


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
