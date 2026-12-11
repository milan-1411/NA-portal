"""All Networking Arena business rules live here.

Every state change goes through one of these functions. Each runs in a
database transaction, locks the rows it changes (SELECT ... FOR UPDATE), and
relies on database constraints as the final guard. Views and the admin portal
never change operational records directly.
"""
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from directory.models import AGNOSTIC_SECTOR_CODE, MAX_ROUNDS, NORMAL_ROUNDS, Investor, Startup
from events.models import Event, EventSlot, Table

from .matching import priority_key, round_group
from .models import (
    ActivityLog,
    InvestorCheckIn,
    MentorshipSession,
    OrganizerAssignment,
    StartupCheckIn,
    TableAttention,
)
from .realtime import broadcast, broadcast_event

A = ActivityLog.Action
QS = StartupCheckIn.Status
SS = MentorshipSession.Status


class ArenaError(Exception):
    """A rule stopped the action. The message is safe to show to staff."""


class NeedsConfirmation(ArenaError):
    """The action is allowed, but staff must confirm a warning first."""


def log(event, action, message, actor=None, slot=None, **refs):
    return ActivityLog.objects.create(
        event=event, slot=slot, actor=actor if actor and actor.is_authenticated else None,
        action=action, message=message[:500], **refs,
    )


def _tm(dt):
    return timezone.localtime(dt).strftime("%H:%M")


# --------------------------------------------------------------------------- slots


def switch_slot(event, slot, user):
    with transaction.atomic():
        event = Event.objects.select_for_update(of=("self",)).get(pk=event.pk)
        event.current_slot = slot
        event.save(update_fields=["current_slot"])
        log(event, A.SLOT_SWITCHED, f"Current slot set to {slot.label}", user, slot)
        broadcast_event("slot")
    return event


# --------------------------------------------------------------------------- waiting list


def waitlist(slot, include_in_session=False):
    """The slot's waiting list in order, with 1-based positions.

    Strictly first-come-first-served by queue_key: the time the startup checked in, or the time
    it came back to the waiting area after a round. The number of rounds a startup has done
    does not change its place: someone back from Round 1 goes behind everyone already waiting,
    and ahead of everyone who checks in after them.
    """
    statuses = list(StartupCheckIn.WAITLIST_STATUSES)
    if include_in_session:
        statuses += list(StartupCheckIn.IN_SESSION_STATUSES)
    entries = list(
        StartupCheckIn.objects.filter(slot=slot, status__in=statuses, startup__rounds_completed__lt=MAX_ROUNDS)
        .select_related("startup__sector", "current_session__table", "current_session__investor")
        .order_by("queue_key", "id")
    )
    pos = 0
    for e in entries:
        if e.status in StartupCheckIn.WAITLIST_STATUSES:
            pos += 1
            e.position = pos
        else:
            e.position = None
    return entries


def last_investor_map(startup_ids):
    """startup_id -> name of the investor it met most recently (completed)."""
    out = {}
    for s in (
        MentorshipSession.objects.filter(startup_id__in=startup_ids, status=SS.COMPLETED)
        .select_related("investor")
        .order_by("started_at")
    ):
        out[s.startup_id] = s.investor
    return out


def move_in_queue(entry_id, direction, user):
    """Admin reorder of a waiting startup (up, down, top, bottom) in the one first-come queue."""
    with transaction.atomic():
        entry = StartupCheckIn.objects.select_for_update(of=("self",)).select_related("startup", "slot__day__event").get(pk=entry_id)
        if entry.status not in StartupCheckIn.WAITLIST_STATUSES:
            raise ArenaError("Only startups on the waiting list can be moved.")
        group = list(
            StartupCheckIn.objects.select_for_update(of=("self",))
            .filter(slot=entry.slot, status__in=StartupCheckIn.WAITLIST_STATUSES,
                    startup__rounds_completed__lt=MAX_ROUNDS)
            .order_by("queue_key", "id")
        )
        idx = next(i for i, e in enumerate(group) if e.pk == entry.pk)
        tick = timedelta(milliseconds=1)
        if direction in ("up", "down"):
            j = idx - 1 if direction == "up" else idx + 1
            if j < 0 or j >= len(group):
                raise ArenaError("Already at the edge of the queue.")
            other = group[j]
            a, b = entry.queue_key, other.queue_key
            if a == b:
                b = a - tick if direction == "up" else a + tick
            entry.queue_key, other.queue_key = b, a
            other.save(update_fields=["queue_key"])
        elif direction == "top":
            entry.queue_key = group[0].queue_key - tick
        elif direction == "bottom":
            entry.queue_key = group[-1].queue_key + tick
        else:
            raise ArenaError("Unknown direction.")
        entry.save(update_fields=["queue_key"])
        log(entry.slot.day.event, A.QUEUE_CHANGED, f"{entry.startup.name} moved {direction} in the queue",
            user, entry.slot, startup=entry.startup)
        broadcast(entry.slot_id, "waitlist")
    return entry


# --------------------------------------------------------------------------- startup check-in


