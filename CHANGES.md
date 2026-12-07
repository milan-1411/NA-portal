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
