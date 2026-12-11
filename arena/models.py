"""Slot-specific operations plus the event-wide mentorship history.

Event-wide:  MentorshipSession (history), ActivityLog
Slot-specific: InvestorCheckIn (= the table assignment for that slot),
               OrganizerAssignment, StartupCheckIn (= waiting-list entry),
               TableAttention
"""
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class InvestorCheckIn(models.Model):
    """An investor sitting at a table in a slot. This is also the slot's table assignment."""

    class Method(models.TextChoices):
        QR = "qr", "QR scan"
        ADMIN = "admin", "Admin"

    slot = models.ForeignKey("events.EventSlot", on_delete=models.CASCADE, related_name="investor_checkins")
    investor = models.ForeignKey("directory.Investor", on_delete=models.CASCADE, related_name="checkins")
    table = models.ForeignKey("events.Table", on_delete=models.CASCADE, related_name="investor_checkins")
    method = models.CharField(max_length=10, choices=Method.choices, default=Method.QR)
    checked_in_at = models.DateTimeField(default=timezone.now)
    checked_in_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    is_active = models.BooleanField(default=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # An investor cannot occupy two tables in one slot.
            models.UniqueConstraint(
                fields=["slot", "investor"], condition=Q(is_active=True), name="one_table_per_investor_per_slot"
            ),
            # A table holds one investor at a time in a slot.
            models.UniqueConstraint(
                fields=["slot", "table"], condition=Q(is_active=True), name="one_investor_per_table_per_slot"
            ),
        ]
        indexes = [models.Index(fields=["slot", "is_active"])]


class OrganizerAssignment(models.Model):
    slot = models.ForeignKey("events.EventSlot", on_delete=models.CASCADE, related_name="organizer_assignments")
    organizer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="table_assignments")
    table = models.ForeignKey("events.Table", on_delete=models.CASCADE, related_name="organizer_assignments")
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["slot", "table"], name="one_organizer_per_table_per_slot")]


class StartupCheckIn(models.Model):
    """A startup's check-in for one slot. Doubles as its waiting-list entry for that slot.

    `status` is the startup's current mentorship status in this slot. The number of completed
    rounds is kept separately on Startup.rounds_completed (event-wide), and every meeting is kept
    in MentorshipSession, so previous investors and tables are never lost.
    """

    class Status(models.TextChoices):
        WAITING = "waiting", "WAITING"
        ROUND_1 = "round_1", "ROUND_1"  # in its first session right now
        ROUND_2 = "round_2", "ROUND_2"  # in its second session right now
        ROUND_3 = "round_3", "ROUND_3"  # rare extra session, after an organizer sent it back
        COMPLETED = "completed", "COMPLETED"  # rounds done; the organizer chose Exit
        EXITED = "exited", "EXITED"  # left early or removed by an admin

    WAITLIST_STATUSES = (Status.WAITING,)
    IN_SESSION_STATUSES = (Status.ROUND_1, Status.ROUND_2, Status.ROUND_3)

    slot = models.ForeignKey("events.EventSlot", on_delete=models.CASCADE, related_name="startup_checkins")
    startup = models.ForeignKey("directory.Startup", on_delete=models.CASCADE, related_name="checkins")
    checked_in_at = models.DateTimeField(default=timezone.now)
    checked_in_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.WAITING)
    # The session the startup is in now (its table and investor), if any.
    current_session = models.ForeignKey(
        "arena.MentorshipSession", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # The waiting list is strictly first-come-first-served on this key, whatever the round count.
    # Set to the check-in time, and reset to "now" whenever the startup comes back to the waiting
    # area after a round, so it goes behind everyone already waiting and ahead of anyone who
    # checks in later. Admin reordering swaps keys.
    queue_key = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["slot", "startup"], name="one_checkin_per_startup_per_slot")]
        indexes = [models.Index(fields=["slot", "status", "queue_key"], name="checkin_slot_status_idx")]

    @property
    def in_session(self):
        return self.status in self.IN_SESSION_STATUSES


