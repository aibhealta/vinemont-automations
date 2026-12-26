#!/usr/bin/env python3
"""Copy Readest Cloud books into a library, without changing cloud state."""
import argparse
import fcntl
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = 'https://web.readest.com'
EXTENSIONS = {'EPUB': 'epub', 'PDF': 'pdf', 'CBZ': 'cbz'}
MAX_BYTES = 512 * 1024 * 1024


class RemoteError(Exception):
    def __init__(self, status, code='request_failed'):
        self.status, self.code = status, code
        super().__init__(f'Readest request failed (HTTP {status}, {code})')


def request(url, payload=None, headers=None):
    req = urllib.request.Request(url, data=None if payload is None else json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read()).get('error', 'request_failed')
        except (ValueError, AttributeError):
            code = 'request_failed'
        # Never log response bodies, URLs, tokens or credentials.
        if not isinstance(code, str) or not re.fullmatch(r'[a-z_]{1,60}', code):
            code = 'request_failed'
        raise RemoteError(exc.code, code) from None
    except urllib.error.URLError:
        raise RuntimeError('Readest connection failed') from None


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.readest-')
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def login(session_path):
    code = request(BASE + '/api/crosspoint/device/code', {})
    print('Approve this importer in your Readest account:')
    print(code['verification_uri_complete'], flush=True)
    deadline = time.monotonic() + code['expires_in']
    while time.monotonic() < deadline:
        try:
            session = request(BASE + '/api/crosspoint/device/token',
                              {'device_code': code['device_code'], 'grant': 'session'})
            if not session.get('refresh_token') or not session.get('user', {}).get('id'):
                raise RuntimeError('Readest returned an incomplete session')
            save(session_path, session)
            print('Importer authorized; session saved with owner-only permissions.')
            return
        except RemoteError as exc:
            if exc.code != 'authorization_pending':
                raise
        time.sleep(max(5, code['interval']))
    raise RuntimeError('Readest approval expired; run login again')


def refresh(session_path):
    session = json.loads(session_path.read_text())
    if session.get('expires_at', 0) > time.time() + 120:
        return session
    # Use the KOReader client settings directly. Readest's web bootstrap is executable JS.
    config = json.loads((Path(__file__).resolve().parents[1] / 'config/readest-import-auth.json').read_text())
    url = config['supabaseUrl'].rstrip('/')
    if not url.startswith('https://'):
        raise RuntimeError('Readest authentication requires HTTPS')
    renewed = request(url + '/auth/v1/token?grant_type=refresh_token',
                      {'refresh_token': session['refresh_token']},
                      {'apikey': config['supabaseAnonKey']})
    if renewed.get('user', {}).get('id') != session['user']['id']:
        raise RuntimeError('Refreshed session belongs to a different account')
    if not renewed.get('refresh_token') or not renewed.get('access_token'):
        raise RuntimeError('Readest returned an incomplete refreshed session')
    # Persist rotating refresh tokens before any further network request.
    save(session_path, renewed)
    return renewed


def book_path(book):
    digest = book.get('book_hash', '')
    if not re.fullmatch(r'[0-9a-fA-F]{16,128}', digest):
        raise ValueError('Unexpected Readest book hash')
    ext = EXTENSIONS[book['format']]
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', '_', book.get('title') or 'Book')
    title = title.strip(' .')[:80] or 'Book'
    return f'{title} [{digest}].{ext}'


def download(url, destination):
    if urllib.parse.urlsplit(url).scheme != 'https':
        raise RuntimeError('Book download requires HTTPS')
    fd, temporary = tempfile.mkstemp(prefix='.readest-', suffix='.part', dir=destination.parent)
    digest, size = hashlib.sha256(), 0
    try:
        # Signed storage URLs need no Readest Authorization header.
        with os.fdopen(fd, 'wb') as output, urllib.request.urlopen(url, timeout=120) as response:
            if urllib.parse.urlsplit(response.url).scheme != 'https':
                raise RuntimeError('Book download redirected away from HTTPS')
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                size += len(block)
                if size > MAX_BYTES:
                    raise RuntimeError('Book exceeds 512 MiB download limit')
                output.write(block)
                digest.update(block)
            output.flush()
            os.fsync(output.fileno())
        if not size:
            raise RuntimeError('Empty book download')
        # Hard-link publication is atomic and refuses to overwrite existing files.
        os.chmod(temporary, 0o644)
        os.link(temporary, destination)
        return {'sha256': digest.hexdigest(), 'bytes': size, 'filename': destination.name}
    except urllib.error.URLError:
        raise RuntimeError('Book download failed') from None
    finally:
        os.unlink(temporary)


