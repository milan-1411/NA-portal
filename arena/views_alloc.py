"""Opening ceremony attendance, Day 1.1 / 1.2 slot allocation, the public slot lookup, and the
one-click initial table allocation."""
import csv
import io

import segno
from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import admin_required, desk_required, organizer_required, staff_required
from directory.models import Startup
from events.models import Event

from . import allocation as alloc
from . import startup_qr
from .models import (
    OpeningAttendance,
    SlotAllocation,
    TableAllocation,
    TableAllocationItem,
)
from .services import ArenaError
from .views_common import NoEvent, active_event, no_event_page, view_slot


# --------------------------------------------------------------------------- attendance


@desk_required
@require_POST
def mark_attendance(request, startup_id):
    """Desk: the "Attendance" option on a scanned startup. Never checks the startup in."""
    from .views_desk import _result_ctx

    event = active_event()
    slot = view_slot(request, event)
    startup = get_object_or_404(Startup.objects.select_related("sector"), pk=startup_id, event=event)
    try:
        rec, created = alloc.mark_attendance(event, startup.id, request.user)
        if created:
            msg, level = f"Attendance recorded: {startup.name} is present at the Day {rec.day} opening ceremony.", "success"
        else:
            msg, level = (f"Already marked present for Day {rec.day} at "
                          f"{timezone.localtime(rec.marked_at):%H:%M}. Nothing changed."), "warning"
    except ArenaError as e:
        msg, level = str(e), "danger"
    ctx = _result_ctx(slot, startup, msg, level)
    if request.headers.get("HX-Request"):
        return render(request, "desk/_scan_result.html", ctx)
    return render(request, "desk/scan_page.html", {**ctx, "section": "checkin"})