def checkin_startup(slot, startup_id, user):
    event = slot.day.event
    with transaction.atomic():
        startup = Startup.objects.select_for_update(of=("self",)).get(pk=startup_id, event=event)
        if startup.status == Startup.Status.COMPLETED:
            raise ArenaError(f"{startup.name} has already finished its rounds and exited.")
        if startup.status == Startup.Status.EXITED:
            raise ArenaError(f"{startup.name} is marked as exited. An admin can restore it.")
        if startup.status == Startup.Status.REMOVED:
            raise ArenaError(f"{startup.name} has been removed. An admin can restore it.")
        existing = StartupCheckIn.objects.filter(slot=slot, startup=startup).first()
        if existing:
            raise ArenaError(f"{startup.name} is already checked in (at {_tm(existing.checked_in_at)}).")
        now = timezone.now()
        try:
            with transaction.atomic():
                entry = StartupCheckIn.objects.create(
                    slot=slot, startup=startup, checked_in_at=now, queue_key=now, checked_in_by=user
                )
        except IntegrityError:
            raise ArenaError(f"{startup.name} was just checked in by someone else.")
        log(event, A.STARTUP_CHECKIN, f"{startup.name} checked in ({startup.rounds_completed} rounds done)",
            user, slot, startup=startup)
        broadcast(slot.id, "waitlist", "stats")
    return entry


# --------------------------------------------------------------------------- investors & tables


def active_investor_checkin(slot, table):
    return (
        InvestorCheckIn.objects.filter(slot=slot, table=table, is_active=True)
        .select_related("investor")
        .prefetch_related("investor__preferences__sector")
        .first()
    )


def investor_checkin(slot, table, investor_id, user=None, method=InvestorCheckIn.Method.QR):
    """QR (or staff) check-in of an investor at a table for the slot."""
    event = slot.day.event
    with transaction.atomic():
        table = Table.objects.select_for_update(of=("self",)).get(pk=table.pk, event=event, is_active=True)
        investor = Investor.objects.select_for_update(of=("self",)).get(pk=investor_id, event=event, is_active=True)
        mine = InvestorCheckIn.objects.filter(slot=slot, investor=investor, is_active=True).select_related("table").first()
        if mine and mine.table_id == table.id:
            raise ArenaError(f"You are already checked in at {table}.")
        if mine:
            raise ArenaError(f"You are already checked in at {mine.table}. Please ask an organizer to move you.")
        occupant = InvestorCheckIn.objects.filter(slot=slot, table=table, is_active=True).select_related("investor").first()
        if not occupant:
            try:
                with transaction.atomic():
                    ci = InvestorCheckIn.objects.create(slot=slot, table=table, investor=investor, method=method,
                                                        checked_in_by=user if user and user.is_authenticated else None)
            except IntegrityError:
                raise ArenaError("That table or investor was just checked in by someone else. Please refresh.")
            log(event, A.INVESTOR_CHECKIN, f"{investor.full_name} checked in at {table}", user, slot,
                investor=investor, table=table)
            broadcast(slot.id, "tables", "stats")
            return ci
    # The table is taken: record an attention flag for the admin, then refuse.
    with transaction.atomic():
        TableAttention.objects.create(
            slot=slot, table=table, raised_by=None,
            reason=f"{investor.full_name} tried to check in, but {occupant.investor.full_name} is already here.",
        )
        log(event, A.TABLE_ATTENTION, f"Conflicting check-in at {table}: {investor.full_name}", None, slot,
            investor=investor, table=table)
        broadcast(slot.id, "tables")
    raise ArenaError(f"{table} already has an investor checked in. An organizer has been alerted.")


def admin_assign_investor(slot, table, investor_id, user):
    """Admin sets (or replaces) the investor at a table, moving them from any other table in the slot."""
    event = slot.day.event
    with transaction.atomic():
        table = Table.objects.select_for_update(of=("self",)).get(pk=table.pk, event=event)
        investor = Investor.objects.select_for_update(of=("self",)).get(pk=investor_id, event=event)
        if MentorshipSession.objects.filter(table=table, status=SS.ACTIVE).exists():
            raise ArenaError(f"{table} has a session in progress. End or cancel it before changing the investor.")
        if MentorshipSession.objects.filter(investor=investor, status=SS.ACTIVE).exists():
            raise ArenaError(f"{investor.full_name} is in a session. End or cancel it first.")
        now = timezone.now()
        old = list(InvestorCheckIn.objects.select_for_update(of=("self",)).filter(
            Q(table=table) | Q(investor=investor), slot=slot, is_active=True).select_related("investor", "table"))
        for ci in old:
            ci.is_active = False
            ci.ended_at = now
            ci.save(update_fields=["is_active", "ended_at"])
        InvestorCheckIn.objects.create(slot=slot, table=table, investor=investor,
                                       method=InvestorCheckIn.Method.ADMIN, checked_in_by=user)
        replaced = ", ".join(f"{c.investor.full_name} @ {c.table}" for c in old) or "none"
        log(event, A.INVESTOR_TABLE, f"{investor.full_name} assigned to {table} (replaced: {replaced})", user, slot,
            investor=investor, table=table)
        broadcast(slot.id, "tables", "stats")


def admin_clear_table(slot, table, user):
    with transaction.atomic():
        if MentorshipSession.objects.filter(table=table, status=SS.ACTIVE).exists():
            raise ArenaError(f"{table} has a session in progress. End or cancel it first.")
        n = InvestorCheckIn.objects.filter(slot=slot, table=table, is_active=True).update(
            is_active=False, ended_at=timezone.now())
        if n:
            log(slot.day.event, A.INVESTOR_TABLE, f"Investor removed from {table}", user, slot, table=table)
            broadcast(slot.id, "tables", "stats")


def raise_attention(slot, table, reason, user):
    with transaction.atomic():
        TableAttention.objects.create(slot=slot, table=table, reason=reason[:300] or "Flagged", raised_by=user)
        log(slot.day.event, A.TABLE_ATTENTION, f"{table} flagged: {reason}", user, slot, table=table)
        broadcast(slot.id, "tables")


