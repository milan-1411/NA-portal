"""Opening ceremony attendance, the Day 1.1 / Day 1.2 split, the startup slot lookup, and the
one-click initial table allocation.

None of this touches arena check-in. A startup's slot is information for the startup only: the
desk can check in any startup at any time, whatever slot it was shown.
"""
import re

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from directory.models import MAX_ROUNDS, NORMAL_ROUNDS, Startup

from . import matching
from .models import (
    ActivityLog,
    InvestorCheckIn,
    MentorshipSession,
    OpeningAttendance,
    SlotAllocation,
    SlotAllocationEntry,
    StartupCheckIn,
    TableAllocation,
    TableAllocationItem,
)
from .realtime import broadcast
from .services import ArenaError, log, preference_ranks, waitlist

A = ActivityLog.Action
SA = SlotAllocation.Status
SS = MentorshipSession.Status
DAYS = (1, 2)
DAY_RE = re.compile(r"^(?:day|d)?\s*[-_.:]?\s*([12])(?:\.0)?$")
SPLIT_DAY = 1  # only Day 1 is split into a morning and an evening slot


def _day(value):
    try:
        d = int(value)
    except (TypeError, ValueError):
        raise ArenaError("Choose Day 1 or Day 2.")
    if d not in DAYS:
        raise ArenaError("Choose Day 1 or Day 2.")
    return d


# --------------------------------------------------------------------------- attendance


def mark_attendance(event, startup_id, user, day=None):
    """Mark a startup present at today's opening ceremony. Marking twice changes nothing.

    Returns (record, created).
    """
    day = _day(day or event.current_day)
    with transaction.atomic():
        startup = Startup.objects.select_for_update(of=("self",)).get(pk=startup_id, event=event)
        existing = OpeningAttendance.objects.filter(startup=startup, day=day).first()
        if existing:
            return existing, False
        try:
            with transaction.atomic():
                rec = OpeningAttendance.objects.create(event=event, startup=startup, day=day,
                                                       marked_by=user if user and user.is_authenticated else None)
        except IntegrityError:
            return OpeningAttendance.objects.get(startup=startup, day=day), False
        log(event, A.ATTENDANCE, f"{startup.name} marked present at the Day {day} opening ceremony", user,
            startup=startup)
    return rec, True


def remove_attendance(event, attendance_id, user):
    with transaction.atomic():
        rec = OpeningAttendance.objects.select_related("startup").filter(pk=attendance_id, event=event).first()
        if not rec:
            raise ArenaError("That attendance record no longer exists.")
        rec.delete()
        log(event, A.ATTENDANCE, f"{rec.startup.name}: Day {rec.day} attendance removed", user, startup=rec.startup)
    return rec


def attendance_for(event, startup, day=None):
    return OpeningAttendance.objects.filter(startup=startup, day=day or event.current_day).first()


def set_current_day(event, day, user):
    day = _day(day)
    with transaction.atomic():
        type(event).objects.filter(pk=event.pk).update(current_day=day)
        log(event, A.RECORD_EDITED, f"Today set to Day {day} (opening ceremony attendance)", user)
    event.current_day = day
    return event


# --------------------------------------------------------------------------- day assignment


def parse_day(value):
    """'1', 1, 'Day 1', 'day-2', 'D2', '1.0' -> 1 or 2. Blank -> None. Anything else -> ValueError."""
    text = str(value if value is not None else "").strip().lower()
    if not text:
        return None
    m = DAY_RE.match(text)
    if not m:
        raise ValueError(f"day must be 1 or 2, not '{value}'")
    return int(m.group(1))


