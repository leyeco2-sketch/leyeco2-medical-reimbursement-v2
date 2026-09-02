"""Tiny additive-only schema sync.

There's no Alembic migration history in this project -- schema changes have
always been applied as direct ALTER TABLE statements against the local dev
database. That doesn't reach the production Neon database, whose
credentials are deliberately never shared with the dev/session tooling.
This closes that gap: each entry below is checked against whatever
database is actually connected (SQLite locally, Postgres in production)
and added if missing.

IMPORTANT: this must be triggered DELIBERATELY -- via `flask sync-schema`
locally, or the Admin-only /admin/sync-schema route in production -- never
automatically on every app boot. It used to run inside create_app(), which
added a mandatory extra database round-trip to every single cold start
forever (not just the one time it was actually needed) and caused a real
production outage when that round-trip hung. See git history for that
incident before reintroducing anything like it.

Every entry must stay purely additive (new nullable column) -- never edit
or remove a past entry once it's shipped, since that history doubles as
the changelog.
"""
from sqlalchemy import inspect, text

# (table, column, DDL type clause) -- ADD COLUMN syntax is the same across
# SQLite and Postgres for a plain nullable column.
ADDITIVE_COLUMNS = [
    ("employees", "retired_at", "TIMESTAMP"),
    ("employees", "retired_by_id", "INTEGER"),
    ("claim_hospital_charges", "supplier_name", "VARCHAR(255)"),
]


def ensure_schema(app, db):
    """Returns the list of (table, column) actually added, empty if already
    up to date."""
    with app.app_context():
        # Creates any brand-new table declared in models.py that doesn't
        # exist yet (e.g. a new feature's own table) -- idempotent and never
        # touches a table that's already there, so it's safe to call on
        # every sync regardless of whether this deploy actually added one.
        db.create_all()

        inspector = inspect(db.engine)
        existing_tables = set(inspector.get_table_names())

        added = []
        with db.engine.begin() as conn:
            for table, column, ddl_type in ADDITIVE_COLUMNS:
                if table not in existing_tables:
                    continue  # db.create_all() will create it with this column already present
                columns = {c["name"] for c in inspector.get_columns(table)}
                if column in columns:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
                added.append((table, column))
        return added