def resolve_attention(slot, table, user):
    with transaction.atomic():
        n = TableAttention.objects.filter(slot=slot, table=table, resolved_at__isnull=True).update(
            resolved_at=timezone.now(), resolved_by=user)
        if n:
            log(slot.day.event, A.TABLE_ATTENTION, f"{table} attention resolved", user, slot, table=table)
            broadcast(slot.id, "tables")


# --------------------------------------------------------------------------- organizer tables


def organizer_tables(slot, organizer):
    return list(
        Table.objects.filter(organizer_assignments__slot=slot, organizer_assignments__organizer=organizer)
        .order_by("number")
    )


def add_organizer_table(slot, organizer, table, by_user):
    event = slot.day.event
    with transaction.atomic():
        existing = OrganizerAssignment.objects.select_for_update(of=("self",)).filter(slot=slot, table=table).select_related("organizer").first()
        if existing and existing.organizer_id == organizer.id:
            return existing
        if not by_user.is_arena_admin:
            raise ArenaError("Only an admin can assign tables to organizers.")
        if existing:
            existing.delete()
        a = OrganizerAssignment.objects.create(slot=slot, organizer=organizer, table=table, assigned_by=by_user)
        log(event, A.ORGANIZER_TABLES, f"{table} assigned to organizer {organizer}", by_user, slot, table=table)
        broadcast(slot.id, "tables")
    return a


def remove_organizer_table(slot, organizer, table, by_user):
    if not by_user.is_arena_admin:
        raise ArenaError("Only an admin can change table assignments.")
    with transaction.atomic():
        n, _ = OrganizerAssignment.objects.filter(slot=slot, organizer=organizer, table=table).delete()
        if n:
            log(slot.day.event, A.ORGANIZER_TABLES, f"{table} removed from organizer {organizer}", by_user, slot, table=table)
            broadcast(slot.id, "tables")


# --------------------------------------------------------------------------- sessions


def start_session(slot, table, startup_id, user, confirm_off_sector=False):
    """Confirm a startup at a table and start the timer.

    This is where duplicate assignments are stopped: the startup and table rows
    are locked, every rule is checked, and the partial unique constraints on
    MentorshipSession catch anything that slips through.
    """
    event = slot.day.event
    with transaction.atomic():
        table = Table.objects.select_for_update(of=("self",)).get(pk=table.pk, event=event)
        startup = Startup.objects.select_for_update(of=("self",)).select_related("sector").get(pk=startup_id, event=event)

        if not user.is_arena_admin and not OrganizerAssignment.objects.filter(
                slot=slot, table=table, organizer=user).exists():
            raise ArenaError(f"{table} is not one of your tables. Add it in Arena Status first.")
        if startup.status != Startup.Status.ACTIVE:
            raise ArenaError(f"{startup.name} is {startup.get_status_display().lower()} and cannot start a session.")
        if startup.rounds_completed >= MAX_ROUNDS:
            raise ArenaError(f"{startup.name} has already had {MAX_ROUNDS} rounds, the most allowed.")
        entry = StartupCheckIn.objects.select_for_update(of=("self",)).filter(slot=slot, startup=startup).first()
        if not entry:
            raise ArenaError(f"{startup.name} is not checked in. Check it in at the registration desk first.")
        busy = MentorshipSession.objects.filter(startup=startup, status=SS.ACTIVE).select_related("table").first()
        if busy:
            raise ArenaError(f"{startup.name} was just assigned to {busy.table} (started {_tm(busy.started_at)}). It is no longer available.")
        if entry.status in (QS.COMPLETED, QS.EXITED):
            raise ArenaError(f"{startup.name} is {entry.get_status_display()}.")
        ci = InvestorCheckIn.objects.select_for_update(of=("self",)).filter(slot=slot, table=table, is_active=True).select_related("investor").first()
        if not ci:
            raise ArenaError(f"No investor is checked in at {table}.")
        investor = ci.investor
        occupied = MentorshipSession.objects.filter(table=table, status=SS.ACTIVE).select_related("startup").first()
        if occupied:
            raise ArenaError(f"{table} is occupied by {occupied.startup.name}. End that session first.")
        met = MentorshipSession.objects.filter(startup=startup, investor=investor, status=SS.COMPLETED).select_related("slot__day").first()
        if met:
            raise ArenaError(
                f"Blocked: {startup.name} already met {investor.full_name} "
                f"({timezone.localtime(met.started_at):%d %b %H:%M}). "
                "A startup cannot meet the same investor twice.")
        rank_of, any_sector = preference_ranks(investor)
        if not any_sector and startup.sector_id not in rank_of and not confirm_off_sector:
            raise NeedsConfirmation(
                f"{startup.name} is in {startup.sector}, which is not one of {investor.full_name}'s preferred sectors. Start anyway?")

        round_number = startup.rounds_completed + 1
        try:
            with transaction.atomic():
                session = MentorshipSession.objects.create(
                    slot=slot, startup=startup, investor=investor, table=table, round_number=round_number,
                    planned_minutes=slot.effective_session_minutes(), started_by=user,
                )
        except IntegrityError:
            raise ArenaError("Someone else just changed this table or startup. Please refresh and try again.")
        entry.status = {1: QS.ROUND_1, 2: QS.ROUND_2}.get(round_number, QS.ROUND_3)
        entry.current_session = session
        entry.save(update_fields=["status", "current_session"])
        TableAttention.objects.filter(slot=slot, table=table, resolved_at__isnull=True,
                                      reason__startswith="Session").update(resolved_at=timezone.now())
        log(event, A.SESSION_STARTED,
            f"Round {round_number}: {startup.name} with {investor.full_name} at {table}", user, slot,
            startup=startup, investor=investor, table=table, session=session)
        broadcast(slot.id, "tables", "waitlist", "stats")
    return session


