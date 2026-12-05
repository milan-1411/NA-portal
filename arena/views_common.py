"""Helpers shared by all portal views."""
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from directory.models import Startup
from events.models import Event, EventSlot, Table

from .services import ArenaError, NeedsConfirmation


class NoEvent(Exception):
    pass


def active_event():
    event = Event.active()
    if not event:
        raise NoEvent()
    return event


def view_slot(request, event, allow_param=False):
    """The slot a page shows: the event's current slot, or ?slot= for admins."""
    if allow_param and request.GET.get("slot"):
        slot = EventSlot.objects.filter(pk=request.GET["slot"], day__event=event).select_related("day__event").first()
        if slot:
            return slot
    if event.current_slot_id:
        return EventSlot.objects.select_related("day__event").get(pk=event.current_slot_id)
    return None


def next_url(request, default):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return nxt
    return default


def confirmed(request):
    return request.POST.get("confirm") == "1"


def perform(request, fn, success, default_next):
    """Run a service call and turn rule failures into messages.

    A NeedsConfirmation shows a confirm page that re-posts the same form with confirm=1.
    """
    try:
        result = fn()
        if success:
            messages.success(request, success(result) if callable(success) else success)
    except NeedsConfirmation as e:
        fields = [(k, v) for k, v in request.POST.items() if k not in ("csrfmiddlewaretoken", "confirm")]
        return render(request, "confirm.html", {"message": str(e), "fields": fields, "action": request.path,
                                                "back": next_url(request, default_next)})
    except ArenaError as e:
        messages.error(request, str(e))
    return redirect(next_url(request, default_next))


def get_table(event, number_or_id, by_number=True):
    try:
        val = int(str(number_or_id).strip())
    except (TypeError, ValueError):
        return None
    qs = Table.objects.filter(event=event)
    return qs.filter(number=val).first() if by_number else qs.filter(pk=val).first()


def resolve_startup(event, text):
    """Accept 'REG123 — Name', a registration ID, or an exact name."""
    text = (text or "").strip()
    if not text:
        return None
    reg = text.split(" — ")[0].strip()
    s = Startup.objects.filter(event=event, registration_id__iexact=reg).first()
    if s:
        return s
    if text.isdigit():
        s = Startup.objects.filter(event=event, pk=int(text)).first()
        if s:
            return s
    return Startup.objects.filter(event=event, name__iexact=text).first()


def no_event_page(request):
    return render(request, "no_event.html", status=200)
