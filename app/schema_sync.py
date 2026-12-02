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

ROLE_RENAMES / USER_ROLE_ASSIGNMENTS below are the same idea applied to a
column's VALUES instead of its shape: a one-time, idempotent UPDATE against
whatever's already stored, run through this same deliberately-manual
button. Never remove a past entry there either -- it's a no-op update (0
rows) forever once nobody holds the old value, which is exactly what makes
it safe to leave in place.
"""
from sqlalchemy import inspect, text

from app.models import Role

# (table, column, DDL type clause) -- ADD COLUMN syntax is the same across
# SQLite and Postgres for a plain nullable column.
ADDITIVE_COLUMNS = [
    ("employees", "retired_at", "TIMESTAMP"),
    ("employees", "retired_by_id", "INTEGER"),
    ("claim_hospital_charges", "supplier_name", "VARCHAR(255)"),
    ("claims", "return_reason", "TEXT"),
    ("claims", "returned_by_id", "INTEGER"),
    ("claims", "returned_at", "TIMESTAMP"),
    ("claims", "returned_from_status", "VARCHAR(20)"),
    ("claims", "is_chargeable_to_office", "BOOLEAN"),
    ("claims", "notes", "TEXT"),
    ("claims", "cba_year", "VARCHAR(20)"),
    ("cash_advances", "liquidation_number", "VARCHAR(20)"),
    ("cash_advances", "return_or_number", "VARCHAR(100)"),
    ("cash_advances", "return_or_date", "DATE"),
    ("users", "extra_capabilities", "TEXT"),
    ("cash_advances", "return_amount", "NUMERIC(12,2)"),
    ("cash_advances", "requested_by_position", "VARCHAR(150)"),
    ("claims", "submitted_stage_days_banked", "INTEGER NOT NULL DEFAULT 0"),
    ("claims", "submitted_stage_reentered_at", "TIMESTAMP"),
    ("claims", "checked_stage_days_banked", "INTEGER NOT NULL DEFAULT 0"),
    ("claims", "checked_stage_reentered_at", "TIMESTAMP"),
    ("claims", "apply_deminimis", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("prescription_corrections", "old_prescribed_period_days", "INTEGER"),
    ("prescription_corrections", "new_prescribed_period_days", "INTEGER"),
    ("employees", "is_non_employee_placeholder", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("benefit_adjustments", "is_tax_only", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("benefit_adjustments", "jv_number", "VARCHAR(50)"),
    ("benefit_adjustments", "jv_date", "DATE"),
    ("adjustment_batches", "cv_number", "VARCHAR(50)"),
    ("adjustment_batches", "disbursement_date", "DATE"),
    ("adjustment_batches", "jv_number", "VARCHAR(50)"),
    ("adjustment_batches", "jv_date", "DATE"),
    ("claim_optical_dental_charges", "provider_name", "VARCHAR(150)"),
    ("cash_advances", "liquidation_jv_number", "VARCHAR(50)"),
    ("cash_advances", "liquidation_jv_date", "DATE"),
    ("payroll_batches", "cv_number", "VARCHAR(50)"),
    ("payroll_batches", "cv_date", "DATE"),
    ("payroll_batches", "disbursed_date", "DATE"),
    ("payroll_batches", "cv_info_updated_by_id", "INTEGER"),
    ("payroll_batches", "cv_info_updated_at", "TIMESTAMP"),
    ("cash_advances", "liquidation_jv_updated_by_id", "INTEGER"),
    ("cash_advances", "liquidation_jv_updated_at", "TIMESTAMP"),
    ("prescription_items", "maintenance_days_granted", "INTEGER"),
    ("prescription_corrections", "old_is_maintenance", "BOOLEAN"),
    ("prescription_corrections", "new_is_maintenance", "BOOLEAN"),
    ("claim_excess_decisions", "custom_amount", "NUMERIC(12,2)"),
]

# (old role value, new role value) -- every user currently holding the old
# value is switched to the new one. The old value is a permanent literal
# (not Role.ACCOUNTING.value -- that member no longer exists once the
# rename is confirmed complete), same as an ADDITIVE_COLUMNS entry: never
# edited or removed, so a stray future row still holding it (a late
# registration submitted before the rename shipped, say) keeps getting
# caught. A no-op UPDATE (0 rows) forever once nobody holds it.
ROLE_RENAMES = [
    ("accounting", Role.PAYROLL.value),
]

# (exact username, new role value) -- a one-time, deliberate promotion.
# Same safety rule as ROLE_RENAMES: the new role value must already be
# accepted everywhere the old one was before this runs, or the named user
# is locked out the instant this UPDATE lands.
USER_ROLE_ASSIGNMENTS = [
    ("Jam", Role.TAX_COMPLIANCE_OFFICER.value),
]


def ensure_schema(app, db):
    """Returns (added, role_changes): added is the list of (table, column)
    actually added; role_changes is the list of human-readable role
    migrations actually applied. Both empty if already up to date."""
    with app.app_context():
        # Creates any brand-new table declared in models.py that doesn't
        # exist yet (e.g. a new feature's own table) -- idempotent and never
        # touches a table that's already there, so it's safe to call on
        # every sync regardless of whether this deploy actually added one.
        db.create_all()

        inspector = inspect(db.engine)
        existing_tables = set(inspector.get_table_names())

        added = []
        role_changes = []
        with db.engine.begin() as conn:
            for table, column, ddl_type in ADDITIVE_COLUMNS:
                if table not in existing_tables:
                    continue  # db.create_all() will create it with this column already present
                columns = {c["name"] for c in inspector.get_columns(table)}
                if column in columns:
                    continue
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
                added.append((table, column))

            if "users" in existing_tables:
                for old_role, new_role in ROLE_RENAMES:
                    result = conn.execute(
                        text("UPDATE users SET role = :new_role WHERE role = :old_role"),
                        {"new_role": new_role, "old_role": old_role},
                    )
                    if result.rowcount:
                        role_changes.append(f"{result.rowcount} user(s): role '{old_role}' -> '{new_role}'")

                for username, new_role in USER_ROLE_ASSIGNMENTS:
                    result = conn.execute(
                        text("UPDATE users SET role = :new_role WHERE username = :username AND role != :new_role"),
                        {"new_role": new_role, "username": username},
                    )
                    if result.rowcount:
                        role_changes.append(f"{username}: role -> '{new_role}'")

        return added, role_changes
