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

    from app.schema_sync import ensure_schema
    ensure_schema(app, db)

    from app.models import User, UserStatus
    from flask_login import current_user

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    @app.context_processor
    def inject_pending_user_count():
        if current_user.is_authenticated and current_user.role == "admin":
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

    from flask import redirect, url_for

    @app.route("/")
    def index():
        return redirect(url_for("dashboard.index"))

    from app import cli
    cli.register(app)

    from app import filters
    filters.register(app)

    return app
