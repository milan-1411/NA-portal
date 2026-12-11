"""Tests for opening attendance, the Day 1.1 / 1.2 split, the slot lookup, the initial table
allocation, and the ROUND-before-PREFERENCE order."""
import itertools
import random

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from directory import importers
from directory.models import Investor, InvestorSectorPreference, Startup
from events.models import Sector, Table

from . import allocation as alloc
from . import matching
from . import services as svc
from .models import (
    MentorshipSession,
    OpeningAttendance,
    SlotAllocation,
    StartupCheckIn,
    TableAllocation,
    TableAllocationItem,
)
from .tests import ArenaFixture


class MatchingMathTests(SimpleTestCase):
    def brute(self, scores):
        """Most tables filled first, then the highest total."""
        n, m = len(scores), len(scores[0])
        best = (0, 0)
        perms = itertools.permutations(range(m), min(n, m)) if n <= m else itertools.permutations(range(n), m)
        for perm in perms:
            pairs = zip(range(n), perm) if n <= m else zip(perm, range(m))
            vals = [scores[r][c] for r, c in pairs if scores[r][c] is not None]
            best = max(best, (len(vals), sum(vals)))
        return best

    def test_hungarian_matches_brute_force(self):
        rnd = random.Random(7)
        for _ in range(150):
            n, m = rnd.randint(1, 4), rnd.randint(1, 5)
            scores = [[None if rnd.random() < 0.2 else rnd.randint(1, 50) for _ in range(m)] for _ in range(n)]
            got = matching.best_assignment(scores)
            self.assertEqual(len(set(got.values())), len(got))  # a column at most once
            total = sum(scores[r][c] for r, c in got.items())
            self.assertTrue(all(scores[r][c] is not None for r, c in got.items()))
            self.assertEqual((len(got), total), self.brute(scores), scores)

    def test_priority_round_before_preference(self):
        order = sorted([(1, 1), (0, 3), (1, 2), (0, 1), (0, 2), (1, 3), (0, None)],
                       key=lambda x: matching.priority_key(*x))
        self.assertEqual(order, [(0, 1), (0, 2), (0, 3), (0, None), (1, 1), (1, 2), (1, 3)])
        # Round 0 pref 3 (or Other) beats Round 1 pref 1 in the table-allocation score too
        self.assertGreater(matching.pair_score(0, 4, 50, 50), matching.pair_score(1, 1, 0, 50))
        self.assertGreater(matching.pair_score(1, 4, 50, 50), matching.pair_score(0, None, 0, 50))

    def test_split_day_follows_investor_demand(self):
        A, B = "A", "B"
        investors = [matching.InvestorSupply(key=i, name=f"I{i}", ranks={A: 1, B: 3}) for i in range(2)]
        cands = [(f"b{i}", B) for i in range(5)] + [(f"a{i}", A) for i in range(5)]
        out = matching.split_day(cands, investors, target=4, meetings_per_investor=10, meetings_per_startup=2)
        self.assertEqual([k for k, _, _ in out.morning], ["a0", "a1", "a2", "a3"])

    def test_split_day_capacity_runs_out(self):
        investors = [matching.InvestorSupply(key=1, name="I", ranks={"A": 1})]
        out = matching.split_day([(i, "A") for i in range(10)] + [("z", "Z")], investors, 100, 4, 2)
        self.assertEqual(out.capacity, 2)
        self.assertEqual(len(out.morning), 2)


