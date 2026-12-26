"""All database access. Connects as the limited garmin_sync role; every statement below only
touches columns that role is allowed to write (see supabase/migrations/0013_garmin_worker_role.sql)."""
import json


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

    def pending_requests(self, runner_id):
        return self._q("select id from public.sync_requests where runner_id = %(r)s and status = 'pending' "
                       "order by created_at", {'r': runner_id})

    def claim_requests(self, runner_id):
        """pending -> running, returns the ids this worker now owns."""
        rows = self._q("update public.sync_requests set status = 'running', started_at = now() "
                       "where runner_id = %(r)s and status = 'pending' returning id", {'r': runner_id})
        return [r['id'] for r in rows]

    def finish_requests(self, ids, ok, error=None):
        for rid in ids:
            self._q("update public.sync_requests set status = %(s)s, finished_at = now(), error = %(e)s "
                    "where id = %(i)s and status = 'running'",
                    {'s': 'done' if ok else 'error', 'e': None if ok else (error or 'failed')[:300], 'i': rid})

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

    def has_splits(self, activity_id):
        return bool(self._q("select 1 as x from public.activity_splits where activity_id = %(a)s limit 1",
                            {'a': activity_id}))

    def save_splits(self, activity_id, splits):
        for i, sec in enumerate(splits, start=1):
            self._q("insert into public.activity_splits (activity_id, km_index, split_sec, source) "
                    "values (%(a)s, %(k)s, %(s)s, 'fit_records') "
                    "on conflict (activity_id, km_index) do update set split_sec = excluded.split_sec, "
                    "source = excluded.source", {'a': activity_id, 'k': i, 's': sec})
        self._q("delete from public.activity_splits where activity_id = %(a)s and km_index > %(n)s",
                {'a': activity_id, 'n': len(splits)})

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
