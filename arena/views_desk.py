"""Registration & Waiting Area Portal, plus the public investor QR check-in."""
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from accounts.permissions import desk_required, staff_required
from directory.models import Investor, Startup
from events.models import Event, Table

from . import services as svc
from .models import InvestorCheckIn, StartupCheckIn
from .views_common import NoEvent, active_event, confirmed, get_table, no_event_page, perform, view_slot


@desk_required
def checkin_page(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    slot = view_slot(request, event)
    return render(request, "desk/checkin.html", {"slot": slot, "section": "checkin"})


@desk_required
def startup_search(request):
    event = active_event()
    slot = view_slot(request, event)
    q = request.GET.get("q", "").strip()
    results = []
    if len(q) >= 2 and slot:
        qs = (Startup.objects.filter(event=event)
              .filter(Q(name__icontains=q) | Q(registration_id__icontains=q))
              .select_related("sector").order_by("name")[:25])
        entries = {e.startup_id: e for e in StartupCheckIn.objects.filter(slot=slot, startup__in=qs)}
        for s in qs:
            e = entries.get(s.id)
            results.append({"startup": s, "entry": e, "status": svc.startup_display_status(s, e)})
    return render(request, "desk/_search_results.html", {"results": results, "q": q})


@desk_required
@require_POST
def checkin_startup(request, startup_id):
    event = active_event()
    slot = view_slot(request, event)

    def go():
        if not slot:
            raise svc.ArenaError("No current slot. Ask an admin to set it.")
        return svc.checkin_startup(slot, startup_id, request.user)

    def ok(entry):
        pos = next((e.position for e in svc.waitlist(slot) if e.pk == entry.pk), "?")
        return f"{entry.startup.name} checked in. Queue position {pos}."

    return perform(request, go, ok, "desk_checkin")


@staff_required
def queue_page(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    return render(request, "desk/queue.html", {"slot": view_slot(request, event), "section": "queue",
                                               "tables": Table.objects.filter(event=event, is_active=True)})


@staff_required
def queue_partial(request):
    event = active_event()
    slot = view_slot(request, event)
    entries = []
    if slot:
        svc.expire_stale_calls(slot)
        entries = svc.waitlist(slot, include_in_session=request.GET.get("all") == "1")
    return render(request, "partials/waitlist_table.html", {
        "entries": entries, "mode": "desk", "tables": Table.objects.filter(event=event, is_active=True)})


@staff_required
@require_POST
def mark_called(request, entry_id):
    event = active_event()
    table = get_table(event, request.POST.get("table_number")) if request.POST.get("table_number") else None
    status = request.POST.get("status")
    if status == "waiting":
        return perform(request, lambda: svc.release_call(entry_id, request.user), "Back to Waiting.", "desk_queue")
    return perform(
        request,
        lambda: svc.call_startup(entry_id, table, request.user, dispatched=status == "dispatched", confirm=confirmed(request)),
        lambda e: f"{e.startup.name}: {e.get_queue_status_display()}" + (f" for {e.called_for_table}" if e.called_for_table else ""),
        "desk_queue")


# ---------------------------------------------------------------- public QR check-in (no login)


def qr_checkin(request, token):
    table = get_object_or_404(Table.objects.select_related("event"), qr_token=token, is_active=True)
    event = table.event
    slot = view_slot(request, event) if event.is_active else None
    ctx = {"table": table, "slot": slot, "event": event}
    if not slot:
        ctx["error"] = "Check-in is not open right now. Please ask an organizer."
        return render(request, "public/qr_checkin.html", ctx)
    current = InvestorCheckIn.objects.filter(slot=slot, table=table, is_active=True).select_related("investor").first()
    ctx["current"] = current
    q = request.GET.get("q", "").strip()
    if len(q) >= 2:
        ctx["q"] = q
        ctx["matches"] = Investor.objects.filter(event=event, is_active=True, full_name__icontains=q).order_by("full_name")[:10]
    pick = request.GET.get("investor")
    if pick:
        ctx["picked"] = Investor.objects.filter(event=event, is_active=True, pk=pick).first()
    return render(request, "public/qr_checkin.html", ctx)


@require_POST
def qr_checkin_submit(request, token):
    table = get_object_or_404(Table.objects.select_related("event"), qr_token=token, is_active=True)
    event = table.event
    slot = view_slot(request, event)
    investor = Investor.objects.filter(event=event, is_active=True, pk=request.POST.get("investor")).first()
    ctx = {"table": table, "slot": slot, "event": event, "picked": investor}
    if not slot or not investor:
        ctx["error"] = "Please choose your name again."
        return render(request, "public/qr_checkin.html", ctx)
    if event.investor_checkin_requires_phone and investor.phone_last4:
        if request.POST.get("phone4", "").strip() != investor.phone_last4:
            ctx["error"] = "Those digits don't match our records. Please try again or ask an organizer."
            return render(request, "public/qr_checkin.html", ctx)
    try:
        svc.investor_checkin(slot, table, investor.id, None, InvestorCheckIn.Method.QR)
    except svc.ArenaError as e:
        ctx["error"] = str(e)
        return render(request, "public/qr_checkin.html", ctx)
    return render(request, "public/qr_done.html", {"table": table, "slot": slot, "investor": investor, "event": event,
                                                     "prefs": investor.ordered_preferences()})
