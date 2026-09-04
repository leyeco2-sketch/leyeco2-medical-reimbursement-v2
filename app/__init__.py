import os

from flask import Flask

from app.config import Config
from app.extensions import db, login_manager, migrate


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Vercel's filesystem is read-only outside /tmp -- these directories are
    # only needed for local-disk uploads / local SQLite, neither of which is
    # ever used on Vercel regardless of whether Blob/Postgres happen to be
    # configured yet (see app/storage.py and DATABASE_URL). Vercel sets the
    # VERCEL env var in every deployment, so this is the one true signal --
    # BLOB_READ_WRITE_TOKEN alone isn't, since it can be added after the
    # first deploy.
    if not os.environ.get("VERCEL"):
        os.makedirs(app.config["UPLOAD_DIR"], exist_ok=True)
        if app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///"):
            os.makedirs(os.path.dirname(app.config["SQLALCHEMY_DATABASE_URI"].replace("sqlite:///", "")), exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)

    from app.models import User, UserStatus, Role
    from flask_login import current_user

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    @app.context_processor
    def inject_pending_user_count():
        if current_user.is_authenticated and current_user.role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value):
            count = User.query.filter_by(status=UserStatus.PENDING.value).count()
            return {"pending_user_count": count}
        return {"pending_user_count": 0}

    from app.auth.routes import auth_bp
    from app.admin.routes import admin_bp
    from app.employees.routes import employees_bp
    from app.claims.routes import claims_bp
    from app.dashboard.routes import dashboard_bp
    from app.reports.routes import reports_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(employees_bp)
    app.register_blueprint(claims_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(reports_bp)

    from app.models import BenefitType, Capability

    @app.context_processor
    def inject_claims_nav_types():
        # The sidebar's expandable "Claims" submenu needs the same
        # benefit-type list the All Claims tab's own picker buttons use --
        # pulled from every page via this context processor rather than
        # every route remembering to pass it, since the sidebar itself is
        # shared chrome (see base.html). Same role gates _build_workspace_context
        # (app/claims/routes.py) applies to each corresponding Claims Workspace
        # tab, copied here so the sidebar never links to a tab a role can't see.
        if not current_user.is_authenticated:
            return {"claims_nav_types": [], "claims_nav_visibility": {}}
        role = current_user.role
        return {
            "claims_nav_types": BenefitType.choices(),
            "claims_nav_visibility": {
                "new_claim": role in (Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value),
                "checker": role in (Role.CHECKER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value),
                "audit": role in (Role.AUDIT.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value),
                "payroll": role in (Role.PAYROLL.value, Role.CASHIER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
                    or current_user.has_capability(Capability.GENERATE_PAYROLL.value),
                "returned": role in (Role.PREPARER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value),
                "cash_advances": role in (Role.PREPARER.value, Role.AUDIT.value, Role.BOOKKEEPER.value, Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value)
                    or current_user.has_capability(Capability.CONFIRM_LIQUIDATION.value),
                "adjustments": role in (Role.ADMIN.value, Role.TAX_COMPLIANCE_OFFICER.value),
            },
        }

    from flask import redirect, url_for

    @app.route("/")
    def index():
        return redirect(url_for("dashboard.index"))

    from app import cli
    cli.register(app)

    from app import filters
    filters.register(app)

    return app
