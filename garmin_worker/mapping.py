"""Turns Garmin's activity JSON into a row. Only a short whitelist is kept: no name, profile
picture, place name or coordinates, which Garmin includes in the raw response."""
from datetime import datetime

RAW_KEYS = ('movingDuration', 'elapsedDuration', 'lapCount', 'fastestSplit_1000', 'fastestSplit_5000', 'eventType')


def _hr(v):
    try:
        v = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    return v if 30 <= v <= 240 else None


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f >= 0 else None


def type_key(item):
    t = item.get('activityType')
    return (t.get('typeKey') if isinstance(t, dict) else None) or 'unknown'


def is_running(item):
    return 'running' in type_key(item).lower()


def to_row(item):
    """Returns a dict for the activities table, or None when the item is unusable."""
    try:
        gid = int(item['activityId'])
        start = datetime.strptime(str(item['startTimeLocal'])[:19], '%Y-%m-%d %H:%M:%S')
    except (KeyError, ValueError, TypeError):
        return None
    dist, dur = _num(item.get('distance')), _num(item.get('duration'))
    if dist is None or dur is None:
        return None
    raw = {}
    for k in RAW_KEYS:
        v = item.get(k)
        if isinstance(v, (int, float, str)) and not isinstance(v, bool):
            raw[k] = v
    return {'garmin_activity_id': gid, 'activity_type': type_key(item)[:40], 'start_time_local': start,
            'distance_m': round(dist, 1), 'duration_s': round(dur, 1),
            'avg_hr': _hr(item.get('averageHR')), 'max_hr': _hr(item.get('maxHR')), 'raw': raw}


def is_time_trial_candidate(distance_m):
    """Long enough to hold 5 or 10 whole kilometres, but not a much longer run."""
    return 5000 <= distance_m < 5600 or 10000 <= distance_m < 10800
