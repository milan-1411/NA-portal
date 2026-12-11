# Change request: QR check-ins, startup statuses, organizer logins

Built on the existing app. Nothing was rebuilt, no data is deleted, and there are no new Python
packages. Tests: 31 automated tests pass on PostgreSQL. A browser run covered every flow below,
including a real camera scan (using a simulated camera).

## Database migrations (run automatically by `start.sh` on deploy)

| Migration | What it does to existing data |
|---|---|
| `accounts/0002_user_must_change_password` | Adds a "must change password" flag to accounts. Existing accounts: off. |
| `events/0002_remove_event_called_timeout_minutes` | Removes the Called-timeout setting (the Call feature is gone). |
| `directory/0002_startup_qr_token` | Adds a personal QR token and a "QR emailed at" time to every startup. **Existing startups get a token.** |
| `arena/0002_checkin_status` | Startup check-in status becomes WAITING / ROUND_1 / ROUND_2 / COMPLETED / EXITED. Existing rows are converted: waiting, called and dispatched become WAITING; in session becomes ROUND_1 or ROUND_2 (from its active session); done becomes COMPLETED or EXITED. Adds the current session link. Removes the three Called columns. |
| `arena/0003_activitylog_actions` | New activity-log action names only. |

Tested on a copy that had live sessions and Called/Dispatched startups: every row converted correctly.

## Phase 1: Investor Directory and investor check-in (one common QR code)
- **New page `/investor/`** behind one common QR code (Admin → Investors → Investor QR code: download PNG or print a poster). The investor types **name + table number** only.
- Name matching ignores capitals and extra spaces. If two investors share a name, they pick their organization. If the name is close but not exact, they get "Is it one of these?". Unknown names get a clear error. Designation, organization and preferences always come from the directory, and no investor record is ever created at check-in.
- The rules stay as before: one table per investor per slot, one investor per table per slot. A clash is flagged for the admin.
- **Slots:** check-ins are stored per slot. Switching the current slot (Setup → Current slot) gives the next slot an empty list. Earlier slots are kept as history (Investor Check-In → "All slots (history)").
- Older per-table QR links still work: they open the same form with the table number filled in.
- Files: `arena/views_desk.py`, `arena/services.py`, `templates/public/investor_checkin.html`, `templates/public/base.html`.

## Phase 2: Startup QR codes
- Every startup has a random 32-character token (about 190 bits), so codes can't be guessed or forged. The QR holds only `https://<site>/d/s/<token>/`, with no name or email. That link needs a desk login, so a startup scanning its own code sees only the login page.
- **Admin → Startups → Startup QR codes:** download all as a zip (one PNG per startup plus `index.csv` for mail merge), send a test email, and email in batches of 25/50/100 until none are left. On a startup's page you can download its PNG, email it, or **Issue new code** (the old code stops working).
- **Email settings come from Railway variables, never the code:** `EMAIL_PROVIDER=resend` + `RESEND_API_KEY`, or `EMAIL_PROVIDER=smtp` + `EMAIL_HOST/PORT/HOST_USER/HOST_PASSWORD`. Railway blocks SMTP on Trial/Hobby, so use Resend there. Without settings, nothing is sent and the page explains what to add.
- Files: `directory/models.py`, `arena/startup_qr.py` (new), `arena/email_backends.py` (new), `config/settings.py`, `templates/admin/startup_qr.html`, `templates/admin/startup_detail.html`.

## Phase 3: Registration Portal scanner
- **Scan & check in** (`/d/`): press **Scan QR**, the camera opens and reads the code. The startup's details appear; press **Confirm check-in**. The check-in record is created and the startup is on the waiting list, with its position shown.
- Scanning the same code again shows **"Already checked in at HH:MM"** with its status, and no duplicate is created. An unknown code shows "QR code not recognised".
- Backups: a USB/handheld scanner (types the code + Enter), and search by name or registration ID.
- Camera reading uses the browser's built-in detector where available, otherwise `static/vendor/jsQR.js` (a free library, served from your own site). The camera needs HTTPS, which Railway provides.
- Desk staff can also scan a startup QR with a phone's normal camera while logged in on that phone.
- The waiting-area page is now read-only (no Called/Dispatched buttons).
- Files: `arena/views_desk.py`, `static/js/scanner.js` (new), `templates/desk/*`.

## Phase 4: Status tracking
- `StartupCheckIn.status` is WAITING, ROUND_1, ROUND_2, COMPLETED, or EXITED (left early or removed by an admin). `current_session` gives the current table and investor. Completed rounds stay separate (`Startup.rounds_completed`), and every meeting stays in the session history.
- Start Round 1 → ROUND_1 (0 completed). End → WAITING (1 completed), at the back of the one-round group. Start Round 2 → ROUND_2. End → COMPLETED (2), off the waiting list. Cancel → back to WAITING, nothing counted. The timer never completes a round.
- Shown in the admin Startup Check-In page, both waitlists, Startup Finding and the scan screen. Changes push live as before.
- Files: `arena/models.py`, `arena/services.py`, `arena/migrations/0002_checkin_status.py`, `templates/partials/*`.