class MentorshipSession(models.Model):
    """One meeting between a startup and an investor. Event-wide history."""

    class Status(models.TextChoices):
        ACTIVE = "active", "In progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled (not counted)"
        VOIDED = "voided", "Voided by admin"

    slot = models.ForeignKey("events.EventSlot", on_delete=models.PROTECT, related_name="sessions")
    startup = models.ForeignKey("directory.Startup", on_delete=models.PROTECT, related_name="sessions")
    investor = models.ForeignKey("directory.Investor", on_delete=models.PROTECT, related_name="sessions")
    table = models.ForeignKey("events.Table", on_delete=models.PROTECT, related_name="sessions")
    round_number = models.PositiveSmallIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    started_at = models.DateTimeField(default=timezone.now)
    planned_minutes = models.PositiveIntegerField()
    extended_minutes = models.PositiveIntegerField(default=0)
    ended_at = models.DateTimeField(null=True, blank=True)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="sessions_started"
    )
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="sessions_ended"
    )
    ended_by_admin_override = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at"]
        constraints = [
            models.UniqueConstraint(fields=["startup"], condition=Q(status="active"), name="one_active_session_per_startup"),
            models.UniqueConstraint(fields=["table"], condition=Q(status="active"), name="one_active_session_per_table"),
            models.UniqueConstraint(fields=["investor"], condition=Q(status="active"), name="one_active_session_per_investor"),
            # A startup never meets the same investor twice (completed meetings), across all slots and days.
            models.UniqueConstraint(
                fields=["startup", "investor"], condition=Q(status="completed"), name="never_meet_same_investor_twice"
            ),
            models.UniqueConstraint(
                fields=["startup", "round_number"], condition=Q(status="completed"), name="one_completed_session_per_round"
            ),
            models.CheckConstraint(condition=Q(round_number__in=[1, 2, 3]), name="round_is_1_to_3"),
        ]
        indexes = [
            models.Index(fields=["slot", "status"]),
            models.Index(fields=["startup", "status"]),
        ]

    @property
    def planned_end(self):
        return self.started_at + timedelta(minutes=self.planned_minutes + self.extended_minutes)

    @property
    def duration(self):
        end = self.ended_at or timezone.now()
        return end - self.started_at

    @property
    def duration_display(self):
        secs = int(self.duration.total_seconds())
        return f"{secs // 60}:{secs % 60:02d}"

    def overrun_seconds(self, now=None):
        now = now or timezone.now()
        return max(0, int((now - self.planned_end).total_seconds()))


class TableAttention(models.Model):
    """A manual 'Needs attention' flag on a table for a slot."""

    slot = models.ForeignKey("events.EventSlot", on_delete=models.CASCADE, related_name="attention_flags")
    table = models.ForeignKey("events.Table", on_delete=models.CASCADE, related_name="attention_flags")
    reason = models.CharField(max_length=300)
    raised_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    raised_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        indexes = [models.Index(fields=["slot", "table", "resolved_at"])]


class ActivityLog(models.Model):
    class Action(models.TextChoices):
        INVESTOR_CHECKIN = "investor_checkin", "Investor check-in"
        INVESTOR_TABLE = "investor_table", "Investor-table assignment"
        STARTUP_CHECKIN = "startup_checkin", "Startup check-in"
        STARTUP_CALLED = "startup_called", "Startup called / dispatched (old)"
        SESSION_STARTED = "session_started", "Session started"
        SESSION_EXTENDED = "session_extended", "Session extended"
        SESSION_ENDED = "session_ended", "Session ended"
        SESSION_CANCELLED = "session_cancelled", "Session cancelled"
        ROUND_COMPLETED = "round_completed", "Round completed"
        RETURNED_TO_WAITLIST = "returned_waitlist", "Startup returned to waiting area"
        STARTUP_EXITED = "startup_exited", "Startup exited"
        ADMIN_OVERRIDE = "admin_override", "Admin override"
        QUEUE_CHANGED = "queue_changed", "Queue modification"
        RECORD_EDITED = "record_edited", "Record edited"
        ORGANIZER_TABLES = "organizer_tables", "Organizer table assignment"
        TABLE_ATTENTION = "table_attention", "Table attention"
        IMPORT = "import", "Data import"
        SLOT_SWITCHED = "slot_switched", "Slot switched"
        CHECKIN_CORRECTED = "checkin_corrected", "Check-in corrected"
        QR_EMAILED = "qr_emailed", "Startup QR emailed"
        ACCOUNT = "account", "Staff account change"
        ATTENDANCE = "attendance", "Opening ceremony attendance"
        SLOT_ALLOCATION = "slot_allocation", "Day slot allocation"
        TABLE_ALLOCATION = "table_allocation", "Initial table allocation"

    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="activity")
    slot = models.ForeignKey("events.EventSlot", null=True, blank=True, on_delete=models.SET_NULL)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=30, choices=Action.choices)
    message = models.CharField(max_length=500)
    startup = models.ForeignKey("directory.Startup", null=True, blank=True, on_delete=models.SET_NULL)
    investor = models.ForeignKey("directory.Investor", null=True, blank=True, on_delete=models.SET_NULL)
    table = models.ForeignKey("events.Table", null=True, blank=True, on_delete=models.SET_NULL)
    session = models.ForeignKey(MentorshipSession, null=True, blank=True, on_delete=models.SET_NULL)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["event", "action", "created_at"])]


