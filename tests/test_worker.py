"""Run: python3 tests/test_worker.py            (unit + mock Garmin)
       PGPORT=5498 python3 tests/test_worker.py  (also integration against Postgres as the garmin_sync role)"""
import os
import subprocess
import sys
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import helpers as H
from garmin_worker import mapping, splits, sync
from garmin_worker.config import Config, HealthConfig
from garmin_worker.garmin_client import GarminAuthError, GarminClient, GarminError, GarminTransientError, extract_token
from garmin_worker.history import parse_history_window, read_garmin_window, summary_changed
from garmin_worker.health import check, describe
from garmin_worker.store import Store

PORT = os.environ.get('PGPORT')
NOSLEEP = lambda s: None


class Unit(unittest.TestCase):
    def test_health_errors_clear_after_recent_success_and_queue_recovery(self):
        failed = {
            'status': 'error', 'last_synced_at': datetime(2026, 12, 1, tzinfo=timezone.utc),
            'sync_stale': True, 'overdue_pending_requests': 1, 'stale_running_requests': 2,
        }
        self.assertEqual(describe(failed)['reasons'], [
            'sync_failed', 'sync_stale', 'pending_requests_overdue', 'running_requests_stale',
        ])
        recovered = {**failed, 'status': 'active', 'sync_stale': False,
                     'overdue_pending_requests': 0, 'stale_running_requests': 0}
        self.assertEqual(describe(recovered)['state'], 'healthy')
        self.assertEqual(describe(recovered)['reasons'], [])
        self.assertEqual(describe({**recovered, 'last_synced_at': None})['reasons'], ['never_synced'])
        self.assertEqual(describe({**failed, 'status': 'paused'})['state'], 'paused')
        self.assertEqual(describe({**recovered, 'status': None})['reasons'], ['connection_missing'])

    def test_health_does_not_expose_database_error_details(self):
        with patch('garmin_worker.health.connect', side_effect=ValueError('private connection details')):
            code, report = check(HealthConfig('unused', 'unused', 3600, 300, 900))
        self.assertEqual(code, 2)
        self.assertEqual(report, {'state': 'unavailable', 'reasons': ['database_check_failed']})

    def test_health_config_defaults_without_garmin_key(self):
        with patch.dict(os.environ, {'DATABASE_URL': 'postgres://worker',
                                     'GARMIN_RUNNER_ID': 'runner',
                                     'SYNC_INTERVAL_MINUTES': '60', 'POLL_SECONDS': '120'}, clear=True):
            cfg = HealthConfig.from_env()
        self.assertEqual((cfg.max_sync_age_seconds, cfg.max_pending_age_seconds, cfg.stale_request_seconds),
                         (7500, 480, 900))

    def test_history_range(self):
        self.assertEqual(parse_history_window('2024-01-01', '2024-12-31'),
                         (date(2024, 1, 1), date(2024, 12, 31)))
        for args in [('2026-02-30', '2026-03-01'), ('2026-01-02', '2026-01-01'),
                     ('20260101', '2026-01-01'), ('2024-01-01', '2025-01-01')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                parse_history_window(*args)

    def test_history_comparison_handles_postgres_numeric_values(self):
        from decimal import Decimal
        incoming = mapping.to_row(H.item(1, dist=5200.1))
        stored = {**incoming, 'distance_m': Decimal('5200.1'),
                  'duration_s': Decimal(str(incoming['duration_s']))}
        self.assertFalse(summary_changed(incoming, stored))
        self.assertTrue(summary_changed(incoming, {**stored, 'distance_m': Decimal('5200.2')}))

    def test_token_shapes(self):
        self.assertEqual(extract_token(H.TOKEN.encode()), H.TOKEN)
        self.assertEqual(extract_token(('"%s"' % H.TOKEN).encode()), H.TOKEN)
        self.assertEqual(extract_token(('{"data":{"access_token":"%s"}}' % H.TOKEN).encode()), H.TOKEN)
        with self.assertRaises(GarminError):
            extract_token(b'<html>oops</html>')

    def test_mapping_keeps_only_whitelist(self):
        row = mapping.to_row(H.item(7, dist=5200.4))
        self.assertEqual(row['garmin_activity_id'], 7)
        self.assertEqual(row['start_time_local'], datetime(2026, 12, 1, 7, 0))
        self.assertNotIn('PRIVATE', str(row))
        self.assertNotIn('12.34', str(row))
        self.assertEqual(set(row['raw']) - set(mapping.RAW_KEYS), set())
        self.assertIsNone(mapping.to_row({'activityId': 1}))
        bad = H.item(8); bad['averageHR'] = 999
        self.assertIsNone(mapping.to_row(bad)['avg_hr'])

    def test_types_and_candidates(self):
        self.assertTrue(mapping.is_running(H.item(1, 'trail_running')))
        self.assertFalse(mapping.is_running(H.item(1, 'cycling')))
        for d, want in [(4990, False), (5000, True), (5599, True), (5600, False), (9999, False), (10000, True), (10799, True), (21097, False)]:
            self.assertEqual(mapping.is_time_trial_candidate(d), want, d)

    def test_window(self):
        today = date(2026, 12, 25)
        self.assertEqual(sync.window(None, 365, today), ('2025-12-25', '2026-12-26'))
        self.assertEqual(sync.window(datetime(2026, 12, 20, 7), 365, today), ('2026-12-17', '2026-12-26'))

    def test_scrub(self):
        self.assertEqual(sync.scrub('failed with KEY123 and postgres://u:pw@h/db', 'KEY123', 'postgres://u:pw@h/db'), 'failed with *** and ***')

    def test_config(self):
        for k in ('GARMIN_PERSONAL_API_KEY', 'DATABASE_URL', 'GARMIN_RUNNER_ID'):
            os.environ.pop(k, None)
        with self.assertRaises(SystemExit):
            Config.from_env()
        os.environ.update(GARMIN_PERSONAL_API_KEY='k', DATABASE_URL='postgres://x', GARMIN_RUNNER_ID='r', GARMIN_API_BASE='http://evil.example')
        with self.assertRaises(SystemExit):
            Config.from_env()
        os.environ['GARMIN_API_BASE'] = 'https://personal.connectapi.garmin.com'
        self.assertEqual(Config.from_env().backfill_days, 365)
        os.environ['SPLITS_MODE'] = 'bogus'
        with self.assertRaises(SystemExit):
            Config.from_env()
        os.environ.pop('SPLITS_MODE')

    def test_splits_from_fit(self):
        s = splits.fit_splits(H.make_fit(pace_s_per_km=300.0, km=5.2))
        self.assertEqual(len(s), 5)
        self.assertTrue(all(abs(x - 300.0) < 1.5 for x in s), s)
        with self.assertRaises(ValueError):
            splits.fit_splits(b'garbage garbage garbage garbage')


class ClientAgainstMock(unittest.TestCase):
    def setUp(self):
        self.state = {'items': [H.item(i, dist=3000.0, day='2026-12-%02d' % (1 + i % 20)) for i in range(1, 151)] + [H.item(900, 'cycling')],
                      'fit_km': {}}
        self.srv, self.base = H.start_mock(self.state)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def client(self, key=H.KEY):
        return GarminClient(self.base, key, pause_s=0, sleep=NOSLEEP)

    def test_paging_and_limit(self):
        c = self.client(); c.authenticate()
        got = list(c.list_running('2026-01-01', '2026-12-31'))
        self.assertEqual(len([g for g in got if g['activityId'] != 900]), 150)
        self.assertEqual([s['limit'] for s in self.state['searches']], ['99', '99'])
        self.assertEqual([s['start'] for s in self.state['searches']], ['0', '99'])
        self.assertTrue(all(s['activityType'] == 'running' for s in self.state['searches']))

    def test_retry_on_429(self):
        self.state['rate_limit_once'] = True
        c = self.client(); c.authenticate()
        self.assertGreater(len(list(c.list_running('2026-01-01', '2026-12-31'))), 0)
        self.assertEqual(len(self.state['searches']), 3)    # 429, retry page 1, page 2

    def test_exhausted_http_retries_are_transient(self):
        self.state['search_failures'] = 4
        c = self.client(); c.authenticate()
        with self.assertRaises(GarminTransientError):
            list(c.list_running('2026-01-01', '2026-12-31'))
        self.assertEqual(len(self.state['searches']), 4)

    def test_historical_inventory_restarts_pagination_after_transient_failure(self):
        self.state['search_failures'] = 4
        self.state['items'] = [H.item(1, day='2026-12-01'), H.item(2, day='2026-12-02'),
                               H.item(3, day='2026-12-03')]
        delays = []
        rows, skipped = read_garmin_window(self.client(), date(2026, 12, 1), date(2026, 12, 2), delays.append)
        self.assertEqual(set(rows), {1, 2})
        self.assertEqual(skipped, 0)
        self.assertEqual(delays, [15])

    def test_bad_key(self):
        with self.assertRaises(GarminAuthError) as cm:
            self.client('WRONG').authenticate()
        self.assertNotIn('WRONG', str(cm.exception))

    def test_download_zip(self):
        self.state['fit_km'][5] = 5.2
        c = self.client(); c.authenticate()
        self.assertEqual(len(splits.fit_splits(c.download_fit(5))), 5)


@unittest.skipUnless(PORT, 'set PGPORT to run integration tests against Postgres')
class Integration(unittest.TestCase):
    RID = os.environ.get('RUNNER_ID', '')

    def su(self, sql):
        return subprocess.run(['psql', '-h', '/tmp', '-p', PORT, '-U', 'postgres', '-d', 't', '-At', '-c', sql],
                              capture_output=True, text=True, env={'PATH': '/usr/lib/postgresql/16/bin:/usr/bin:/bin'}).stdout.strip()

    def setUp(self):
        self.su('truncate public.activities cascade; delete from public.sync_requests; delete from public.garmin_connections;')
        self.su(f"insert into public.garmin_connections(runner_id, route) values ('{self.RID}', 'personal_api')")
        items = [H.item(i, dist=3000.0, day='2026-12-%02d' % (1 + i % 20)) for i in range(1, 121)]
        items += [H.item(500, dist=5230.0, day='2026-12-10'), H.item(501, dist=10310.0, day='2026-12-12'),
                  H.item(502, dist=21097.0, day='2026-12-14'), H.item(503, 'trail_running', dist=8000.0, day='2026-12-15'),
                  H.item(900, 'cycling', dist=30000.0, day='2026-12-16'), {'activityId': 'junk'}]
        self.state = {'items': items, 'fit_km': {500: 5.23, 501: 10.31}, 'bad_fit': set()}
        self.srv, self.base = H.start_mock(self.state)
        os.environ.update(GARMIN_PERSONAL_API_KEY=H.KEY, DATABASE_URL='postgres://garmin_sync@localhost/t', GARMIN_RUNNER_ID=self.RID, GARMIN_API_BASE=self.base)
        self.cfg = Config.from_env()
        self.store = Store(H.PsqlConn(int(PORT)))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def run_once(self):
        return sync.run_sync(self.cfg, self.store, GarminClient(self.base, H.KEY, pause_s=0, sleep=NOSLEEP))

    def n(self, sql):
        return self.su(sql)

    def test_full_flow(self):
        self.su(f"insert into public.sync_requests(runner_id, source) values ('{self.RID}', 'mcp')")
        r = self.run_once()
        self.assertTrue(r['ok'], r)
        self.assertEqual((r['new'], r['updated']), (124, 0))      # 120 short + 500 + 501 + 503 (trail); not 900, not junk
        self.assertEqual(r['splits'], 2)
        self.assertEqual(self.n("select count(*) from public.activities"), '124')
        self.assertEqual(self.n("select count(*) from public.activities where activity_type like '%cycling%'"), '0')
        self.assertEqual(self.n("select count(*) from public.activities where import_state <> 'new'"), '0')
        self.assertEqual(self.n("select count(*) from public.activity_splits s join public.activities a on a.id=s.activity_id where a.garmin_activity_id=500"), '5')
        self.assertEqual(self.n("select count(*) from public.activity_splits s join public.activities a on a.id=s.activity_id where a.garmin_activity_id=501"), '10')
        self.assertEqual(self.n("select count(*) from public.activity_splits s join public.activities a on a.id=s.activity_id where a.garmin_activity_id=502"), '0')
        self.assertEqual(self.n("select round(avg(split_sec)) from public.activity_splits"), '300')
        self.assertEqual(self.n("select count(*) from public.activities where raw::text ilike '%PRIVATE%' or raw::text like '%12.34%' or raw::text ilike '%ownerFullName%'"), '0')
        self.assertEqual(self.n("select status || ' ' || (last_synced_at is not null) || ' ' || coalesce(last_error,'none') || ' ' || (sync_cursor is not null) from public.garmin_connections"), 'active true none true')
        self.assertEqual(self.n("select status from public.sync_requests"), 'done')
        self.assertEqual(self.state['downloads'], [500, 501])
        self.assertEqual(self.state['token_calls'], 1)

    def test_idempotent_and_keeps_user_choices(self):
        self.run_once()
        self.su("update public.activities set import_state='imported' where garmin_activity_id=500")
        self.su("update public.activities set import_state='ignored' where garmin_activity_id=1")
        self.state.setdefault('downloads', []).clear()
        recent = next(i for i in self.state['items'] if str(i.get('startTimeLocal', ''))[:10] >= '2026-12-19')
        recent['distance'] = 3100.0                         # Garmin corrected a recent run (inside the 3-day overlap)
        old = self.state['items'][0]
        old['distance'] = 3999.0                            # an old run is not re-read: incremental, by design
        r = self.run_once()
        self.assertTrue(r['ok'], r)
        self.assertEqual(self.n("select count(*) from public.activities"), '124')
        self.assertEqual(self.n("select import_state from public.activities where garmin_activity_id=500"), 'imported')
        self.assertEqual(self.n("select import_state from public.activities where garmin_activity_id=1"), 'ignored')
        self.assertEqual(self.n(f"select distance_m from public.activities where garmin_activity_id={recent['activityId']}"), '3100.0')
        self.assertEqual(self.n("select distance_m from public.activities where garmin_activity_id=1"), '3000.0')
        self.assertEqual(self.state.get('downloads', []), [])      # splits already held: no new FIT downloads
        # incremental: second search window starts a few days before the newest run, not a year back
        self.assertGreater(self.state['searches'][-1]['startDate'], '2026-12-01')

    def test_bad_fit_does_not_stop_sync(self):
        self.state['bad_fit'] = {500}
        r = self.run_once()
        self.assertTrue(r['ok'], r)
        self.assertEqual((r['splits'], r['split_errors']), (1, 1))
        self.assertEqual(self.n("select count(*) from public.activities"), '124')

    def test_failed_split_write_rolls_back_and_can_be_retried(self):
        self.state['items'] = [H.item(500, dist=5230.0, day='2026-12-10')]
        save = self.store.save_splits
        with patch.object(self.store, 'save_splits',
                          side_effect=lambda aid, values: save(aid, [*values[:-1], -1])):
            result = self.run_once()
        self.assertFalse(result['ok'])
        self.assertEqual(result['split_write_errors'], 1)
        self.assertEqual(result['detail_errors'], 0)
        self.assertEqual(self.n('select count(*) from public.activity_splits'), '0')
        self.assertEqual(self.n('select sync_cursor is null from public.garmin_connections'), 't')
        self.assertTrue(self.run_once()['ok'])
        self.assertEqual(self.n('select count(*) from public.activity_splits'), '5')

    def test_auth_failure_then_recovery(self):
        self.su(f"insert into public.sync_requests(runner_id, source) values ('{self.RID}', 'app')")
        self.state['token_fail'] = True
        r = self.run_once()
        self.assertFalse(r['ok'])
        self.assertEqual(self.n("select status from public.garmin_connections"), 'error')
        err = self.n("select last_error from public.garmin_connections")
        self.assertIn('API key', err)
        self.assertNotIn(H.KEY, err)
        self.assertEqual(self.n("select status from public.sync_requests"), 'error')
        self.state['token_fail'] = False
        self.assertTrue(self.run_once()['ok'])
        self.assertEqual(self.n("select status || coalesce(last_error,'-') from public.garmin_connections"), 'active-')

    def test_no_connection_and_paused(self):
        self.su("delete from public.garmin_connections")
        self.su(f"insert into public.sync_requests(runner_id, source) values ('{self.RID}', 'app')")
        r = self.run_once()
        self.assertFalse(r['ok'])
        self.assertIn('No Garmin connection', self.n("select error from public.sync_requests"))
        self.su(f"insert into public.garmin_connections(runner_id, route, status) values ('{self.RID}', 'personal_api', 'paused')")
        self.assertFalse(self.run_once()['ok'])
        self.assertEqual(self.n("select count(*) from public.activities"), '0')

    def test_pending_and_claim(self):
        self.assertEqual(self.store.pending_requests(self.RID, 900), [])
        self.su(f"insert into public.sync_requests(runner_id, source) values ('{self.RID}', 'mcp')")
        self.assertEqual(len(self.store.pending_requests(self.RID, 900)), 1)
        self.run_once()
        self.assertEqual(self.store.pending_requests(self.RID, 900), [])


if __name__ == '__main__':
    unittest.main(verbosity=1)
