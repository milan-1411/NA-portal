"""Event set-up: the event itself, its days and slots, sectors and tables.

All of these are configured from the Admin Portal. Nothing is hard-coded.
"""
import uuid

from django.db import models
from django.db.models import Q


class Event(models.Model):
    name = models.CharField(max_length=200)
    is_active = models.BooleanField(default=True, help_text="The portal runs the one active event.")
    current_slot = models.ForeignKey(
        "events.EventSlot", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Configurable operating numbers
    session_minutes = models.PositiveIntegerField(default=15)
    extension_minutes = models.PositiveIntegerField(default=5, help_text="Default step when a meeting is extended.")
    tables_per_organizer = models.PositiveIntegerField(default=4)
    max_rounds = models.PositiveSmallIntegerField(default=2, editable=False)
    attention_overrun_minutes = models.PositiveIntegerField(
        default=5, help_text="A table needs attention when a session runs this far past its planned end."
    )
    investor_checkin_requires_phone = models.BooleanField(
        default=False, help_text="Investor check-in also asks for the last 4 digits of the investor's phone."
    )
    # Day 1.1 / Day 1.2 slot allocation and opening ceremony attendance
    current_day = models.PositiveSmallIntegerField(
        default=1, help_text="Which event day it is today (1 or 2). Opening ceremony attendance is recorded for this day.")
    morning_slot_size = models.PositiveIntegerField(
        default=100, help_text="How many Day 1 startups to place in Day 1.1 (morning).")
    slot_length_minutes = models.PositiveIntegerField(
        default=180, help_text="Length of one arena slot. With the meeting length it gives how many meetings "
                               "each investor can take, which caps the morning list when few investors are in.")
    expected_startups = models.PositiveIntegerField(default=600)
    expected_investors = models.PositiveIntegerField(default=160)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["is_active"], condition=Q(is_active=True), name="one_active_event"),
        ]

    def __str__(self):
        return self.name

    @classmethod
    def active(cls):
        return cls.objects.filter(is_active=True).select_related("current_slot__day").first()

    def ensure_session(self):
        """The arena runs as one continuous session: days and slots are not shown anywhere.

        Internally that session is a single EventSlot, which check-ins, tables and history hang
        off. This makes sure the event has one and that it is the current one.
        """
        if self.current_slot_id:
            return self.current_slot
        slot = EventSlot.objects.filter(day__event=self).order_by("day__order", "order").first()
        if not slot:
            day = EventDay.objects.create(event=self, label="Event", order=1)
            slot = EventSlot.objects.create(day=day, name="Arena", order=1)
        self.current_slot = slot
        self.save(update_fields=["current_slot"])
        return slot


class EventDay(models.Model):
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="days")
    label = models.CharField(max_length=50)  # "Day 1"
    date = models.DateField(null=True, blank=True)
    order = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["order"]
        constraints = [models.UniqueConstraint(fields=["event", "order"], name="unique_day_order")]

    def __str__(self):
        return self.label


class EventSlot(models.Model):
    day = models.ForeignKey(EventDay, on_delete=models.CASCADE, related_name="slots")
    name = models.CharField(max_length=50)  # "Morning"
    order = models.PositiveSmallIntegerField(default=1)
    starts_at = models.TimeField(null=True, blank=True)
    ends_at = models.TimeField(null=True, blank=True)
    session_minutes = models.PositiveIntegerField(
        null=True, blank=True, help_text="Leave empty to use the event's default meeting length."
    )

    class Meta:
        ordering = ["day__order", "order"]
        constraints = [models.UniqueConstraint(fields=["day", "order"], name="unique_slot_order")]

    @property
    def event(self):
        return self.day.event

    @property
    def label(self):
        return f"{self.day.label} — {self.name}"

    def effective_session_minutes(self):
        return self.session_minutes or self.day.event.session_minutes

    def __str__(self):
        return self.label


class Sector(models.Model):
    """Standardized sector categories. Imports match on name, code or an alias."""

    name = models.CharField(max_length=100, unique=True)
    code = models.SlugField(max_length=40, unique=True)
    aliases = models.CharField(max_length=500, blank=True, help_text="Comma-separated alternative spellings for imports.")
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    @staticmethod
    def normalize(value):
        """'deep_tech', 'Deep-Tech' and ' deep  tech ' all become 'deep tech'."""
        value = (value or "").strip().lower().replace("_", " ").replace("-", " ")
        return " ".join(value.split())

    @classmethod
    def lookup(cls, value, cache=None):
        value = cls.normalize(value)
        if not value:
            return None
        sectors = cache if cache is not None else list(cls.objects.all())
        # Exact code first, then name, then aliases, so an alias never beats a real code or name.
        for s in sectors:
            if value == cls.normalize(s.code):
                return s
        for s in sectors:
            if value == cls.normalize(s.name):
                return s
        for s in sectors:
            if value in {cls.normalize(a) for a in s.aliases.split(",") if a.strip()}:
                return s
        return None


class Table(models.Model):
    """A physical table. Tables are event-wide; who sits there is per slot."""

    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="tables")
    number = models.PositiveIntegerField()
    label = models.CharField(max_length=50, blank=True)
    qr_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["number"]
        constraints = [models.UniqueConstraint(fields=["event", "number"], name="unique_table_number")]

    def __str__(self):
        return f"Table {self.number}"
