# Architecture and database design

## Stack

- **Django 5.2** on ASGI (Daphne), **Django Channels 4** with **Redis** as the channel layer.
- **PostgreSQL 16**: foreign keys, unique and partial unique constraints, check constraints, row locks.
- **Django templates + HTMX 2 + Bootstrap 5** (served locally, no CDN). No React.
- **Django REST Framework** for one read-only endpoint (`/api/state/`) for integrations or displays.
- **No Celery.** Nothing needs a background worker: timers are computed from timestamps, and stale
  "Called" entries are expired when the waitlist is read.

## Code layout

```
config/        settings (all from environment variables), urls, asgi (HTTP + WebSocket routing)
accounts/      User with role (admin / organizer / desk), role decorators used by every view
events/        Event (configurable numbers), EventDay, EventSlot, Sector, Table
directory/     Investor, InvestorSectorPreference, Startup, CSV/XLSX importers
arena/
  models.py    InvestorCheckIn, OrganizerAssignment, StartupCheckIn, MentorshipSession,
               TableAttention, ActivityLog
  services.py  ALL business rules: check-ins, calling, waitlist order, start/end/cancel/extend,
               admin corrections, table states, startup finding, dashboard stats
  realtime.py  broadcast after commit;  consumers.py  WebSocket consumer per slot
  views_*.py   thin views: parse input, call a service, show the result
templates/     base layout, partials, admin/, organizer/, desk/, public/
static/        arena.js (live updates, timers, confirmations), arena.css, vendor/
```

Views never change operational records directly. Every change goes through `arena/services.py`,
so the admin, organizer and desk screens all obey the same rules.

## Concurrency and integrity

