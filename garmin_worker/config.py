"""Settings, read from environment variables only. Nothing secret is ever logged."""
import os
from dataclasses import dataclass


def _int(name, default, lo, hi):
    raw = os.environ.get(name, '').strip()
    value = int(raw) if raw else default
    if not lo <= value <= hi:
        raise SystemExit(f'{name} must be between {lo} and {hi}, got {value}')
    return value


@dataclass(frozen=True)
class Config:
    api_key: str            # Garmin Personal API key (never stored in the database)
    database_url: str       # connects as the limited garmin_sync role, NOT service_role
    runner_id: str          # the one runner this key belongs to (phase 1: you)
    garmin_base: str
    backfill_days: int
    interval_minutes: int   # scheduled sync
    poll_seconds: int       # how often the queue is checked
    splits_mode: str        # candidates | all | none

    @staticmethod
    def from_env():
        missing = [k for k in ('GARMIN_PERSONAL_API_KEY', 'DATABASE_URL', 'GARMIN_RUNNER_ID') if not os.environ.get(k, '').strip()]
        if missing:
            raise SystemExit('Missing environment variables: ' + ', '.join(missing))
        base = os.environ.get('GARMIN_API_BASE', 'https://personal.connectapi.garmin.com').rstrip('/')
        if not base.startswith('https://') and not base.startswith('http://127.0.0.1') and not base.startswith('http://localhost'):
            raise SystemExit('GARMIN_API_BASE must be https')
        mode = os.environ.get('SPLITS_MODE', 'candidates').strip()
        if mode not in ('candidates', 'all', 'none'):
            raise SystemExit('SPLITS_MODE must be candidates, all or none')
        return Config(
            api_key=os.environ['GARMIN_PERSONAL_API_KEY'].strip(),
            database_url=os.environ['DATABASE_URL'].strip(),
            runner_id=os.environ['GARMIN_RUNNER_ID'].strip(),
            garmin_base=base,
            backfill_days=_int('BACKFILL_DAYS', 365, 1, 3650),
            interval_minutes=_int('SYNC_INTERVAL_MINUTES', 360, 15, 10080),
            poll_seconds=_int('POLL_SECONDS', 30, 5, 3600),
            splits_mode=mode,
        )
