"""Create a demo event with sectors, 40 tables, investors, startups and staff logins.

    python manage.py seed_demo            # demo data
    python manage.py seed_demo --sectors-only
"""
import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from directory.models import Investor, InvestorSectorPreference, Startup
from events.models import Event, EventDay, EventSlot, Sector, Table

# Standard sectors, matching the E-Summit startup registration form (codes = the form's values).
SECTORS = [
    ("B2B Software / SaaS", "b2b_software_saas", "saas,b2b saas,enterprise,b2b software,saas / enterprise"),
    ("Deep Tech", "deep_tech", "deeptech,ai,ai / deep tech,artificial intelligence,ai-deeptech"),
    ("Healthcare", "healthcare", "health,healthtech,medtech"),
    ("Marketplace", "marketplace", "e-commerce,ecommerce,d2c"),
    ("Consumer Goods & Services", "consumer_goods_services", "consumer,consumer goods,consumer services,fmcg"),
    ("Energy & Environment", "energy_environment", "energy,environment,cleantech,climate,cleantech / climate"),
    ("Fintech", "fintech", "finance,financial services"),
    ("Web3 / Blockchain", "web3_blockchain", "web3,blockchain,crypto"),
    ("Sector Agnostic", "sector_agnostic", "agnostic,any,all sectors"),
    ("Other", "other", "others"),
]


class Command(BaseCommand):
    help = "Seed demo data (sectors, event, tables, investors, startups, staff)."

    def add_arguments(self, parser):
        parser.add_argument("--sectors-only", action="store_true")
        parser.add_argument("--startups", type=int, default=600)
        parser.add_argument("--investors", type=int, default=160)
        parser.add_argument("--tables", type=int, default=40)
        parser.add_argument("--password", default=None, help="Password for new demo logins (default arena-demo-123).")

    @transaction.atomic
    def handle(self, *args, **o):
        for i, (name, code, aliases) in enumerate(SECTORS):
            Sector.objects.update_or_create(code=code, defaults={"name": name, "aliases": aliases, "order": i})
        if o["sectors_only"]:
            self.stdout.write("Sectors created.")
            return
        event = Event.active()
        if not event:
            event = Event.objects.create(name="Networking Arena (demo)")
            for d in (1, 2):
                day = EventDay.objects.create(event=event, label=f"Day {d}", order=d)
                for i, n in enumerate(("Morning", "Evening"), start=1):
                    EventSlot.objects.create(day=day, name=n, order=i)
            event.current_slot = EventSlot.objects.filter(day__event=event).first()
            event.save()
        for n in range(1, o["tables"] + 1):
            Table.objects.get_or_create(event=event, number=n)
        sectors = list(Sector.objects.all())
        rnd = random.Random(42)
        orgs = ["Blume", "Accel", "Sequoia Surge", "Kalaari", "Angel Network", "Independent", "Venture Catalysts", "Chiratae"]
        titles = ["Partner", "Principal", "Angel Investor", "Founder & Mentor", "Managing Director", "VP Investments"]
        first = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Anaya", "Vikram", "Isha", "Arjun", "Sara", "Neel", "Tara"]
        last = ["Shah", "Iyer", "Kapoor", "Rao", "Mehta", "Das", "Nair", "Gupta", "Bose", "Khan", "Singh", "Menon"]
        if not Investor.objects.filter(event=event).exists():
            for i in range(o["investors"]):
                inv = Investor.objects.create(
                    event=event, full_name=f"{rnd.choice(first)} {rnd.choice(last)} {i + 1}",
                    designation=rnd.choice(titles), organization=rnd.choice(orgs),
                    email=f"investor{i + 1}@example.com", phone=f"+91 98{rnd.randint(10000000, 99999999)}")
                for rank, s in enumerate(rnd.sample(sectors, 3), start=1):
                    InvestorSectorPreference.objects.create(investor=inv, sector=s, rank=rank)
        if not Startup.objects.filter(event=event).exists():
            words = ["Nova", "Pixel", "Quantum", "Leaf", "Orbit", "Spark", "Bloom", "Pulse", "Atlas", "Cobalt", "Echo", "Zen"]
            ends = ["Labs", "AI", "Pay", "Health", "Works", "Grid", "Cart", "Learn", "Farm", "Cloud"]
            base = timezone.now() - timedelta(days=10)
            Startup.objects.bulk_create([
                Startup(event=event, registration_id=f"NA{1000 + i}", name=f"{rnd.choice(words)}{rnd.choice(ends)} {i + 1}",
                        sector=rnd.choice(sectors), contact_name=f"{rnd.choice(first)} {rnd.choice(last)}",
                        email=f"founder{i + 1}@example.com", registered_at=base + timedelta(minutes=7 * i))
                for i in range(o["startups"])
            ])
        User = get_user_model()
        accounts = [("admin", "admin", "Arena", "Admin"), ("desk", "desk", "Registration", "Desk")] + [
            (f"org{i}", "organizer", "Organizer", chr(64 + i)) for i in range(1, 11)]
        for username, role, fn, ln in accounts:
            u, created = User.objects.get_or_create(username=username, defaults={"role": role, "first_name": fn, "last_name": ln})
            if created:
                u.set_password(o.get("password") or "arena-demo-123")
                if role == "admin":
                    u.is_staff = u.is_superuser = True
                u.save()
        self.stdout.write(self.style.SUCCESS(
            "Demo ready. Logins: admin, desk, org1…org10"
            + ("." if o.get("password") else " (password arena-demo-123). Change these before real use.")))
