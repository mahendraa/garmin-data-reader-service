import argparse
import json
import logging
import signal
import time

from .config import Config, HealthConfig
from .garmin_client import GarminClient
from .health import check
from .store import Store, connect
from .history import parse_history_window, run_history
from .sync import run_sync


def main():
    ap = argparse.ArgumentParser(prog='garmin_worker')
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument('--once', action='store_true', help='run one sync and exit')
    mode.add_argument('--health-check', action='store_true', help='report sync and queue health without writing')
    mode.add_argument('--backfill', nargs=2, metavar=('START', 'END'), help='repair an inclusive historical date range')
    mode.add_argument('--reconcile', nargs=2, metavar=('START', 'END'), help='compare an inclusive range without writing')
    args = ap.parse_args()
    if args.health_check:
        code, report = check(HealthConfig.from_env())
        print(json.dumps(report, sort_keys=True))
        raise SystemExit(code)
    history = args.backfill or args.reconcile
    if history:
        try:
            history = parse_history_window(*history)
        except ValueError as e:
            ap.error(str(e))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    cfg = Config.from_env()
    stop = {'now': False}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.update(now=True))

    def one_pass():
        client = GarminClient(cfg.garmin_base, cfg.api_key)
        conn = connect(cfg.database_url)
        try:
            if history:
                return run_history(cfg, Store(conn), client, *history, apply=args.backfill is not None)
            return run_sync(cfg, Store(conn), client)
        finally:
            conn.close()

    if history:
        result = one_pass()
        print(json.dumps(result, sort_keys=True))
        raise SystemExit(0 if result.get('ok') else 1)
    if args.once:
        raise SystemExit(0 if one_pass().get('ok') else 1)

    last_run = 0.0
    logging.info('worker started: scheduled every %s min, queue checked every %s s', cfg.interval_minutes, cfg.poll_seconds)
    while not stop['now']:
        due = time.monotonic() - last_run >= cfg.interval_minutes * 60
        try:
            if not due:
                conn = connect(cfg.database_url)
                try:
                    due = bool(Store(conn).pending_requests(cfg.runner_id, cfg.stale_request_seconds))
                finally:
                    conn.close()
            if due:
                one_pass()
                last_run = time.monotonic()
        except Exception as e:
            logging.error('loop error: %s', str(e).replace(cfg.database_url, '***')[:200])
            time.sleep(min(cfg.poll_seconds * 4, 300))
        for _ in range(cfg.poll_seconds):
            if stop['now']:
                break
            time.sleep(1)


if __name__ == '__main__':
    main()
