"""Explicit, runner-scoped historical audit and repair."""
import logging
import time
from datetime import date
from decimal import Decimal

from . import mapping
from .garmin_client import GarminTransientError
from .sync import SYNC_RETRY_DELAYS, scrub, sync_fit, wants_splits

log = logging.getLogger('garmin_worker')


def parse_history_window(start, end):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise ValueError('Use dates in YYYY-MM-DD format') from None
    if (first.isoformat(), last.isoformat()) != (start, end):
        raise ValueError('Use dates in YYYY-MM-DD format')
    if not first <= last < date.max or (last - first).days >= 366:
        raise ValueError('Use an ordered range of at most 366 inclusive days ending before 9999-12-31')
    return first, last


def read_garmin_window(client, start, end, sleep):
    # Finish pagination before counting absent rows or writing any repairs.
    for attempt in range(len(SYNC_RETRY_DELAYS) + 1):
        try:
            client.authenticate()
            rows, skipped = {}, 0
            for item in client.list_running(start.isoformat(), end.isoformat()):
                if not isinstance(item, dict):
                    skipped += 1
                    continue
                if not mapping.is_running(item):
                    continue
                row = mapping.to_row(item)
                if row is None:
                    skipped += 1
                elif start <= row['start_time_local'].date() <= end:
                    rows[row['garmin_activity_id']] = row
            return rows, skipped
        except GarminTransientError:
            if attempt == len(SYNC_RETRY_DELAYS):
                raise
            sleep(SYNC_RETRY_DELAYS[attempt])


def summary_changed(incoming, stored):
    for key, value in incoming.items():
        if key in ('distance_m', 'duration_s'):
            value = Decimal(str(value))
        if value != stored[key]:
            return True
    return False


def run_history(cfg, store, client, start, end, *, apply=False, sleep=time.sleep):
    report = {'mode': 'backfill' if apply else 'reconcile',
              'start_date': start.isoformat(), 'end_date': end.isoformat()}
    try:
        with store.runner_lock(cfg.runner_id) as acquired:
            if not acquired:
                return {**report, 'ok': False, 'error': 'another sync is running'}
            connection = store.get_connection(cfg.runner_id)
            if not connection or connection['status'] == 'paused':
                return {**report, 'ok': False, 'error': 'Garmin connection missing or paused'}
            incoming, skipped = read_garmin_window(client, start, end, sleep)
            stored = {row['garmin_activity_id']: row for row in
                      store.historical_activities(cfg.runner_id, start, end)}
            missing = incoming.keys() - stored.keys()
            stored_only = stored.keys() - incoming.keys()
            changed = {key for key in incoming.keys() & stored.keys()
                       if summary_changed(incoming[key], stored[key])}
            matched = incoming.keys() & stored.keys()
            report.update(garmin_runs=len(incoming), stored_runs=len(stored),
                          missing_from_store_window=len(missing), changed_summaries=len(changed),
                          stored_only=len(stored_only), stored_only_sample=sorted(stored_only)[:20],
                          skipped_garmin_items=skipped, inventory_complete=skipped == 0,
                          missing_fit=sum(not stored[key]['has_detail'] for key in matched),
                          missing_split_sets=sum(wants_splits(cfg, incoming[key]) and
                                                 not stored[key]['has_splits'] for key in matched))
            if skipped:
                return {**report, 'ok': False, 'error': 'Garmin returned unusable rows; inventory incomplete'}
            if not apply:
                return {**report, 'ok': True}
            report.update(new=0, updated=0, details=0, splits=0, detail_errors=0, split_errors=0,
                          split_write_errors=0)
            for key, row in incoming.items():
                if key in missing or key in changed:
                    activity_id, inserted = store.upsert_activity(cfg.runner_id, row)
                    report['new' if inserted else 'updated'] += 1
                else:
                    old = stored[key]
                    if old['has_detail'] and (old['has_splits'] or not wants_splits(cfg, row)):
                        continue
                    activity_id = old['id']
                sync_fit(cfg, store, client, row, activity_id, report)
            return {**report, 'ok': not (report['detail_errors'] or report['split_errors'])}
    except Exception as e:
        return {**report, 'ok': False, 'error': scrub(e, cfg.api_key, cfg.database_url)}