def extend_session(session_id, minutes, user):
    with transaction.atomic():
        s = MentorshipSession.objects.select_for_update(of=("self",)).select_related("slot__day__event", "startup", "table").get(pk=session_id)
        if s.status != SS.ACTIVE:
            raise ArenaError("This session has already ended.")
        if not user.is_arena_admin and not OrganizerAssignment.objects.filter(slot=s.slot, table=s.table, organizer=user).exists():
            raise ArenaError(f"{s.table} is not one of your tables.")
        minutes = max(1, min(int(minutes), 120))
        s.extended_minutes += minutes
        s.save(update_fields=["extended_minutes"])
        log(s.slot.day.event, A.SESSION_EXTENDED, f"{s.table}: {s.startup.name} extended by {minutes} min", user, s.slot,
            startup=s.startup, table=s.table, session=s)
        broadcast(s.slot_id, "tables")
    return s


AFTER_EXIT = "exit"
AFTER_WAITING = "waiting"


def end_session(session_id, user, admin_override=False, notes="", after=AFTER_EXIT):
    """Complete a session: count the round and move the startup on.

    Round 1 -> back to the waiting area, behind everyone already waiting (first come, first served).
    Round 2 -> the organizer chooses `after`:
               "exit"    the startup is Completed and leaves every list (default);
               "waiting" back to the waiting area, like after Round 1, for a rare Round 3.
    Round 3 -> always Completed and exits.
    Ending an already-ended session is refused, so a double click can never
    count a round twice.
    """
    if after not in (AFTER_EXIT, AFTER_WAITING):
        raise ArenaError("Choose Exit or Back to waiting area.")
    with transaction.atomic():
        s = MentorshipSession.objects.select_for_update(of=("self",)).select_related("slot__day__event", "table", "investor").get(pk=session_id)
        event = s.slot.day.event
        if s.status != SS.ACTIVE:
            raise ArenaError(f"This session was already ended ({s.get_status_display()}).")
        if not user.is_arena_admin and not OrganizerAssignment.objects.filter(slot=s.slot, table=s.table, organizer=user).exists():
            raise ArenaError(f"{s.table} is not one of your tables.")
        startup = Startup.objects.select_for_update(of=("self",)).get(pk=s.startup_id)
        now = timezone.now()
        new_rounds = min(startup.rounds_completed + 1, MAX_ROUNDS)
        s.status = SS.COMPLETED
        s.ended_at = now
        s.ended_by = user
        s.ended_by_admin_override = admin_override
        s.round_number = new_rounds
        if notes:
            s.notes = notes
        try:
            with transaction.atomic():
                s.save()
        except IntegrityError:
            raise ArenaError("This round is already recorded for the startup. Ask an admin to check its history.")
        startup.rounds_completed = new_rounds
        entry = StartupCheckIn.objects.select_for_update(of=("self",)).filter(slot=s.slot, startup=startup).first()
        refs = dict(startup=startup, investor=s.investor, table=s.table, session=s)
        log(event, A.SESSION_ENDED, f"{s.table}: session with {startup.name} ended after {s.duration_display}",
            user, s.slot, **refs)
        log(event, A.ROUND_COMPLETED, f"{startup.name} completed Round {new_rounds} with {s.investor.full_name}",
            user, s.slot, **refs)
        if admin_override:
            log(event, A.ADMIN_OVERRIDE, f"Admin ended the session at {s.table} remotely", user, s.slot, **refs)
        back_to_waiting = new_rounds < NORMAL_ROUNDS or (new_rounds < MAX_ROUNDS and after == AFTER_WAITING)
        if not back_to_waiting:
            startup.status = Startup.Status.COMPLETED
            startup.exited_at = now
            if entry:
                entry.status = QS.COMPLETED
            log(event, A.STARTUP_EXITED, f"{startup.name} exited after Round {new_rounds}", user, s.slot, startup=startup)
        else:
            if entry:
                entry.status = QS.WAITING
                entry.queue_key = now  # behind everyone already waiting, ahead of later check-ins
            log(event, A.RETURNED_TO_WAITLIST,
                f"{startup.name} returned to the waiting area ({new_rounds} round{'s' if new_rounds > 1 else ''} done)",
                user, s.slot, startup=startup)
        startup.save(update_fields=["rounds_completed", "status", "exited_at"])
        if entry:
            entry.current_session = None
            entry.save(update_fields=["status", "queue_key", "current_session"])
        broadcast(s.slot_id, "tables", "waitlist", "stats")
    return s


def after_round_message(session):
    """Staff message for where the startup went after its session ended."""
    entry = StartupCheckIn.objects.filter(slot=session.slot_id, startup=session.startup_id).only("status").first()
    if entry and entry.status == QS.WAITING:
        return " It is back in the waiting area, behind everyone already waiting."
    return " It has exited and is off every list."


def cancel_session(session_id, user, reason=""):
    """Stop a session without counting a round (no-show, wrong startup, investor left)."""
    with transaction.atomic():
        s = MentorshipSession.objects.select_for_update(of=("self",)).select_related("slot__day__event", "table", "startup").get(pk=session_id)
        if s.status != SS.ACTIVE:
            raise ArenaError("This session has already ended.")
        if not user.is_arena_admin and not OrganizerAssignment.objects.filter(slot=s.slot, table=s.table, organizer=user).exists():
            raise ArenaError(f"{s.table} is not one of your tables.")
        s.status = SS.CANCELLED
        s.ended_at = timezone.now()
        s.ended_by = user
        s.ended_by_admin_override = user.is_arena_admin
        s.notes = reason
        s.save()
        entry = StartupCheckIn.objects.select_for_update(of=("self",)).filter(slot=s.slot, startup=s.startup).first()
        if entry and entry.status in StartupCheckIn.IN_SESSION_STATUSES:
            entry.status = QS.WAITING  # keeps its original queue position
            entry.current_session = None
            entry.save(update_fields=["status", "current_session"])
        log(s.slot.day.event, A.SESSION_CANCELLED,
            f"{s.table}: session with {s.startup.name} cancelled, not counted. {reason}".strip(), user, s.slot,
            startup=s.startup, table=s.table, session=s)
        broadcast(s.slot_id, "tables", "waitlist", "stats")
    return s


