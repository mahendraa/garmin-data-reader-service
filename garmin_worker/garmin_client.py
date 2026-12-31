"""Talks to the Garmin Personal API. Verified against the real API on 2026-12-24:
the key is exchanged for a 24 h plain-text token, activity search pages at most 99."""
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

PAGE_LIMIT = 99          # limit=200 returns HTTP 500
TOKEN_PATH = '/personalapitoken-service/personal-api/personal-api-key/token'
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*$')


class GarminAuthError(Exception):
    """The key was rejected or expired. The user has to create a new key."""


class GarminError(Exception):
    pass


class GarminTransientError(GarminError):
    """The upstream request still failed after its HTTP retry budget."""


def extract_token(body, ctype=''):
    text = body.decode('utf-8', 'replace').strip()
    if _TOKEN_RE.match(text):
        return text
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if isinstance(obj, str) and _TOKEN_RE.match(obj.strip()):
        return obj.strip()
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if isinstance(v, str) and 'token' in k.lower() and v.strip():
                    return v.strip()
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    raise GarminError('token response had no token')


class GarminClient:
    def __init__(self, base, api_key, pause_s=0.5, sleep=time.sleep, max_attempts=4):
        self.base, self._key, self.pause_s, self._sleep, self.max_attempts = base, api_key, pause_s, sleep, max_attempts
        self._token = None

    def _request(self, method, path, headers, query=None, accept_codes=(200,)):
        url = self.base + path + ('?' + urllib.parse.urlencode(query) if query else '')
        for attempt in range(1, self.max_attempts + 1):
            self._sleep(self.pause_s)
            req = urllib.request.Request(url, method=method, data=b'' if method == 'POST' else None,
                                         headers={'User-Agent': 'garmin-service/0.1', **headers})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, dict(r.headers), r.read()
            except urllib.error.HTTPError as e:
                code = e.code
                e.close()
                if code in (401, 403):
                    raise GarminAuthError(f'Garmin rejected the credentials (HTTP {code})')
                if code == 429 or code >= 500:
                    if attempt < self.max_attempts:
                        retry_after = e.headers.get('Retry-After') if e.headers else None
                        wait = int(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt * 2
                        self._sleep(min(wait, 120))
                        continue
                    raise GarminTransientError(f'Garmin returned HTTP {code} for {path}')
                raise GarminError(f'Garmin returned HTTP {code} for {path}')
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt < self.max_attempts:
                    self._sleep(2 ** attempt)
                    continue
                raise GarminTransientError(f'Could not reach Garmin: {getattr(e, "reason", e)}')
        raise GarminError('unreachable')

    def authenticate(self):
        """Fresh token every run: tokens last 24 h and there is no refresh token."""
        try:
            status, headers, body = self._request('POST', TOKEN_PATH, {'Authorization': 'ApiKey ' + self._key})
        except GarminAuthError:
            raise GarminAuthError('Garmin rejected the API key. It may have expired; create a new one.')
        self._token = extract_token(body, headers.get('Content-Type', ''))

    def _auth(self, **extra):
        if not self._token:
            raise GarminError('not authenticated')
        return {'Authorization': 'Bearer ' + self._token, **extra}

    def list_running(self, start_date, end_date):
        """Yield activity summaries (dicts) for running activities, oldest page last, newest first."""
        offset = 0
        while True:
            _, _, body = self._request('GET', '/activitylist-service/activities/search/activities', self._auth(), {
                'start': offset, 'limit': PAGE_LIMIT, 'activityType': 'running',
                'startDate': start_date, 'endDate': end_date})
            page = json.loads(body.decode('utf-8') or '[]')
            if not isinstance(page, list):
                raise GarminError('unexpected activity list response')
            for item in page:
                yield item
            if len(page) < PAGE_LIMIT:
                return
            offset += PAGE_LIMIT

    def download_fit(self, activity_id):
        _, _, body = self._request('GET', f'/download-service/files/activity/{int(activity_id)}',
                                   self._auth(Accept='application/x-zip-compressed'))
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            names = [n for n in z.namelist() if n.lower().endswith('.fit')]
            if not names:
                raise GarminError('download had no .fit file')
            info = z.getinfo(names[0])
            if info.file_size > 50 * 1024 * 1024:
                raise GarminError('FIT file unexpectedly large')
            return z.read(names[0])
