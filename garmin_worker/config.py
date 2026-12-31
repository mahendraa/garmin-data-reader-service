"""Settings, read from environment variables only. Nothing secret is ever logged."""
import os
from dataclasses import dataclass


def _int(name, default, lo, hi):
    raw = os.environ.get(name, '').strip()
    value = int(raw) if raw else default
    if not lo <= value <= hi:
        raise SystemExit(f'{name} must be between {lo} and {hi}, got {value}')
    return value


def _required(*names):
    missing = [name for name in names if not os.environ.get(name, '').strip()]
    if missing:
        raise SystemExit('Missing environment variables: ' + ', '.join(missing))


def _stale_request_seconds():
    return _int('STALE_REQUEST_SECONDS', 900, 60, 86400)


@dataclass(frozen=True)
class HealthConfig:
    database_url: str
    runner_id: str
    max_sync_age_seconds: int
    max_pending_age_seconds: int
    stale_request_seconds: int

    @staticmethod
    def from_env():
        _required('DATABASE_URL', 'GARMIN_RUNNER_ID')
        interval = _int('SYNC_INTERVAL_MINUTES', 360, 15, 10080)
        poll = _int('POLL_SECONDS', 30, 5, 3600)
        return HealthConfig(
            database_url=os.environ['DATABASE_URL'].strip(),
            runner_id=os.environ['GARMIN_RUNNER_ID'].strip(),
            max_sync_age_seconds=_int('HEALTH_MAX_SYNC_AGE_SECONDS', 2 * interval * 60 + 300, 60, 2592000),
            max_pending_age_seconds=_int('HEALTH_MAX_PENDING_AGE_SECONDS', max(300, 4 * poll), 60, 86400),
            stale_request_seconds=_stale_request_seconds(),
        )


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
    stale_request_seconds: int = 900

    @staticmethod
    def from_env():
        _required('GARMIN_PERSONAL_API_KEY', 'DATABASE_URL', 'GARMIN_RUNNER_ID')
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
            stale_request_seconds=_stale_request_seconds(),
        )
