from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """A staff login. Investors and startups never get logins."""

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        ORGANIZER = "organizer", "Organizer"
        DESK = "desk", "Registration / Waiting area"

    role = models.CharField(max_length=20, choices=Role.choices, default=Role.ORGANIZER)
    phone = models.CharField(max_length=30, blank=True)
    must_change_password = models.BooleanField(
        default=False, help_text="Ask the user to choose a new password at their next login."
    )

    @property
    def is_arena_admin(self):
        return self.is_superuser or self.role == self.Role.ADMIN

    @property
    def is_organizer(self):
        return self.role == self.Role.ORGANIZER or self.is_arena_admin

    @property
    def is_desk(self):
        return self.role == self.Role.DESK or self.is_arena_admin

    def __str__(self):
        return self.get_full_name() or self.username
