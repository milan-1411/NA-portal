"""Registration Portal (QR scanner + startup check-in) and the public investor check-in pages."""
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import desk_required
from directory.models import Investor, Startup
from events.models import Event, Table

from . import services as svc
from .models import InvestorCheckIn, StartupCheckIn
from .views_common import NoEvent, active_event, no_event_page, view_slot


# ---------------------------------------------------------------- Registration Portal


@desk_required
def checkin_page(request):
    """The registration desk screen: camera QR scanner, with manual search as a backup."""
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    return render(request, "desk/checkin.html", {"slot": view_slot(request, event), "section": "checkin"})


def _result_ctx(slot, startup, message=None, level=None):
    entry = StartupCheckIn.objects.filter(slot=slot, startup=startup).select_related(
        "current_session__table", "current_session__investor").first() if slot and startup else None
    position = None
    if entry and entry.status == StartupCheckIn.Status.WAITING:
        position = next((e.position for e in svc.waitlist(slot) if e.pk == entry.pk), None)
    ctx = {"slot": slot, "startup": startup, "entry": entry, "position": position,
           "message": message, "level": level,
           "display_status": svc.startup_display_status(startup, entry) if startup else None}
    if startup:
        from . import allocation
        event = startup.event
        # Opening ceremony attendance is a separate record, and the slot is information only:
        # neither one is checked by the check-in button.
        ctx.update(today=event.current_day, attendance=allocation.attendance_for(event, startup),
                   slot_info=allocation.startup_slot(event, startup))
    return ctx


@desk_required
def scan_lookup(request):
    """Identify a startup from a scanned QR code (or a manual pick) and show its details."""
    event = active_event()
    slot = view_slot(request, event)
    if request.GET.get("startup"):
        startup = Startup.objects.filter(event=event, pk=request.GET["startup"]).select_related("sector").first()
    else:
        startup = svc.startup_from_scan(event, request.GET.get("code", ""))
    if not startup:
        return render(request, "desk/_scan_result.html", {
            "message": "QR code not recognised. It does not belong to a registered startup. "
                       "Use the manual search below.", "level": "danger"})
    ctx = _result_ctx(slot, startup)
    if ctx["entry"]:
        ctx.update(message=f"Already checked in at {ctx['entry'].checked_in_at:%H:%M}. No new check-in was made.",
                   level="warning")
    return render(request, "desk/_scan_result.html", ctx)


@desk_required
def scan_token(request, token):
    """Opened when desk staff scan a startup QR with a phone's normal camera app."""
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    slot = view_slot(request, event)
    startup = Startup.objects.filter(event=event, qr_token=token).select_related("sector").first()
    if startup:
        ctx = _result_ctx(slot, startup)
        if ctx["entry"]:
            ctx.update(message=f"Already checked in at {ctx['entry'].checked_in_at:%H:%M}.", level="warning")
    else:
        ctx = {"message": "QR code not recognised. It does not belong to a registered startup.", "level": "danger"}
    return render(request, "desk/scan_page.html", {**ctx, "section": "checkin", "slot": slot})


