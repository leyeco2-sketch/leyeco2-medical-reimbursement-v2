import calendar
from functools import wraps
from datetime import date

from flask import abort
from flask_login import current_user


def roles_required(*roles, capabilities=None):
    """Gates a view to a fixed set of roles. `capabilities` is an optional
    extra allowance: a user whose role isn't listed can still pass if the
    Tax Compliance Officer has granted them one of these Capability values
    (see User.has_capability) -- checked in addition to, never instead of,
    the normal role gate."""
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if current_user.role not in roles and not (capabilities and current_user.has_capability(*capabilities)):
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


def current_year():
    return date.today().year


def upper_filter(value):
    return value.upper() if value else value


def add_months(d, months):
    """Add a whole number of calendar months to a date, clamping the day to
    the target month's last valid day (e.g. Jan 31 + 1 month -> Feb 28/29)."""
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)