## Phase 5: Admin Portal
- The menu now has **Investors** (Directory, Check-In, common QR, Upload) and **Startups** (Directory, Check-In, QR codes, Upload), and Staff is renamed **Accounts**. The dashboard, table monitoring, timers and override are unchanged.
- **Investor Check-In:** table, name, organization, designation, preferences, day/slot and status, with filters. **Move** an investor to another table, **Remove** a wrong check-in (kept in history), or check one in manually.
- **Startup Check-In:** name, registration ID, sector, check-in time, status, rounds, queue position, current table and investor, and previous investor. Filter by slot, status, sector and rounds. Updates live.
- Files: `arena/views_admin.py`, `arena/urls.py`, `templates/base.html`, `templates/admin/*`.

## Phase 6: Organizer Portal
- The "add table" box and the ✕ remove buttons are gone. Only an admin can assign tables (Accounts page, or a table's page), and the server refuses organizer attempts.
- Startup Finding works only for the organizer's own tables (one-tap buttons per table).
- **Call Startup is fully removed:** buttons, server endpoints, Called/Dispatched statuses and the timeout setting.
- Organizers can no longer open the Registration Portal pages.
- Files: `arena/views_organizer.py`, `templates/organizer/*`.

## Phase 7: Individual logins
- **Accounts → Add organizer / account:** name, username, role, and **Generate a temporary password** (shown once) or type one. **Reset password** and **Activate/Deactivate** on every row; last login and "temporary password" badges.
- Anyone with a temporary password must choose their own at their next login (`/password/`). Everyone can change their password from the link in the top bar.
- Passwords are hashed by Django, and there are no shared or hard-coded passwords.
- Files: `accounts/models.py`, `accounts/views.py` (new), `accounts/middleware.py` (new), `arena/forms.py`, `config/urls.py`, `templates/admin/staff.html`, `templates/password_change.html`.

## How to test after deploying (about 15 minutes)
1. Log in as admin. Open **Startups → Startup QR codes** → Download all. Open one PNG on your phone.
2. Log in as a desk user on a laptop → **Scan QR** → show the phone. Confirm. Scan again and you should see "Already checked in".
3. **Investors → Investor QR code**: scan with your phone, enter an investor's name and table number. **Investors → Investor Check-In** shows it. Try the same table with another name: it's blocked.
4. **Accounts → Add organizer**, note the temporary password, then assign tables. Log in as that organizer in a private window. You're asked for a new password, then you see only your tables, with no add-table box and no Call buttons.
5. Start a session from Startup Finding. **Startups → Startup Check-In** shows ROUND_1 with the table and investor. End it and it shows WAITING with 1 round completed.

## Co-founders (Dec 6)
- Startups store co-founders (`Startup.cofounders`, migration directory/0003). The startup import reads
  `cofounder_N_name / _email / _contact` columns; a file without them keeps the stored list.
- Desk scan result, startup page and startup list show the team size (registered founder + co-founders)
  and names, so the desk can verify who is entering. Admins can edit co-founders on the startup page.
- Import startups page lists the co-founder columns; the blank template includes Cofounder 1–4 Name/Email/Contact.
- Setup page: "Remove demo data" button (type DELETE). Deletes only example.com demo startups/investors with their
  sessions and check-ins, then unused non-standard sectors. Shown only while demo records exist.

## Dec 7: no days/slots, end-of-session clearing, fuller Startup Finding
- Days and slots are gone from every page. Internally the event keeps one running session (one EventSlot,
  created by `Event.ensure_session()` on deploy), so check-ins, timers and history work as before.
- Investor Check-In: "Clear all investor check-ins" at the end of each session (refused while meetings run).
  The common QR works again for the next session; cleared rows stay in History.
- Startup Check-In: optional "Clear waiting startups" (e.g. end of day). Round counts are kept.
- Startup Finding sections: 1) waiting, no round, in investor's sectors; 2) waiting, one round; 3) matching
  startups at other tables in their first round, with live time left; 4) other waiting startups (last resort).
  An investor with no preferences or "Sector Agnostic" matches every sector.
- Startup QR codes page: "Download startup list with QR codes (.xlsx)" (one row per startup with a public QR image
  link and an =IMAGE() column for Google Sheets mail merge). Public QR picture route /qr/<token>.png.

## Dec 11 change request: Day 1 slots, opening attendance, one-click table allocation, round order

Nothing was rebuilt and no data is deleted. No new Python packages. 71 automated tests pass on
PostgreSQL (29 new), plus a run on the real startup and investor files (473 startups, 247 investors,
40 tables): the Day 1 split and the table allocation each take under 0.1 s.

### Database migrations (run automatically by `start.sh` on deploy)
| Migration | What it adds |
|---|---|
| `events/0003_event_allocation_settings` | Event: today's day (1/2), Day 1.1 size (default 100), slot length (default 180 min). |
| `directory/0005_startup_assigned_day` | Startup: assigned day (1 or 2, empty until you upload it). |
| `arena/0005_attendance_and_allocations` | New tables: opening attendance, day slot allocations (+ rows), table allocations (+ rows). |