@desk_required
@require_POST
def checkin_startup(request, startup_id):
    """Confirm check-in. Creates the check-in record and puts the startup on the waiting list."""
    event = active_event()
    slot = view_slot(request, event)
    startup = get_object_or_404(Startup.objects.select_related("sector"), pk=startup_id, event=event)
    try:
        if not slot:
            raise svc.ArenaError("No active event. Ask an admin to create it in Setup.")
        svc.checkin_startup(slot, startup.id, request.user)
        ctx = _result_ctx(slot, startup)
        ctx.update(message=f"Checked in. {startup.name} is on the waiting list at position {ctx['position']}.",
                   level="success", just_checked_in=True)
    except svc.ArenaError as e:
        ctx = _result_ctx(slot, startup, str(e), "warning")
    if request.headers.get("HX-Request"):
        return render(request, "desk/_scan_result.html", ctx)
    return render(request, "desk/scan_page.html", {**ctx, "section": "checkin"})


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
def queue_page(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    return render(request, "desk/queue.html", {"slot": view_slot(request, event), "section": "queue"})


@desk_required
def queue_partial(request):
    event = active_event()
    slot = view_slot(request, event)
    entries = svc.waitlist(slot, include_in_session=request.GET.get("all") == "1") if slot else []
    return render(request, "partials/waitlist_table.html", {"entries": entries, "mode": "desk"})


# ---------------------------------------------------------------- Investor check-in: one common QR code


def investor_checkin(request):
    """Public page behind the common investor QR code: name + table number."""
    event = Event.active()
    slot = view_slot(request, event) if event else None
    ctx = {"event": event, "slot": slot, "name": "", "table_number": ""}
    if not slot:
        ctx["error"] = "Check-in is not open right now. Please ask an organizer."
        return render(request, "public/investor_checkin.html", ctx)
    if request.method != "POST":
        return render(request, "public/investor_checkin.html", ctx)

    name = request.POST.get("name", "").strip()[:200]
    table_number = request.POST.get("table_number", "").strip()[:6]
    ctx.update(name=name, table_number=table_number)
    if not name or not table_number:
        ctx["error"] = "Please enter your registered name and your table number."
        return render(request, "public/investor_checkin.html", ctx)

    investor = None
    if request.POST.get("investor"):
        investor = Investor.objects.filter(event=event, is_active=True, pk=request.POST["investor"]).first()
    if not investor:
        investor, choices = svc.find_investor_by_name(event, name)
        if not investor:
            if choices and all(" ".join(c.full_name.split()).lower() == " ".join(name.split()).lower() for c in choices):
                ctx.update(choices=choices, choose_reason="same_name")
            elif choices:
                ctx.update(choices=choices, choose_reason="suggest",
                           error=f"We couldn't find “{name}” exactly. Is it one of these?")
            else:
                ctx["error"] = (f"We couldn't find “{name}” in the investor list. Please type your name as "
                                "registered, or ask an organizer.")
            return render(request, "public/investor_checkin.html", ctx)

    if event.investor_checkin_requires_phone and investor.phone_last4:
        given = request.POST.get("phone4")
        if given is None or given.strip() != investor.phone_last4:
            ctx.update(picked=investor, ask_phone=True)
            if given is not None:
                ctx["error"] = "Those digits don't match our records. Please try again or ask an organizer."
            return render(request, "public/investor_checkin.html", ctx)

    try:
        ci = svc.investor_checkin_at_number(slot, table_number, investor.id, None, InvestorCheckIn.Method.QR)
    except svc.ArenaError as e:
        ctx.update(error=str(e), picked=investor)
        return render(request, "public/investor_checkin.html", ctx)
    return render(request, "public/qr_done.html", {"table": ci.table, "slot": slot, "investor": investor,
                                                     "event": event, "prefs": investor.ranked_preferences()})


# ---------------------------------------------------------------- old per-table QR links (still work)


def qr_checkin(request, token):
    """Older per-table QR codes keep working: they open the common form with the table filled in."""
    table = get_object_or_404(Table.objects.select_related("event"), qr_token=token, is_active=True)
    event = table.event
    slot = view_slot(request, event) if event.is_active else None
    ctx = {"event": event, "slot": slot, "name": "", "table_number": str(table.number)}
    if not slot:
        ctx["error"] = "Check-in is not open right now. Please ask an organizer."
    return render(request, "public/investor_checkin.html", ctx)


def qr_checkin_submit(request, token):
    return redirect("investor_checkin")


def startup_qr_image(request, token):
    """Public QR picture for a startup, so a mail merge can show it. Knowing the link is the same as
    having the QR code itself; the desk still has to scan it to check anyone in."""
    from directory.models import Startup
    from . import startup_qr
    startup = Startup.objects.filter(qr_token=token).first()
    if not startup or len(token) < 20:
        raise Http404()
    resp = HttpResponse(startup_qr.qr_png(startup, request), content_type="image/png")
    resp["Cache-Control"] = "public, max-age=86400"
    return resp
