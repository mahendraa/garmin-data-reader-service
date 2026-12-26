"""Decode all data messages from a Garmin FIT activity into portable JSON.

FIT field names, scaled values and units come from fitdecode's FIT profile. The
result keeps every message (including developer fields) so consumers can analyze
all data recorded by the watch without making the tracker UI load it by default.
"""
import io
import math
from datetime import date, datetime

import fitdecode


def _json_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return {'encoding': 'hex', 'value': value.hex()}
    if isinstance(value, (list, tuple)):
        return [_json_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_value(v) for k, v in value.items()}
    return str(value)


def decode(data):
    """Return all decoded FIT data messages with field names, units and values."""
    messages = []
    with fitdecode.FitReader(io.BytesIO(data)) as reader:
        for frame in reader:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            fields = []
            for field in frame.fields:
                fields.append({
                    'name': field.name,
                    'value': _json_value(field.value),
                    'units': field.units,
                })
            messages.append({'type': frame.name, 'fields': fields})
    if not messages:
        raise ValueError('FIT file contained no data messages')
    return {'format': 'fit', 'decoder': 'fitdecode', 'messages': messages}
