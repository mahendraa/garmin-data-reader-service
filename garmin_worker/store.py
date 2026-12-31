"""All database access. Connects as the limited garmin_sync role; every statement below only
touches columns that role is allowed to write (see supabase/migrations/0013_garmin_worker_role.sql)."""
import json
from contextlib import contextmanager


STALE_RUNNING = """status = 'running' and coalesce(started_at, created_at)
        <= now() - make_interval(secs => %(stale)s)"""
READY_REQUEST = f"(status = 'pending' or ({STALE_RUNNING}))"


def connect(database_url):
    import psycopg                      # imported here so tests can run without it
    from psycopg.rows import dict_row
    return psycopg.connect(database_url, autocommit=True, row_factory=dict_row, connect_timeout=15)


class Store:
    def __init__(self, conn):
        self.conn = conn

    def _q(self, sql, params=None):
        with self.conn.cursor() as cur:
            cur.execute(sql, params or {})
            return cur.fetchall() if cur.description else []

    def get_connection(self, runner_id):
        rows = self._q("select runner_id, route, status, last_synced_at, sync_cursor "
                       "from public.garmin_connections where runner_id = %(r)s", {'r': runner_id})
        return rows[0] if rows else None

    def health_snapshot(self, cfg):
        return self._q(
            "select c.status, c.last_synced_at, "
            "coalesce(c.last_synced_at <= now() - make_interval(secs => %(max_sync_age)s), false) as sync_stale, "
            "(select count(*) from public.sync_requests where runner_id = %(r)s and status = 'pending' "
            "and created_at <= now() - make_interval(secs => %(max_pending_age)s)) as overdue_pending_requests, "
            f"(select count(*) from public.sync_requests where runner_id = %(r)s and {STALE_RUNNING}) "
            "as stale_running_requests from (values (%(r)s::uuid)) as runner(id) "
            "left join public.garmin_connections c on c.runner_id = runner.id",
            {'r': cfg.runner_id, 'max_sync_age': cfg.max_sync_age_seconds,
             'max_pending_age': cfg.max_pending_age_seconds, 'stale': cfg.stale_request_seconds})[0]

    @contextmanager
    def runner_lock(self, runner_id):
        """Serialize an entire sync pass on one direct or session-mode connection."""
        key = "hashtextextended('garmin_sync:' || %(r)s::uuid::text, 0)"
        params = {'r': runner_id}
        acquired = self._q(f"select pg_try_advisory_lock({key}) as acquired", params)[0]['acquired']
        try:
            yield acquired
        finally:
            if acquired and not self.conn.closed:
                self._q(f"select pg_advisory_unlock({key})", params)

    def pending_requests(self, runner_id, stale_seconds):
        return self._q(f"select id from public.sync_requests where runner_id = %(r)s and {READY_REQUEST} "
                       "order by created_at limit 1", {'r': runner_id, 'stale': stale_seconds})

    def claim_requests(self, runner_id, stale_seconds):
        """Claim pending and abandoned work while holding the runner lock."""
        return self._q("update public.sync_requests set status = 'running', started_at = clock_timestamp(), "
                       f"finished_at = null, error = null where runner_id = %(r)s and {READY_REQUEST} "
                       "returning id, started_at", {'r': runner_id, 'stale': stale_seconds})

    def finish_requests(self, claims, ok, error=None):
        for claim in claims:
            self._q("update public.sync_requests set status = %(s)s, finished_at = now(), error = %(e)s "
                    "where id = %(id)s and status = 'running' and started_at = %(started_at)s",
                    {**claim, 's': 'done' if ok else 'error', 'e': None if ok else (error or 'failed')[:300]})

    def upsert_activity(self, runner_id, row):
        rows = self._q(
            "insert into public.activities (runner_id, garmin_activity_id, activity_type, start_time_local, "
            "distance_m, duration_s, avg_hr, max_hr, raw) values (%(runner_id)s, %(garmin_activity_id)s, "
            "%(activity_type)s, %(start_time_local)s, %(distance_m)s, %(duration_s)s, %(avg_hr)s, %(max_hr)s, "
            "%(raw)s::jsonb) on conflict (runner_id, garmin_activity_id) do update set "
            "activity_type = excluded.activity_type, start_time_local = excluded.start_time_local, "
            "distance_m = excluded.distance_m, duration_s = excluded.duration_s, avg_hr = excluded.avg_hr, "
            "max_hr = excluded.max_hr, raw = excluded.raw returning id, (xmax = 0) as inserted",
            {**row, 'runner_id': runner_id, 'raw': json.dumps(row['raw'])})
        return rows[0]['id'], bool(rows[0]['inserted'])

    def historical_activities(self, runner_id, start, end):
        return self._q(
            "select id, garmin_activity_id, activity_type, start_time_local, distance_m, duration_s, "
            "avg_hr, max_hr, raw, "
            "exists (select 1 from public.activity_details d where d.activity_id = a.id) as has_detail, "
            "exists (select 1 from public.activity_splits s where s.activity_id = a.id) as has_splits "
            "from public.activities a where runner_id = %(r)s and activity_type ilike '%%running%%' "
            "and start_time_local >= %(start)s::date and start_time_local < %(end)s::date + 1",
            {'r': runner_id, 'start': start, 'end': end})

    def has_splits(self, activity_id):
        return bool(self._q("select 1 as x from public.activity_splits where activity_id = %(a)s limit 1",
                            {'a': activity_id}))

    def save_splits(self, activity_id, splits):
        # The delete and upsert affect disjoint kilometre indexes. One statement
        # makes them commit or roll back together, even on an autocommit connection.
        self._q(
            "with removed as ("
            "delete from public.activity_splits where activity_id = %(a)s and km_index > %(n)s"
            ") insert into public.activity_splits (activity_id, km_index, split_sec, source) "
            "select %(a)s, km, seconds::numeric, 'fit_records' "
            "from jsonb_array_elements_text(%(splits)s::jsonb) with ordinality as s(seconds, km) "
            "on conflict (activity_id, km_index) do update set split_sec = excluded.split_sec, "
            "source = excluded.source",
            {'a': activity_id, 'n': len(splits), 'splits': json.dumps(splits)})

    def has_detail(self, activity_id):
        return bool(self._q("select 1 as x from public.activity_details where activity_id = %(a)s limit 1",
                            {'a': activity_id}))

    def save_detail(self, activity_id, detail):
        self._q("insert into public.activity_details (activity_id, fit_data) values (%(a)s, %(d)s::jsonb) "
                "on conflict (activity_id) do update set fit_data = excluded.fit_data, updated_at = now()",
                {'a': activity_id, 'd': json.dumps(detail)})

    def mark_connection(self, runner_id, status, cursor=None, error=None, synced=False):
        self._q("update public.garmin_connections set status = %(s)s, last_error = %(e)s, "
                "sync_cursor = coalesce(%(c)s, sync_cursor), "
                "last_synced_at = case when %(y)s then now() else last_synced_at end where runner_id = %(r)s",
                {'s': status, 'e': error, 'c': cursor, 'y': synced, 'r': runner_id})
