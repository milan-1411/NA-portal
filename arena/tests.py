import io
import threading
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directory import importers
from directory.models import Investor, InvestorSectorPreference, Startup
from events.models import Event, EventDay, EventSlot, Sector, Table

from . import services as svc
from .models import InvestorCheckIn, MentorshipSession, StartupCheckIn, TableAttention

User = get_user_model()


class ArenaFixture:
    def build(self):
        self.fin = Sector.objects.create(name="Fintech", code="fintech")
        self.ai = Sector.objects.create(name="AI / Deep Tech", code="ai", aliases="ai,deep tech")
        self.mkt = Sector.objects.create(name="Marketplace", code="mkt")
        self.health = Sector.objects.create(name="HealthTech", code="health")
        self.event = Event.objects.create(name="Test Arena")
        d1 = EventDay.objects.create(event=self.event, label="Day 1", order=1)
        self.slot1 = EventSlot.objects.create(day=d1, name="Morning", order=1)
        self.slot2 = EventSlot.objects.create(day=d1, name="Evening", order=2)
        self.event.current_slot = self.slot1
        self.event.save()
        self.tables = [Table.objects.create(event=self.event, number=n) for n in range(1, 5)]
        self.admin = User.objects.create_user("admin", password="x", role="admin")
        self.org = User.objects.create_user("org", password="x", role="organizer")
        self.org2 = User.objects.create_user("org2", password="x", role="organizer")
        self.desk = User.objects.create_user("desk", password="x", role="desk")
        self.inv = [self.make_investor(f"Investor {i}", [self.fin, self.ai, self.mkt]) for i in range(4)]
        for t in self.tables[:2]:
            svc.add_organizer_table(self.slot1, self.org, t, self.admin)
        for t in self.tables[2:]:
            svc.add_organizer_table(self.slot1, self.org2, t, self.admin)

    def make_investor(self, name, sectors):
        inv = Investor.objects.create(event=self.event, full_name=name, organization="Fund")
        for i, s in enumerate(sectors, start=1):
            InvestorSectorPreference.objects.create(investor=inv, sector=s, rank=i)
        return inv

    def startup(self, n, sector=None):
        return Startup.objects.create(event=self.event, registration_id=f"R{n}", name=f"S{n}", sector=sector or self.fin)

    def seat(self, inv_idx, table_idx, slot=None):
        return svc.investor_checkin(slot or self.slot1, self.tables[table_idx], self.inv[inv_idx].id)

    def checkin(self, startup, slot=None):
        return svc.checkin_startup(slot or self.slot1, startup.id, self.desk)


class RulesTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()

    def names(self, slot=None):
        return [e.startup.name for e in svc.waitlist(slot or self.slot1)]

    def test_queue_is_first_come_first_served_by_checkin_time(self):
        """A startup back from Round 1 goes behind everyone already waiting, but ahead of anyone
        who checks in after it came back. The round count never changes the order."""
        a, b, c, d = (self.startup(i) for i in range(4))
        for s in (a, b, c, d):
            self.checkin(s)
        self.seat(0, 0)
        s = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        self.assertEqual(s.round_number, 1)
        svc.end_session(s.id, self.org)  # S0 is back in the waiting area now
        e = self.startup(5)
        self.checkin(e)  # checks in after S0 came back: goes behind S0
        self.assertEqual(self.names(), ["S1", "S2", "S3", "S0", "S5"])
        self.assertEqual([x.position for x in svc.waitlist(self.slot1)], [1, 2, 3, 4, 5])
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 1)

    def test_one_round_startup_waiting_longer_stays_ahead_of_fresh_checkins(self):
        a, b = self.startup(1), self.startup(2)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        svc.end_session(svc.start_session(self.slot1, self.tables[0], a.id, self.org).id, self.org)
        self.checkin(b)  # B checks in fresh after A came back from Round 1
        self.assertEqual(self.names(), ["S1", "S2"])
        # another fresh startup checks in while B is in Round 1; B comes back after it
        svc.start_session(self.slot1, self.tables[1], b.id, self.org)
        c = self.startup(3)
        self.checkin(c)
        svc.end_session(StartupCheckIn.objects.get(startup=b).current_session_id, self.org)
        self.assertEqual(self.names(), ["S1", "S3", "S2"])

    def test_round2_completes_and_exits(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        svc.end_session(svc.start_session(self.slot1, self.tables[0], a.id, self.org).id, self.org)
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        self.assertEqual(s2.round_number, 2)
        svc.end_session(s2.id, self.org)  # default after Round 2: Exit
        a.refresh_from_db()
        self.assertEqual((a.rounds_completed, a.status), (2, Startup.Status.COMPLETED))
        self.assertEqual(self.names(), [])
        self.assertEqual(StartupCheckIn.objects.get(startup=a).status, "completed")

    def test_round2_back_to_waiting_allows_round3_then_exits(self):
        a, b = self.startup(1), self.startup(2)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        self.seat(2, 2)
        svc.add_organizer_table(self.slot1, self.org, self.tables[2], self.admin)
        svc.end_session(svc.start_session(self.slot1, self.tables[0], a.id, self.org).id, self.org)
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        self.checkin(b)  # waiting before A's Round 2 ends
        c = Client()
        c.force_login(self.org)
        r = c.get(reverse("org_arena_partial"))
        self.assertContains(r, "End · Exit")
        self.assertContains(r, "End · Back to waiting")
        r = c.post(reverse("org_end_session", args=[s2.id]), {"after": "waiting"}, follow=True)
        self.assertContains(r, "back in the waiting area")
        a.refresh_from_db()
        self.assertEqual((a.rounds_completed, a.status), (2, Startup.Status.ACTIVE))
        self.assertEqual(self.names(), ["S2", "S1"])  # back of the queue
        s3 = svc.start_session(self.slot1, self.tables[2], a.id, self.org)
        self.assertEqual(s3.round_number, 3)
        self.assertEqual(StartupCheckIn.objects.get(startup=a).status, "round_3")
        svc.end_session(s3.id, self.org, after="waiting")  # after Round 3 it always exits
        a.refresh_from_db()
        self.assertEqual((a.rounds_completed, a.status), (3, Startup.Status.COMPLETED))
        self.assertEqual(self.names(), ["S2"])
        with self.assertRaises(svc.ArenaError):
            svc.end_session(s3.id, self.org)

    def test_never_meets_same_investor_twice_even_in_another_slot(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        svc.end_session(svc.start_session(self.slot1, self.tables[0], a.id, self.org).id, self.org)
        # Next slot: same investor at a different table
        svc.switch_slot(self.event, self.slot2, self.admin)
        svc.add_organizer_table(self.slot2, self.org, self.tables[3], self.admin)
        svc.investor_checkin(self.slot2, self.tables[3], self.inv[0].id)
        self.checkin(a, self.slot2)
        with self.assertRaisesMessage(svc.ArenaError, "cannot meet the same investor twice"):
            svc.start_session(self.slot2, self.tables[3], a.id, self.org)
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 1)  # round count did not reset across slots

    def test_double_end_does_not_double_count(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        s = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        svc.end_session(s.id, self.org)
        with self.assertRaises(svc.ArenaError):
            svc.end_session(s.id, self.admin, admin_override=True)
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 1)

    def test_no_double_assignment(self):
        a, b = self.startup(1), self.startup(2)
        self.checkin(a)
        self.checkin(b)
        self.seat(0, 0)
        self.seat(1, 1)
        svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        with self.assertRaisesMessage(svc.ArenaError, "no longer available"):
            svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        with self.assertRaisesMessage(svc.ArenaError, "occupied"):
            svc.start_session(self.slot1, self.tables[0], b.id, self.org)

    def test_must_be_checked_in_and_on_own_table(self):
        a = self.startup(1)
        self.seat(0, 0)
        with self.assertRaisesMessage(svc.ArenaError, "not checked in"):
            svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        self.checkin(a)
        with self.assertRaisesMessage(svc.ArenaError, "not one of your tables"):
            svc.start_session(self.slot1, self.tables[0], a.id, self.org2)

    def test_investor_cannot_take_two_tables_and_conflict_is_flagged(self):
        self.seat(0, 0)
        with self.assertRaisesMessage(svc.ArenaError, "already checked in at Table 1"):
            self.seat(0, 1)
        with self.assertRaisesMessage(svc.ArenaError, "already has an investor"):
            self.seat(1, 0)
        self.assertEqual(TableAttention.objects.filter(table=self.tables[0]).count(), 1)
        state = svc.table_states(self.slot1, [self.tables[0]])[0]
        self.assertEqual(state.status, "attention")

    def test_duplicate_checkin_and_completed_startup_blocked(self):
        a = self.startup(1)
        self.checkin(a)
        with self.assertRaisesMessage(svc.ArenaError, "already checked in"):
            self.checkin(a)
        b = self.startup(2)
        b.status = Startup.Status.COMPLETED
        b.save()
        with self.assertRaises(svc.ArenaError):
            self.checkin(b)

    def test_off_sector_needs_confirmation(self):
        h = self.startup(1, self.health)
        self.checkin(h)
        self.seat(0, 0)
        with self.assertRaises(svc.NeedsConfirmation):
            svc.start_session(self.slot1, self.tables[0], h.id, self.org)
        s = svc.start_session(self.slot1, self.tables[0], h.id, self.org, confirm_off_sector=True)
        self.assertEqual(s.status, "active")

    def test_cancel_keeps_queue_position_and_counts_nothing(self):
        a, b = self.startup(1), self.startup(2)
        self.checkin(a)
        self.checkin(b)
        self.seat(0, 0)
        s = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        svc.cancel_session(s.id, self.org, "no-show")
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 0)
        self.assertEqual(self.names(), ["S1", "S2"])
        # A cancelled meeting does not block meeting this investor later
        svc.start_session(self.slot1, self.tables[0], a.id, self.org)

    def test_finding_filters_groups_and_orders(self):
        f0, a0, m0, h0, f1, done = (self.startup(1, self.fin), self.startup(2, self.ai), self.startup(3, self.mkt),
                                    self.startup(4, self.health), self.startup(5, self.fin), self.startup(6, self.fin))
        busy = self.startup(7, self.ai)
        self.startup(8, self.fin)  # never checked in
        for s in (f1, f0, a0, m0, h0, busy, done):
            self.checkin(s)
        self.seat(0, 0)
        self.seat(1, 1)
        self.seat(2, 2)
        # f1 meets investor 1 -> one round; done meets investor 0 (the table we search) -> excluded
        svc.end_session(svc.start_session(self.slot1, self.tables[1], f1.id, self.org).id, self.org)
        svc.end_session(svc.start_session(self.slot1, self.tables[0], done.id, self.org).id, self.org)
        svc.start_session(self.slot1, self.tables[2], busy.id, self.org2)
        ci, found = svc.startup_finding(self.slot1, self.tables[0])
        self.assertEqual(ci.investor, self.inv[0])
        self.assertEqual([sec for _, sec, _ in found["prefs"]], [self.fin, self.ai, self.mkt])  # no "Other" sector in this fixture
        names = lambda key: [e.startup.name for e in found[key]]
        # investor's sectors only; preference 1 (fintech) first, then 2 (ai), 3 (mkt);
        # queue order inside one preference: S5 checked in first but came back from Round 1 later
        self.assertEqual(names("waiting"), ["S1", "S5", "S2", "S3"])
        self.assertEqual([e.pref_rank for e in found["waiting"]], [1, 1, 2, 3])
        self.assertEqual(found["waiting"][1].previous_investor, self.inv[1])
        self.assertEqual(names("in_arena"), ["S7"])  # at table 3 in its first round, with a timer
        self.assertEqual(found["in_arena"][0].session.table, self.tables[2])
        self.assertEqual(names("others"), ["S4"])  # outside the sectors: last resort
        # the page shows all four sections and the timer
        c = Client()
        c.force_login(self.org)
        r = c.get(reverse("org_finding_partial"), {"table": self.tables[0].number})
        for text in ("Waiting in this investor", "Pref 1", "at other tables", "Other waiting startups", "arena-timer"):
            self.assertContains(r, text)

    def test_end_of_session_clears_checkins(self):
        a, b = self.startup(1), self.startup(2)
        self.checkin(a)
        self.checkin(b)
        self.seat(0, 0)
        s = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        with self.assertRaises(svc.ArenaError):  # a meeting is still running
            svc.clear_investor_checkins(self.slot1, self.admin)
        svc.end_session(s.id, self.org)
        self.assertEqual(svc.clear_investor_checkins(self.slot1, self.admin), 1)
        self.assertFalse(InvestorCheckIn.objects.filter(is_active=True).exists())
        self.seat(0, 1)  # the same investor checks in again next session
        self.assertEqual(svc.clear_waiting_startups(self.slot1, self.admin), 2)
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 1)  # rounds are kept
        self.checkin(a)  # and they can scan in again

    def test_admin_override_and_round_correction(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        s1 = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        svc.end_session(s1.id, self.admin, admin_override=True)
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.admin)
        svc.end_session(s2.id, self.admin, admin_override=True)
        a.refresh_from_db()
        self.assertEqual(a.status, Startup.Status.COMPLETED)
        svc.set_rounds(a.id, 1, self.admin, "second meeting was a mistake")
        a.refresh_from_db()
        s2.refresh_from_db()
        self.assertEqual((a.rounds_completed, a.status, s2.status), (1, "active", "voided"))
        self.assertEqual(self.names(), ["S1"])  # back on the list
        # Re-mark the voided session as completed: rounds recount to 2
        svc.admin_set_session_status(s2.id, "completed", self.admin, "it did happen")
        a.refresh_from_db()
        self.assertEqual((a.rounds_completed, a.status), (2, "completed"))

    def test_session_status_correction_renumbers_rounds(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        s1 = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        svc.end_session(s1.id, self.org)
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        svc.end_session(s2.id, self.org)
        svc.admin_set_session_status(s1.id, "cancelled", self.admin, "wrong")
        s2.refresh_from_db()
        a.refresh_from_db()
        self.assertEqual((s2.round_number, a.rounds_completed, a.status), (1, 1, "active"))

    def test_queue_move_across_round_counts(self):
        a, b, c = self.startup(1), self.startup(2), self.startup(3)
        for s in (a, b, c):
            self.checkin(s)
        entry_c = StartupCheckIn.objects.get(startup=c)
        svc.move_in_queue(entry_c.id, "top", self.admin)
        self.assertEqual(self.names(), ["S3", "S1", "S2"])
        svc.move_in_queue(entry_c.id, "down", self.admin)
        self.assertEqual(self.names(), ["S1", "S3", "S2"])

    def test_status_tracking_through_both_rounds(self):
        a = self.startup(1)
        e = self.checkin(a)
        self.seat(0, 0)
        self.seat(1, 1)
        st = lambda: (StartupCheckIn.objects.get(pk=e.pk).status, Startup.objects.get(pk=a.pk).rounds_completed)
        self.assertEqual(st(), ("waiting", 0))
        s1 = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        self.assertEqual(st(), ("round_1", 0))  # active round 1 is not a completed round
        self.assertEqual(StartupCheckIn.objects.get(pk=e.pk).current_session, s1)
        svc.end_session(s1.id, self.org)
        self.assertEqual(st(), ("waiting", 1))
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        self.assertEqual(st(), ("round_2", 1))
        svc.cancel_session(s2.id, self.org)
        self.assertEqual(st(), ("waiting", 1))
        s2 = svc.start_session(self.slot1, self.tables[1], a.id, self.org)
        svc.end_session(s2.id, self.org)
        self.assertEqual(st(), ("completed", 2))
        self.assertIsNone(StartupCheckIn.objects.get(pk=e.pk).current_session)

    def test_only_admin_assigns_tables(self):
        with self.assertRaises(svc.ArenaError):
            svc.add_organizer_table(self.slot1, self.org, self.tables[2], self.org)
        with self.assertRaises(svc.ArenaError):
            svc.remove_organizer_table(self.slot1, self.org, self.tables[0], self.org)

    def test_find_investor_by_name(self):
        twin = self.make_investor("Investor 1", [self.fin])
        inv, choices = svc.find_investor_by_name(self.event, "  investor   2 ")
        self.assertEqual((inv, choices), (self.inv[2], []))
        inv, choices = svc.find_investor_by_name(self.event, "Investor 1")
        self.assertIsNone(inv)
        self.assertEqual(set(choices), {self.inv[1], twin})
        inv, choices = svc.find_investor_by_name(self.event, "Nobody Here")
        self.assertEqual((inv, choices), (None, []))

    def test_investor_checkin_by_table_number_and_new_slot(self):
        svc.investor_checkin_at_number(self.slot1, "2", self.inv[0].id)
        with self.assertRaisesMessage(svc.ArenaError, "does not exist"):
            svc.investor_checkin_at_number(self.slot1, "99", self.inv[1].id)
        # Next slot: fresh list, same investor checks in again without a new directory record
        svc.investor_checkin_at_number(self.slot2, "3", self.inv[0].id)
        self.assertEqual(InvestorCheckIn.objects.filter(investor=self.inv[0]).count(), 2)
        self.assertEqual(Investor.objects.filter(full_name="Investor 0").count(), 1)

    def test_startup_qr_token_lookup(self):
        a = self.startup(1)
        self.assertGreaterEqual(len(a.qr_token), 30)
        self.assertEqual(svc.startup_from_scan(self.event, a.qr_token), a)
        self.assertEqual(svc.startup_from_scan(self.event, f"https://x.test/d/s/{a.qr_token}/"), a)
        self.assertIsNone(svc.startup_from_scan(self.event, a.qr_token[:-1] + "x"))
        self.assertIsNone(svc.startup_from_scan(self.event, "NA1001"))
        old = a.qr_token
        svc.regenerate_startup_qr(a.id, self.admin)
        self.assertIsNone(svc.startup_from_scan(self.event, old))

    def test_timer_overrun_flags_attention_but_never_ends(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        s = svc.start_session(self.slot1, self.tables[0], a.id, self.org)
        MentorshipSession.objects.filter(pk=s.pk).update(started_at=timezone.now() - timedelta(minutes=40))
        st = svc.table_states(self.slot1, [self.tables[0]])[0]
        self.assertEqual(st.status, "attention")
        s.refresh_from_db()
        self.assertEqual(s.status, "active")
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 0)


class ConcurrencyTests(ArenaFixture, TransactionTestCase):
    def setUp(self):
        self.build()

    def test_two_organizers_assign_same_startup_at_once(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        self.seat(2, 2)
        results = []
        barrier = threading.Barrier(2)

        def attempt(table, user):
            try:
                barrier.wait()
                svc.start_session(self.slot1, table, a.id, user)
                results.append("ok")
            except svc.ArenaError:
                results.append("blocked")
            finally:
                connection.close()

        ts = [threading.Thread(target=attempt, args=(self.tables[0], self.org)),
              threading.Thread(target=attempt, args=(self.tables[2], self.org2))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(sorted(results), ["blocked", "ok"])
        self.assertEqual(MentorshipSession.objects.filter(startup=a, status="active").count(), 1)


class ImportTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()

    def test_startup_import_validates_and_updates(self):
        csv = b"Registration ID,Startup Name,Sector,Website\nNA1,Alpha,fintech,a.com\nNA2,Beta,Unknown,b.com\n"
        res = importers.import_startups(self.event, SimpleUploadedFile("s.csv", csv))
        self.assertFalse(res.committed)
        self.assertEqual(len(res.errors), 1)
        res = importers.import_startups(self.event, SimpleUploadedFile("s.csv", csv), skip_invalid=True)
        self.assertEqual((res.created, res.skipped), (1, 1))
        self.assertEqual(Startup.objects.get(registration_id="NA1").extra, {"website": "a.com"})
        csv2 = b"Registration ID,Startup Name,Sector\nna1,Alpha Renamed,deep tech\n"
        res = importers.import_startups(self.event, SimpleUploadedFile("s.csv", csv2))
        self.assertEqual(res.updated, 1)
        self.assertEqual(Startup.objects.get(registration_id="NA1").sector, self.ai)

    def test_investor_import_duplicates_merge_and_blanks_keep_data(self):
        csv = (b"Full Name,Organization,Email,Preference 1,Preference 2,Preference 3\n"
               b"Asha,Fund,asha@x.com,Fintech,AI,Marketplace\nAsha K,Fund,ASHA@x.com,,,\n")
        res = importers.import_investors(self.event, SimpleUploadedFile("i.csv", csv))
        self.assertEqual((res.created, res.merged), (1, 1))
        inv = Investor.objects.get(email="asha@x.com")
        self.assertEqual(inv.full_name, "Asha K")
        self.assertEqual(len(inv.ordered_preferences()), 3)
        # a later file without preferences or organization does not erase them
        form = (b"Timestamp,Email Address,Full Name,Contact Number,Which slot will you be attending?\n"
                b"11/23/2026 18:06:22,asha@x.com,Asha K,0982,\"12th December: Morning (10:00 AM to 1:00 PM)\"\n"
                b"11/23/2026 18:07:00,new@x.com,New Person,123,\n")
        res = importers.import_investors(self.event, SimpleUploadedFile("form.csv", form))
        self.assertEqual((res.created, res.updated), (1, 1))
        inv.refresh_from_db()
        self.assertEqual((inv.organization, len(inv.ordered_preferences()), inv.phone), ("Fund", 3, "0982"))
        self.assertEqual(inv.slots_short, "12 Dec AM")
        self.assertTrue(any("New Person" in w for _, w in res.warnings))

    def test_startup_import_cofounders(self):
        Sector.objects.create(name="Deep Tech", code="deep_tech")
        csv = (b"id,startup_name,sector,user_name,cofounders,cofounder_1_name,cofounder_1_email,cofounder_1_contact,"
               b"cofounder_2_name,cofounder_2_email,cofounder_2_contact\n"
               b"1,Alpha,deep_tech,Yogesh,\"10905,10906\",Ishita,ISH@x.com,9814373913.0,,,\n"
               b"2,Beta,deep_tech,Ravi,,,,,,,\n")
        res = importers.import_startups(self.event, SimpleUploadedFile("s.csv", csv))
        self.assertTrue(res.committed, res.errors)
        a = Startup.objects.get(registration_id="1")
        self.assertEqual(a.cofounders, [{"name": "Ishita", "email": "ish@x.com", "phone": "9814373913"}])
        self.assertEqual((a.team_size, a.extra), (2, {}))
        self.assertEqual(Startup.objects.get(registration_id="2").team_size, 1)
        # a later file without co-founder columns keeps them
        importers.import_startups(self.event, SimpleUploadedFile("s2.csv", b"id,startup_name,sector\n1,Alpha,deep_tech\n"))
        a.refresh_from_db()
        self.assertEqual(a.cofounder_count, 1)

    def test_investor_import_shortens_long_designation(self):
        csv = b"Full Name,Email,Designation\nLong,l@x.com," + b"Advisor " * 40 + b"\n"
        res = importers.import_investors(self.event, SimpleUploadedFile("i.csv", csv))
        self.assertTrue(res.committed, res.errors)
        self.assertEqual(len(Investor.objects.get(email="l@x.com").designation), 200)
        self.assertTrue(any("shortened" in w for _, w in res.warnings))

    def test_esummit_startup_export(self):
        Sector.objects.create(name="Deep Tech", code="deep_tech")
        csv = (b"id,date_created,user,startup_name,sector,email,contact_number,registration_mail_status,user_name,website\n"
               b"481,2026-12-06 21:37:29,6455,Latentbee,deep_tech,a@x.com,9820,TO_SEND,Yogesh,https://l.com\n"
               b"482,2026-12-06 21:38:00,6456,Latentbee ,fintech,b@x.com,9821,TO_SEND,Ravi,\n")
        res = importers.import_startups(self.event, SimpleUploadedFile("s.csv", csv))
        self.assertTrue(res.committed, res.errors)
        s = Startup.objects.get(registration_id="481")
        self.assertEqual((s.name, s.sector.code, s.contact_name, s.phone), ("Latentbee", "deep_tech", "Yogesh", "9820"))
        self.assertEqual(s.extra, {"website": "https://l.com"})
        self.assertEqual(len(res.warnings), 1)  # same name registered twice


class ViewTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()
        self.c = Client()

    def test_role_access(self):
        self.c.force_login(self.org)
        self.assertEqual(self.c.get(reverse("org_arena")).status_code, 200)
        self.assertEqual(self.c.get(reverse("admin_dashboard")).status_code, 403)
        self.c.force_login(self.desk)
        self.assertEqual(self.c.get(reverse("desk_checkin")).status_code, 200)
        self.assertEqual(self.c.get(reverse("org_arena")).status_code, 403)

    def test_admin_pages_render(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        svc.start_session(self.slot1, self.tables[0], a.id, self.admin)
        self.c.force_login(self.admin)
        for name, args in [("admin_dashboard", []), ("admin_tables_partial", []), ("admin_stats_partial", []),
                           ("admin_table", [self.tables[0].pk]), ("admin_tables_manage", []), ("admin_qr_sheet", []),
                           ("admin_investors", []), ("admin_investor_edit", [self.inv[0].pk]), ("admin_startups", []),
                           ("admin_startup", [a.pk]), ("admin_waitlist", []), ("admin_waitlist_partial", []),
                           ("admin_staff", []), ("admin_setup", []), ("admin_activity", []), ("admin_sessions", []),
                           ("admin_investor_checkins", []), ("admin_investor_qr", []), ("admin_startup_checkins", []),
                           ("admin_startup_qr", []), ("admin_staff_new", []), ("desk_checkin", []), ("desk_queue", []),
                           ("password_change", []),
                           ("admin_import", ["startups"]), ("org_arena_partial", []), ("org_waitlist_partial", []),
                           ("desk_queue_partial", []), ("api_state", [])]:
            r = self.c.get(reverse(name, args=args))
            self.assertEqual(r.status_code, 200, name)
        r = self.c.get(reverse("org_finding_partial") + "?table=1")
        self.assertEqual(r.status_code, 200)

    def test_organizer_flow_over_http(self):
        a = self.startup(1)
        self.checkin(a)
        self.seat(0, 0)
        self.c.force_login(self.org)
        r = self.c.post(reverse("org_start_session"), {"table_id": self.tables[0].pk, "startup": "R1 — S1"})
        self.assertEqual(r.status_code, 302)
        s = MentorshipSession.objects.get(startup=a)
        self.c.post(reverse("org_end_session", args=[s.pk]))
        a.refresh_from_db()
        self.assertEqual(a.rounds_completed, 1)

    def test_common_investor_qr_checkin(self):
        url = reverse("investor_checkin")
        self.assertEqual(self.c.get(url).status_code, 200)
        r = self.c.post(url, {"name": "investor 3", "table_number": "4"})
        self.assertContains(r, "You are checked in")
        self.assertTrue(InvestorCheckIn.objects.filter(table=self.tables[3], investor=self.inv[3], is_active=True).exists())
        r = self.c.post(url, {"name": "Investor 2", "table_number": "4"})
        self.assertContains(r, "already has an investor")
        r = self.c.post(url, {"name": "Investor 3", "table_number": "1"})
        self.assertContains(r, "already checked in at Table 4")
        r = self.c.post(url, {"name": "Someone Else", "table_number": "1"})
        self.assertContains(r, "couldn")

    def test_registration_scan_and_duplicate(self):
        a = self.startup(1)
        self.c.force_login(self.desk)
        r = self.c.get(reverse("desk_scan_lookup"), {"code": f"https://site/d/s/{a.qr_token}/"})
        self.assertContains(r, "Confirm check-in")
        r = self.c.post(reverse("desk_checkin_startup", args=[a.pk]), HTTP_HX_REQUEST="true")
        self.assertContains(r, "Checked in")
        self.assertEqual(StartupCheckIn.objects.get(startup=a).status, "waiting")
        r = self.c.get(reverse("desk_scan_lookup"), {"code": a.qr_token})
        self.assertContains(r, "Already checked in")
        r = self.c.post(reverse("desk_checkin_startup", args=[a.pk]), HTTP_HX_REQUEST="true")
        self.assertContains(r, "already checked in")
        self.assertEqual(StartupCheckIn.objects.filter(startup=a).count(), 1)
        r = self.c.get(reverse("desk_scan_lookup"), {"code": "garbage-code-that-is-long-enough-123"})
        self.assertContains(r, "not recognised")
        self.assertEqual(self.c.get(reverse("desk_scan_token", args=[a.qr_token])).status_code, 200)

    def test_clear_demo_data_keeps_real_records(self):
        from events.models import Sector as Sec
        old = Sec.objects.create(name="EdTech", code="edtech")
        demo = Startup.objects.create(event=self.event, registration_id="NA1", name="Demo", sector=old, email="founder1@example.com")
        real = self.startup(1)
        self.c.force_login(self.admin)
        self.assertContains(self.c.get(reverse("admin_setup")), "Remove demo data")
        self.c.post(reverse("admin_setup"), {"op": "clear_demo", "confirm": "nope"})
        self.assertTrue(Startup.objects.filter(pk=demo.pk).exists())
        self.c.post(reverse("admin_setup"), {"op": "clear_demo", "confirm": "DELETE"})
        self.assertFalse(Startup.objects.filter(pk=demo.pk).exists())
        self.assertTrue(Startup.objects.filter(pk=real.pk).exists())
        self.assertFalse(Sec.objects.filter(code="edtech").exists())

    def test_every_startup_gets_qr_and_list_export(self):
        Sector.objects.get_or_create(name="Deep Tech", code="deep_tech")
        importers.import_startups(self.event, SimpleUploadedFile(
            "s.csv", b"id,startup_name,sector,email\n9001,Qa,deep_tech,a@x.com\n9002,Qb,deep_tech,b@x.com\n"))
        a, b = Startup.objects.get(registration_id="9001"), Startup.objects.get(registration_id="9002")
        self.assertTrue(a.qr_token and b.qr_token and a.qr_token != b.qr_token)
        r = Client().get(reverse("startup_qr_image", args=[a.qr_token]))  # public, for mail merge
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "image/png"))
        self.assertEqual(Client().get(reverse("startup_qr_image", args=["x" * 32])).status_code, 404)
        c = Client()
        c.force_login(self.admin)
        r = c.get(reverse("admin_startup_qr"), {"download": "xlsx"})
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(r.content)).active
        rows = {row[0]: row for row in ws.iter_rows(min_row=2, values_only=True)}
        self.assertIn(a.qr_token, rows["9001"][8])
        self.assertTrue(rows["9001"][9].startswith("=IMAGE("))

    def test_scan_shows_cofounders(self):
        a = self.startup(1)
        a.contact_name = "Founder One"
        a.cofounders = [{"name": "Ishita Arora", "email": "", "phone": "98"}, {"name": "Yashu Kumari", "email": "", "phone": ""}]
        a.save()
        self.c.force_login(self.desk)
        r = self.c.get(reverse("desk_scan_lookup"), {"code": a.qr_token})
        self.assertContains(r, "3 people")
        self.assertContains(r, "Ishita Arora")
        self.assertContains(r, "Yashu Kumari")

    def test_organizer_cannot_reach_desk_or_admin_and_sees_own_tables_only(self):
        self.c.force_login(self.org)
        self.assertEqual(self.c.get(reverse("desk_checkin")).status_code, 403)
        self.assertEqual(self.c.get(reverse("desk_queue")).status_code, 403)
        self.seat(2, 2)
        r = self.c.get(reverse("org_finding_partial") + "?table=3")
        self.assertContains(r, "not one of your tables")

    def test_temporary_password_forces_change(self):
        self.c.force_login(self.admin)
        r = self.c.post(reverse("admin_staff_new"), {"first_name": "Organizer", "last_name": "A", "username": "organizer_a",
                                                    "role": "organizer", "is_active": "on", "generate": "on",
                                                    "must_change_password": "on"}, follow=True)
        self.assertContains(r, "Temporary password for organizer_a")
        u = User.objects.get(username="organizer_a")
        self.assertTrue(u.must_change_password)
        pw = [m.message for m in r.context["messages"]][0].split(": ")[1].split()[0]
        c2 = Client()
        self.assertTrue(c2.login(username="organizer_a", password=pw))
        self.assertRedirects(c2.get(reverse("org_arena")), reverse("password_change"))
        r = c2.post(reverse("password_change"), {"old_password": pw, "new_password1": "Arena-Strong-77x",
                                                 "new_password2": "Arena-Strong-77x"})
        self.assertEqual(r.status_code, 302)
        u.refresh_from_db()
        self.assertFalse(u.must_change_password)
        self.assertEqual(c2.get(reverse("org_arena")).status_code, 200)

    def test_qr_downloads_and_email(self):
        a = self.startup(1)
        a.email = "founder@example.com"
        a.save()
        self.c.force_login(self.admin)
        r = self.c.get(reverse("admin_startup_qr") + "?download=zip")
        self.assertEqual(r["Content-Type"], "application/zip")
        r = self.c.get(reverse("admin_startup_qr_png", args=[a.pk]))
        self.assertEqual(r.content[:4], b"\x89PNG")
        from django.core import mail
        from django.test import override_settings
        from . import startup_qr
        with override_settings(EMAIL_PROVIDER="smtp", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            sent, failures = startup_qr.send_qr_emails([a], self.event)
        self.assertEqual((sent, failures), (1, []))
        self.assertEqual(mail.outbox[0].to, ["founder@example.com"])
        self.assertEqual(mail.outbox[0].attachments[0][0], "QR_R1.png")
        self.assertNotIn("founder@example.com", startup_qr.qr_link(a))


class PreferenceOrderTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()
        self.other = Sector.objects.create(name="Other", code="other")

    def test_finding_sorted_by_preference_with_other_as_implicit_fourth(self):
        # investor 0 prefers fintech, ai, mkt (1, 2, 3); Other is implicit 4; health is unrelated
        o, m, h, a, f = (self.startup(1, self.other), self.startup(2, self.mkt), self.startup(3, self.health),
                         self.startup(4, self.ai), self.startup(5, self.fin))
        for s in (o, m, h, a, f):  # check-in order is the reverse of preference order
            self.checkin(s)
        self.seat(0, 0)
        ci, found = svc.startup_finding(self.slot1, self.tables[0])
        self.assertEqual([(r, sec.name, imp) for r, sec, imp in found["prefs"]],
                         [(1, "Fintech", False), (2, "AI / Deep Tech", False), (3, "Marketplace", False), (4, "Other", True)])
        self.assertEqual([e.startup.name for e in found["waiting"]], ["S5", "S4", "S2", "S1"])
        self.assertEqual([e.pref_rank for e in found["waiting"]], [1, 2, 3, 4])
        self.assertEqual([e.startup.name for e in found["others"]], ["S3"])
        # an "Other" startup starts without the off-sector warning; health still warns
        svc.start_session(self.slot1, self.tables[0], o.id, self.org)
        self.seat(1, 1)
        with self.assertRaises(svc.NeedsConfirmation):
            svc.start_session(self.slot1, self.tables[1], h.id, self.org)
        # the page shows the implicit preference
        c = Client()
        c.force_login(self.org)
        r = c.get(reverse("org_arena_partial"))
        self.assertContains(r, "4. Other (auto)")

    def test_investor_who_chose_other_or_is_agnostic_gets_no_extra(self):
        inv = self.make_investor("Picks Other", [self.fin, self.other])
        self.assertEqual([(r, sec.code, imp) for r, sec, imp in inv.ranked_preferences()],
                         [(1, "fintech", False), (2, "other", False)])
        agn = Sector.objects.create(name="Sector Agnostic", code="sector_agnostic")
        inv2 = self.make_investor("Any", [agn])
        self.assertEqual(len(inv2.ranked_preferences()), 1)
        two = self.make_investor("Two", [self.fin, self.ai])
        self.assertEqual(two.ranked_preferences()[-1][:2], (3, self.other))
        self.assertEqual(self.make_investor("None", []).ranked_preferences(), [])
