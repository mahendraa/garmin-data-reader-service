import argparse
import logging
import signal
import time

from .config import Config
from .garmin_client import GarminClient
from .store import Store, connect
from .sync import run_sync


def main():
    ap = argparse.ArgumentParser(prog='garmin_worker')
    ap.add_argument('--once', action='store_true', help='run one sync and exit')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    cfg = Config.from_env()
    stop = {'now': False}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.update(now=True))

    def one_pass():
        client = GarminClient(cfg.garmin_base, cfg.api_key)
        conn = connect(cfg.database_url)
        try:
            return run_sync(cfg, Store(conn), client)
        finally:
            conn.close()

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
                    due = bool(Store(conn).pending_requests(cfg.runner_id))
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
