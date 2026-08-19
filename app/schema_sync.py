"""Tiny additive-only schema sync, run once per app boot (see create_app()).

There's no Alembic migration history in this project -- schema changes have
always been applied as direct ALTER TABLE statements against the local dev
database. That doesn't reach the production Neon database, whose
credentials are deliberately never shared with the dev/session tooling.
This closes that gap: each entry below is checked against whatever
database is actually connected (SQLite locally, Postgres in production)
and added if missing, so a new column shows up automatically on the next
deploy without anyone needing direct database access. Every entry must
stay purely additive (new nullable column) -- never edit or remove a past
entry once it's shipped, since that history doubles as the changelog.
"""
from sqlalchemy import inspect, text

# (table, column, DDL type clause) -- ADD COLUMN syntax is the same across
# SQLite and Postgres for a plain nullable column.
ADDITIVE_COLUMNS = [
    ("employees", "retired_at", "TIMESTAMP"),
    ("employees", "retired_by_id", "INTEGER"),
]


def ensure_schema(app, db):
    with app.app_context():
        try:
            inspector = inspect(db.engine)
            existing_tables = set(inspector.get_table_names())
        except Exception:
            return  # no database reachable yet -- nothing to sync

        with db.engine.begin() as conn:
            for table, column, ddl_type in ADDITIVE_COLUMNS:
                if table not in existing_tables:
                    continue  # db.create_all() will create it with this column already present
                columns = {c["name"] for c in inspector.get_columns(table)}
                if column in columns:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