class RoundOrderFindingTests(ArenaFixture, TestCase):
    """Startup Finding: Round 0 pref 1, 2, 3 before Round 1 pref 1, 2, 3."""

    def setUp(self):
        self.build()

    def test_waiting_list_sorted_round_first(self):
        self.seat(0, 0)  # investor prefs: fin(1), ai(2), mkt(3)
        made = {}
        # queue order: R1-fin, R1-ai, R0-mkt, R0-ai, R0-fin, R1-mkt
        for n, (rounds, sector) in enumerate([(1, self.fin), (1, self.ai), (0, self.mkt), (0, self.ai),
                                              (0, self.fin), (1, self.mkt)]):
            s = self.startup(n, sector)
            Startup.objects.filter(pk=s.pk).update(rounds_completed=rounds)
            self.checkin(s)
            made[n] = s
        _, found = svc.startup_finding(self.slot1, self.tables[0])
        got = [e.startup.name for e in found["waiting"]]
        self.assertEqual(got, ["S4", "S3", "S2", "S0", "S1", "S5"])

    def test_others_round_zero_first(self):
        self.seat(0, 0)
        a = self.startup(1, self.health)
        b = self.startup(2, self.health)
        Startup.objects.filter(pk=a.pk).update(rounds_completed=1)
        self.checkin(a)
        self.checkin(b)
        _, found = svc.startup_finding(self.slot1, self.tables[0])
        self.assertEqual([e.startup.name for e in found["others"]], ["S2", "S1"])


class AttendanceTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()
        self.s = self.startup(1)
        self.c = Client()
        self.c.force_login(self.desk)

    def test_attendance_is_separate_from_checkin(self):
        r = self.c.post(reverse("desk_mark_attendance", args=[self.s.pk]), HTTP_HX_REQUEST="true")
        self.assertContains(r, "Attendance recorded")
        self.assertEqual(OpeningAttendance.objects.filter(startup=self.s, day=1).count(), 1)
        self.assertFalse(StartupCheckIn.objects.filter(startup=self.s).exists())
        # twice: no duplicate
        r = self.c.post(reverse("desk_mark_attendance", args=[self.s.pk]), HTTP_HX_REQUEST="true")
        self.assertContains(r, "Already marked present")
        self.assertEqual(OpeningAttendance.objects.count(), 1)
        # check-in still works and does not add attendance
        s2 = self.startup(2)
        self.checkin(s2)
        self.assertFalse(OpeningAttendance.objects.filter(startup=s2).exists())

    def test_scan_shows_both_options(self):
        r = self.c.get(reverse("desk_scan_lookup") + f"?startup={self.s.pk}")
        self.assertContains(r, "Mark attendance")
        self.assertContains(r, "Confirm check-in")

    def test_attendance_follows_current_day_and_list(self):
        alloc.set_current_day(self.event, 2, self.admin)
        alloc.mark_attendance(self.event, self.s.pk, self.desk)
        self.assertTrue(OpeningAttendance.objects.filter(startup=self.s, day=2).exists())
        r = self.c.get(reverse("attendance") + "?day=2")
        self.assertContains(r, self.s.name)
        r = self.c.get(reverse("attendance") + "?day=2&download=csv")
        self.assertIn(self.s.name, r.content.decode())

    def test_only_admin_removes_attendance(self):
        rec, _ = alloc.mark_attendance(self.event, self.s.pk, self.desk)
        self.c.post(reverse("attendance"), {"op": "remove", "id": rec.pk})
        self.assertTrue(OpeningAttendance.objects.filter(pk=rec.pk).exists())
        a = Client()
        a.force_login(self.admin)
        a.post(reverse("attendance"), {"op": "remove", "id": rec.pk})
        self.assertFalse(OpeningAttendance.objects.filter(pk=rec.pk).exists())


class DaySplitTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()
        self.event.morning_slot_size = 5
        self.event.save()

    def day1(self, n, sector, attended=True, start=0):
        out = []
        for i in range(start, start + n):
            s = Startup.objects.create(event=self.event, registration_id=f"D{i}", name=f"Day1 {i}", sector=sector,
                                       assigned_day=1)
            if attended:
                alloc.mark_attendance(self.event, s.pk, self.desk)
            out.append(s)
        return out

    def test_requires_investors_and_startups(self):
        with self.assertRaisesMessage(svc.ArenaError, "No startups are marked Day 1"):
            alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.day1(3, self.fin)
        with self.assertRaisesMessage(svc.ArenaError, "No investors are checked in"):
            alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        with self.assertRaises(svc.ArenaError):
            alloc.generate_slot_allocation(self.event, self.slot1, self.org, day=2)

    def test_best_n_morning_rest_evening(self):
        self.seat(0, 0)
        self.seat(1, 1)  # both: fin 1, ai 2, mkt 3
        mkt = self.day1(4, self.mkt, start=0)
        fin = self.day1(4, self.fin, start=10)
        absent = self.day1(3, self.fin, attended=False, start=20)
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        morning = set(run.entries.filter(slot="morning").values_list("startup_id", flat=True))
        evening = set(run.entries.filter(slot="evening").values_list("startup_id", flat=True))
        self.assertEqual(len(morning), 5)
        self.assertTrue({s.id for s in fin} <= morning)  # preference 1 sector first
        self.assertEqual(len(evening), 11 - 5)
        self.assertTrue({s.id for s in absent} <= evening)
        self.assertFalse(morning & evening)

    def test_fewer_attendees_than_morning_size(self):
        self.seat(0, 0)
        self.day1(3, self.fin)
        self.day1(10, self.fin, attended=False, start=50)
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.assertEqual(run.entries.filter(slot="morning").count(), 3)
        self.assertEqual(run.entries.filter(slot="evening").count(), 10)

    def test_investor_capacity_limits_morning(self):
        self.event.morning_slot_size = 100
        self.event.slot_length_minutes = 60  # 4 meetings of 15 min
        self.event.save()
        self.seat(0, 0)
        self.day1(10, self.fin)
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.assertEqual(run.morning_capacity, 2)
        self.assertEqual(run.entries.filter(slot="morning").count(), 2)

    def test_finalize_once_and_controlled_regenerate(self):
        self.seat(0, 0)
        self.day1(8, self.fin)
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        alloc.finalize_slot_allocation(self.event, run.pk, self.org)
        with self.assertRaisesMessage(svc.ArenaError, "already finalized"):
            alloc.finalize_slot_allocation(self.event, run.pk, self.org)
        run2 = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.assertEqual(SlotAllocation.objects.filter(status="final").count(), 1)  # old final still in force
        with self.assertRaisesMessage(svc.ArenaError, "already has a final allocation"):
            alloc.finalize_slot_allocation(self.event, run2.pk, self.org)
        alloc.finalize_slot_allocation(self.event, run2.pk, self.org, replace_confirmed=True)
        run.refresh_from_db()
        self.assertEqual(run.status, "superseded")
        self.assertEqual(SlotAllocation.objects.filter(status="final").get().pk, run2.pk)
        # regenerating twice keeps one draft only
        alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.assertEqual(SlotAllocation.objects.filter(status="draft").count(), 1)

    def test_lookup_reads_final_only_and_day2(self):
        self.seat(0, 0)
        st = self.day1(1, self.fin)[0]
        late = self.day1(1, self.fin, attended=False, start=40)[0]
        d2 = Startup.objects.create(event=self.event, registration_id="X2", name="Second Day Co", sector=self.fin,
                                    assigned_day=2)
        self.assertFalse(alloc.startup_slot(self.event, st)["final"])
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        self.assertFalse(alloc.startup_slot(self.event, st)["final"])  # draft is not shown
        alloc.finalize_slot_allocation(self.event, run.pk, self.org)
        self.assertEqual(alloc.startup_slot(self.event, st)["label"], "Day 1.1 – Morning")
        self.assertEqual(alloc.startup_slot(self.event, late)["label"], "Day 1.2 – Evening")
        self.assertEqual(alloc.startup_slot(self.event, d2)["label"], "Day 2")
        new = Startup.objects.create(event=self.event, registration_id="N1", name="Added Later", sector=self.fin,
                                     assigned_day=1)
        self.assertEqual(alloc.startup_slot(self.event, new)["label"], "Day 1.2 – Evening")
        c = Client()
        r = c.post(reverse("slot_lookup"), {"name": "  second   day co "})
        self.assertContains(r, "Day 2")
        self.assertNotContains(r, "Day 2.1")
        r = c.post(reverse("slot_lookup"), {"name": st.name.lower()})
        self.assertContains(r, "Day 1.1 – Morning")
        r = c.post(reverse("slot_lookup"), {"name": "nothing like it"})
        self.assertContains(r, "couldn")

    def test_slot_never_blocks_checkin(self):
        self.seat(0, 0)
        self.day1(5, self.fin)
        evening = self.day1(2, self.fin, attended=False, start=30)
        run = alloc.generate_slot_allocation(self.event, self.slot1, self.org)
        alloc.finalize_slot_allocation(self.event, run.pk, self.org)
        for s in evening:  # Day 1.2 startups check in during the morning
            self.assertEqual(alloc.startup_slot(self.event, s)["slot"], "evening")
            self.checkin(s)
        morning = run.entries.filter(slot="morning").first().startup
        self.checkin(morning, slot=self.slot2)  # a Day 1.1 startup in the evening
        c = Client()
        c.force_login(self.desk)
        d2 = Startup.objects.create(event=self.event, registration_id="Y2", name="Day Two", sector=self.fin,
                                    assigned_day=2)
        r = c.post(reverse("desk_checkin_startup", args=[d2.pk]), HTTP_HX_REQUEST="true")
        self.assertContains(r, "Checked in")

    def test_views(self):
        self.seat(0, 0)
        self.day1(6, self.fin)
        c = Client()
        c.force_login(self.org)
        r = c.post(reverse("slot_allocation"), {"op": "generate"}, follow=True)
        self.assertContains(r, "Day 1.1 – Morning")
        run = SlotAllocation.objects.get(status="draft")
        c.post(reverse("slot_allocation"), {"op": "finalize", "allocation_id": run.pk})
        self.assertEqual(SlotAllocation.objects.get(pk=run.pk).status, "final")
        # organizer cannot upload the day list or change settings
        c.post(reverse("slot_allocation"), {"op": "settings", "morning_slot_size": 3, "slot_length_minutes": 60})
        self.event.refresh_from_db()
        self.assertEqual(self.event.morning_slot_size, 5)
        desk = Client()
        desk.force_login(self.desk)
        self.assertEqual(desk.get(reverse("slot_allocation")).status_code, 403)


class DayListImportTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()

    def test_parse_day(self):
        for v, want in [("1", 1), ("Day 2", 2), ("d1", 1), (2, 2), ("2.0", 2), ("", None)]:
            self.assertEqual(alloc.parse_day(v), want)
        for v in ("3", "Day 12", "morning"):
            with self.assertRaises(ValueError):
                alloc.parse_day(v)

    def test_upload_all_or_nothing(self):
        a, b = self.startup(1), self.startup(2)
        bad = SimpleUploadedFile("d.csv", b"Registration ID,Day\nR1,1\nR2,5\n")
        n, errors = alloc.import_day_list(self.event, bad, self.admin)
        self.assertEqual(n, 0)
        self.assertTrue(errors)
        a.refresh_from_db()
        self.assertIsNone(a.assigned_day)
        good = SimpleUploadedFile("d.csv", b"Registration ID,Startup Name,Day\nR1,,Day 1\n,S2,2\n")
        n, errors = alloc.import_day_list(self.event, good, self.admin)
        self.assertEqual((n, errors), (2, []))
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual((a.assigned_day, b.assigned_day), (1, 2))

    def test_startup_import_day_column(self):
        f = SimpleUploadedFile("s.csv", b"Registration ID,Startup Name,Sector,Day\nQ1,Alpha,Fintech,2\n")
        res = importers.import_startups(self.event, f)
        self.assertTrue(res.committed, res.errors)
        self.assertEqual(Startup.objects.get(registration_id="Q1").assigned_day, 2)
        # a file without the column keeps the stored day
        f = SimpleUploadedFile("s.csv", b"Registration ID,Startup Name,Sector\nQ1,Alpha,Fintech\n")
        importers.import_startups(self.event, f)
        self.assertEqual(Startup.objects.get(registration_id="Q1").assigned_day, 2)


class TableAllocationTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()
        self.extra_tables = [Table.objects.create(event=self.event, number=n) for n in range(5, 9)]

    def test_only_free_tables_get_matches(self):
        self.seat(0, 0)
        self.seat(1, 1)
        for i in range(6):
            self.checkin(self.startup(i))
        run = alloc.generate_table_allocation(self.slot1, self.org)
        self.assertEqual(run.tables_available, 2)
        self.assertEqual(run.items.count(), 2)
        # a table with a running meeting is not free
        svc.start_session(self.slot1, self.tables[0], run.items.first().startup_id, self.admin)
        run = alloc.generate_table_allocation(self.slot1, self.org)
        self.assertEqual(run.items.count(), 1)
        self.assertEqual(TableAllocation.objects.filter(status="draft").count(), 1)

    def test_errors_without_tables_or_waiting(self):
        with self.assertRaises(svc.ArenaError):
            alloc.generate_table_allocation(self.slot1, self.org)
        self.seat(0, 0)
        with self.assertRaisesMessage(svc.ArenaError, "Nobody is waiting"):
            alloc.generate_table_allocation(self.slot1, self.org)

    def test_round_zero_and_preferences_win_across_arena(self):
        # Table 1: fin investor only; Table 2: health investor only
        i_fin = self.make_investor("Fin Only", [self.fin])
        i_h = self.make_investor("Health Only", [self.health])
        svc.investor_checkin(self.slot1, self.tables[0], i_fin.id)
        svc.investor_checkin(self.slot1, self.tables[1], i_h.id)
        r1_fin = self.startup(1, self.fin)
        Startup.objects.filter(pk=r1_fin.pk).update(rounds_completed=1)
        self.checkin(r1_fin)  # first in the queue, but already had a round
        r0_h = self.startup(2, self.health)
        self.checkin(r0_h)
        r0_fin = self.startup(3, self.fin)
        self.checkin(r0_fin)
        run = alloc.generate_table_allocation(self.slot1, self.org)
        got = {it.table.number: it.startup.name for it in run.items.select_related("table", "startup")}
        self.assertEqual(got, {1: "S3", 2: "S2"})

    def test_global_optimum_not_greedy(self):
        # Greedy by table would give T1 the only startup T2 can use.
        a = self.make_investor("Wide", [self.fin, self.ai])
        b = self.make_investor("Narrow", [self.fin])
        svc.investor_checkin(self.slot1, self.tables[0], a.id)
        svc.investor_checkin(self.slot1, self.tables[1], b.id)
        f = self.startup(1, self.fin)
        x = self.startup(2, self.ai)
        self.checkin(f)
        self.checkin(x)
        run = alloc.generate_table_allocation(self.slot1, self.org)
        got = {it.table.number: it.startup.name for it in run.items.select_related("table", "startup")}
        self.assertEqual(got, {1: "S2", 2: "S1"})

    def test_never_same_investor_twice(self):
        self.seat(0, 0)
        s = self.startup(1)
        self.checkin(s)
        sess = svc.start_session(self.slot1, self.tables[0], s.id, self.admin)
        svc.end_session(sess.id, self.admin)
        with self.assertRaisesMessage(svc.ArenaError, "already met"):
            alloc.generate_table_allocation(self.slot1, self.org)

    def test_confirm_starts_meetings_and_blocks_doubles(self):
        for i in range(4):
            self.seat(i, i)
        for i in range(6):
            self.checkin(self.startup(i))
        run = alloc.generate_table_allocation(self.slot1, self.org)
        # organizer 1 owns tables 1-2 only
        started, skipped, others = alloc.confirm_table_allocation(run.pk, self.org, self.slot1)
        self.assertEqual((len(started), len(skipped), len(others)), (2, 0, 2))
        run.refresh_from_db()
        self.assertEqual(run.status, "draft")  # still open for organizer 2
        started, skipped, others = alloc.confirm_table_allocation(run.pk, self.org2, self.slot1)
        self.assertEqual((len(started), len(others)), (2, 0))
        run.refresh_from_db()
        self.assertEqual(run.status, "confirmed")
        self.assertEqual(MentorshipSession.objects.filter(status="active").count(), 4)
        self.assertEqual(StartupCheckIn.objects.filter(status="round_1").count(), 4)
        self.assertEqual(len(svc.waitlist(self.slot1)), 2)
        with self.assertRaisesMessage(svc.ArenaError, "already confirmed"):
            alloc.confirm_table_allocation(run.pk, self.admin, self.slot1)

    def test_changed_rows_are_skipped(self):
        self.seat(0, 0)
        self.seat(1, 1)
        for i in range(3):
            self.checkin(self.startup(i))
        run = alloc.generate_table_allocation(self.slot1, self.admin)
        item = run.items.select_related("table").first()
        # someone starts that startup elsewhere first
        svc.start_session(self.slot1, self.tables[1] if item.table == self.tables[0] else self.tables[0],
                          item.startup_id, self.admin)
        started, skipped, _ = alloc.confirm_table_allocation(run.pk, self.admin, self.slot1)
        self.assertEqual(len(skipped), 2)  # its startup is busy, and the other table is now taken
        self.assertEqual(len(started), 0)
        self.assertTrue(all(i.status == TableAllocationItem.Status.SKIPPED for i in skipped))

    def test_views_and_permissions(self):
        self.seat(0, 0)
        self.checkin(self.startup(1))
        c = Client()
        c.force_login(self.org)
        r = c.post(reverse("table_allocation"), {"op": "generate"}, follow=True)
        self.assertContains(r, "Suggested startup")
        self.assertContains(r, "S1")
        run = TableAllocation.objects.get(status="draft")
        c.post(reverse("table_allocation"), {"op": "confirm", "allocation_id": run.pk})
        self.assertTrue(MentorshipSession.objects.filter(status="active", table=self.tables[0]).exists())
        desk = Client()
        desk.force_login(self.desk)
        self.assertEqual(desk.get(reverse("table_allocation")).status_code, 403)


