# Garmin service: sync worker

A separate service from Running Tracker. It pulls your running activities from the Garmin Personal API
into the shared Supabase database. The tracker app and the MCP server only read what it writes.

```
Garmin Personal API  -->  this worker  -->  Supabase (activities, activity_splits)  -->  Running Tracker
                              ^
              sync_requests queue (from the app or the MCP)
```

## What it does
- Every `SYNC_INTERVAL_MINUTES`, and whenever a row is waiting in `sync_requests`, it runs one sync.
- Gets a fresh 24 h token from your key on every run (no refresh tokens exist).
- Reads running activities newest first, 99 per page, from the last `BACKFILL_DAYS` on the first run and
  from a few days before the last sync afterwards.
- Saves a short whitelist of fields only. Garmin's response includes your name, profile picture, place names
  and coordinates; none of those are stored.
- For runs that could be a 5 km or 10 km time trial (5.0 to 5.6 km, 10.0 to 10.8 km), downloads the FIT file
  and computes per-km splits by interpolating the time at each exact 1000 m mark. Checked against Garmin
  Connect's lap table on a real run: within about 1 second.
- New rows are `import_state = 'new'`. The worker cannot change that column. The app's review and import
  screen is a separate follow-up; until it exists, review/import is not available in the app.
- Safe to run twice: it upserts by `garmin_activity_id` and never overwrites your import or ignore choices.

## Where secrets live
Only in this service's environment (`.env`, or your host's secret store).
- The Garmin key is never written to the database, logs or error messages.
- The database login is the limited `garmin_sync` role, not `service_role`. It can touch only the four
  Garmin tables, and only specific columns.

## Setup
1. In the Running Tracker Supabase project, run `0012_garmin_sync.sql`, then `0013_garmin_worker_role.sql`.
2. Set the role's password yourself (not in git): `alter role garmin_sync with password '<long random>';`
3. Tell the system which runner is you and that you use the Personal API:
   ```sql
   select id, name from public.runners;          -- copy your runner id
   insert into public.garmin_connections (runner_id, route) values ('<runner id>', 'personal_api');
   ```
4. `cp .env.example .env` and fill it in.
5. Try one sync: `docker compose run --rm garmin-worker python -m garmin_worker --once`
   (exit code 0 on success). Confirm activities and connection status in Supabase, then run
   `docker compose up -d` for scheduled and queued syncs.

Check results: `select status, last_synced_at, last_error from garmin_connections;`
and `select count(*) from activities;`

## Key expiry
When Garmin rejects the key, the connection goes to `status = 'error'` with a clear `last_error`, and
waiting requests are marked `error`. Create a new key, update `.env`, restart. The next sync clears the error.

## Tests
```
python3 tests/test_worker.py                      # unit tests + mock Garmin server
PGPORT=<port> RUNNER_ID=<uuid> python3 tests/test_worker.py   # also integration against Postgres as garmin_sync
```
The integration tests need a Postgres with the migrations applied and a runner row. They use a small `psql`
stand-in for the driver, so the real `psycopg` connection is exercised only when you first run `--once`.

## Not covered yet
Team members' keys (the Personal API is for one person's own data), Garmin OAuth, and non-running activities.
