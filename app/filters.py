from decimal import Decimal, InvalidOperation

from app.models import role_label


def money(value):
    """Formats a number as XXX,XXX,XXX.XX -- thousands-separated, always 2 decimals."""
    if value is None:
        return "—"
    try:
        value = Decimal(str(value))
    except InvalidOperation:
        return "—"
    return "{:,.2f}".format(value)


def register(app):
    app.jinja_env.filters["money"] = money
    app.jinja_env.filters["role_label"] = role_label
