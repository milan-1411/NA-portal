"""Organizer Portal: Arena Status, Waitlist, Startup Finding."""
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts.permissions import organizer_required

from . import services as svc
from .models import MentorshipSession
from .views_common import (
    NoEvent, active_event, confirmed, get_table, no_event_page, perform, resolve_startup, view_slot,
)


def _ctx(request):
    event = active_event()
    slot = view_slot(request, event)
    return event, slot


@organizer_required
def arena_status(request):
    try:
        event, slot = _ctx(request)
    except NoEvent:
        return no_event_page(request)
    return render(request, "organizer/arena.html", {"slot": slot, "section": "arena", **_arena_ctx(request, slot)})


def _arena_ctx(request, slot):
    if not slot:
        return {"states": [], "candidates": []}
    tables = svc.organizer_tables(slot, request.user)
    candidates = [e for e in svc.waitlist(slot)]
    return {"states": svc.table_states(slot, tables), "candidates": candidates,
            "extension": slot.day.event.extension_minutes}


@organizer_required
def arena_partial(request):
    event, slot = _ctx(request)
    return render(request, "organizer/_arena_tables.html", {"slot": slot, **_arena_ctx(request, slot)})


@organizer_required
@require_POST
def start_session(request):
    event, slot = _ctx(request)
    table = get_table(event, request.POST.get("table_id"), by_number=False)
    startup = resolve_startup(event, request.POST.get("startup"))

    def go():
        if not slot:
            raise svc.ArenaError("No current slot.")
        if not table:
            raise svc.ArenaError("Choose a table.")
        if not startup:
            raise svc.ArenaError(f"No startup matches '{request.POST.get('startup', '')}'.")
        return svc.start_session(slot, table, startup.id, request.user, confirm_off_sector=confirmed(request))

    return perform(request, go, lambda s: f"Round {s.round_number} started: {s.startup.name} at {s.table}.", "org_arena")


@organizer_required
@require_POST
def end_session(request, session_id):
    return perform(request, lambda: svc.end_session(session_id, request.user),
                   lambda s: f"Session ended. {s.startup.name} completed Round {s.round_number}."
                   + (" It has finished both rounds." if s.round_number == 2 else " It is back on the waiting list."),
                   "org_arena")


@organizer_required
@require_POST
def extend_session(request, session_id):
    minutes = request.POST.get("minutes") or active_event().extension_minutes
    return perform(request, lambda: svc.extend_session(session_id, minutes, request.user),
                   lambda s: f"{s.table} extended by {minutes} min.", "org_arena")


@organizer_required
@require_POST
def cancel_session(request, session_id):
    return perform(request, lambda: svc.cancel_session(session_id, request.user, request.POST.get("reason", "")),
                   "Session cancelled. No round was counted and the startup kept its queue position.", "org_arena")


@organizer_required
@require_POST
def flag_table(request, table_id):
    event, slot = _ctx(request)
    table = get_table(event, table_id, by_number=False)
    if table and slot:
        svc.raise_attention(slot, table, request.POST.get("reason") or "Flagged by organizer", request.user)
        messages.success(request, f"{table} flagged for attention.")
    return redirect(request.POST.get("next") or "org_arena")


@organizer_required
def waitlist_page(request):
    try:
        event, slot = _ctx(request)
    except NoEvent:
        return no_event_page(request)
    return render(request, "organizer/waitlist.html", {"slot": slot, "section": "waitlist"})


@organizer_required
def waitlist_partial(request):
    event, slot = _ctx(request)
    entries = []
    if slot:
        entries = svc.waitlist(slot, include_in_session=request.GET.get("all") == "1")
    return render(request, "partials/waitlist_table.html", {"entries": entries, "mode": "organizer"})


@organizer_required
def finding_page(request):
    try:
        event, slot = _ctx(request)
    except NoEvent:
        return no_event_page(request)
    my_tables = svc.organizer_tables(slot, request.user) if slot else []
    return render(request, "organizer/finding.html", {
        "slot": slot, "section": "finding", "table_no": request.GET.get("table", ""), "my_tables": my_tables})


@organizer_required
def finding_partial(request):
    event, slot = _ctx(request)
    table_no = request.GET.get("table", "").strip()
    ctx = {"table_no": table_no, "slot": slot}
    if slot and table_no:
        table = get_table(event, table_no)
        ctx["table"] = table
        mine = request.user.is_arena_admin or (table and table in svc.organizer_tables(slot, request.user))
        if table and not mine:
            ctx["not_mine"] = True
        elif table:
            ci, groups = svc.startup_finding(slot, table)
            ctx.update(checkin=ci, groups=groups,
                       active=MentorshipSession.objects.filter(table=table, status="active").select_related("startup").first(),
                       is_mine=True)
    return render(request, "organizer/_finding_results.html", ctx)
