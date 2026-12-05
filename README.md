# Networking Arena Management Portal

A Django portal for running a Networking Arena: about 600 startups, 150–160 investors and mentors,
around 40 tables per slot, and four slots over two days. It has three interfaces that share one
PostgreSQL database and update live:

| Portal | Who | Main screens |
|---|---|---|
| Admin (`/a/`) | Admins | Dashboard with live table grid, table detail with emergency override, waitlist reordering, startups, investors, sessions history and CSV export, staff and organizer tables, activity log, event setup, QR code sheet |
| Organizer (`/o/`) | Organizers | Arena Status, Waitlist, Startup Finding |
| Registration & Waiting Area (`/d/`) | Desk team | Startup check-in, waiting-area queue with Called / Dispatched |
| Investor QR check-in (`/checkin/<table>/`) | Investors, no login | Mobile page opened by scanning the table's QR code |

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

## A typical event flow

1. **Before the event:** admin imports investors and startups, adds tables 1–40, prints the QR sheet
   (Setup → Print QR codes), creates organizer and desk accounts, and sets the current slot.
2. **Investors arrive:** each scans the QR code on their table, finds their name, confirms. The table
   now shows the investor and their three sector preferences everywhere.
3. **Organizers log in** and type their table numbers (for example `7, 8, 10`) in Arena Status, or the
   admin assigns them in Staff.
4. **Startups arrive:** the desk searches by name or registration ID and presses Check in. The startup
   joins the waiting list.
5. **Organizer picks a startup:** Startup Finding shows eligible startups for the table's investor,
   grouped by preference 1, 2, 3, with zero-round startups first. The organizer presses
   *Call for T7*; the waiting area sees "Called · Table 7", marks it *Dispatched* and sends it over.
6. **Startup sits down:** organizer presses *Arrived · start* (or types it in Arena Status). The timer
   starts from the server's timestamp.
7. **Meeting ends:** organizer presses *End session*. Round 1 → back of the one-round group in the
   waitlist. Round 2 → Completed and exits.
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
  place is the time its session ended, so it goes to the back of the one-round group.
- Each slot has its own check-ins and waiting list. **Startups still waiting at the end of a slot do
  not carry over;** they check in again in the next slot. Round counts and history carry over.
- A startup may check in to any slot (there is no per-slot schedule for startups or investors).
- Admin reordering only moves a startup **within its own priority group**.

**Statuses**
- Startup statuses (event-wide): Active, Completed (both rounds), Exited (left early), Removed.
  Queue statuses (per slot): Waiting, Called, Dispatched, In session, Done for this slot.
- **Called and Dispatched are separate steps.** Both record the table. Called startups stay visible to
  other organizers with a "Called · Table N" badge, keep their queue position, and go back to Waiting
  after 10 minutes with no session (configurable).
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