# --------------------------------------------------------------------------- opening ceremony attendance


class OpeningAttendance(models.Model):
    """A startup marked present at the opening ceremony of an event day.

    Kept apart from StartupCheckIn on purpose: attendance never puts a startup on the waiting list,
    and checking in at the arena never marks attendance.
    """

    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="attendance")
    startup = models.ForeignKey("directory.Startup", on_delete=models.CASCADE, related_name="attendance")
    day = models.PositiveSmallIntegerField()
    marked_at = models.DateTimeField(default=timezone.now)
    marked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")

    class Meta:
        ordering = ["marked_at"]
        constraints = [models.UniqueConstraint(fields=["startup", "day"], name="one_attendance_per_startup_per_day")]
        indexes = [models.Index(fields=["event", "day"], name="attendance_event_day_idx")]


# --------------------------------------------------------------------------- Day 1.1 / Day 1.2 allocation


class SlotAllocation(models.Model):
    """One run of the Day N morning/evening split. A draft is reviewed, then finalized once.

    At most one draft and one final exist per day; finalizing a new draft supersedes the old final.
    The startup-facing lookup reads only the final one.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft (not visible to startups)"
        FINAL = "final", "Final"
        SUPERSEDED = "superseded", "Replaced"

    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="slot_allocations")
    day = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    morning_target = models.PositiveIntegerField(help_text="Morning size asked for (event setting).")
    morning_capacity = models.PositiveIntegerField(help_text="Seats the checked-in investors can serve.")
    attendees = models.PositiveIntegerField(default=0)
    investors = models.PositiveIntegerField(default=0)
    meetings_per_investor = models.PositiveIntegerField(default=0)
    summary = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    finalized_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name="+")
    finalized_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["event", "day"], condition=Q(status="final"), name="one_final_allocation_per_day"),
            models.UniqueConstraint(fields=["event", "day"], condition=Q(status="draft"), name="one_draft_allocation_per_day"),
        ]


class SlotAllocationEntry(models.Model):
    class Slot(models.TextChoices):
        MORNING = "morning", "Morning"
        EVENING = "evening", "Evening"

    allocation = models.ForeignKey(SlotAllocation, on_delete=models.CASCADE, related_name="entries")
    startup = models.ForeignKey("directory.Startup", on_delete=models.CASCADE, related_name="slot_entries")
    slot = models.CharField(max_length=10, choices=Slot.choices)
    attended = models.BooleanField(default=False)
    rank = models.PositiveIntegerField(null=True, blank=True, help_text="Pick order for the morning list.")
    score = models.FloatField(default=0)
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["slot", "rank", "startup__name"]
        constraints = [models.UniqueConstraint(fields=["allocation", "startup"], name="one_entry_per_startup_per_allocation")]


# --------------------------------------------------------------------------- initial table allocation


class TableAllocation(models.Model):
    """A proposed set of startup-to-table matches for the current session, reviewed before it starts.

    Confirming a row starts that table's meeting through the normal start-session rules, so every
    existing guard (one active meeting per startup, table and investor; never the same investor twice)
    still applies.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Waiting for confirmation"
        CONFIRMED = "confirmed", "Confirmed"
        DISCARDED = "discarded", "Discarded"

    slot = models.ForeignKey("events.EventSlot", on_delete=models.CASCADE, related_name="table_allocations")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    tables_available = models.PositiveIntegerField(default=0)
    startups_waiting = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["slot"], condition=Q(status="draft"), name="one_draft_table_allocation_per_slot"),
        ]


class TableAllocationItem(models.Model):
    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        STARTED = "started", "Started"
        SKIPPED = "skipped", "Skipped"

    allocation = models.ForeignKey(TableAllocation, on_delete=models.CASCADE, related_name="items")
    table = models.ForeignKey("events.Table", on_delete=models.CASCADE, related_name="+")
    investor = models.ForeignKey("directory.Investor", on_delete=models.CASCADE, related_name="+")
    startup = models.ForeignKey("directory.Startup", on_delete=models.CASCADE, related_name="+")
    pref_rank = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Empty = outside the investor's sectors.")
    rounds_completed = models.PositiveSmallIntegerField(default=0)
    queue_position = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PROPOSED)
    session = models.ForeignKey(MentorshipSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["table__number"]
        constraints = [
            models.UniqueConstraint(fields=["allocation", "table"], name="one_item_per_table_per_allocation"),
            models.UniqueConstraint(fields=["allocation", "startup"], name="one_item_per_startup_per_allocation"),
            models.UniqueConstraint(fields=["allocation", "investor"], name="one_item_per_investor_per_allocation"),
        ]
