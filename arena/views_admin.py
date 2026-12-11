"""Admin Portal: full visibility, control and emergency overrides."""
import csv

import segno
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.permissions import admin_required
from directory import importers
from directory.models import Investor, InvestorSectorPreference, Startup
from events.models import Event, EventDay, EventSlot, Sector, Table

from . import allocation, exports
from . import services as svc
from . import startup_qr
from .forms import DayForm, EventForm, ImportForm, InvestorForm, SectorForm, SlotForm, StaffUserForm, StartupForm
from .models import ActivityLog, InvestorCheckIn, MentorshipSession, OrganizerAssignment, StartupCheckIn
from .views_common import NoEvent, active_event, confirmed, get_table, no_event_page, perform, resolve_startup, view_slot

User = get_user_model()
A = ActivityLog.Action


def _slot_qs(slot):
    return ""  # days and slots are no longer chosen on any page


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
                  or any(str(sec.pk) == sector for _, sec, _ in s.preferences)]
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
                                                        notes=request.POST.get("notes", ""),
                                                        after=request.POST.get("after") or svc.AFTER_EXIT),
                       lambda s: f"Session completed by admin override. {s.startup.name} now has {s.round_number} round(s); table freed."
                       + svc.after_round_message(s),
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
    missing = request.GET.get("missing")
    if missing == "prefs":
        qs = qs.filter(preferences__isnull=True)
    elif missing == "details":
        qs = qs.filter(Q(designation="") | Q(organization=""))
    qs = qs.distinct()
    slot = view_slot(request, event)
    if request.GET.get("export") in ("xlsx", "csv"):
        headers, rows = exports.investor_rows(event, slot, Investor.objects.filter(pk__in=qs.values("pk")))
        return exports.respond(headers, rows, "investors", request.GET["export"])
    seated = {c.investor_id: c.table for c in InvestorCheckIn.objects.filter(slot=slot, is_active=True).select_related("table")} if slot else {}
    page = Paginator(qs, 50).get_page(request.GET.get("page"))
    for inv in page:
        inv.seated_at = seated.get(inv.id)
    no_prefs = Investor.objects.filter(event=event, is_active=True, preferences__isnull=True).count()
    return render(request, "admin/investors.html", {"page": page, "q": q, "section": "investors", "slot": slot,
                                                    "missing": missing, "no_prefs": no_prefs, "params": request.GET})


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
                                          f"{result.skipped} skipped"
                                          + (f", {result.merged} duplicate rows merged" if result.merged else "") + ".")
            else:
                messages.error(request, f"Nothing imported: {len(result.errors)} row(s) have problems. Fix them, or tick "
                                        "'skip invalid rows'.")
    if kind == "investors":
        cols = importers.INVESTOR_COLUMNS
    else:
        cols = {**importers.STARTUP_COLUMNS,
                "co-founders": ["cofounder 1 name, cofounder 1 email, cofounder 1 contact, "
                                "then cofounder 2 …, cofounder 3 … and so on"]}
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
        w.writerow(["Registration ID", "Startup Name", "Sector", "Contact Name", "Email", "Phone", "Registration Time", "Day"]
                   + [f"Cofounder {i} {f}" for i in range(1, 5) for f in ("Name", "Email", "Contact")])
    return resp


# ------------------------------------------------------------------ startups


def _startup_filter(request, event):
    qs = Startup.objects.filter(event=event).select_related("sector")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(registration_id__icontains=q))
    if request.GET.get("sector", "").isdigit():
        qs = qs.filter(sector_id=request.GET["sector"])
    if request.GET.get("status"):
        qs = qs.filter(status=request.GET["status"])
    if request.GET.get("rounds", "").isdigit():
        qs = qs.filter(rounds_completed=request.GET["rounds"])
    if request.GET.get("day") in ("1", "2"):
        qs = qs.filter(assigned_day=request.GET["day"])
    elif request.GET.get("day") == "none":
        qs = qs.filter(assigned_day__isnull=True)
    return qs, q


