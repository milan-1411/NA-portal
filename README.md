# Networking Arena Management Portal

A Django portal for running a Networking Arena: about 600 startups, 150–160 investors and mentors,
around 40 tables per slot, and four slots over two days. It has three interfaces that share one
PostgreSQL database and update live:

| Portal | Who | Main screens |
|---|---|---|
| Admin (`/a/`) | Admins | Dashboard with live table grid, table detail with emergency override, waitlist reordering, startups, investors, sessions history and CSV export, staff and organizer tables, activity log, event setup, QR code sheet |
| Organizer (`/o/`) | Organizers | Arena Status, Waitlist, Startup Finding |
| Registration (`/d/`) | Desk team | Camera QR scanner for startup check-in, manual search backup, read-only waiting list |
| Investor check-in (`/investor/`) | Investors, no login | One common QR code: name + table number |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design, database schema and business rules,
and the **Assumptions** section below for decisions made where the brief left a choice open.

## Run it locally

Requirements: Python 3.12+, PostgreSQL 14+, Redis (optional locally).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
createdb arena                       # or set POSTGRES_DB / POSTGRES_USER / POSTGRES_PASSWORD / POSTGRES_HOST
python manage.py migrate
python manage.py seed_demo           # demo event, 8 sectors, 40 tables, 160 investors, 600 startups, staff logins
export REDIS_URL=redis://localhost:6379/0   # leave unset to use the in-memory channel layer (single process only)
daphne -b 127.0.0.1 -p 8000 config.asgi:application
```

Open http://127.0.0.1:8000 and log in. Demo logins all use the password `arena-demo-123`:
`admin`, `desk`, `org1` … `org10`. **Delete or change these before real use.**

For real data: run `python manage.py seed_demo --sectors-only` (or add sectors in Setup), create the
event in **Setup**, add tables, then import investors and startups from **Investors → Import** and
**Startups → Import** (CSV or .xlsx; a blank template can be downloaded from each import page).

**Hosting on Railway:** see [RAILWAY.md](RAILWAY.md).

Run the tests (they need PostgreSQL, because they exercise row locks and partial unique constraints):

```bash
python manage.py test arena
```

## Accounts: first admin and organizers

1. **First admin:** on Railway, set the variable `ADMIN_PASSWORD` before the first deploy. The app
   creates the login `admin` with that password on start-up. (Locally: `python manage.py createsuperuser`.)
   Log in, then use **Change password** in the top bar if you like.
2. **Organizers and desk staff:** **Accounts → Add organizer / account**. Enter the name, a username
   (for example `organizer_a`), the role, and leave **Generate a temporary password** ticked. Save; the
   temporary password is shown once. Give it to the person.
3. They log in and must choose their own password straight away.
4. Assign an organizer's tables on the Accounts page (type `7, 8, 10` and Save) for each slot.
5. Forgotten password: **Reset password** on their row gives a new temporary one. **Deactivate** blocks
   a login without deleting it.

## Email (startup QR codes)

Set these in Railway → app service → Variables (never in the code):

```
EMAIL_PROVIDER=resend            # Railway Trial/Hobby block SMTP; Resend works over HTTPS
RESEND_API_KEY=re_xxx            # from resend.com, after verifying your sending domain
DEFAULT_FROM_EMAIL=Networking Arena <arena@yourdomain.com>
```

On Railway Pro (or another host) you can use `EMAIL_PROVIDER=smtp` with `EMAIL_HOST`, `EMAIL_PORT`,
`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS=1`. Without these variables nothing is sent;
use **Startup QR codes → Download all** instead. `SITE_URL` (optional) sets the address printed in QR
codes; it defaults to the Railway domain.

See [CHANGES.md](CHANGES.md) for the latest change request.

## A typical event flow

1. **Before the event:** admin imports investors and startups, adds tables 1–40, prints the common
   investor QR poster (Investors → Investor QR code), emails or downloads the startup QR codes
   (Startups → Startup QR codes), creates organizer and desk accounts, assigns organizer tables, and
   sets the current slot.
2. **Investors arrive:** each scans the common QR code and enters their name and table number. The
   table now shows the investor and their three sector preferences everywhere.
3. **Organizers log in** with their own account and see only the tables the admin assigned to them.
4. **Startups arrive:** the desk presses *Scan QR*, reads the startup's QR code and confirms. The
   startup joins the waiting list as WAITING.
5. **Organizer picks a startup:** Startup Finding shows eligible startups for the table's investor,
   sorted by preference 1, 2, 3, then "Other" (every investor's automatic preference 4), and by queue
   position inside each preference. The organizer walks to the waiting
   area and asks for the startup.
6. **Startup sits down:** organizer presses *Arrived · start* (or types it in Arena Status). The timer
   starts from the server's timestamp.
7. **Meeting ends:** organizer presses *End session*. Round 1 → back of the waiting queue (behind
   everyone already waiting). Round 2 → the organizer picks *End · Exit* (Completed, off every list)
   or *End · Back to waiting* (back of the queue for a rare Round 3). Round 3 → always exits.
8. **Something goes wrong:** the admin opens the table and uses *End session & count round*,
   *Remove startup (not counted)*, *Replace investor*, or corrects rounds and session statuses on the
   startup page. Every change is logged.

## Deploying

The included `docker-compose.yml` runs the whole stack on one Linux server:
Caddy (automatic HTTPS) → Daphne (Django ASGI, HTTP + WebSockets) → PostgreSQL 16 + Redis 7, plus a
backup container that dumps the database every 15 minutes into `./backups`.

```bash
cp .env.example .env          # set DJANGO_SECRET_KEY, POSTGRES_PASSWORD, hosts, TIME_ZONE
# edit deploy/Caddyfile with your domain, and point the domain's DNS at the server
docker compose up -d --build
docker compose exec web python manage.py createsuperuser
```

**Sizing and cost (approximate, check current prices):** at this scale (tens of staff screens, about
600 startups) one server with 2 vCPU and 4 GB RAM is plenty. That is roughly €6–10 a month on Hetzner
Cloud or about $24 a month on DigitalOcean, plus a domain (about $10–15 a year). Managed PostgreSQL
(about $15 a month extra on DigitalOcean) is optional; the compose file runs PostgreSQL on the same
server with frequent dumps. Copy the `backups` folder off the server (for example to object storage)
during the event. For error monitoring, Sentry's free tier is enough; add `sentry-sdk` and a DSN.

Operationally you need someone who can SSH into the server on event days, and venue Wi-Fi with a
phone hotspot as a backup. The portal needs a connection; if WebSockets drop, every live panel still
refreshes every 30 seconds.

## Assumptions

You answered "Yes" to the bracketed defaults in the clarifying questions. Where a question had no
default, the simplest option was used. All of these can be changed.

**Queue and slots**
- First-come-first-served order uses **check-in time in the current slot**. After Round 1, a startup's
  place is the time its session ended, so it goes behind everyone already waiting and ahead of anyone
  who checks in later. The round count never changes the order.
- Each slot has its own check-ins and waiting list. **Startups still waiting at the end of a slot do
  not carry over;** they check in again in the next slot. Round counts and history carry over.
- A startup may check in to any slot (there is no per-slot schedule for startups or investors).
- Admin reordering moves a startup anywhere in the one queue.

**Statuses**
- Startup statuses (event-wide): Active, Completed (both rounds), Exited (left early), Removed.
  Check-in status (per slot): WAITING, ROUND_1, ROUND_2, COMPLETED, EXITED. Completed rounds are
  counted separately. (Called/Dispatched was removed in the December change request.)
- A table is **Needs Attention** when no investor is checked in, a session is more than 5 minutes over
  time (configurable), a session was left open from an earlier slot, someone flagged it, or a second
  investor tried to check in there. Flags are cleared from the admin table page.
- A startup can be marked Exited early by an admin and restored later. There is no separate
  "away" status.

**Sessions**
- Extending adds a fixed step (5 minutes, configurable). Meeting length is set for the event and can
  be overridden per slot.
- An organizer can start a session with a startup outside the investor's three sectors after
  confirming a warning.
- **Cancel (not counted)** ends a session without using a round (no-show, wrong startup). Only
  *completed* sessions count for the never-meet-twice rule.
- If the admin lowers a round count, the later completed sessions are marked Voided. Admins can also
  change a finished session between Completed, Cancelled and Voided; rounds are then recounted.
- An investor can't be replaced, and a table can't be cleared, while a session is running there. End
  or cancel it first.
- Organizers can only start, end, extend or cancel sessions on their own tables. Admins can act on
  any table. One organizer covers a table per slot; organizers have a table limit (4, configurable),
  which admins can exceed.

**Investors and QR**
- The QR page asks the investor to find and confirm their name. An optional setting also asks for
  the last 4 digits of their registered phone number.
- A second investor scanning an occupied table is blocked and the table is flagged for the admin.
- Investors need at least one sector preference and can have up to three.
- Investors have no logins.

**Data**
- Import sectors must match a standard sector by name, code or alias; otherwise the row is rejected
  with the list of valid sectors. Aliases are editable in Setup.
- Duplicate investors are detected by email, otherwise by name + organization. Startups are matched by
  registration ID. Re-importing updates existing records instead of duplicating them.
- Walk-in startups that are not in the file can be added by an admin (Startups → Add startup).
- Desk staff share the Registration & Waiting Area role; shared desk logins are fine.

**Not built yet (ask if you want them):** offline mode, email/SMS notifications, per-investor
reports beyond the sessions CSV, login rate limiting, and two-factor login for admins. The brief
stopped partway through Part 10, so any further security requirements are not included.