# --------------------------------------------------------------------------- admin corrections


def _sync_startup_state(startup, slot, now):
    """After a round-count change, make status and the current slot's queue entry agree."""
    if startup.rounds_completed >= NORMAL_ROUNDS:
        if startup.status == Startup.Status.ACTIVE:
            startup.status = Startup.Status.COMPLETED
            startup.exited_at = now
        StartupCheckIn.objects.filter(startup=startup, status__in=StartupCheckIn.WAITLIST_STATUSES).update(
            status=QS.COMPLETED)
    elif startup.status == Startup.Status.COMPLETED:
        startup.status = Startup.Status.ACTIVE
        startup.exited_at = None
        if slot:
            StartupCheckIn.objects.filter(startup=startup, slot=slot, status__in=[QS.COMPLETED, QS.EXITED]).update(
                status=QS.WAITING, queue_key=now)


def set_rounds(startup_id, value, user, reason=""):
    """Admin correction of a round count. Lowering it voids the later completed sessions."""
    value = int(value)
    if value not in range(MAX_ROUNDS + 1):
        raise ArenaError(f"Round count must be between 0 and {MAX_ROUNDS}.")
    with transaction.atomic():
        startup = Startup.objects.select_for_update(of=("self",)).select_related("event__current_slot").get(pk=startup_id)
        if MentorshipSession.objects.filter(startup=startup, status=SS.ACTIVE).exists():
            raise ArenaError("End or cancel the startup's active session first.")
        old = startup.rounds_completed
        now = timezone.now()
        voided = MentorshipSession.objects.filter(startup=startup, status=SS.COMPLETED, round_number__gt=value)
        n_void = voided.update(status=SS.VOIDED, notes=f"Voided by admin round correction. {reason}".strip())
        startup.rounds_completed = value
        _sync_startup_state(startup, startup.event.current_slot, now)
        startup.save(update_fields=["rounds_completed", "status", "exited_at"])
        log(startup.event, A.ADMIN_OVERRIDE,
            f"{startup.name}: round count {old} -> {value}" + (f", {n_void} session(s) voided" if n_void else "")
            + (f". Reason: {reason}" if reason else ""), user, startup.event.current_slot, startup=startup)
        if startup.event.current_slot_id:
            broadcast(startup.event.current_slot_id, "waitlist", "stats", "tables")
    return startup


def admin_set_session_status(session_id, new_status, user, reason=""):
    """Correct a finished session's status (Completed / Cancelled / Voided) and recount rounds."""
    if new_status not in (SS.COMPLETED, SS.CANCELLED, SS.VOIDED):
        raise ArenaError("Choose Completed, Cancelled or Voided. Use End or Cancel for a live session.")
    with transaction.atomic():
        s = MentorshipSession.objects.select_for_update(of=("self",)).select_related("slot__day__event").get(pk=session_id)
        if s.status == SS.ACTIVE:
            raise ArenaError("This session is still running. End or cancel it instead.")
        startup = Startup.objects.select_for_update(of=("self",)).select_related("event__current_slot").get(pk=s.startup_id)
        old = s.status
        if old == new_status:
            return s
        if new_status == SS.COMPLETED and MentorshipSession.objects.filter(
                startup=startup, investor=s.investor, status=SS.COMPLETED).exclude(pk=s.pk).exists():
            raise ArenaError("The startup already has a completed session with this investor.")
        s.status = new_status
        s.notes = (s.notes + f"\nStatus {old} -> {new_status} by admin. {reason}").strip()
        # Park the row outside the partial constraints while round numbers are recomputed.
        s_status_final = new_status
        s.status = SS.CANCELLED
        s.save()
        completed = list(MentorshipSession.objects.select_for_update(of=("self",)).filter(startup=startup, status=SS.COMPLETED))
        if s_status_final == SS.COMPLETED:
            completed.append(s)
        completed.sort(key=lambda x: x.started_at)
        if len(completed) > MAX_ROUNDS:
            raise ArenaError(f"That would give the startup more than {MAX_ROUNDS} completed rounds.")
        for c in completed:
            if c.pk != s.pk:
                MentorshipSession.objects.filter(pk=c.pk).update(status=SS.CANCELLED)
        for i, c in enumerate(completed, start=1):
            MentorshipSession.objects.filter(pk=c.pk).update(status=SS.COMPLETED, round_number=i)
        if s_status_final != SS.COMPLETED:
            MentorshipSession.objects.filter(pk=s.pk).update(status=s_status_final)
        startup.rounds_completed = len(completed)
        _sync_startup_state(startup, startup.event.current_slot, timezone.now())
        startup.save(update_fields=["rounds_completed", "status", "exited_at"])
        log(startup.event, A.ADMIN_OVERRIDE,
            f"Session #{s.pk} ({startup.name}) status {old} -> {s_status_final}; rounds now {len(completed)}. {reason}".strip(),
            user, s.slot, startup=startup, session=s)
        if startup.event.current_slot_id:
            broadcast(startup.event.current_slot_id, "waitlist", "stats", "tables")
    s.refresh_from_db()
    return s


