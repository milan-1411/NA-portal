"""Admin Portal: full visibility, control and emergency overrides."""
import csv

import segno
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import admin_required
from directory import importers
from directory.models import Investor, InvestorSectorPreference, Startup
from events.models import Event, EventDay, EventSlot, Sector, Table

from . import services as svc
from .forms import DayForm, EventForm, ImportForm, InvestorForm, SectorForm, SlotForm, StaffUserForm, StartupForm
from .models import ActivityLog, InvestorCheckIn, MentorshipSession, OrganizerAssignment, StartupCheckIn
from .views_common import NoEvent, active_event, confirmed, get_table, no_event_page, perform, resolve_startup, view_slot

User = get_user_model()
A = ActivityLog.Action


def _slot_qs(slot):
    return f"?slot={slot.pk}" if slot else ""


# ------------------------------------------------------------------ dashboard & tables


@admin_required
def dashboard(request):
    try:
        event = active_event()
    except NoEvent:
        return redirect("admin_setup")
    slot = view_slot(request, event, allow_param=True)
    sector = Sector.objects.filter(pk=request.GET.get("sector") or 0).first()
    return render(request, "admin/dashboard.html", {
        "slot": slot, "section": "dashboard", "sector": sector, "sectors": Sector.objects.all(),
        "slots": EventSlot.objects.filter(day__event=event).select_related("day"),
        "stats": svc.dashboard_stats(event, slot, sector),
        "status_filter": request.GET.get("status", ""),
    })


