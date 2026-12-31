"""Read-only health report for one configured runner."""
from contextlib import closing

from .store import Store, connect


def describe(snapshot):
    status = snapshot['status']
    last_synced = snapshot['last_synced_at']
    reasons = []
    if status is None:
        reasons.append('connection_missing')
    elif status == 'paused':
        reasons.append('sync_paused')
    else:
        if status == 'error':
            reasons.append('sync_failed')
        if last_synced is None:
            reasons.append('never_synced')
        elif snapshot['sync_stale']:
            reasons.append('sync_stale')
        if snapshot['overdue_pending_requests']:
            reasons.append('pending_requests_overdue')
        if snapshot['stale_running_requests']:
            reasons.append('running_requests_stale')

    return {
        'state': 'paused' if status == 'paused' else 'unhealthy' if reasons else 'healthy',
        'reasons': reasons,
        'last_success_at': last_synced.isoformat() if last_synced else None,
        'overdue_pending_requests': snapshot['overdue_pending_requests'],
        'stale_running_requests': snapshot['stale_running_requests'],
    }


def check(cfg):
    try:
        with closing(connect(cfg.database_url)) as conn, conn.transaction():
            conn.execute('SET TRANSACTION READ ONLY')
            conn.execute("SET LOCAL statement_timeout = '5s'")
            report = describe(Store(conn).health_snapshot(cfg))
    except Exception:
        # Connection and query errors may include deployment details.
        return 2, {'state': 'unavailable', 'reasons': ['database_check_failed']}
    return (0 if report['state'] == 'healthy' else 1), report