def set_startup_status(startup_id, status, user, reason=""):
    """Admin: mark exited, remove, or restore a startup."""
    with transaction.atomic():
        startup = Startup.objects.select_for_update(of=("self",)).select_related("event__current_slot").get(pk=startup_id)
        if MentorshipSession.objects.filter(startup=startup, status=SS.ACTIVE).exists():
            raise ArenaError("End or cancel the startup's active session first.")
        now = timezone.now()
        old = startup.get_status_display()
        slot = startup.event.current_slot
        if status in (Startup.Status.EXITED, Startup.Status.REMOVED):
            startup.status = status
            startup.exited_at = now if status == Startup.Status.EXITED else startup.exited_at
            StartupCheckIn.objects.filter(startup=startup, status__in=StartupCheckIn.WAITLIST_STATUSES).update(
                status=QS.EXITED)
            action = A.STARTUP_EXITED if status == Startup.Status.EXITED else A.ADMIN_OVERRIDE
        elif status == "restore":
            startup.status = Startup.Status.COMPLETED if startup.rounds_completed >= NORMAL_ROUNDS else Startup.Status.ACTIVE
            startup.exited_at = None if startup.status == Startup.Status.ACTIVE else startup.exited_at
            if startup.status == Startup.Status.ACTIVE and slot:
                StartupCheckIn.objects.filter(startup=startup, slot=slot, status__in=[QS.COMPLETED, QS.EXITED]).update(
                    status=QS.WAITING, queue_key=now)
            action = A.ADMIN_OVERRIDE
        else:
            raise ArenaError("Unknown status.")
        startup.save(update_fields=["status", "exited_at"])
        log(startup.event, action, f"{startup.name}: {old} -> {startup.get_status_display()}. {reason}".strip(),
            user, slot, startup=startup)
        if slot:
            broadcast(slot.id, "waitlist", "stats")
    return startup


# --------------------------------------------------------------------------- read models


@dataclass
class TableState:
    table: Table
    checkin: InvestorCheckIn | None = None
    session: MentorshipSession | None = None
    organizer: object = None
    flags: list = field(default_factory=list)
    reasons: list = field(default_factory=list)

    @property
    def investor(self):
        return self.checkin.investor if self.checkin else None

    @property
    def preferences(self):
        """[(rank, sector, implicit)], including the implicit "Other"."""
        return self.investor.ranked_preferences() if self.investor else []

    @property
    def status(self):
        if self.reasons:
            return "attention"
        return "occupied" if self.session else "available"

    @property
    def status_label(self):
        return {"attention": "Needs Attention", "occupied": "Occupied", "available": "Available"}[self.status]


def table_states(slot, tables=None):
    event = slot.day.event
    tables = list(tables if tables is not None else Table.objects.filter(event=event, is_active=True).order_by("number"))
    ids = [t.id for t in tables]
    checkins = {c.table_id: c for c in InvestorCheckIn.objects.filter(slot=slot, table_id__in=ids, is_active=True)
                .select_related("investor").prefetch_related("investor__preferences__sector")}
    sessions = {s.table_id: s for s in MentorshipSession.objects.filter(table_id__in=ids, status=SS.ACTIVE)
                .select_related("startup__sector", "investor", "slot__day")}
    orgs = {a.table_id: a.organizer for a in OrganizerAssignment.objects.filter(slot=slot, table_id__in=ids).select_related("organizer")}
    flags = {}
    for f in TableAttention.objects.filter(slot=slot, table_id__in=ids, resolved_at__isnull=True).order_by("raised_at"):
        flags.setdefault(f.table_id, []).append(f)
    now = timezone.now()
    out = []
    for t in tables:
        st = TableState(table=t, checkin=checkins.get(t.id), session=sessions.get(t.id),
                        organizer=orgs.get(t.id), flags=flags.get(t.id, []))
        if not st.checkin:
            st.reasons.append("No investor checked in")
        st.reasons += [f.reason for f in st.flags]
        if st.session:
            if st.session.slot_id != slot.id:
                st.reasons.append("Session left open from earlier")
            over = st.session.overrun_seconds(now)
            if over > event.attention_overrun_minutes * 60:
                st.reasons.append(f"Session {over // 60} min over time")
        out.append(st)
    return out


def preference_ranks(investor):
    """(sector_id -> rank, any_sector) for an investor, with "Other" as an implicit last preference.

    any_sector is True for an investor with no preferences or with "Sector Agnostic": every sector
    matches them, so ranks do not order anything.
    """
    ranked = investor.ranked_preferences()
    any_sector = not ranked or any(sec.code == AGNOSTIC_SECTOR_CODE for _, sec, _ in ranked)
    return {sec.id: rank for rank, sec, _ in ranked}, any_sector