def run(session_path, state_path, destination, dry_run=False):
    session = refresh(session_path)
    headers = {'Authorization': 'Bearer ' + session['access_token']}
    records = request(BASE + '/api/sync?type=books&since=0', headers=headers).get('books')
    if not isinstance(records, list):
        raise RuntimeError('Unexpected Readest library response')
    state = json.loads(state_path.read_text()) if state_path.exists() else {'books': {}}
    user_id = session['user']['id']
    if state.get('user_id', user_id) != user_id:
        raise RuntimeError('Import state belongs to a different account')
    state['user_id'] = user_id
    imported, pending, failures = 0, 0, 0
    for book in records:
        if book.get('deleted_at') or book.get('format') not in EXTENSIONS or not book.get('uploaded_at'):
            continue
        if book.get('user_id') != user_id:
            raise RuntimeError('Library contains a book for a different account')
        digest = book.get('book_hash', '')
        if digest in state['books']:
            continue
        pending += 1
        if dry_run:
            continue
        try:
            target = destination / book_path(book)
            file_key = f'{user_id}/Readest/Books/{digest}/{digest}.{EXTENSIONS[book["format"]]}'
            signed = request(BASE + '/api/storage/download?' + urllib.parse.urlencode({'fileKey': file_key}),
                             headers=headers)
            state['books'][digest] = download(signed['downloadUrl'], target)
            save(state_path, state)
            imported += 1
        except (RemoteError, RuntimeError, OSError, ValueError, KeyError):
            # No cursor advancement: a missing/not-yet-uploaded file is retried next run.
            failures += 1
    summary = {'imported': imported, 'pending': pending, 'failed': failures, 'dry_run': dry_run}
    print(json.dumps(summary))
    if failures:
        raise RuntimeError(f'{failures} book imports failed; existing files preserved; retry next run')
    return summary


def write_result(path, status, count, message):
    save(path, {
        'schema': 'aerie.automation.result.v1',
        'automation_id': 'readest-import',
        'execution_id': os.environ.get('RD_JOB_EXECID', 'manual'),
        'status': status,
        'completed_at': dt.datetime.now(dt.timezone.utc).isoformat(),
        'summary': {'label': 'New books', 'value': str(count)},
        'blocks': [{'type': 'message', 'title': 'Book import', 'text': message}],
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['login', 'sync'])
    parser.add_argument('--session', required=True, type=Path)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--destination', type=Path)
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--result', type=Path)
    args = parser.parse_args()
    if args.command == 'sync' and (not args.state or not args.destination):
        parser.error('sync requires --state and --destination')
    os.umask(0o077)
    args.session.parent.mkdir(parents=True, exist_ok=True)
    with open(str(args.session) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == 'login':
            login(args.session)
        else:
            if not args.destination.is_dir():
                raise RuntimeError('Destination directory must already exist')
            try:
                summary = run(args.session, args.state, args.destination, args.dry_run)
            except Exception:
                if args.result:
                    write_result(args.result, 'failure', 0,
                                 'Import failed; see execution log. Existing files are preserved.')
                raise
            if args.result:
                write_result(args.result, 'success', summary['imported'],
                             'Readest Cloud files copied to Stump watched folder. '
                             'Reading progress remains managed by Readest.')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Some stdlib exceptions contain signed URLs; do not print their messages.
        print(str(exc) if isinstance(exc, (RemoteError, RuntimeError)) else
              f'Importer failed ({type(exc).__name__}); check configuration', file=sys.stderr)
        sys.exit(1)