### 1. Opening ceremony attendance + Day 1.1 / Day 1.2
- **Set each startup's day first:** Allocation → Day 1 slot allocation → *Upload the day list*
  (.csv/.xlsx with Registration ID or Startup Name, and Day = 1 or 2; all rows checked before anything
  changes). A `Day` column in the normal startup upload or the startup page also works.
- **Scan screen** now shows two separate options: **1 · Attendance** (opening ceremony, today's day)
  and **2 · Check-in** (unchanged). Attendance is its own table and never touches the waiting list;
  marking twice changes nothing. List + CSV: Allocation → Opening attendance (desk and organizers can
  view; admin can remove a wrong mark and set "today" to Day 1 or Day 2).
- **Generate Day 1 Slot Allocation** (organizer and admin): uses Day 1 startups marked present and the
  investors checked in at that moment. Each investor's preferences give weight (pref 1 = 3, 2 = 2,
  3 = 1, Other = 0.5, sector-agnostic = 1); a startup's score is its best two investor matches, and an
  investor's weight shrinks as their meetings fill, so the morning follows real demand across sectors.
  The best 100 (setting) go to Day 1.1; every other Day 1 startup, including absentees, goes to Day 1.2.
  Fewer attendees than 100: all attendees with a matching investor go in, capped by investor capacity
  (investors × meetings per slot ÷ 2 rounds).
- It is a **draft** until **Confirm & finalize**. Regenerating replaces the draft only; replacing a
  final allocation needs the "Replace the current final allocation" tick. One final per day, enforced by
  the database. CSV download of both lists.
- **Startup slot lookup** (public, one common QR: Allocation → Startup slot lookup QR): the startup types
  its name and sees name, day and slot: *Day 1.1 – Morning*, *Day 1.2 – Evening*, or just *Day 2*. It
  reads the finalized allocation only. Before finalizing, Day 1 startups are told the slot comes at
  about 10 AM. A Day 1 startup added after finalizing shows Day 1.2.
- **The slot never restricts check-in.** No check is added anywhere in check-in; tests check in Day 1.2
  startups in the morning, Day 1.1 in the evening, and Day 2 startups on Day 1.

### 2. Generate Initial Table Allocation (Organizer → Table Allocation)
- Takes every table with a checked-in investor and no running meeting (25 free tables → 25 matches),
  and every startup on the waiting list, and solves the whole arena at once (optimal assignment), not
  first-startup-to-first-table. Priority: Round 0 before Round 1, then preference 1, 2, 3, Other, then
  queue order. A startup is never given an investor it already met. If a table can only get a startup
  outside its investor's sectors, the row is marked "outside preferences".
- Shows Table | Investor | Suggested startup | Match | Queue #, with a printable list for the waiting area.
- **Confirm & start** starts those meetings through the normal start-session rules (timer starts,
  startup moves to ROUND_1/ROUND_2, off the waiting list). Admins confirm all rows; an organizer confirms
  their own tables, and the rest stay open in the same proposal for the other organizers. A row whose
  startup, table or investor changed since the proposal is skipped with the reason, never double-booked.
  A no-show is cancelled from Arena Status as before (keeps queue place, no round counted).

### 3. Round order fix (Startup Finding and the table allocation)
- Waiting startups are now ordered **Round 0: pref 1, 2, 3, Other → Round 1: pref 1, 2, 3, Other**, queue
  order inside each group. "Other waiting startups" also lists Round 0 first. Round eligibility and the
  never-meet-twice rule are unchanged.

### Files
New: `arena/allocation.py`, `arena/matching.py`, `arena/views_alloc.py`, `arena/tests_allocation.py`,
`templates/allocation/*`, `templates/attendance/list.html`, `templates/public/slot_lookup.html`, 3 migrations.
Changed: `arena/models.py`, `arena/services.py`, `arena/urls.py`, `arena/views_desk.py`,
`arena/views_admin.py`, `arena/forms.py`, `arena/tests.py`, `directory/models.py`, `directory/importers.py`,
`events/models.py`, `templates/base.html`, `templates/desk/_scan_result.html`, `templates/desk/checkin.html`,
`templates/organizer/_finding_results.html`, `templates/organizer/finding.html`, `templates/admin/startups.html`,
`templates/admin/startup_detail.html`, `templates/public/base.html`.

## Dec 11 (later): Export buttons
- **Startup Directory** and **Investor Directory** have **Export Excel** and **CSV** buttons (admin only).
  The download follows the filters on the page (search, sector, status, rounds, day), and is built from
  live data when you press it.
- Startups: registration ID, name, sector, assigned day, slot shown to the startup, Day 1 / Day 2 opening
  attendance times, check-in time, arena status, queue position, current table and investor, rounds,
  meetings so far (round, investor, table), directory status, founder, email, phone, team size,
  co-founders, registration time.
- Investors: name, designation, organization, email, phone, preferences 1-3, slots attending, checked in
  now, table, check-in time, current meeting, meetings completed, startups met, active, notes.
- Files: `arena/exports.py` (new), `arena/views_admin.py`, `templates/admin/startups.html`,
  `templates/admin/investors.html`, `arena/tests_allocation.py`.