def import_day_list(event, uploaded, user):
    """Set Startup.assigned_day from a file with a registration ID (or startup name) and a day column.

    Every row is checked first; nothing changes unless every row is valid. Returns (updated, errors).
    """
    from directory.importers import read_rows

    rows = read_rows(uploaded)
    if not rows:
        raise ArenaError("The file has no rows.")
    by_reg = {s.registration_id.lower(): s for s in Startup.objects.filter(event=event)}
    by_name = {}
    for s in by_reg.values():
        by_name.setdefault(" ".join(s.name.split()).lower(), []).append(s)
    reg_cols = ["registration id", "reg id", "registration number", "id", "startup id"]
    name_cols = ["startup name", "name", "company name"]
    day_cols = ["day", "assigned day", "allocated day", "event day", "allotted day"]
    changes, errors = [], []
    for n, row in enumerate(rows, start=2):
        reg = next((str(row[c]).strip() for c in reg_cols if c in row and str(row[c]).strip()), "")
        if reg.endswith(".0"):
            reg = reg[:-2]
        name = next((" ".join(str(row[c]).split()) for c in name_cols if c in row and str(row[c]).strip()), "")
        raw_day = next((row[c] for c in day_cols if c in row and str(row[c]).strip()), "")
        try:
            day = parse_day(raw_day)
            if day is None:
                raise ValueError("missing day")
        except ValueError as e:
            errors.append((n, str(e)))
            continue
        st = by_reg.get(reg.lower()) if reg else None
        if not st and name:
            matches = by_name.get(name.lower(), [])
            if len(matches) > 1:
                errors.append((n, f"“{name}” matches {len(matches)} startups; give the registration ID"))
                continue
            st = matches[0] if matches else None
        if not st:
            errors.append((n, f"no startup with registration ID '{reg}'" if reg else f"no startup named “{name}”"))
            continue
        changes.append((st, day))
    if errors:
        return 0, errors
    with transaction.atomic():
        for st, day in changes:
            if st.assigned_day != day:
                Startup.objects.filter(pk=st.pk).update(assigned_day=day)
        log(event, A.IMPORT, f"Day list uploaded: {len(changes)} startups", user)
    return len(changes), []


# --------------------------------------------------------------------------- Day 1.1 / Day 1.2 split


def _checked_in_investors(slot):
    """Investors sitting at a table right now, as matching.InvestorSupply."""
    out = []
    for ci in (InvestorCheckIn.objects.filter(slot=slot, is_active=True, table__is_active=True)
               .select_related("investor").prefetch_related("investor__preferences__sector")):
        ranks, any_sector = preference_ranks(ci.investor)
        out.append(matching.InvestorSupply(key=ci.investor_id, name=ci.investor.full_name, ranks=ranks,
                                           any_sector=any_sector))
    return out


