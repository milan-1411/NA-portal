"""Run on every container start (see start.sh). Safe to run again and again.

- ADMIN_PASSWORD set: makes sure an "admin" login exists. Its password is set only when the
  account is first created, so a password changed later in the portal is kept.
- SEED_DEMO=1: loads the demo event (600 startups, 160 investors, staff logins). Demo staff
  logins get ADMIN_PASSWORD as their password instead of the public demo password.
- Otherwise only the default sectors are created, ready for real data.
"""
import os

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Prepare a fresh deployment: sectors, admin login and optional demo data."

    def handle(self, *args, **options):
        password = os.environ.get("ADMIN_PASSWORD", "").strip()
        seed = os.environ.get("SEED_DEMO", "").strip().lower() in ("1", "true", "yes", "on")
        User = get_user_model()

        if seed:
            call_command("seed_demo", password=password or None)
        else:
            call_command("seed_demo", sectors_only=True)

        from events.models import Event
        event = Event.active()
        if event:
            event.ensure_session()

        if password and not User.objects.filter(username="admin").exists():
            User.objects.create_superuser(username="admin", password=password, role="admin",
                                          first_name="Arena", last_name="Admin")
            self.stdout.write(self.style.SUCCESS("Created the admin login."))
        elif not User.objects.filter(is_superuser=True).exists():
            self.stdout.write(self.style.WARNING("No admin login yet: set ADMIN_PASSWORD and redeploy."))