def startup_finding(slot, table):
    """Filter (never recommend) startups for the investor at a table.

    Returns (checkin, result). result is a dict:
      prefs     [(rank, sector, implicit)] in the investor's order; "Other" is added as an
                implicit last preference (4 for someone with three choices)
      waiting   waiting startups in the investor's sectors, ROUND first, then preference:
                Round 0 pref 1, 2, 3, Other, then Round 1 pref 1, 2, 3, Other. Inside one
                group, by queue position (first come, first served)
      in_arena  startups in the investor's sectors that are at another table in their first round:
                they can come here next. Sorted by preference, then soonest to finish; each has
                .session for the timer.
      others    waiting startups outside the investor's sectors (last resort), queue order
    Each listed startup has .pref_rank. Startups that already met this investor, finished their
    rounds, or left are never listed. An investor with no preferences, or with "Sector Agnostic",
    matches every sector.
    """
    ci = active_investor_checkin(slot, table)
    if not ci:
        return None, {}
    investor = ci.investor
    ranked = investor.ranked_preferences()
    rank_of, any_sector = preference_ranks(investor)
    met_ids = set(MentorshipSession.objects.filter(investor=investor, status=SS.COMPLETED).values_list("startup_id", flat=True))

    def matches(e):
        return any_sector or e.startup.sector_id in rank_of

    def by_pref(e):
        return e.pref_rank if e.pref_rank is not None else 99

    entries = [
        e for e in waitlist(slot, include_in_session=True)
        if e.startup.status == Startup.Status.ACTIVE and e.startup.rounds_completed < MAX_ROUNDS
        and e.startup_id not in met_ids
    ]
    last = last_investor_map([e.startup_id for e in entries if e.startup.rounds_completed])
    for e in entries:
        e.previous_investor = last.get(e.startup_id)
        e.pref_rank = rank_of.get(e.startup.sector_id)
        e.session = e.current_session
    waiting = [e for e in entries if e.status in StartupCheckIn.WAITLIST_STATUSES]  # queue order
    in_session = [e for e in entries if e.status in StartupCheckIn.IN_SESSION_STATUSES and e.session
                  and e.session.status == SS.ACTIVE and e.session.table_id != table.id]
    for e in entries:
        e.round_group = round_group(e.startup.rounds_completed)
    result = {
        "prefs": ranked,
        "any_sector": any_sector,
        # ROUND before PREFERENCE: Round 0 pref 1, 2, 3, Other, then Round 1 pref 1, 2, 3, Other.
        # sorted() is stable, so inside one (round, preference) group the queue order is kept.
        "waiting": sorted([e for e in waiting if matches(e)],
                          key=lambda e: priority_key(e.startup.rounds_completed, e.pref_rank)),
        # a startup in its first round can still have a second; one in its second round is done after it
        "in_arena": sorted([e for e in in_session if matches(e) and e.startup.rounds_completed == 0],
                           key=lambda e: (by_pref(e), e.session.planned_end)),
        # outside the investor's sectors: Round 0 first, then Round 1, queue order inside
        "others": [] if any_sector else sorted([e for e in waiting if not matches(e)],
                                               key=lambda e: round_group(e.startup.rounds_completed)),
    }
    return ci, result


def clear_investor_checkins(slot, user):
    """End of a session: every investor leaves their table. Records are kept as history, and the
    same common QR code works again for the next session."""
    with transaction.atomic():
        busy = sorted(MentorshipSession.objects.filter(slot=slot, status=SS.ACTIVE).values_list("table__number", flat=True))
        if busy:
            raise ArenaError("Meetings are still running at table(s) " + ", ".join(map(str, busy))
                             + ". End or cancel them first.")
        n = InvestorCheckIn.objects.filter(slot=slot, is_active=True).update(is_active=False, ended_at=timezone.now())
        log(slot.day.event, A.CHECKIN_CORRECTED, f"End of session: {n} investor check-ins cleared", user, slot)
    broadcast(slot.id, "tables", "stats")
    return n


def clear_waiting_startups(slot, user):
    """End of a session: remove waiting startups' check-ins (they scan in again next time).
    Their round counts and meeting history are kept. Startups at a table are not touched."""
    with transaction.atomic():
        qs = StartupCheckIn.objects.filter(slot=slot, status__in=StartupCheckIn.WAITLIST_STATUSES)
        n = qs.count()
        qs.delete()
        log(slot.day.event, A.CHECKIN_CORRECTED, f"End of session: {n} waiting startups cleared", user, slot)
    broadcast(slot.id, "waitlist", "stats")
    return n


def dashboard_stats(event, slot, sector=None):
    startups = Startup.objects.filter(event=event).exclude(status=Startup.Status.REMOVED)
    if sector:
        startups = startups.filter(sector=sector)
    agg = startups.aggregate(
        total=Count("id"),
        r1=Count("id", filter=Q(rounds_completed__gte=1)),
        r2=Count("id", filter=Q(rounds_completed__gte=2)),
        completed=Count("id", filter=Q(status=Startup.Status.COMPLETED)),
        exited=Count("id", filter=Q(status=Startup.Status.EXITED)),
    )
    stats = {"startups_total": agg["total"], "round1_done": agg["r1"], "round2_done": agg["r2"],
             "completed": agg["completed"], "exited_early": agg["exited"],
             "investors_total": Investor.objects.filter(event=event, is_active=True).count()}
    tables = Table.objects.filter(event=event, is_active=True)
    stats["tables_total"] = tables.count()
    if slot:
        ci = StartupCheckIn.objects.filter(slot=slot)
        if sector:
            ci = ci.filter(startup__sector=sector)
        c = ci.aggregate(
            checked=Count("id"),
            waiting=Count("id", filter=Q(status__in=StartupCheckIn.WAITLIST_STATUSES)),
        )
        active = MentorshipSession.objects.filter(status=SS.ACTIVE, slot=slot)
        if sector:
            active = active.filter(startup__sector=sector)
        occupied = MentorshipSession.objects.filter(status=SS.ACTIVE, table__in=tables).values("table").distinct().count()
        stats.update(
            checked_in=c["checked"], waiting=c["waiting"], in_session=active.count(),
            investors_checked_in=InvestorCheckIn.objects.filter(slot=slot, is_active=True).count(),
            tables_occupied=occupied, tables_available=stats["tables_total"] - occupied,
            active_sessions=active.count(),
        )
    return stats


