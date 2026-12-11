"""Excel / CSV export of the Startup and Investor directories, with live check-in data.

The export follows the filters on the page it was opened from, so "Export" on a filtered list
downloads exactly that list. Every value comes straight from the database at download time.
"""
import csv
import io

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from directory.models import Investor, Startup

from . import allocation
from .models import InvestorCheckIn, MentorshipSession, OpeningAttendance, SlotAllocation, SlotAllocationEntry, StartupCheckIn

SS = MentorshipSession.Status


def _t(dt, fmt="%Y-%m-%d %H:%M"):
    return timezone.localtime(dt).strftime(fmt) if dt else ""


def startup_rows(event, slot, qs):
    """(headers, rows) for the given Startup queryset."""
    qs = qs.select_related("sector").order_by("name")
    ids = list(qs.values_list("id", flat=True))
    entries = {e.startup_id: e for e in StartupCheckIn.objects.filter(slot=slot, startup_id__in=ids)
               .select_related("current_session__table", "current_session__investor")} if slot else {}
    positions = {}
    if slot:
        from .services import waitlist
        positions = {e.startup_id: e.position for e in waitlist(slot) if e.position}
    attend = {}
    for a in OpeningAttendance.objects.filter(event=event, startup_id__in=ids):
        attend[(a.startup_id, a.day)] = a.marked_at
    final = SlotAllocation.objects.filter(event=event, day=allocation.SPLIT_DAY, status=SlotAllocation.Status.FINAL).first()
    slot_of = dict(SlotAllocationEntry.objects.filter(allocation=final).values_list("startup_id", "slot")) if final else {}
    met = {}
    for s in (MentorshipSession.objects.filter(startup_id__in=ids, status=SS.COMPLETED)
              .select_related("investor", "table").order_by("started_at")):
        met.setdefault(s.startup_id, []).append(f"R{s.round_number}: {s.investor.full_name} (T{s.table.number})")

    def slot_label(s):
        if s.assigned_day == 2:
            return "Day 2"
        if s.assigned_day != 1:
            return ""
        if not final:
            return "Day 1 (not finalized)"
        return allocation.SLOT_LABELS[slot_of.get(s.id, "evening")]

    headers = ["Registration ID", "Startup", "Sector", "Assigned day", "Slot shown to startup",
               "Day 1 opening attendance", "Day 2 opening attendance", "Checked in (this session)",
               "Arena status", "Queue position", "Current table", "Current investor", "Rounds completed",
               "Meetings", "Directory status", "Founder", "Email", "Phone", "Team size", "Co-founders",
               "Registered at"]
    rows = []
    for s in qs:
        e = entries.get(s.id)
        sess = e.current_session if e else None
        rows.append([
            s.registration_id, s.name, str(s.sector), s.assigned_day or "", slot_label(s),
            _t(attend.get((s.id, 1))), _t(attend.get((s.id, 2))), _t(e.checked_in_at) if e else "",
            e.get_status_display() if e else "Not checked in", positions.get(s.id, ""),
            sess.table.number if sess else "", sess.investor.full_name if sess else "", s.rounds_completed,
            "; ".join(met.get(s.id, [])), s.get_status_display(), s.contact_name, s.email, s.phone, s.team_size,
            "; ".join(", ".join(x for x in (p.get("name", ""), p.get("email", ""), p.get("phone", "")) if x)
                      for p in (s.cofounders or [])),
            _t(s.registered_at),
        ])
    return headers, rows


def investor_rows(event, slot, qs):
    qs = qs.prefetch_related("preferences__sector").order_by("full_name")
    ids = list(qs.values_list("id", flat=True))
    seated = {c.investor_id: c for c in InvestorCheckIn.objects.filter(slot=slot, is_active=True, investor_id__in=ids)
              .select_related("table")} if slot else {}
    busy = {s.investor_id: s for s in MentorshipSession.objects.filter(status=SS.ACTIVE, investor_id__in=ids)
            .select_related("startup")}
    done = {}
    for s in MentorshipSession.objects.filter(status=SS.COMPLETED, investor_id__in=ids).select_related("startup"):
        done.setdefault(s.investor_id, []).append(s.startup.name)
    headers = ["Name", "Designation", "Organization", "Email", "Phone", "Preference 1", "Preference 2",
               "Preference 3", "Slots attending", "Checked in now", "Table", "Checked in at", "In a meeting with",
               "Meetings completed", "Startups met", "Active in directory", "Notes"]
    rows = []
    for inv in qs:
        prefs = {p.rank: p.sector.name for p in inv.preferences.all()}
        ci = seated.get(inv.id)
        b = busy.get(inv.id)
        rows.append([
            inv.full_name, inv.designation, inv.organization, inv.email, inv.phone,
            prefs.get(1, ""), prefs.get(2, ""), prefs.get(3, ""), (inv.extra or {}).get("Slots attending", ""),
            "Yes" if ci else "No", ci.table.number if ci else "", _t(ci.checked_in_at) if ci else "",
            b.startup.name if b else "", len(done.get(inv.id, [])), "; ".join(done.get(inv.id, [])),
            "Yes" if inv.is_active else "No", inv.notes,
        ])
    return headers, rows


def respond(headers, rows, basename, fmt):
    stamp = timezone.localtime().strftime("%Y%m%d_%H%M")
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(headers)
        w.writerows([[_safe(v) for v in r] for r in rows])
        resp = HttpResponse("﻿" + buf.getvalue(), content_type="text/csv; charset=utf-8")  # BOM: Excel reads UTF-8
        resp["Content-Disposition"] = f'attachment; filename="{basename}_{stamp}.csv"'
        return resp
    wb = Workbook()
    ws = wb.active
    ws.title = basename[:31]
    ws.append(headers)
    for r in rows:
        ws.append([_safe(v) for v in r])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F2A44")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, h in enumerate(headers, start=1):
        width = max([len(str(h))] + [len(str(r[i - 1])) for r in rows[:300]])
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 10), 50)
    out = io.BytesIO()
    wb.save(out)
    resp = HttpResponse(out.getvalue(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{basename}_{stamp}.xlsx"'
    return resp


def _safe(v):
    """Stop a text cell that starts with "=" from becoming a formula in Excel."""
    if isinstance(v, str) and v.startswith("="):
        return " " + v
    return v
