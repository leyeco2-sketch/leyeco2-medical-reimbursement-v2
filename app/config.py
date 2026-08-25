import os

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")
    # Authorizes the one-time /auth/setup page that creates the database
    # schema and the first Admin account on a brand-new deployment (see
    # app/auth/routes.py). Unset locally on purpose -- local dev already has
    # a database and doesn't need this route to do anything.
    SETUP_TOKEN = os.environ.get("SETUP_TOKEN")
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{os.path.join(INSTANCE_DIR, 'reimbursement.db')}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Neon (and serverless Postgres generally) suspends idle connections on
    # its own schedule -- without this, a Vercel function reusing a warm
    # instance (Fluid compute) can hand SQLAlchemy a connection Neon has
    # already closed, surfacing as "SSL connection has been closed
    # unexpectedly". pool_pre_ping tests each pooled connection with a
    # cheap query before handing it to a request and transparently opens a
    # fresh one if it's gone stale; pool_recycle proactively retires
    # connections before they're likely to go stale in the first place.
    # Harmless no-ops against local SQLite.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }
    UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(INSTANCE_DIR, "uploads"))
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB per upload request
    ALLOWED_UPLOAD_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "gif", "doc", "docx", "xls", "xlsx"}