def startup_display_status(startup, entry):
    if startup.status != Startup.Status.ACTIVE:
        return startup.get_status_display()
    if not entry:
        return "Not checked in"
    return entry.get_status_display()


def current_slot_or_error(event):
    if event:
        event.ensure_session()
    if not event or not event.current_slot_id:
        raise ArenaError("No active event. An admin must create it in Setup.")
    return EventSlot.objects.select_related("day__event").get(pk=event.current_slot_id)


# --------------------------------------------------------------------------- common investor QR & startup QR


def _norm(text):
    return " ".join((text or "").split()).lower()


def find_investor_by_name(event, name):
    """Match a typed name against the Investor Directory.

    Returns (investor, choices): an exact (case- and space-insensitive) unique match gives
    (investor, []). Several people with the same name give (None, those people) so the
    investor can pick their organization. No exact match gives (None, close matches), which
    may be empty.
    """
    wanted = _norm(name)
    if len(wanted) < 2:
        return None, []
    active = Investor.objects.filter(event=event, is_active=True)
    exact = [i for i in active.filter(full_name__iexact=" ".join(name.split())) if _norm(i.full_name) == wanted]
    if not exact:
        exact = [i for i in active.filter(full_name__icontains=wanted.split()[0]) if _norm(i.full_name) == wanted]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    close = active.filter(full_name__icontains=" ".join(name.split()))[:5]
    if not close:
        q = Q()
        for word in wanted.split():
            if len(word) >= 3:
                q &= Q(full_name__icontains=word)
        close = active.filter(q)[:5] if q else []
    return None, list(close)


def investor_checkin_at_number(slot, table_number, investor_id, user=None, method=InvestorCheckIn.Method.QR):
    """Check an investor in at the table number they typed on the common QR form."""
    try:
        number = int(str(table_number).strip())
    except (TypeError, ValueError):
        raise ArenaError("Please enter the table number as a number, for example 7.")
    table = Table.objects.filter(event=slot.day.event, number=number, is_active=True).first()
    if not table:
        raise ArenaError(f"Table {number} does not exist. Please check the number on your table.")
    return investor_checkin(slot, table, investor_id, user, method)


def remove_investor_checkin(checkin_id, user):
    """Admin: undo a wrong investor check-in. The record is kept (marked inactive) for history."""
    with transaction.atomic():
        ci = InvestorCheckIn.objects.select_for_update(of=("self",)).select_related(
            "slot__day__event", "investor", "table").get(pk=checkin_id)
        if not ci.is_active:
            return ci
        if MentorshipSession.objects.filter(table=ci.table, status=SS.ACTIVE, investor=ci.investor).exists():
            raise ArenaError(f"{ci.table} has a session in progress. End or cancel it first.")
        ci.is_active = False
        ci.ended_at = timezone.now()
        ci.save(update_fields=["is_active", "ended_at"])
        log(ci.slot.day.event, A.CHECKIN_CORRECTED, f"Check-in removed: {ci.investor.full_name} at {ci.table}",
            user, ci.slot, investor=ci.investor, table=ci.table)
        broadcast(ci.slot_id, "tables", "stats")
    return ci


def token_from_scan(code):
    """Accept the raw token or the full URL printed in the QR code."""
    code = (code or "").strip()
    if "/s/" in code:
        code = code.rstrip("/").rsplit("/s/", 1)[-1]
    return code.strip("/ ")


def startup_from_scan(event, code):
    token = token_from_scan(code)
    if len(token) < 20:
        return None
    return Startup.objects.filter(event=event, qr_token=token).select_related("sector").first()


def regenerate_startup_qr(startup_id, user):
    from directory.models import new_qr_token

    with transaction.atomic():
        st = Startup.objects.select_for_update(of=("self",)).get(pk=startup_id)
        st.qr_token = new_qr_token()
        st.qr_emailed_at = None
        st.save(update_fields=["qr_token", "qr_emailed_at"])
        log(st.event, A.RECORD_EDITED, f"{st.name}: new QR code issued (old one no longer works)", user, startup=st)
    return st


DEMO_EMAIL_SUFFIX = "@example.com"  # every demo startup and investor uses an example.com address


def demo_counts(event):
    return (Startup.objects.filter(event=event, email__iendswith=DEMO_EMAIL_SUFFIX).count(),
            Investor.objects.filter(event=event, email__iendswith=DEMO_EMAIL_SUFFIX).count())


@transaction.atomic
def clear_demo_data(event, actor=None):
    """Delete the demo startups and investors (example.com emails) with their sessions and check-ins,
    then any sector outside the standard list that nothing uses any more. Real records are never touched."""
    from directory.models import InvestorSectorPreference
    from events.models import Sector

    from .management.commands.seed_demo import SECTORS

    startups = Startup.objects.filter(event=event, email__iendswith=DEMO_EMAIL_SUFFIX)
    investors = Investor.objects.filter(event=event, email__iendswith=DEMO_EMAIL_SUFFIX)
    MentorshipSession.objects.filter(Q(startup__in=startups) | Q(investor__in=investors)).delete()
    n_startups, n_investors = startups.count(), investors.count()
    startups.delete()
    investors.delete()
    standard = {code for _, code, _ in SECTORS}
    removed_sectors = []
    for s in Sector.objects.exclude(code__in=standard):
        if not s.startups.exists() and not InvestorSectorPreference.objects.filter(sector=s).exists():
            removed_sectors.append(s.name)
            s.delete()
    log(event, ActivityLog.Action.RECORD_EDITED,
        f"Demo data cleared: {n_startups} startups, {n_investors} investors", actor)
    return n_startups, n_investors, removed_sectors