Each service function runs in `transaction.atomic()` and locks the rows it changes with
`SELECT … FOR UPDATE` (the startup, the table, the investor's check-in, the session). PostgreSQL
partial unique constraints are the final guard, so even a bug or a race cannot store:

| Rule | Constraint |
|---|---|
| A startup has at most one active session | `UNIQUE(startup) WHERE status='active'` |
| A table has at most one active session | `UNIQUE(table) WHERE status='active'` |
| An investor is in at most one active session | `UNIQUE(investor) WHERE status='active'` |
| A startup never meets the same investor twice (any slot or day) | `UNIQUE(startup, investor) WHERE status='completed'` |
| One completed session per round per startup | `UNIQUE(startup, round_number) WHERE status='completed'` |
| An investor occupies one table per slot | `UNIQUE(slot, investor) WHERE is_active` on InvestorCheckIn |
| A table holds one investor per slot | `UNIQUE(slot, table) WHERE is_active` on InvestorCheckIn |
| One check-in per startup per slot | `UNIQUE(slot, startup)` on StartupCheckIn |
| Round count is 0–2 | `CHECK(rounds_completed BETWEEN 0 AND 2)` |

Ending a session first checks that it is still active under a row lock, so a double click or an
organizer and an admin ending at the same moment can only count the round once. A test starts the
same startup at two tables from two threads at once and checks that exactly one succeeds.

## Real-time updates

After a transaction commits, the service sends a small notice ("tables", "waitlist", "stats") to the
WebSocket group for that slot. Screens re-fetch only the affected panel from the server with HTMX,
so the database is always the source of truth. Panels also refresh every 30 seconds in case the
WebSocket drops, and a panel is not replaced while someone is typing in it. Switching the current
slot tells every screen to reload.

## Timers

A session stores `started_at`, `planned_minutes` and `extended_minutes`. The page receives the start
and planned end as ISO timestamps plus the server's current time, works out the browser's clock
offset, and counts down every second. After zero it shows time over in red. Nothing ends a session
automatically; refreshing or restarting the browser loses nothing.

## Database schema

**Event-wide** (persist across all slots): Event, EventDay, EventSlot, Sector, Table, Investor,
InvestorSectorPreference, Startup (including `rounds_completed` and `status`), MentorshipSession
(history), ActivityLog.
**Slot-specific** (each has a `slot` foreign key): InvestorCheckIn (also the slot's table
assignment), OrganizerAssignment, StartupCheckIn (also the slot's waiting-list entry), TableAttention.

| Model | Purpose | Key fields | Constraints / indexes |
|---|---|---|---|
| **User** | Staff login | username, role (admin/organizer/desk), phone | Django auth, hashed passwords |
| **Event** | The event and all configurable numbers | name, is_active, current_slot → EventSlot, session_minutes, extension_minutes, tables_per_organizer, called_timeout_minutes, attention_overrun_minutes, investor_checkin_requires_phone, expected_* | only one active event |
| **EventDay** | Day 1, Day 2 … | event →, label, date, order | unique (event, order) |
| **EventSlot** | Morning / Evening … | day →, name, order, start/end time, session_minutes override | unique (day, order) |
| **Sector** | Standard categories | name, code, aliases, order | unique name, unique code |
| **Table** | Physical table | event →, number, label, qr_token (UUID), is_active | unique (event, number), unique qr_token |
| **Investor** | Investor / mentor | event →, full_name, designation, organization, email, phone, notes, extra (JSON), is_active | unique (event, lower(email)) when email set; index lower(full_name) |
| **InvestorSectorPreference** | Ranked preferences | investor →, sector →, rank 1–3 | unique (investor, rank), unique (investor, sector), check rank 1–3 |
| **Startup** | Startup | event →, registration_id, name, sector →, contact fields, extra (JSON), registered_at, rounds_completed, status, exited_at | unique (event, registration_id); check rounds 0–2; index lower(name); index (event, status, sector) |
| **InvestorCheckIn** | Investor at a table in a slot (= table assignment) | slot →, investor →, table →, method (qr/admin), checked_in_at/by, is_active, ended_at | partial unique (slot, investor), (slot, table) where active |
| **OrganizerAssignment** | Organizer covers a table in a slot | slot →, organizer → User, table →, assigned_by | unique (slot, table) |
| **StartupCheckIn** | Startup's check-in and waiting-list entry for a slot | slot →, startup →, checked_in_at/by, queue_status, queue_key, called_for_table →, called_at/by | unique (slot, startup); index (slot, queue_status, queue_key) |
| **MentorshipSession** | One meeting (history) | slot →, startup →, investor →, table →, round_number, status (active/completed/cancelled/voided), started_at, planned_minutes, extended_minutes, ended_at, started_by, ended_by, ended_by_admin_override, notes | partial uniques listed above; check round 1–2; index (slot, status), (startup, status) |
| **TableAttention** | Manual or automatic "needs attention" flag | slot →, table →, reason, raised_by/at, resolved_by/at | index (slot, table, resolved_at) |
| **ActivityLog** | Audit trail | event →, slot →, actor → User, action, message, startup/investor/table/session →, data (JSON), created_at | index (event, action, created_at), created_at |

The brief listed a separate TableAssignment and Role model. InvestorCheckIn already records "this
investor is at this table in this slot", so it doubles as the table assignment; the role is a field on
User, which is enough for three fixed roles. Both can be split out later without restructuring.

## Waiting-list order

```
ORDER BY queue_key, id
```

`queue_key` is the check-in time. When a startup comes back to the waiting area after a round it is
set to that time, so it goes behind everyone already waiting and ahead of later check-ins. The round
count plays no part in the order. Admin reordering swaps `queue_key` values, so nobody has to renumber hundreds of rows. Positions shown
on screen are computed from this order.

## Startup Finding

For the investor at the table: take the slot's waiting list in the order above, keep only startups
that are Active, have fewer than two rounds, are in one of the investor's sectors and have not
completed a session with this investor, then split them into preference 1, 2 and 3 groups. Startups
in a session are not on the waiting list, so they never appear. Nothing is selected or reserved:
"Call" only marks the startup for the waiting area, and the table is confirmed only when the organizer
starts the session.
