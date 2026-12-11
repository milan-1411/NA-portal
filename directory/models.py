"""Event-wide people records: investors/mentors and startups."""
import secrets

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower

# Every investor implicitly accepts the "Other" sector as their next preference after the
# ones they chose (rank 4 for someone with three), so startups in "Other" are always a fallback.
OTHER_SECTOR_CODE = "other"
AGNOSTIC_SECTOR_CODE = "sector_agnostic"

# A startup normally has two rounds. After Round 2 an organizer may send it back to the waiting
# area for a rare third round; after Round 3 it always leaves.
NORMAL_ROUNDS = 2
MAX_ROUNDS = 3


class Investor(models.Model):
    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="investors")
    full_name = models.CharField(max_length=200)
    designation = models.CharField(max_length=200, blank=True)
    organization = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    notes = models.TextField(blank=True)
    extra = models.JSONField(default=dict, blank=True, help_text="Other columns from the import file.")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["full_name"]
        constraints = [
            models.UniqueConstraint(
                "event", Lower("email"), condition=~Q(email=""), name="unique_investor_email"
            ),
        ]
        indexes = [models.Index(Lower("full_name"), name="investor_name_idx")]

    def __str__(self):
        return self.full_name

    @property
    def phone_last4(self):
        digits = "".join(ch for ch in self.phone if ch.isdigit())
        return digits[-4:]

    @property
    def slots_short(self):
        """'12th December: Morning (10:00 AM ...), ...' -> '12 Dec AM, 12 Dec PM'."""
        raw = (self.extra or {}).get("Slots attending", "")
        out = []
        for part in [p.strip() for p in raw.split("),") if p.strip()]:
            day = part.split(":")[0].replace("th", "").replace("December", "Dec").strip()
            when = "AM" if "Morning" in part else "PM" if "Evening" in part else ""
            out.append(f"{day} {when}".strip())
        return ", ".join(out)

    def ordered_preferences(self):
        """The sectors the investor chose, in their order (1, 2, 3). Excludes the implicit "Other"."""
        return [p.sector for p in sorted(self.preferences.all(), key=lambda p: p.rank)]

    def ranked_preferences(self, other_sector=None):
        """[(rank, sector, implicit)] in preference order, including the implicit "Other".

        "Other" is added after the chosen sectors (rank 4 for three choices) unless the investor
        already chose it, is Sector Agnostic, or has no preferences (both of which match every
        sector anyway). Pass other_sector to avoid a query when listing many investors.
        """
        chosen = sorted(self.preferences.all(), key=lambda p: p.rank)
        out = [(p.rank, p.sector, False) for p in chosen]
        if not chosen or any(p.sector.code in (OTHER_SECTOR_CODE, AGNOSTIC_SECTOR_CODE) for p in chosen):
            return out
        if other_sector is None:  # False means "looked up already: there is no Other sector"
            from events.models import Sector

            other_sector = Sector.objects.filter(code=OTHER_SECTOR_CODE).first()
        if other_sector:
            out.append((chosen[-1].rank + 1, other_sector, True))
        return out


class InvestorSectorPreference(models.Model):
    investor = models.ForeignKey(Investor, on_delete=models.CASCADE, related_name="preferences")
    sector = models.ForeignKey("events.Sector", on_delete=models.PROTECT, related_name="+")
    rank = models.PositiveSmallIntegerField()  # 1, 2 or 3

    class Meta:
        ordering = ["rank"]
        constraints = [
            models.UniqueConstraint(fields=["investor", "rank"], name="unique_pref_rank"),
            models.UniqueConstraint(fields=["investor", "sector"], name="unique_pref_sector"),
            models.CheckConstraint(condition=Q(rank__gte=1) & Q(rank__lte=3), name="pref_rank_1_to_3"),
        ]


def new_qr_token():
    """A random, unguessable token for a startup's personal QR code (about 190 bits)."""
    return secrets.token_urlsafe(24)


class Startup(models.Model):
    """Event-wide startup record. Round count and history persist across slots."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        COMPLETED = "completed", "Completed"  # rounds done and exited by the organizer
        EXITED = "exited", "Exited"  # left the arena early
        REMOVED = "removed", "Removed"  # removed by admin (restorable)

    event = models.ForeignKey("events.Event", on_delete=models.CASCADE, related_name="startups")
    registration_id = models.CharField(max_length=60)
    name = models.CharField(max_length=200)
    sector = models.ForeignKey("events.Sector", on_delete=models.PROTECT, related_name="startups")
    contact_name = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    extra = models.JSONField(default=dict, blank=True)
    cofounders = models.JSONField(default=list, blank=True,
                                  help_text='Co-founders as a list of {"name", "email", "phone"}.')
    registered_at = models.DateTimeField(null=True, blank=True, help_text="Registration time from the import.")
    qr_token = models.CharField(max_length=64, unique=True, default=new_qr_token, editable=False,
                                help_text="Secret token inside the startup's personal QR code.")
    qr_emailed_at = models.DateTimeField(null=True, blank=True, help_text="When the QR code was last emailed.")
    assigned_day = models.PositiveSmallIntegerField(
        null=True, blank=True, choices=[(1, "Day 1"), (2, "Day 2")],
        help_text="The event day this startup was given. Day 1 startups are later split into Day 1.1 / Day 1.2.")
    rounds_completed = models.PositiveSmallIntegerField(default=0)  # 0-2, or 3 for a rare extra round
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    exited_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["event", "registration_id"], name="unique_startup_regid"),
            models.CheckConstraint(
                condition=Q(rounds_completed__gte=0) & Q(rounds_completed__lte=MAX_ROUNDS), name="rounds_0_to_3"
            ),
        ]
        indexes = [
            models.Index(Lower("name"), name="startup_name_idx"),
            models.Index(fields=["event", "status", "sector"], name="startup_status_sector_idx"),
        ]

    def __str__(self):
        return f"{self.name} ({self.registration_id})"

    @property
    def cofounder_count(self):
        return len(self.cofounders or [])

    @property
    def team_size(self):
        """People expected at the desk: the registered founder plus co-founders."""
        return (1 if self.contact_name else 0) + self.cofounder_count
