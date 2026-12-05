"""Server-side role checks used by every view."""
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied


def role_required(*checks):
    """Allow the view if the user passes any of the named checks.

    Example: @role_required("is_arena_admin", "is_desk")
    """

    def decorator(view):
        @login_required
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if not any(getattr(request.user, c, False) for c in checks):
                raise PermissionDenied("Your role cannot open this page.")
            return view(request, *args, **kwargs)

        return wrapper

    return decorator


admin_required = role_required("is_arena_admin")
organizer_required = role_required("is_organizer")
desk_required = role_required("is_desk")
staff_required = role_required("is_organizer", "is_desk")