@admin_required
def tables_partial(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    states = svc.table_states(slot) if slot else []
    status = request.GET.get("status")
    if status:
        states = [s for s in states if s.status == status]
    sector = request.GET.get("sector")
    if sector:
        states = [s for s in states if s.session and str(s.session.startup.sector_id) == sector
                  or any(str(p.pk) == sector for p in s.preferences)]
    return render(request, "admin/_tables_grid.html", {"states": states, "slot": slot})


@admin_required
def stats_partial(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    sector = Sector.objects.filter(pk=request.GET.get("sector") or 0).first()
    return render(request, "admin/_stats.html", {"stats": svc.dashboard_stats(event, slot, sector), "slot": slot})


@admin_required
def table_detail(request, table_id):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    table = get_object_or_404(Table, pk=table_id, event=event)
    state = svc.table_states(slot, [table])[0] if slot else None
    history = MentorshipSession.objects.filter(table=table).select_related("startup", "investor", "slot__day")[:30]
    return render(request, "admin/table_detail.html", {
        "slot": slot, "table": table, "state": state, "history": history, "section": "dashboard",
        "investors": Investor.objects.filter(event=event, is_active=True).order_by("full_name"),
        "candidates": svc.waitlist(slot) if slot else [],
        "organizers": User.objects.filter(role=User.Role.ORGANIZER, is_active=True),
        "extension": event.extension_minutes,
    })


@admin_required
@require_POST
def table_action(request, table_id):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    table = get_object_or_404(Table, pk=table_id, event=event)
    back = reverse("admin_table", args=[table.pk]) + _slot_qs(slot)
    op = request.POST.get("op")
    u = request.user
    session_id = request.POST.get("session_id")
    if op == "assign_investor":
        return perform(request, lambda: svc.admin_assign_investor(slot, table, request.POST.get("investor_id"), u),
                       "Investor assigned.", back)
    if op == "clear_investor":
        return perform(request, lambda: svc.admin_clear_table(slot, table, u), "Investor removed from table.", back)
    if op == "start":
        st = resolve_startup(event, request.POST.get("startup"))
        def go():
            if not st:
                raise svc.ArenaError("No startup matches that entry.")
            return svc.start_session(slot, table, st.id, u, confirm_off_sector=confirmed(request))
        return perform(request, go, lambda s: f"{s.startup.name} assigned to {table} (Round {s.round_number}).", back)
    if op == "end":
        return perform(request, lambda: svc.end_session(session_id, u, admin_override=True,
                                                        notes=request.POST.get("notes", "")),
                       lambda s: f"Session completed by admin override. {s.startup.name} now has {s.round_number} round(s); table freed.",
                       back)
    if op == "cancel":
        return perform(request, lambda: svc.cancel_session(session_id, u, request.POST.get("reason", "Removed by admin")),
                       "Startup removed from table. No round counted.", back)
    if op == "extend":
        return perform(request, lambda: svc.extend_session(session_id, request.POST.get("minutes") or event.extension_minutes, u),
                       "Session extended.", back)
    if op == "flag":
        return perform(request, lambda: svc.raise_attention(slot, table, request.POST.get("reason") or "Flagged by admin", u),
                       "Table flagged.", back)
    if op == "resolve":
        return perform(request, lambda: svc.resolve_attention(slot, table, u), "Attention cleared.", back)
    if op == "organizer":
        org = User.objects.filter(pk=request.POST.get("organizer_id")).first()
        def go():
            if org:
                return svc.add_organizer_table(slot, org, table, u)
            OrganizerAssignment.objects.filter(slot=slot, table=table).delete()
            svc.log(event, A.ORGANIZER_TABLES, f"{table}: organizer removed", u, slot, table=table)
            svc.broadcast(slot.id, "tables")
        return perform(request, go, "Organizer assignment updated.", back)
    messages.error(request, "Unknown action.")
    return redirect(back)


@admin_required
def tables_manage(request):
    event = active_event()
    if request.method == "POST":
        op = request.POST.get("op")
        try:
            with transaction.atomic():
                if op == "add":
                    start = int(request.POST.get("from") or 0)
                    end = int(request.POST.get("to") or start)
                    made = 0
                    for n in range(start, end + 1):
                        _, created = Table.objects.get_or_create(event=event, number=n)
                        made += created
                    messages.success(request, f"{made} table(s) added.")
                elif op == "renumber":
                    t = get_object_or_404(Table, pk=request.POST["table_id"], event=event)
                    old = t.number
                    t.number = int(request.POST["number"])
                    t.label = request.POST.get("label", t.label)
                    t.save()
                    svc.log(event, A.RECORD_EDITED, f"Table {old} renumbered to {t.number}", request.user, table=t)
                    messages.success(request, f"Table {old} is now Table {t.number}.")
                elif op == "toggle":
                    t = get_object_or_404(Table, pk=request.POST["table_id"], event=event)
                    if t.is_active and MentorshipSession.objects.filter(table=t, status="active").exists():
                        raise svc.ArenaError("This table has a session in progress.")
                    t.is_active = not t.is_active
                    t.save(update_fields=["is_active"])
                    messages.success(request, f"{t} {'enabled' if t.is_active else 'disabled'}.")
                elif op == "delete":
                    t = get_object_or_404(Table, pk=request.POST["table_id"], event=event)
                    if t.sessions.exists():
                        raise svc.ArenaError(f"{t} has session history, so it can only be disabled, not deleted.")
                    t.delete()
                    messages.success(request, "Table deleted.")
                if event.current_slot_id:
                    svc.broadcast(event.current_slot_id, "tables", "stats")
        except IntegrityError:
            messages.error(request, "That table number is already used.")
        except (svc.ArenaError, ValueError) as e:
            messages.error(request, str(e) or "Enter valid numbers.")
        return redirect("admin_tables_manage")
    return render(request, "admin/tables_manage.html", {"tables": Table.objects.filter(event=event), "section": "setup"})


@admin_required
def table_qr_sheet(request):
    event = active_event()
    tables = Table.objects.filter(event=event, is_active=True)
    items = []
    for t in tables:
        url = request.build_absolute_uri(reverse("qr_checkin", args=[t.qr_token]))
        items.append({"table": t, "url": url, "svg": segno.make(url, error="m").svg_inline(scale=6)})
    return render(request, "admin/qr_sheet.html", {"items": items, "event": event})


# ------------------------------------------------------------------ investors


@admin_required
def investors(request):
    event = active_event()
    q = request.GET.get("q", "").strip()
    qs = Investor.objects.filter(event=event).prefetch_related("preferences__sector")
    if q:
        qs = qs.filter(Q(full_name__icontains=q) | Q(organization__icontains=q) | Q(email__icontains=q))
    slot = view_slot(request, event)
    seated = {c.investor_id: c.table for c in InvestorCheckIn.objects.filter(slot=slot, is_active=True).select_related("table")} if slot else {}
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    for inv in page:
        inv.seated_at = seated.get(inv.id)
    return render(request, "admin/investors.html", {"page": page, "q": q, "section": "investors", "slot": slot})


@admin_required
def investor_edit(request, pk=None):
    event = active_event()
    inv = get_object_or_404(Investor, pk=pk, event=event) if pk else Investor(event=event)
    form = InvestorForm(request.POST or None, instance=inv)
    form.event = event
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            inv = form.save()
            inv.preferences.all().delete()
            prefs = [form.cleaned_data[k] for k in ("pref1", "pref2", "pref3") if form.cleaned_data.get(k)]
            InvestorSectorPreference.objects.bulk_create(
                [InvestorSectorPreference(investor=inv, sector=s, rank=i) for i, s in enumerate(prefs, start=1)])
            svc.log(event, A.RECORD_EDITED, f"Investor {inv.full_name} {'updated' if pk else 'created'}", request.user,
                    investor=inv)
            if event.current_slot_id:
                svc.broadcast(event.current_slot_id, "tables")
        messages.success(request, "Investor saved.")
        return redirect("admin_investors")
    history = inv.sessions.select_related("startup", "slot__day", "table") if pk else []
    return render(request, "admin/form_page.html", {
        "form": form, "title": f"Edit {inv.full_name}" if pk else "Add investor", "section": "investors",
        "back": reverse("admin_investors"), "history": history, "history_kind": "investor"})


@admin_required
def import_page(request, kind):
    event = active_event()
    form = ImportForm(request.POST or None, request.FILES or None)
    result = None
    if request.method == "POST" and form.is_valid():
        fn = importers.import_investors if kind == "investors" else importers.import_startups
        try:
            result = fn(event, form.cleaned_data["file"], form.cleaned_data["skip_invalid"])
        except Exception as e:  # unreadable file
            messages.error(request, f"Could not read the file: {e}")
        else:
            if result.committed:
                svc.log(event, A.IMPORT, f"{kind.title()} import: {result.created} created, {result.updated} updated, "
                        f"{result.skipped} skipped", request.user)
                messages.success(request, f"Import done: {result.created} created, {result.updated} updated, "
                                          f"{result.skipped} skipped.")
            else:
                messages.error(request, f"Nothing imported: {len(result.errors)} row(s) have problems. Fix them, or tick "
                                        "'skip invalid rows'.")
    cols = importers.INVESTOR_COLUMNS if kind == "investors" else importers.STARTUP_COLUMNS
    return render(request, "admin/import.html", {"form": form, "result": result, "kind": kind, "columns": cols,
                                                 "section": kind, "sectors": Sector.objects.all()})


@admin_required
def import_template(request, kind):
    resp = HttpResponse(content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="{kind}_template.csv"'
    w = csv.writer(resp)
    if kind == "investors":
        w.writerow(["Full Name", "Designation", "Organization", "Email", "Phone", "First Sector Preference",
                    "Second Sector Preference", "Third Sector Preference", "Notes"])
    else:
        w.writerow(["Registration ID", "Startup Name", "Sector", "Contact Name", "Email", "Phone", "Registration Time"])
    return resp


# ------------------------------------------------------------------ startups


@admin_required
def startups(request):
    event = active_event()
    slot = view_slot(request, event)
    qs = Startup.objects.filter(event=event).select_related("sector")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(registration_id__icontains=q))
    if request.GET.get("sector"):
        qs = qs.filter(sector_id=request.GET["sector"])
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    if request.GET.get("rounds") not in (None, ""):
        qs = qs.filter(rounds_completed=request.GET["rounds"])
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    entries = {e.startup_id: e for e in StartupCheckIn.objects.filter(slot=slot, startup__in=list(page))} if slot else {}
    for s in page:
        s.display_status = svc.startup_display_status(s, entries.get(s.id))
    return render(request, "admin/startups.html", {
        "page": page, "q": q, "sectors": Sector.objects.all(), "statuses": Startup.Status.choices,
        "section": "startups", "slot": slot, "params": request.GET})


@admin_required
def startup_detail(request, pk=None):
    event = active_event()
    st = get_object_or_404(Startup, pk=pk, event=event) if pk else Startup(event=event)
    form = StartupForm(request.POST or None, instance=st)
    form.event = event
    if request.method == "POST" and form.is_valid():
        st = form.save()
        svc.log(event, A.RECORD_EDITED, f"Startup {st.name} {'updated' if pk else 'created'}", request.user, startup=st)
        if event.current_slot_id:
            svc.broadcast(event.current_slot_id, "waitlist")
        messages.success(request, "Startup saved.")
        return redirect("admin_startup", pk=st.pk)
    ctx = {"form": form, "startup": st if pk else None, "section": "startups"}
    if pk:
        slot = view_slot(request, event)
        entry = StartupCheckIn.objects.filter(slot=slot, startup=st).first() if slot else None
        ctx.update(
            sessions=st.sessions.select_related("investor", "table", "slot__day", "started_by", "ended_by"),
            checkins=st.checkins.select_related("slot__day"),
            entry=entry, display_status=svc.startup_display_status(st, entry),
            log=ActivityLog.objects.filter(startup=st).select_related("actor")[:50],
            session_statuses=[c for c in MentorshipSession.Status.choices if c[0] != "active"],
        )
    return render(request, "admin/startup_detail.html", ctx)


@admin_required
@require_POST
def startup_action(request, pk):
    event = active_event()
    st = get_object_or_404(Startup, pk=pk, event=event)
    back = reverse("admin_startup", args=[pk])
    op = request.POST.get("op")
    reason = request.POST.get("reason", "")
    u = request.user
    if op == "rounds":
        return perform(request, lambda: svc.set_rounds(st.pk, request.POST.get("rounds"), u, reason),
                       "Round count corrected.", back)
    if op in ("exited", "removed", "restore"):
        return perform(request, lambda: svc.set_startup_status(st.pk, op, u, reason), "Status updated.", back)
    if op == "session_status":
        return perform(request, lambda: svc.admin_set_session_status(request.POST.get("session_id"),
                                                                     request.POST.get("status"), u, reason),
                       "Session status corrected and rounds recounted.", back)
    if op == "checkin":
        def go():
            slot = svc.current_slot_or_error(event)
            return svc.checkin_startup(slot, st.pk, u)
        return perform(request, go, "Checked in for the current slot.", back)
    messages.error(request, "Unknown action.")
    return redirect(back)


# ------------------------------------------------------------------ waitlist


@admin_required
def waitlist_page(request):
    try:
        event = active_event()
    except NoEvent:
        return no_event_page(request)
    return render(request, "admin/waitlist.html", {"slot": view_slot(request, event, allow_param=True), "section": "waitlist"})


@admin_required
def waitlist_partial(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    entries = []
    if slot:
        svc.expire_stale_calls(slot)
        entries = svc.waitlist(slot, include_in_session=request.GET.get("all") == "1")
    return render(request, "partials/waitlist_table.html", {"entries": entries, "mode": "admin"})


@admin_required
@require_POST
def waitlist_move(request, entry_id):
    return perform(request, lambda: svc.move_in_queue(entry_id, request.POST.get("dir"), request.user),
                   None, "admin_waitlist")


# ------------------------------------------------------------------ organizers & staff


@admin_required
def staff(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    users = User.objects.order_by("role", "username")
    assignments = {}
    if slot:
        for a in OrganizerAssignment.objects.filter(slot=slot).select_related("table"):
            assignments.setdefault(a.organizer_id, []).append(a.table)
    for usr in users:
        usr.slot_tables = sorted(assignments.get(usr.id, []), key=lambda t: t.number)
    return render(request, "admin/staff.html", {"users": users, "slot": slot, "section": "staff",
                                                "slots": EventSlot.objects.filter(day__event=event).select_related("day")})


@admin_required
def staff_edit(request, pk=None):
    usr = get_object_or_404(User, pk=pk) if pk else User()
    form = StaffUserForm(request.POST or None, instance=usr)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Account saved.")
        return redirect("admin_staff")
    return render(request, "admin/form_page.html", {"form": form, "title": f"Edit {usr}" if pk else "Add staff account",
                                                    "section": "staff", "back": reverse("admin_staff")})


@admin_required
@require_POST
def staff_tables(request, pk):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    org = get_object_or_404(User, pk=pk)
    raw = request.POST.get("tables", "").replace(";", ",").replace(" ", ",")
    wanted = []
    for part in [p for p in raw.split(",") if p.strip()]:
        t = get_table(event, part)
        if not t:
            messages.error(request, f"Table {part} does not exist.")
            return redirect(reverse("admin_staff") + _slot_qs(slot))
        wanted.append(t)
    with transaction.atomic():
        OrganizerAssignment.objects.filter(slot=slot, organizer=org).exclude(table__in=wanted).delete()
        for t in wanted:
            svc.add_organizer_table(slot, org, t, request.user)
        svc.log(event, A.ORGANIZER_TABLES, f"{org} tables set to {', '.join(str(t.number) for t in wanted) or 'none'}",
                request.user, slot)
        svc.broadcast(slot.id, "tables")
    messages.success(request, f"Tables updated for {org}.")
    return redirect(reverse("admin_staff") + _slot_qs(slot))


# ------------------------------------------------------------------ event set-up


@admin_required
def setup(request):
    event = Event.active()
    if request.method == "POST" and request.POST.get("op") == "create_event":
        with transaction.atomic():
            event = Event.objects.create(name=request.POST.get("name") or "Networking Arena")
            for d in (1, 2):
                day = EventDay.objects.create(event=event, label=f"Day {d}", order=d)
                for i, name in enumerate(("Morning", "Evening"), start=1):
                    EventSlot.objects.create(day=day, name=name, order=i)
            event.current_slot = EventSlot.objects.filter(day__event=event).first()
            event.save()
        messages.success(request, "Event created with 2 days and 4 slots. Adjust anything below.")
        return redirect("admin_setup")
    if not event:
        return render(request, "admin/setup_new.html", {"section": "setup"})
    form = EventForm(request.POST or None, instance=event, prefix="ev")
    if request.method == "POST" and request.POST.get("op") == "event" and form.is_valid():
        form.save()
        svc.log(event, A.RECORD_EDITED, "Event settings updated", request.user)
        messages.success(request, "Settings saved.")
        return redirect("admin_setup")
    return render(request, "admin/setup.html", {
        "form": form, "event": event, "section": "setup",
        "slots": EventSlot.objects.filter(day__event=event).select_related("day"),
        "days": event.days.all(), "sectors": Sector.objects.all(),
    })


@admin_required
@require_POST
def switch_slot(request):
    event = active_event()
    slot = get_object_or_404(EventSlot, pk=request.POST.get("slot_id"), day__event=event)
    svc.switch_slot(event, slot, request.user)
    messages.success(request, f"Current slot is now {slot.label}. All screens will switch.")
    return redirect(request.POST.get("next") or "admin_dashboard")


@admin_required
def edit_simple(request, kind, pk=None):
    event = active_event()
    model, form_cls = {"day": (EventDay, DayForm), "slot": (EventSlot, SlotForm), "sector": (Sector, SectorForm)}[kind]
    obj = get_object_or_404(model, pk=pk) if pk else (EventDay(event=event) if kind == "day" else model())
    form = form_cls(request.POST or None, instance=obj)
    if kind == "slot":
        form.fields["day"].queryset = event.days.all()
    if request.method == "POST":
        if request.POST.get("delete") and pk:
            try:
                obj.delete()
                messages.success(request, f"{kind.title()} deleted.")
            except Exception:
                messages.error(request, f"This {kind} is in use and cannot be deleted.")
            return redirect("admin_setup")
        if form.is_valid():
            try:
                form.save()
            except IntegrityError:
                messages.error(request, "That order number is already used.")
            else:
                messages.success(request, f"{kind.title()} saved.")
                return redirect("admin_setup")
    return render(request, "admin/form_page.html", {"form": form, "title": f"{'Edit' if pk else 'Add'} {kind}",
                                                    "section": "setup", "back": reverse("admin_setup"),
                                                    "can_delete": bool(pk)})


# ------------------------------------------------------------------ history & logs


@admin_required
def activity(request):
    event = active_event()
    qs = ActivityLog.objects.filter(event=event).select_related("actor", "slot__day")
    if request.GET.get("action"):
        qs = qs.filter(action=request.GET["action"])
    if request.GET.get("slot"):
        qs = qs.filter(slot_id=request.GET["slot"])
    if request.GET.get("q"):
        qs = qs.filter(message__icontains=request.GET["q"])
    page = Paginator(qs, 100).get_page(request.GET.get("page"))
    return render(request, "admin/activity.html", {
        "page": page, "actions": ActivityLog.Action.choices, "section": "activity", "params": request.GET,
        "slots": EventSlot.objects.filter(day__event=event).select_related("day")})


@admin_required
def sessions(request):
    event = active_event()
    qs = MentorshipSession.objects.filter(slot__day__event=event).select_related(
        "startup__sector", "investor", "table", "slot__day", "started_by", "ended_by")
    if request.GET.get("slot"):
        qs = qs.filter(slot_id=request.GET["slot"])
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="sessions_{timezone.now():%Y%m%d_%H%M}.csv"'
        w = csv.writer(resp)
        w.writerow(["Session", "Startup", "Registration ID", "Sector", "Investor", "Organization", "Table", "Day",
                    "Slot", "Round", "Start", "End", "Duration (min)", "Organizer", "Ended by", "Status", "Admin override"])
        for s in qs.order_by("started_at"):
            w.writerow([s.pk, s.startup.name, s.startup.registration_id, s.startup.sector, s.investor.full_name,
                        s.investor.organization, s.table.number, s.slot.day.label, s.slot.name, s.round_number,
                        timezone.localtime(s.started_at).isoformat(timespec="seconds"),
                        timezone.localtime(s.ended_at).isoformat(timespec="seconds") if s.ended_at else "",
                        round(s.duration.total_seconds() / 60, 1), s.started_by or "", s.ended_by or "",
                        s.get_status_display(), "yes" if s.ended_by_admin_override else ""])
        return resp
    page = Paginator(qs, 100).get_page(request.GET.get("page"))
    return render(request, "admin/sessions.html", {
        "page": page, "section": "sessions", "params": request.GET, "statuses": MentorshipSession.Status.choices,
        "slots": EventSlot.objects.filter(day__event=event).select_related("day")})