class ExportTests(ArenaFixture, TestCase):
    def setUp(self):
        self.build()

    def test_exports(self):
        import openpyxl
        from io import BytesIO
        s = self.startup(1)
        Startup.objects.filter(pk=s.pk).update(assigned_day=2, name="=SUM(A1)")
        self.startup(2, self.ai)
        alloc.mark_attendance(self.event, s.pk, self.desk)
        self.checkin(s)
        self.seat(0, 0)
        c = Client()
        c.force_login(self.admin)
        r = c.get(reverse("admin_startups") + "?export=xlsx&sector=" + str(self.fin.pk))
        self.assertEqual(r.status_code, 200)
        ws = openpyxl.load_workbook(BytesIO(r.content)).active
        rows = list(ws.values)
        self.assertEqual(len(rows), 2)  # header + the one fintech startup (filter respected)
        h = rows[0]
        row = dict(zip(h, rows[1]))
        self.assertEqual(row["Slot shown to startup"], "Day 2")
        self.assertTrue(row["Day 1 opening attendance"])
        self.assertEqual(row["Arena status"], "WAITING")
        self.assertFalse(str(row["Startup"]).startswith("="))
        r = c.get(reverse("admin_investors") + "?export=csv")
        text = r.content.decode("utf-8-sig")
        self.assertIn("Investor 0", text)
        self.assertIn("Preference 1", text)
        desk = Client()
        desk.force_login(self.desk)
        self.assertEqual(desk.get(reverse("admin_startups") + "?export=xlsx").status_code, 403)
