import os

BASE_DIR = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")


def _database_url():
    """DATABASE_URL, with a bare postgres:// / postgresql:// URL rewritten to
    name the psycopg2 driver explicitly. SQLAlchemy 2.1 changed what a bare
    postgresql:// means -- from psycopg2 to psycopg (v3), which isn't
    installed here -- so the first Vercel build to resolve 2.1 crashed every
    function at startup (ModuleNotFoundError: psycopg) while builds made
    before it kept working. Spelling the driver out keeps the app on
    psycopg2 whichever SQLAlchemy version gets installed."""
    url = os.environ.get("DATABASE_URL", f"sqlite:///{os.path.join(INSTANCE_DIR, 'reimbursement.db')}")
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")
    # Authorizes the one-time /auth/setup page that creates the database
    # schema and the first Admin account on a brand-new deployment (see
    # app/auth/routes.py). Unset locally on purpose -- local dev already has
    # a database and doesn't need this route to do anything.
    SETUP_TOKEN = os.environ.get("SETUP_TOKEN")
    SQLALCHEMY_DATABASE_URI = _database_url()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Neon (and serverless Postgres generally) suspends idle connections --
    # and, on autoscaling tiers, the whole compute instance -- on its own
    # schedule. Without this, a Vercel function reusing a warm instance
    # (Fluid compute) can hand SQLAlchemy a connection Neon has already
    # closed ("SSL connection has been closed unexpectedly"), or a fresh
    # connection attempt can hang waiting on a suspended compute to wake up
    # with no time limit -- which is what actually eats a request's entire
    # 60s Vercel budget as a silent timeout rather than a fast, clear
    # error. pool_pre_ping tests a pooled connection before handing it to a
    # request and transparently opens a fresh one if it's gone stale;
    # pool_recycle proactively retires connections before they're likely to
    # go stale; connect_timeout bounds how long establishing a brand new
    # one is allowed to take, so a genuinely stuck attempt fails within
    # seconds instead of riding out the full request budget. psycopg2-only
    # (SQLite's driver doesn't take this kwarg), so local dev is unaffected.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }
    if SQLALCHEMY_DATABASE_URI.startswith("postgres"):
        SQLALCHEMY_ENGINE_OPTIONS["connect_args"] = {"connect_timeout": 10}
    UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(INSTANCE_DIR, "uploads"))
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16 MB per upload request
    ALLOWED_UPLOAD_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "gif", "doc", "docx", "xls", "xlsx"}