@admin_required
def startups(request):
    event = active_event()
    slot = view_slot(request, event)
    qs, q = _startup_filter(request, event)
    if request.GET.get("export") in ("xlsx", "csv"):
        headers, rows = exports.startup_rows(event, slot, qs)
        return exports.respond(headers, rows, "startups", request.GET["export"])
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
            qr_svg=startup_qr.qr_svg_inline(st, request), email_ready=startup_qr.email_configured(),
            slot_info=allocation.startup_slot(event, st), attendance=st.attendance.all(),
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
    if op == "email_qr":
        def go():
            if not startup_qr.email_configured():
                raise svc.ArenaError("Email is not set up yet. See the Startup QR codes page.")
            if not st.email:
                raise svc.ArenaError("This startup has no email address.")
            sent, failures = startup_qr.send_qr_emails([st], event, request)
            if failures:
                raise svc.ArenaError(f"Email failed: {failures[0][1]}")
            svc.log(event, A.QR_EMAILED, f"QR code emailed to {st.name} ({st.email})", u, startup=st)
        return perform(request, go, f"QR code emailed to {st.email}.", back)
    if op == "regen_qr":
        return perform(request, lambda: svc.regenerate_startup_qr(st.pk, u),
                       "New QR code issued. The old one no longer works; email or download the new one.", back)
    if op == "checkin":
        def go():
            slot = svc.current_slot_or_error(event)
            return svc.checkin_startup(slot, st.pk, u)
        return perform(request, go, "Checked in.", back)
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
        usr = form.save()
        event = Event.active()
        if event:
            svc.log(event, A.ACCOUNT, f"Account {usr.username} ({usr.get_role_display()}) {'updated' if pk else 'created'}"
                    + ("; password reset" if form.generated_password or form.cleaned_data.get("password") else ""),
                    request.user)
        if form.generated_password:
            messages.warning(request, f"Temporary password for {usr.username}: {form.generated_password}  "
                                      "(shown only once; they will be asked to change it when they log in)")
        else:
            messages.success(request, "Account saved.")
        return redirect("admin_staff")
    return render(request, "admin/form_page.html", {"form": form, "title": f"Edit {usr}" if pk else "Add staff account",
                                                    "section": "staff", "back": reverse("admin_staff")})


@admin_required
@require_POST
def staff_reset_password(request, pk):
    from .forms import generate_password
    usr = get_object_or_404(User, pk=pk)
    if usr == request.user:
        messages.error(request, "Use Change password for your own account.")
        return redirect("admin_staff")
    pw = generate_password()
    usr.set_password(pw)
    usr.must_change_password = True
    usr.save(update_fields=["password", "must_change_password"])
    event = Event.active()
    if event:
        svc.log(event, A.ACCOUNT, f"Password reset for {usr.username}", request.user)
    messages.warning(request, f"New temporary password for {usr.username}: {pw}  (shown only once)")
    return redirect("admin_staff")