@staff_required
def attendance_page(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    if request.method == "POST":
        op = request.POST.get("op")
        try:
            if op == "remove":
                if not request.user.is_arena_admin:
                    raise ArenaError("Only an admin can remove an attendance record.")
                rec = alloc.remove_attendance(event, request.POST.get("id"), request.user)
                messages.success(request, f"{rec.startup.name}: Day {rec.day} attendance removed.")
            elif op == "set_day":
                if not request.user.is_arena_admin:
                    raise ArenaError("Only an admin can change today's day.")
                alloc.set_current_day(event, request.POST.get("day"), request.user)
                messages.success(request, f"Today is now Day {event.current_day}. New attendance is recorded for Day {event.current_day}.")
        except ArenaError as e:
            messages.error(request, str(e))
        return redirect(reverse("attendance") + f"?day={request.POST.get('view_day', event.current_day)}")
    try:
        day = alloc._day(request.GET.get("day") or event.current_day)
    except ArenaError:
        day = event.current_day
    q = request.GET.get("q", "").strip()
    rows = OpeningAttendance.objects.filter(event=event, day=day).select_related("startup__sector", "marked_by")
    if q:
        rows = rows.filter(startup__name__icontains=q)
    if request.GET.get("download") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="opening_attendance_day{day}.csv"'
        w = csv.writer(resp)
        w.writerow(["Registration ID", "Startup", "Sector", "Assigned day", "Marked at", "Marked by"])
        for r in rows:
            w.writerow([r.startup.registration_id, r.startup.name, r.startup.sector, r.startup.assigned_day or "",
                        timezone.localtime(r.marked_at).strftime("%Y-%m-%d %H:%M"), r.marked_by or ""])
        return resp
    day_total = Startup.objects.filter(event=event, assigned_day=day).exclude(status=Startup.Status.REMOVED).count()
    return render(request, "attendance/list.html", {
        "rows": rows, "day": day, "q": q, "event": event, "day_total": day_total,
        "present_of_day": rows.filter(startup__assigned_day=day).count() if not q else None,
        "section": "attendance", "slot": view_slot(request, event)})


# --------------------------------------------------------------------------- Day 1.1 / 1.2 allocation


@organizer_required
def slot_allocation(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    slot = view_slot(request, event)
    day = alloc.SPLIT_DAY
    if request.method == "POST":
        return _slot_allocation_post(request, event, slot, day)
    draft = SlotAllocation.objects.filter(event=event, day=day, status=SlotAllocation.Status.DRAFT).first()
    final = SlotAllocation.objects.filter(event=event, day=day, status=SlotAllocation.Status.FINAL).first()
    show = draft or final
    entries = list(show.entries.select_related("startup__sector")) if show else []
    if show and request.GET.get("download") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="day1_slot_allocation_{show.status}.csv"'
        w = csv.writer(resp)
        w.writerow(["Slot", "Rank", "Registration ID", "Startup", "Sector", "Attended", "Reason"])
        for e in entries:
            w.writerow([alloc.SLOT_LABELS[e.slot], e.rank or "", e.startup.registration_id, e.startup.name,
                        e.startup.sector, "Yes" if e.attended else "No", e.reason])
        return resp
    counts = {d: Startup.objects.filter(event=event, assigned_day=d).exclude(status=Startup.Status.REMOVED).count()
              for d in (1, 2)}
    counts["none"] = Startup.objects.filter(event=event, assigned_day__isnull=True).exclude(
        status=Startup.Status.REMOVED).count()
    from .models import InvestorCheckIn
    return render(request, "allocation/slots.html", {
        "event": event, "slot": slot, "section": "slot_alloc", "draft": draft, "final": final, "show": show,
        "morning": [e for e in entries if e.slot == "morning"],
        "evening": [e for e in entries if e.slot == "evening"],
        "counts": counts,
        "attended_now": OpeningAttendance.objects.filter(event=event, day=day, startup__assigned_day=day).count(),
        "investors_now": InvestorCheckIn.objects.filter(slot=slot, is_active=True).count(),
        "per_investor": alloc.meetings_per_investor(event, slot),
        "history": SlotAllocation.objects.filter(event=event, day=day).exclude(status=SlotAllocation.Status.DRAFT)[:10],
    })


def _slot_allocation_post(request, event, slot, day):
    op = request.POST.get("op")
    u = request.user
    try:
        if op == "generate":
            run = alloc.generate_slot_allocation(event, slot, u, day)
            n = run.entries.filter(slot="morning").count()
            messages.success(request, f"Draft ready: {n} startups in Day 1.1 and {run.entries.count() - n} in Day 1.2. "
                                      "Review it below, then finalize. Startups don't see it until then.")
        elif op == "finalize":
            run = alloc.finalize_slot_allocation(event, request.POST.get("allocation_id"), u,
                                                 replace_confirmed=request.POST.get("replace") == "1")
            messages.success(request, f"Day {run.day} allocation finalized. Startups now see their slot in the lookup.")
        elif op == "discard":
            alloc.discard_slot_allocation(event, request.POST.get("allocation_id"), u)
            messages.success(request, "Draft discarded. The final allocation, if any, is unchanged.")
        elif op == "settings":
            if not u.is_arena_admin:
                raise ArenaError("Only an admin can change these settings.")
            try:
                size = int(request.POST.get("morning_slot_size", ""))
                length = int(request.POST.get("slot_length_minutes", ""))
            except ValueError:
                raise ArenaError("Enter whole numbers.")
            if size < 1 or length < 1:
                raise ArenaError("Both numbers must be at least 1.")
            Event.objects.filter(pk=event.pk).update(morning_slot_size=size, slot_length_minutes=length)
            messages.success(request, f"Saved: up to {size} startups in Day 1.1; slots are {length} minutes long.")
        elif op == "upload_days":
            if not u.is_arena_admin:
                raise ArenaError("Only an admin can upload the day list.")
            f = request.FILES.get("file")
            if not f:
                raise ArenaError("Choose a .csv or .xlsx file.")
            try:
                n, errors = alloc.import_day_list(event, f, u)
            except ValueError as e:
                raise ArenaError(str(e))
            if errors:
                shown = "; ".join(f"row {r}: {m}" for r, m in errors[:15])
                more = f" (and {len(errors) - 15} more)" if len(errors) > 15 else ""
                raise ArenaError(f"Nothing was changed. Fix these rows and upload again: {shown}{more}")
            messages.success(request, f"Day list uploaded: {n} startups updated.")
        else:
            raise ArenaError("Unknown action.")
    except ArenaError as e:
        messages.error(request, str(e))
    return redirect("slot_allocation")


# --------------------------------------------------------------------------- public slot lookup


def slot_lookup(request):
    """Public page behind the startup slot QR code: type the startup name, see day and slot."""
    event = Event.active()
    ctx = {"event": event, "name": ""}
    if not event:
        ctx["error"] = "The lookup is not open right now."
        return render(request, "public/slot_lookup.html", ctx)
    if request.method != "POST":
        return render(request, "public/slot_lookup.html", ctx)
    name = request.POST.get("name", "").strip()[:200]
    ctx["name"] = name
    startup = None
    if request.POST.get("startup"):
        startup = Startup.objects.filter(event=event, pk=request.POST["startup"]).exclude(
            status=Startup.Status.REMOVED).first()
    if not startup:
        if not name:
            ctx["error"] = "Please enter your startup's name."
            return render(request, "public/slot_lookup.html", ctx)
        startup, choices = alloc.find_startup_by_name(event, name)
        if not startup:
            if choices and all(" ".join(c.name.split()).lower() == " ".join(name.split()).lower() for c in choices):
                ctx.update(choices=choices, choose_reason="same_name")
            elif choices:
                ctx.update(choices=choices, choose_reason="suggest",
                           error=f"We couldn't find “{name}” exactly. Is it one of these?")
            else:
                ctx["error"] = f"We couldn't find “{name}”. Please type the name you registered with, or ask at the help desk."
            return render(request, "public/slot_lookup.html", ctx)
    ctx.update(startup=startup, info=alloc.startup_slot(event, startup))
    return render(request, "public/slot_lookup.html", ctx)


@admin_required
def slot_lookup_qr(request):
    url = startup_qr.site_base(request) + reverse("slot_lookup")
    if request.GET.get("download"):
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="png", scale=12, border=4)
        resp = HttpResponse(buf.getvalue(), content_type="image/png")
        resp["Content-Disposition"] = 'attachment; filename="startup_slot_lookup_qr.png"'
        return resp
    template = "allocation/lookup_qr_print.html" if request.GET.get("print") == "1" else "allocation/lookup_qr.html"
    return render(request, template, {"url": url, "svg": segno.make(url, error="m").svg_inline(scale=10),
                                      "event": active_event(), "section": "slot_alloc"})


# --------------------------------------------------------------------------- initial table allocation


@organizer_required
def table_allocation(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    slot = view_slot(request, event)
    if request.method == "POST":
        op = request.POST.get("op")
        u = request.user
        try:
            if op == "generate":
                run = alloc.generate_table_allocation(slot, u)
                messages.success(request, f"Proposal ready: {run.items.count()} matches for {run.tables_available} "
                                          f"free tables. Review it, then confirm to start the meetings.")
            elif op == "confirm":
                started, skipped, others = alloc.confirm_table_allocation(request.POST.get("allocation_id"), u, slot)
                msg = f"{len(started)} meeting(s) started."
                if skipped:
                    msg += f" {len(skipped)} skipped (see the reasons below)."
                if others:
                    msg += f" {len(others)} table(s) belong to other organizers and wait for them or an admin."
                (messages.success if started else messages.warning)(request, msg)
            elif op == "discard":
                alloc.discard_table_allocation(request.POST.get("allocation_id"), u, slot)
                messages.success(request, "Proposal discarded. Nothing was changed.")
            else:
                raise ArenaError("Unknown action.")
        except ArenaError as e:
            messages.error(request, str(e))
        return redirect("table_allocation")
    draft = TableAllocation.objects.filter(slot=slot, status=TableAllocation.Status.DRAFT).first()
    last = TableAllocation.objects.filter(slot=slot, status=TableAllocation.Status.CONFIRMED).first()
    show = draft or last
    items = list(show.items.select_related("table", "investor", "startup__sector", "session")) if show else []
    from .models import OrganizerAssignment
    mine = set(OrganizerAssignment.objects.filter(slot=slot, organizer=request.user).values_list("table_id", flat=True))
    for it in items:
        it.mine = request.user.is_arena_admin or it.table_id in mine
    if show and request.GET.get("print") == "1":
        return render(request, "allocation/tables_print.html", {"run": show, "items": items, "event": event})
    from . import services as svc
    stats = svc.dashboard_stats(event, slot)
    proposed = [it for it in items if it.status == TableAllocationItem.Status.PROPOSED]
    return render(request, "allocation/tables.html", {
        "slot": slot, "section": "table_alloc", "draft": draft, "show": show, "items": items,
        "free_tables": len(alloc._free_tables(slot)), "waiting": stats.get("waiting", 0),
        "mine_count": sum(1 for it in proposed if it.mine),
        "others_count": sum(1 for it in proposed if not it.mine),
    })
