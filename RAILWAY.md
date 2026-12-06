# Hosting on Railway

The app runs on Railway from its `Dockerfile`. Every deploy builds the image, then `start.sh`
applies database changes, runs `prepare_site` (sectors, admin login, optional demo data) and starts
Daphne on Railway's `$PORT`. HTTP and WebSockets both go through the same service.

## One-time setup (about 10 minutes, all in the browser)

1. Sign up at https://railway.com with your GitHub account.
2. **New Project → Deploy from GitHub repo** and pick this repository. The first build may fail
   because the database is not there yet; that is fine.
3. In the same project press **+ Create → Database → PostgreSQL**, then again **+ Create →
   Database → Redis**.
4. Open the app service → **Variables → Raw Editor**, paste the block below, change the two
   marked values, and press **Update variables**:

   ```
   DATABASE_URL=${{Postgres.DATABASE_URL}}
   REDIS_URL=${{Redis.REDIS_URL}}
   DJANGO_SECRET_KEY=<a long random string>
   ADMIN_PASSWORD=<the password you want for the admin login>
   TIME_ZONE=Asia/Kolkata
   SEED_DEMO=0
   ```

   Set `SEED_DEMO=1` to load the demo event (600 startups, 160 investors) for a trial. The demo
   logins `admin`, `desk` and `org1`…`org10` then all use your `ADMIN_PASSWORD`.
5. App service → **Settings → Networking → Generate Domain**. You get an address like
   `https://arena-production.up.railway.app`. The app trusts that address automatically.
6. Press **Deploy** (or wait for the automatic redeploy). Open the address and log in as `admin`.

## Email for startup QR codes (optional)

Add to the app service variables: `EMAIL_PROVIDER=resend`, `RESEND_API_KEY=<key from resend.com>`,
`DEFAULT_FROM_EMAIL=Networking Arena <arena@yourdomain.com>`. Railway blocks SMTP on Trial and Hobby
plans, which is why Resend (HTTPS) is used. Then use Admin → Startups → Startup QR codes.

## Notes

- `DJANGO_DEBUG` is off automatically on Railway. `ALLOWED_HOSTS` and CSRF origins include the
  Railway domain automatically; add a custom domain with `DJANGO_ALLOWED_HOSTS` and
  `DJANGO_CSRF_TRUSTED_ORIGINS` if you use one.
- `ADMIN_PASSWORD` is only used when the admin login is first created. Change passwords afterwards
  in **Staff** inside the portal.
- Railway Postgres has backups on paid plans (Database → Backups). Download a backup before and
  after each event day.
- To take the site down after the event, delete the Railway project.
