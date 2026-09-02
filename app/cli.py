import click

from app.extensions import db
from app.models import User, UserStatus, Role


def register(app):
    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.option("--surname", prompt=True)
    @click.option("--first-name", prompt="First name")
    @click.option("--middle-name", prompt="Middle name (blank if none)", default="")
    @click.option("--position", prompt=True, default="Administrator")
    @click.option("--department", prompt=True, default="Finance")
    @click.option(
        "--password", prompt=True, hide_input=True, confirmation_prompt=True,
        help="Can also be passed non-interactively for scripted setup.",
    )
    def create_admin(username, surname, first_name, middle_name, position, department, password):
        """Bootstrap the first Admin account (registration normally needs an
        existing Admin to approve it, so this seeds one directly)."""
        existing = User.query.filter_by(username=username).first()
        if existing:
            click.echo(f"User '{username}' already exists.")
            return

        if len(password) < 6:
            click.echo("Password must be at least 6 characters.")
            return

        user = User(
            surname=surname.upper(),
            first_name=first_name.upper(),
            middle_name=middle_name.upper() or None,
            position=position.upper(),
            department=department.upper(),
            role=Role.ADMIN.value,
            username=username,
            status=UserStatus.APPROVED.value,
        )
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        click.echo(f"Admin '{username}' created and approved.")

    @app.cli.command("sync-schema")
    def sync_schema():
        """Applies any additive columns listed in app/schema_sync.py that
        aren't already present on the connected database. Deliberately NOT
        run automatically on app boot (see admin/routes.py's sync_schema
        route for why) -- run this by hand against local dev, or via that
        Admin-only route in production, whenever a new entry is added."""
        from app.schema_sync import ensure_schema
        added, role_changes = ensure_schema(app, db)
        if added:
            click.echo("Added: " + ", ".join(f"{t}.{c}" for t, c in added))
        if role_changes:
            click.echo("Role changes applied: " + "; ".join(role_changes))
        if not added and not role_changes:
            click.echo("Already up to date -- nothing to add.")
