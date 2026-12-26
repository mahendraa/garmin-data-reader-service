"""One sync pass: Garmin -> activities (+ splits for time-trial candidates). Idempotent: running it
twice changes nothing. New rows start as import_state 'new'; only the user imports them."""
import logging
from datetime import date, datetime, timedelta

from . import fit_detail, mapping, splits
from .garmin_client import GarminAuthError, GarminError

log = logging.getLogger('garmin_worker')
OVERLAP_DAYS = 3     # re-read a few days before the cursor so late edits and uploads are picked up


def scrub(message, *secrets):
    text = str(message)
    for s in secrets:
        if s:
            text = text.replace(s, '***')
    return text[:300]


def window(cursor, backfill_days, today=None):
    today = today or date.today()
    start = (cursor.date() - timedelta(days=OVERLAP_DAYS)) if cursor else (today - timedelta(days=backfill_days))
    start = max(start, today - timedelta(days=3650))
    return start.isoformat(), (today + timedelta(days=1)).isoformat()


def run_sync(cfg, store, client):
    """Returns a dict of counts. Raises nothing: failures are recorded on the connection and requests."""
    conn = store.get_connection(cfg.runner_id)
    ids = store.claim_requests(cfg.runner_id)
    if conn is None:
        msg = 'No Garmin connection for this runner. Connect Garmin in the app first.'
        store.finish_requests(ids, False, msg)
        log.warning(msg)
        return {'ok': False, 'error': msg}
    if conn['status'] == 'paused':
        store.finish_requests(ids, False, 'Garmin sync is paused for this runner.')
        return {'ok': False, 'error': 'paused'}
    stats = {'seen': 0, 'new': 0, 'updated': 0, 'details': 0, 'splits': 0,
             'skipped': 0, 'detail_errors': 0, 'split_errors': 0}
    try:
        client.authenticate()
        start, end = window(conn['sync_cursor'], cfg.backfill_days)
        newest = conn['sync_cursor']
        for item in client.list_running(start, end):
            if not mapping.is_running(item):
                continue
            row = mapping.to_row(item)
            if row is None:
                stats['skipped'] += 1
                continue
            stats['seen'] += 1
            activity_id, inserted = store.upsert_activity(cfg.runner_id, row)
            stats['new' if inserted else 'updated'] += 1
            if newest is None or row['start_time_local'] > newest.replace(tzinfo=None):
                newest = row['start_time_local']
            want = cfg.splits_mode == 'all' or (cfg.splits_mode == 'candidates'
                                                and mapping.is_time_trial_candidate(row['distance_m']))
            need_detail = not store.has_detail(activity_id)
            need_splits = want and not store.has_splits(activity_id)
            if need_detail or need_splits:
                try:
                    fit_bytes = client.download_fit(row['garmin_activity_id'])
                    if need_detail:
                        store.save_detail(activity_id, fit_detail.decode(fit_bytes))
                        stats['details'] += 1
                    result = splits.fit_splits(fit_bytes) if need_splits else []
                    if need_splits and result:
                        store.save_splits(activity_id, result)
                        stats['splits'] += 1
                except GarminAuthError:
                    raise
                except Exception as e:      # one bad FIT file must not stop the whole sync
                    if need_detail:
                        stats['detail_errors'] += 1
                    if need_splits:
                        stats['split_errors'] += 1
                    log.warning('FIT processing failed for activity %s: %s', row['garmin_activity_id'], scrub(e, cfg.api_key))
        store.mark_connection(cfg.runner_id, 'active', cursor=newest, synced=True)
        store.finish_requests(ids, True)
        log.info('sync ok: %s', stats)
        return {'ok': True, **stats}
    except (GarminAuthError, GarminError) as e:
        msg = scrub(e, cfg.api_key)
        store.mark_connection(cfg.runner_id, 'error', error=msg)
        store.finish_requests(ids, False, msg)
        log.error('sync failed: %s', msg)
        return {'ok': False, 'error': msg, **stats}
    except Exception as e:                   # database or unexpected failure
        msg = scrub(e, cfg.api_key, cfg.database_url)
        try:
            store.mark_connection(cfg.runner_id, 'error', error=msg)
            store.finish_requests(ids, False, msg)
        except Exception:
            log.exception('could not record failure')
        log.error('sync failed: %s', msg)
        return {'ok': False, 'error': msg, **stats}
