import io
import json
import re
import subprocess
import sys
import threading
import zipfile
import http.server
import urllib.parse
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'running-tracker/tools/garmin-validate'))
from test_validate import make_fit      # synthetic FIT encoder (tested in the validate tool)

TOKEN = 'aaaaaaaaaaaaaaaa.bbbbbbbbbbbbbbbb.cccccccccccccccc'
KEY = 'SECRET-KEY-DO-NOT-LOG'


def item(i, typ='running', dist=3000.0, day='2026-12-01', hour=7):
    return {'activityId': i, 'activityType': {'typeKey': typ, 'typeId': 1, 'parentTypeId': 17},
            'startTimeLocal': f'{day} {hour:02d}:00:00', 'startTimeGMT': f'{day} {hour:02d}:00:00',
            'distance': dist, 'duration': dist / 3.0, 'movingDuration': dist / 3.0 - 5, 'elapsedDuration': dist / 3.0 + 9,
            'averageHR': 151.0, 'maxHR': 177.0, 'lapCount': 4, 'fastestSplit_1000': 280.5, 'eventType': {'typeKey': 'uncategorized'},
            'ownerFullName': 'PRIVATE NAME', 'locationName': 'PRIVATE PLACE', 'startLatitude': 12.34, 'startLongitude': 56.78,
            'ownerProfileImageUrlLarge': 'https://example.invalid/me.png', 'activityName': 'Morning Run in PRIVATE PLACE'}


class Mock(http.server.BaseHTTPRequestHandler):
    state = {}

    def log_message(self, *a):
        pass

    def _send(self, code, body=b'', ctype='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        s = self.state
        s['token_calls'] = s.get('token_calls', 0) + 1
        if s.get('token_fail'):
            return self._send(401, b'{"error":"bad key"}')
        if self.headers.get('Authorization') != 'ApiKey ' + KEY:
            return self._send(401, b'nope')
        self._send(200, TOKEN.encode(), 'text/plain')

    def do_GET(self):
        s = self.state
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            return self._send(401, b'no token')
        if u.path.endswith('/activities/search/activities'):
            s.setdefault('searches', []).append(q)
            if s.get('search_failures', 0):
                s['search_failures'] -= 1
                return self._send(503, b'temporarily unavailable')
            if s.get('rate_limit_once') and not s.get('rate_limited'):
                s['rate_limited'] = True
                return self._send(429, b'slow down')
            if int(q.get('limit', 99)) > 99:
                return self._send(500, b'too many')
            rows = [r for r in s['items'] if q['startDate'] <= str(r.get('startTimeLocal', '9999'))[:10] <= q['endDate']
                    or 'startTimeLocal' not in r]   # Garmin may also return odd items and a cycling item: the worker must filter
            start, limit = int(q.get('start', 0)), int(q.get('limit', 99))
            return self._send(200, json.dumps(rows[start:start + limit]).encode())
        m = re.search(r'/download-service/files/activity/(\d+)$', u.path)
        if m:
            aid = int(m.group(1))
            s.setdefault('downloads', []).append(aid)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as z:
                if aid in s.get('bad_fit', ()):
                    z.writestr(f'{aid}_ACTIVITY.fit', b'this is not a fit file')
                else:
                    z.writestr(f'{aid}_ACTIVITY.fit', make_fit(pace_s_per_km=s.get('pace', {}).get(aid, 300.0), km=s['fit_km'][aid]))
            return self._send(200, buf.getvalue(), 'application/x-zip-compressed')
        self._send(404, b'')


def start_mock(state):
    Mock.state = state
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'


# ---- psycopg stand-in for tests: runs each statement through psql as the garmin_sync login ----
_ISO = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d')


def _lit(v):
    if v is None:
        return 'NULL'
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, datetime):
        return "'" + v.isoformat(sep=' ') + "'"
    return "'" + str(v).replace("'", "''") + "'"


class PsqlCursor:
    def __init__(self, conn):
        self.conn, self.description, self.rows = conn, None, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        sql = re.sub(r'%\((\w+)\)s', lambda m: _lit((params or {})[m.group(1)]), sql)
        returns = sql.lstrip().lower().startswith('select') or ' returning ' in sql.lower()
        if returns:
            sql = f"with q as ({sql}) select coalesce(json_agg(row_to_json(q)), '[]'::json) from q"
        p = subprocess.run(['psql', '-h', '/tmp', '-p', str(self.conn.port), '-U', 'garmin_sync', '-d', 't', '-At',
                            '-v', 'ON_ERROR_STOP=1', '-c', sql], capture_output=True, text=True,
                           env={'PATH': '/usr/lib/postgresql/16/bin:/usr/bin:/bin'})
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip().splitlines()[0] if p.stderr.strip() else 'psql failed')
        self.rows, self.description = [], None
        if returns:
            data = json.loads(p.stdout.strip().splitlines()[0])
            for r in data:
                for k, v in r.items():
                    if isinstance(v, str) and _ISO.match(v):
                        r[k] = datetime.fromisoformat(v)
            self.rows, self.description = data, True

    def fetchall(self):
        return self.rows


class PsqlConn:
    closed = False

    def __init__(self, port):
        self.port = port

    def cursor(self):
        return PsqlCursor(self)

    def close(self):
        pass