@admin_required
@require_POST
def staff_toggle_active(request, pk):
    usr = get_object_or_404(User, pk=pk)
    if usr == request.user:
        messages.error(request, "You cannot deactivate your own account.")
        return redirect("admin_staff")
    usr.is_active = not usr.is_active
    usr.save(update_fields=["is_active"])
    event = Event.active()
    if event:
        svc.log(event, A.ACCOUNT, f"Account {usr.username} {'activated' if usr.is_active else 'deactivated'}", request.user)
    messages.success(request, f"{usr.username} is now {'active' if usr.is_active else 'deactivated'}.")
    return redirect("admin_staff")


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
            event.ensure_session()
        messages.success(request, "Event created. Adjust anything below.")
        return redirect("admin_setup")
    if not event:
        return render(request, "admin/setup_new.html", {"section": "setup"})
    if request.method == "POST" and request.POST.get("op") == "clear_demo":
        if request.POST.get("confirm", "").strip().upper() != "DELETE":
            messages.error(request, "Type DELETE in the box to confirm. Nothing was removed.")
        else:
            n_s, n_i, secs = svc.clear_demo_data(event, request.user)
            messages.success(request, f"Demo data removed: {n_s} startups, {n_i} investors"
                             + (f", sectors {', '.join(secs)}" if secs else "") + ". Real records were not touched.")
        return redirect("admin_setup")
    form = EventForm(request.POST or None, instance=event, prefix="ev")
    if request.method == "POST" and request.POST.get("op") == "event" and form.is_valid():
        form.save()
        svc.log(event, A.RECORD_EDITED, "Event settings updated", request.user)
        messages.success(request, "Settings saved.")
        return redirect("admin_setup")
    return render(request, "admin/setup.html", {
        "form": form, "event": event, "section": "setup",
        "slots": EventSlot.objects.filter(day__event=event).select_related("day"),
        "days": event.days.all(), "sectors": Sector.objects.all(), "demo_counts": svc.demo_counts(event),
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
        w.writerow(["Session", "Startup", "Registration ID", "Sector", "Investor", "Organization", "Table",
                    "Round", "Start", "End", "Duration (min)", "Organizer", "Ended by", "Status", "Admin override"])
        for s in qs.order_by("started_at"):
            w.writerow([s.pk, s.startup.name, s.startup.registration_id, s.startup.sector, s.investor.full_name,
                        s.investor.organization, s.table.number, s.round_number,
                        timezone.localtime(s.started_at).isoformat(timespec="seconds"),
                        timezone.localtime(s.ended_at).isoformat(timespec="seconds") if s.ended_at else "",
                        round(s.duration.total_seconds() / 60, 1), s.started_by or "", s.ended_by or "",
                        s.get_status_display(), "yes" if s.ended_by_admin_override else ""])
        return resp
    page = Paginator(qs, 100).get_page(request.GET.get("page"))
    return render(request, "admin/sessions.html", {
        "page": page, "section": "sessions", "params": request.GET, "statuses": MentorshipSession.Status.choices,
        "slots": EventSlot.objects.filter(day__event=event).select_related("day")})


# ------------------------------------------------------------------ investor check-in (live + history)


@admin_required
def investor_checkins(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    show = request.GET.get("show", "active")
    qs = InvestorCheckIn.objects.filter(slot__day__event=event).select_related(
        "investor", "table", "slot__day", "checked_in_by").prefetch_related("investor__preferences__sector")
    if show == "active":
        qs = qs.filter(is_active=True)
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(investor__full_name__icontains=q) | Q(investor__organization__icontains=q))
    qs = qs.order_by("table__number", "-checked_in_at") if show == "active" else qs.order_by("-checked_in_at")
    not_checked = []
    if slot and show == "active":
        seated = InvestorCheckIn.objects.filter(slot=slot, is_active=True).values_list("investor_id", flat=True)
        not_checked = Investor.objects.filter(event=event, is_active=True).exclude(id__in=seated).count()
    return render(request, "admin/investor_checkins.html", {
        "rows": qs[:500], "slot": slot, "show": show, "q": q, "section": "inv_checkin",
        "slots": EventSlot.objects.filter(day__event=event).select_related("day"), "not_checked": not_checked,
        "investors": Investor.objects.filter(event=event, is_active=True).order_by("full_name"),
    })


@admin_required
@require_POST
def investor_checkin_action(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    back = reverse("admin_investor_checkins") + _slot_qs(slot)
    op = request.POST.get("op")
    if op == "clear_all":
        return perform(request, lambda: svc.clear_investor_checkins(slot, request.user),
                       lambda n: f"{n} investor check-in(s) cleared. Ready for the next session.", back)
    if op == "remove":
        return perform(request, lambda: svc.remove_investor_checkin(request.POST.get("checkin_id"), request.user),
                       "Check-in removed. The record is kept in the history.", back)
    if op in ("move", "add"):
        table = get_table(event, request.POST.get("table_number"))
        def go():
            if not table:
                raise svc.ArenaError("That table number does not exist.")
            return svc.admin_assign_investor(slot, table, request.POST.get("investor_id"), request.user)
        return perform(request, go, "Check-in saved.", back)
    messages.error(request, "Unknown action.")
    return redirect(back)


@admin_required
def investor_qr(request):
    """The one common QR code for investor check-in (all tables, all slots)."""
    url = startup_qr.site_base(request) + reverse("investor_checkin")
    if request.GET.get("download"):
        import io
        buf = io.BytesIO()
        segno.make(url, error="m").save(buf, kind="png", scale=12, border=4)
        resp = HttpResponse(buf.getvalue(), content_type="image/png")
        resp["Content-Disposition"] = 'attachment; filename="investor_checkin_qr.png"'
        return resp
    template = "admin/investor_qr_print.html" if request.GET.get("print") == "1" else "admin/investor_qr.html"
    return render(request, template, {
        "url": url, "svg": segno.make(url, error="m").svg_inline(scale=10), "event": active_event(),
        "print": request.GET.get("print") == "1"})


# ------------------------------------------------------------------ startup check-in list


@admin_required
def startup_checkins(request):
    event = active_event()
    slot = view_slot(request, event, allow_param=True)
    if request.method == "POST" and request.POST.get("op") == "clear_waiting":
        return perform(request, lambda: svc.clear_waiting_startups(slot, request.user),
                       lambda n: f"{n} waiting startup(s) cleared.", reverse("admin_startup_checkins"))
    qs = StartupCheckIn.objects.filter(slot=slot).select_related(
        "startup__sector", "current_session__table", "current_session__investor", "checked_in_by")
    status = request.GET.get("status", "")
    if status:
        qs = qs.filter(status=status)
    if request.GET.get("sector"):
        qs = qs.filter(startup__sector_id=request.GET["sector"])
    if request.GET.get("rounds") not in (None, ""):
        qs = qs.filter(startup__rounds_completed=request.GET["rounds"])
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(startup__name__icontains=q) | Q(startup__registration_id__icontains=q))
    rows = list(qs.order_by("checked_in_at"))
    positions = {e.pk: e.position for e in svc.waitlist(slot)} if slot else {}
    last = svc.last_investor_map([r.startup_id for r in rows])
    for r in rows:
        r.position = positions.get(r.pk)
        r.previous_investor = last.get(r.startup_id)
    counts = dict(StartupCheckIn.objects.filter(slot=slot).values_list("status").annotate(n=Count("id"))) if slot else {}
    return render(request, "admin/startup_checkins.html", {
        "rows": rows, "slot": slot, "section": "st_checkin", "params": request.GET,
        "statuses": StartupCheckIn.Status.choices, "sectors": Sector.objects.all(), "counts": counts,
        "slots": EventSlot.objects.filter(day__event=event).select_related("day"),
    })


# ------------------------------------------------------------------ startup QR codes


@admin_required
def startup_qr_codes(request):
    event = active_event()
    startups = Startup.objects.filter(event=event).exclude(status=Startup.Status.REMOVED).select_related("sector")
    if request.method == "POST":
        op = request.POST.get("op")
        if not startup_qr.email_configured():
            messages.error(request, "Email is not set up yet. Add the email settings in Railway first (see below).")
            return redirect("admin_startup_qr")
        if op == "test":
            to = request.POST.get("to", "").strip()
            sample = startups.first()
            if not to or not sample:
                messages.error(request, "Enter an address, and make sure at least one startup exists.")
            else:
                try:
                    startup_qr.get_connection().send_messages([startup_qr.build_email(sample, event, request, to=to)])
                    messages.success(request, f"Test email (with {sample.name}'s QR code) sent to {to}.")
                except Exception as e:
                    messages.error(request, f"Test email failed: {e}")
            return redirect("admin_startup_qr")
        if op == "batch":
            size = max(1, min(int(request.POST.get("size") or 25), 100))
            batch = list(startups.filter(qr_emailed_at__isnull=True).exclude(email="").order_by("registration_id")[:size])
            sent, failures = startup_qr.send_qr_emails(batch, event, request)
            svc.log(event, A.QR_EMAILED, f"QR batch: {sent} emailed, {len(failures)} failed", request.user)
            if sent:
                messages.success(request, f"{sent} QR code email(s) sent.")
            for s, err in failures[:10]:
                messages.error(request, f"{s.name}: {err}")
            return redirect("admin_startup_qr")
    if request.GET.get("download") == "xlsx":
        data = startup_qr.qr_xlsx(startups.order_by("registration_id"), request)
        resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="startups_with_qr_{timezone.now():%Y%m%d}.xlsx"'
        return resp
    if request.GET.get("download") == "zip":
        data = startup_qr.qr_zip(startups.order_by("registration_id"), request)
        resp = HttpResponse(data, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="startup_qr_codes_{timezone.now():%Y%m%d}.zip"'
        return resp
    stats = {
        "total": startups.count(),
        "with_email": startups.exclude(email="").count(),
        "emailed": startups.filter(qr_emailed_at__isnull=False).count(),
        "pending": startups.filter(qr_emailed_at__isnull=True).exclude(email="").count(),
        "no_email": startups.filter(email="").count(),
    }
    from django.conf import settings
    return render(request, "admin/startup_qr.html", {
        "stats": stats, "section": "startups", "email_ready": startup_qr.email_configured(),
        "provider": settings.EMAIL_PROVIDER, "from_email": settings.DEFAULT_FROM_EMAIL,
        "no_email_list": startups.filter(email="")[:50]})


@admin_required
def startup_qr_png(request, pk):
    event = active_event()
    st = get_object_or_404(Startup, pk=pk, event=event)
    resp = HttpResponse(startup_qr.qr_png(st, request), content_type="image/png")
    resp["Content-Disposition"] = f'attachment; filename="{startup_qr.qr_filename(st)}"'
    return resp
