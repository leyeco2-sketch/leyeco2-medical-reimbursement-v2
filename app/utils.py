import calendar
from functools import wraps
from datetime import date

from flask import abort
from flask_login import current_user


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if current_user.role not in roles:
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
