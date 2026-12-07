from .models import Event


def current_event(request):
    if not request.user.is_authenticated:
        return {"arena_event": None, "arena_slot": None}
    event = Event.active()
    return {"arena_event": event, "arena_slot": event.ensure_session() if event else None}