def meetings_per_investor(event, slot=None):
    minutes = slot.effective_session_minutes() if slot else event.session_minutes
    return max(1, event.slot_length_minutes // max(minutes, 1))


def generate_slot_allocation(event, slot, user, day=SPLIT_DAY):
    """Work out a fresh draft split for the day from live data. Replaces any earlier draft;
    the final allocation (if any) stays in force until a new draft is finalized."""
    day = _day(day)
    if day != SPLIT_DAY:
        raise ArenaError("Only Day 1 is split into morning and evening. Day 2 startups simply see Day 2.")
    startups = list(Startup.objects.filter(event=event, assigned_day=day).exclude(status=Startup.Status.REMOVED)
                    .select_related("sector"))
    if not startups:
        raise ArenaError(f"No startups are marked Day {day}. Upload the day list first.")
    investors = _checked_in_investors(slot)
    if not investors:
        raise ArenaError("No investors are checked in yet. The split uses the investors at their tables, "
                         "so wait until they have checked in.")
    attended = {a.startup_id: a.marked_at for a in OpeningAttendance.objects.filter(event=event, day=day)}
    present = sorted((s for s in startups if s.id in attended), key=lambda s: (attended[s.id], s.name.lower()))
    per_investor = meetings_per_investor(event, slot)
    split = matching.split_day([(s.id, s.sector_id) for s in present], investors, event.morning_slot_size,
                               per_investor, NORMAL_ROUNDS)
    picked = {key: (i, score, who) for i, (key, score, who) in enumerate(split.morning, start=1)}

    with transaction.atomic():
        SlotAllocation.objects.filter(event=event, day=day, status=SA.DRAFT).delete()
        run = SlotAllocation.objects.create(
            event=event, day=day, morning_target=event.morning_slot_size, morning_capacity=split.capacity,
            attendees=len(present), investors=len(investors), meetings_per_investor=per_investor,
            created_by=user, summary={"stopped": split.stopped_reason, "startups": len(startups)})
        rows = []
        for s in startups:
            if s.id in picked:
                rank, score, who = picked[s.id]
                reason = "Best matches: " + ", ".join(
                    f"{name} ({'any sector' if r is None else 'Other' if r == 4 else f'pref {r}'})" for name, r in who)
                rows.append(SlotAllocationEntry(allocation=run, startup=s, slot="morning", attended=True,
                                                rank=rank, score=score, reason=reason[:300]))
            elif s.id in attended:
                why = ("Morning list full" if split.stopped_reason == "full"
                       else "No checked-in investor has meetings left for this sector")
                rows.append(SlotAllocationEntry(allocation=run, startup=s, slot="evening", attended=True, reason=why))
            else:
                rows.append(SlotAllocationEntry(allocation=run, startup=s, slot="evening", attended=False,
                                                reason="Not marked at the opening ceremony"))
        SlotAllocationEntry.objects.bulk_create(rows)
        log(event, A.SLOT_ALLOCATION,
            f"Day {day} draft split: {len(picked)} morning, {len(rows) - len(picked)} evening "
            f"({len(present)} attended, {len(investors)} investors in)", user)
    return run


def finalize_slot_allocation(event, allocation_id, user, replace_confirmed=False):
    with transaction.atomic():
        run = SlotAllocation.objects.select_for_update().filter(pk=allocation_id, event=event).first()
        if not run:
            raise ArenaError("That draft no longer exists. Generate the allocation again.")
        if run.status != SA.DRAFT:
            raise ArenaError("This allocation was already finalized or replaced. Nothing was changed.")
        current = SlotAllocation.objects.select_for_update().filter(event=event, day=run.day, status=SA.FINAL).first()
        if current and not replace_confirmed:
            raise ArenaError(f"Day {run.day} already has a final allocation (finalized "
                             f"{timezone.localtime(current.finalized_at):%d %b %H:%M}). Tick “Replace the current "
                             "final allocation” to replace it.")
        if current:
            current.status = SA.SUPERSEDED
            current.save(update_fields=["status"])
        run.status = SA.FINAL
        run.finalized_by = user
        run.finalized_at = timezone.now()
        run.save(update_fields=["status", "finalized_by", "finalized_at"])
        n_m = run.entries.filter(slot="morning").count()
        log(event, A.SLOT_ALLOCATION,
            f"Day {run.day} allocation finalized: {n_m} morning, {run.entries.count() - n_m} evening"
            + (" (replaced the earlier one)" if current else ""), user)
    return run


def discard_slot_allocation(event, allocation_id, user):
    with transaction.atomic():
        n, _ = SlotAllocation.objects.filter(pk=allocation_id, event=event, status=SA.DRAFT).delete()
        if n:
            log(event, A.SLOT_ALLOCATION, "Draft day allocation discarded", user)
    return n


SLOT_LABELS = {"morning": "Day 1.1 – Morning", "evening": "Day 1.2 – Evening"}


def startup_slot(event, startup):
    """What the startup is told: {"day", "label", "final"}. Reads the finalized allocation only."""
    if startup.assigned_day == 2:
        return {"day": 2, "label": "Day 2", "final": True}
    if startup.assigned_day != SPLIT_DAY:
        return {"day": None, "label": "Not allocated yet", "final": False,
                "note": "Your day has not been set yet. Please ask at the help desk."}
    final = SlotAllocation.objects.filter(event=event, day=SPLIT_DAY, status=SA.FINAL).first()
    if not final:
        return {"day": 1, "label": "Day 1", "final": False,
                "note": "Your slot (morning or evening) is announced at about 10 AM after the opening ceremony. "
                        "Please check again then."}
    entry = SlotAllocationEntry.objects.filter(allocation=final, startup=startup).first()
    slot = entry.slot if entry else "evening"  # a Day 1 startup added after finalizing goes to the evening
    return {"day": 1, "slot": slot, "label": SLOT_LABELS[slot], "final": True}


def find_startup_by_name(event, name):
    """Like the investor name match: (startup, choices)."""
    wanted = " ".join((name or "").split()).lower()
    if len(wanted) < 2:
        return None, []
    qs = Startup.objects.filter(event=event).exclude(status=Startup.Status.REMOVED)
    exact = [s for s in qs.filter(name__iexact=" ".join(name.split()))]
    if not exact:
        exact = [s for s in qs.filter(name__icontains=wanted.split()[0]) if " ".join(s.name.split()).lower() == wanted]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    close = list(qs.filter(name__icontains=" ".join(name.split()))[:5])
    if not close:
        q = Q()
        for word in wanted.split():
            if len(word) >= 3:
                q &= Q(name__icontains=word)
        close = list(qs.filter(q)[:5]) if q else []
    return None, close


# --------------------------------------------------------------------------- initial table allocation


def _free_tables(slot):
    """Active investor check-ins whose table and investor are free now, by table number."""
    busy_tables = set(MentorshipSession.objects.filter(status=SS.ACTIVE).values_list("table_id", flat=True))
    busy_investors = set(MentorshipSession.objects.filter(status=SS.ACTIVE).values_list("investor_id", flat=True))
    return [ci for ci in (InvestorCheckIn.objects.filter(slot=slot, is_active=True, table__is_active=True)
                          .select_related("investor", "table").prefetch_related("investor__preferences__sector")
                          .order_by("table__number"))
            if ci.table_id not in busy_tables and ci.investor_id not in busy_investors]


def generate_table_allocation(slot, user):
    """Propose the best startup for every free table, from the live waiting list. Saves a draft
    (replacing an earlier unconfirmed draft); nothing about any startup or table changes yet."""
    event = slot.day.event
    seats = _free_tables(slot)
    if not seats:
        raise ArenaError("No table is free: every checked-in investor is already in a meeting, or no investor "
                         "has checked in.")
    in_meeting = set(MentorshipSession.objects.filter(status=SS.ACTIVE).values_list("startup_id", flat=True))
    queue = [e for e in waitlist(slot)
             if e.status == StartupCheckIn.Status.WAITING and e.startup.status == Startup.Status.ACTIVE
             and e.startup.rounds_completed < MAX_ROUNDS and e.startup_id not in in_meeting]
    if not queue:
        raise ArenaError("Nobody is waiting. Check startups in at the registration desk first.")
    met = set(MentorshipSession.objects.filter(
        status=SS.COMPLETED, startup_id__in=[e.startup_id for e in queue],
        investor_id__in=[ci.investor_id for ci in seats]).values_list("startup_id", "investor_id"))
    ranks = [preference_ranks(ci.investor) for ci in seats]
    scores = []
    for (rank_of, any_sector), ci in zip(ranks, seats):
        row = []
        for idx, e in enumerate(queue):
            if (e.startup_id, ci.investor_id) in met:
                row.append(None)  # never the same investor twice
                continue
            pref = matching.ANY_SECTOR_RANK if any_sector else rank_of.get(e.startup.sector_id)
            row.append(matching.pair_score(e.startup.rounds_completed, pref, idx, len(queue)))
        scores.append(row)
    picks = matching.best_assignment(scores)
    if not picks:
        raise ArenaError("No waiting startup can go to a free table: they have already met these investors.")

    with transaction.atomic():
        TableAllocation.objects.filter(slot=slot, status=TableAllocation.Status.DRAFT).update(
            status=TableAllocation.Status.DISCARDED, closed_at=timezone.now())
        run = TableAllocation.objects.create(slot=slot, tables_available=len(seats), startups_waiting=len(queue),
                                             created_by=user)
        items = []
        for r, c in sorted(picks.items(), key=lambda rc: seats[rc[0]].table.number):
            ci, e = seats[r], queue[c]
            rank_of, any_sector = ranks[r]
            items.append(TableAllocationItem(
                allocation=run, table=ci.table, investor=ci.investor, startup=e.startup,
                pref_rank=matching.ANY_SECTOR_RANK if any_sector else rank_of.get(e.startup.sector_id),
                rounds_completed=e.startup.rounds_completed, queue_position=e.position))
        TableAllocationItem.objects.bulk_create(items)
        log(event, A.TABLE_ALLOCATION,
            f"Initial table allocation proposed: {len(items)} matches for {len(seats)} free tables "
            f"({len(queue)} waiting)", user, slot)
    return run


def _can_run(user, slot, table_id):
    from .models import OrganizerAssignment

    return user.is_arena_admin or OrganizerAssignment.objects.filter(slot=slot, table_id=table_id,
                                                                     organizer=user).exists()


def confirm_table_allocation(allocation_id, user, slot):
    """Start the proposed meetings the user may run (admin: every table; organizer: their tables).

    Each row goes through services.start_session, so a startup, table or investor that changed
    since the proposal is skipped with the reason, never double-booked. Returns (started, skipped,
    left for others).
    """
    from .services import start_session

    with transaction.atomic():
        run = TableAllocation.objects.select_for_update().filter(pk=allocation_id, slot=slot).first()
        if not run:
            raise ArenaError("That proposal no longer exists. Generate it again.")
        if run.status != TableAllocation.Status.DRAFT:
            raise ArenaError("This proposal was already confirmed or replaced. Generate a new one.")
        started, skipped, others = [], [], []
        for item in run.items.select_for_update(of=("self",)).filter(status=TableAllocationItem.Status.PROPOSED) \
                .select_related("table", "investor", "startup"):
            if not _can_run(user, slot, item.table_id):
                others.append(item)
                continue
            seat = InvestorCheckIn.objects.filter(slot=slot, table=item.table, is_active=True).first()
            try:
                if not seat or seat.investor_id != item.investor_id:
                    raise ArenaError(f"{item.investor.full_name} is no longer at {item.table}.")
                session = start_session(slot, item.table, item.startup_id, user, confirm_off_sector=True)
            except ArenaError as e:
                item.status = TableAllocationItem.Status.SKIPPED
                item.note = str(e)[:300]
                item.save(update_fields=["status", "note"])
                skipped.append(item)
                continue
            item.status = TableAllocationItem.Status.STARTED
            item.session = session
            item.save(update_fields=["status", "session"])
            started.append(item)
        if not others:
            run.status = TableAllocation.Status.CONFIRMED
            run.closed_at = timezone.now()
            run.save(update_fields=["status", "closed_at"])
        log(slot.day.event, A.TABLE_ALLOCATION,
            f"Initial table allocation confirmed by {user}: {len(started)} started, {len(skipped)} skipped"
            + (f", {len(others)} left for other organizers" if others else ""), user, slot)
        broadcast(slot.id, "tables", "waitlist", "stats")
    return started, skipped, others


def discard_table_allocation(allocation_id, user, slot):
    with transaction.atomic():
        n = TableAllocation.objects.filter(pk=allocation_id, slot=slot, status=TableAllocation.Status.DRAFT).update(
            status=TableAllocation.Status.DISCARDED, closed_at=timezone.now())
        if n:
            log(slot.day.event, A.TABLE_ALLOCATION, "Initial table allocation proposal discarded", user, slot)
    return n
