#!/usr/bin/env python3
"""Ask the icloud-photos container to back up new iCloud Photos, for every account.

Rundeck runs this daily and on demand from Aerie's Run button. It is the
backup's scheduler; the container also runs on its own if no request arrives for
26 hours, so a Rundeck outage does not stop backups.

Rundeck can't exec into the container, so this drops a request into the folder
both share (host /mnt/user/appdata/automations/icloud-photos-sync). The
container's runner (myserver icloud-photos/run-requests.sh) adopts it into a
run that backs up every Apple account (the family) in turn, each into its own
folder, writes each account's log next to it and answers with the outcome.
This script relays both, waits for the upload sidecar's Immich pass and
publishes the Aerie result.

The card shows one line per configured account from its latest pass
(state/accounts/<name>/last-run.json) and its Immich upload (state/immich.json),
so it stays complete even when this run ends early.

When Apple's session for an account has expired, the runner sets that
account aside. Scheduled runs never open a sign-in page (Apple would prompt
the person's devices unannounced); the card says to click Run. A Run click
(Rundeck executionType "user") asks for one: after the other accounts are
backed up the runner holds a sign-in page for up to an hour, and this script
fails at once with a link naming whose page it is, but only when Apple wants a
password or 2FA code. When only the web access approval on the iPhone is
missing, it waits and reports how the backup ended. A small history file
(state/history.json) records the last success and when the current failing
streak began; "still downloading" counts as neither.
"""
import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo('America/New_York')
except Exception:  # pragma: no cover - zoneinfo/tzdata missing
    LOCAL_TZ = datetime.timezone.utc

AUTOMATION_ID = 'icloud-photos-sync'
ROOT = Path('/opt/automations') / AUTOMATION_ID
SIGN_IN_URL = 'https://icloud.example.com'
PICKUP_TIMEOUT_S = 120
STALE_HEARTBEAT_S = 120
TOTAL_TIMEOUT_S = 60 * 60
IMMICH_TIMEOUT_S = 5 * 60
IMMICH_STALE_S = 26 * 3600      # the uploader passes at least daily
IMMICH_BEAT_S = 15 * 60         # its heartbeat during a long pass
POLL_S = 3

FAILURE_TITLES = {
    'sign_in_needed': 'Sign-in needed',
    'web_access_off': 'iCloud web access is off',
    'approval_timeout': 'Web access not approved',
    'apple_id_changed': 'Apple ID changed',
    'bad_account_file': 'Account file ignored',
    'not_configured': 'No Apple account configured',
    'not_set_up': 'Not set up',
    'not_picked_up': 'Container not running',
    'interrupted': 'Run interrupted',
    'stalled': 'Backup stalled',
    'missing_result': 'Not backed up this run',
    'immich_failed': 'Immich upload failed',
    'immich_stale': 'Immich uploader not running',
}

# icloudpd states in which someone has to use the sign-in page.
PAGE_STATES = ('need_password', 'need_mfa')

# Log lines that explain a failed pass better than its exit code.
LOG_REASONS = [
    ('web_access_off', 'Web access to iCloud data is disabled'),
    ('approval_timeout', 'Timed out waiting for the iCloud web access approval'),
]


class SyncError(Exception):
    def __init__(self, reason, message, account=None, sign_in_open=None):
        super().__init__(message)
        self.reason = reason
        self.account = account
        self.sign_in_open = sign_in_open


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_iso(text):
    try:
        return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return None


def human_time(text):
    when = parse_iso(text)
    if when is None:
        return text or 'unknown'
    return when.astimezone(LOCAL_TZ).strftime('%b %-d, %-I:%M %p %Z')


def human_epoch(value):
    try:
        when = datetime.datetime.fromtimestamp(int(value), datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return 'never'
    return human_time(when.strftime('%Y-%m-%dT%H:%M:%SZ'))


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, prefix='.', suffix='.tmp',
                                     delete=False) as handle:
        json.dump(data, handle, indent=2)
        temp = handle.name
    os.chmod(temp, 0o644)
    os.replace(temp, path)


def read_json(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def update_history(path, ok, reason, completed_at):
    """Record this run; return the history as it stands after it."""
    history = read_json(path) or {}
    previous_failures = int(history.get('consecutive_failures') or 0)
    if ok:
        history.update(last_success_at=completed_at, consecutive_failures=0,
                       failing_since=None, last_failure_reason=None,
                       recovered_after=previous_failures or None)
    else:
        history.update(consecutive_failures=previous_failures + 1,
                       failing_since=history.get('failing_since') or completed_at,
                       last_failure_reason=reason, recovered_after=None)
    atomic_json(path, history)
    return history


def request_id():
    raw = os.environ.get('RD_JOB_EXECID', '')
    if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', raw):
        return raw
    return 'manual-' + str(int(time.time()))


def wants_sign_in():
    """A Run click (Rundeck executionType "user") may open sign-in pages. Unknown
    counts as scheduled, so a missing variable never opens them unattended."""
    return os.environ.get('RD_JOB_EXECUTIONTYPE', 'scheduled') == 'user'


def configured(state):
    """Account names from the runner's last scan, or None before its first run."""
    data = read_json(state / 'accounts.json')
    return None if data is None else [str(a) for a in data.get('accounts') or []]


def waiting_accounts(state):
    """Configured accounts marked as needing sign-in, in name order."""
    names = configured(state)
    marked = sorted(p.parent.name for p in (state / 'accounts').glob('*/sign-in-needed'))
    return [n for n in marked if names is None or n in names]


def sign_in_message(accounts, open_for=None):
    if open_for:
        others = [a for a in accounts if a != open_for]
        text = (f'A sign-in page for {open_for} is up at {SIGN_IN_URL} for up to an hour. It '
                f"names the Apple ID it wants: enter that password, then the 2FA code from "
                f"{open_for}'s iPhone, then approve the iCloud web access request on the "
                'iPhone (it asks up to 5 times, 2 minutes each). Their backup runs right after.')
        if others:
            text += f" Also waiting: {', '.join(others)}; click Run again for them afterwards."
        return text
    who = ', '.join(accounts) or 'an account'
    return (f'Apple needs {who} to sign in again. When they '
            f'can, click Run here: once the other accounts are backed up, a sign-in page comes '
            f'up at {SIGN_IN_URL} for an hour. Scheduled runs never open it.')


def prune_responses(responses, keep_s=7 * 24 * 3600, now=time.time):
    """Drop answers to requests whose job gave up (e.g. sign-in waits)."""
    for path in responses.glob('*.json'):
        try:
            if now() - path.stat().st_mtime > keep_s:
                path.unlink()
        except OSError:
            pass


def request_sync(root, rid, clock=time.monotonic, sleep=time.sleep, out=sys.stdout,
                 pickup_timeout=PICKUP_TIMEOUT_S, total_timeout=TOTAL_TIMEOUT_S, wall=time.time,
                 sign_in=False):
    """Drop a request, stream the run's logs and return its outcome."""
    state = root / 'state'
    requests, responses = state / 'requests', state / 'responses'
    if not requests.is_dir() or not os.access(requests, os.W_OK):
        raise SyncError('not_set_up',
                        f'{requests} is missing or not writable. Deploy the icloud-photos '
                        'stack (its runner creates this folder and hands it to Rundeck).')
    prune_responses(responses)
    request = requests / f'{rid}.json'
    response = responses / f'{rid}.json'
    atomic_json(request, {'requested_at': now_iso(), 'sign_in': sign_in})
    print(f'Requested a backup run from icloud-photos ({request.name}).', file=out, flush=True)

    started = clock()
    log_path, printed, announced = None, 0, None

    def stream():
        nonlocal printed
        if log_path is None or not log_path.exists():
            return
        text = log_path.read_text(errors='replace')
        if len(text) > printed:
            out.write(text[printed:])
            out.flush()
            printed = len(text)

    while True:
        active = read_json(state / 'active.json')
        ours = bool(active) and rid in (active.get('requests') or [])
        if ours:
            run_log = state / str(active.get('log', ''))
            if run_log != log_path and run_log.parent == state / 'logs':
                stream()
                log_path, printed = run_log, 0
                print(f"--- run {active.get('run_id')}, {active.get('account')}: "
                      f"{active.get('mode')} pass ({active.get('phase')} phase) ---",
                      file=out, flush=True)
                announced = active.get('run_id')
        stream()
        if response.exists():
            outcome = read_json(response) or {'status': 'failure', 'reason': 'error',
                                              'message': 'Unreadable response from icloud-photos.'}
            stream()
            try:
                response.unlink()
            except OSError:
                pass
            for entry in outcome.get('accounts') or []:
                entry['log_tail'] = log_tail(state / str(entry.get('log', '')), state / 'logs')
            return outcome

        # A run (ours, or one ours is queued behind) is holding a sign-in page that
        # someone must use. Any other state (starting, or waiting for the iPhone's
        # web access approval) can still end in a backup: keep waiting.
        if active and active.get('phase') == 'signin' \
                and active.get('page_state', PAGE_STATES[0]) in PAGE_STATES \
                and active.get('waiting_for_sign_in_since') and (ours or request.exists()):
            who = active.get('account')
            waiting = waiting_accounts(state) or [who]
            text = sign_in_message(waiting, who)
            if not ours:
                text += ' This backup run starts once that page closes.'
            raise SyncError('sign_in_needed', text, ', '.join(waiting), sign_in_open=who)

        elapsed = clock() - started
        if request.exists() and elapsed > pickup_timeout:
            busy = active and wall() - float(active.get('heartbeat') or 0) < STALE_HEARTBEAT_S
            if not busy:
                try:
                    request.unlink()
                except FileNotFoundError:
                    continue                      # adopted just now
                raise SyncError('not_picked_up',
                                f'icloud-photos did not pick up the request within '
                                f'{pickup_timeout // 60} minutes. Check that the icloud-photos '
                                'container is running (Dockhand stack icloud-photos).')
        if elapsed > total_timeout:
            waiting = waiting_accounts(state)
            if waiting:
                text = (f"{', '.join(waiting)} must sign in again. The other accounts are still "
                        'downloading; the sign-in page comes up once they finish.'
                        if sign_in else sign_in_message(waiting))
                raise SyncError('sign_in_needed', text, ', '.join(waiting))
            return {'status': 'success', 'reason': 'still_running', 'run_id': announced,
                    'message': (f'Still downloading after {total_timeout // 60} minutes '
                                f"({(active or {}).get('account', 'unknown')} now). It keeps "
                                'running; this is normal for a first backup.')}
        sleep(POLL_S)


def wait_for_immich(root, run_id, clock=time.monotonic, sleep=time.sleep,
                    timeout=IMMICH_TIMEOUT_S):
    """The upload sidecar's pass for `run_id`, or None if it has not finished in time."""
    started = clock()
    while True:
        immich = read_json(root / 'state' / 'immich.json')
        if immich and immich.get('after_run') == run_id:
            return immich
        if clock() - started > timeout:
            return None
        sleep(POLL_S)


def immich_stale(state, now=time.time):
    """Why the upload sidecar looks stopped, or None while it is working."""
    beat = read_json(state / 'immich-active.json') or {}
    try:
        if now() - float(beat.get('heartbeat') or 0) < IMMICH_BEAT_S:
            return None
    except (TypeError, ValueError):
        pass
    done = parse_iso((read_json(state / 'immich.json') or {}).get('completed_at'))
    if done and now() - done.timestamp() < IMMICH_STALE_S:
        return None
    since = f"since {human_time(done.strftime('%Y-%m-%dT%H:%M:%SZ'))}" if done else 'yet'
    return (f'The backup succeeded, but the Immich upload sidecar has not finished a pass {since}. '
            'Check the icloud-photos-upload container (Dockhand stack icloud-photos) and its log.')


def apply_immich(outcome, immich):
    """Fold the Immich upload pass into a successful backup outcome."""
    outcome['immich'] = immich
    if outcome.get('status') == 'success' and immich and immich.get('status') == 'failure':
        outcome.update(status='failure', reason='immich_failed',
                       message=('The backup succeeded, but new files were not uploaded to '
                                f"Immich. {immich.get('message')} They are uploaded on the next "
                                'pass after this is fixed.'))
    return outcome


def log_tail(path, logs_dir, limit=5):
    """The last ERROR lines of an account's log, for the result card."""
    if path.parent != logs_dir or not path.is_file():
        return []
    lines = [line.strip() for line in path.read_text(errors='replace').splitlines()
             if ' ERROR ' in line]
    return lines[-limit:]


def account_message(entry):
    reason = entry.get('reason')
    if reason == 'web_access_off':
        return ('Turn on Settings > [their name] > iCloud > "Access iCloud Data on the Web" on '
                "that person's iPhone, then click Run.")
    if reason == 'approval_timeout':
        return ("The iCloud web access request on that person's iPhone was not approved in "
                'time. Click Run when they can approve it, or approve it at the next daily run.')
    if reason == 'sign_in_needed':
        return ('Needs to sign in again: click Run when they can, then open '
                f'{SIGN_IN_URL} once the other accounts are backed up.')
    if reason == 'stalled':
        return ('icloudpd made no progress for 3 hours and was stopped; the next run carries on. '
                'If it repeats, see the run log in this execution.')
    if reason == 'apple_id_changed':
        return ('Its account file now holds a different Apple ID than the one this backup '
                'folder belongs to, so it was not backed up. Fix the file, or if a new Apple ID '
                'is intended, use a new name (or delete state/accounts/<name>/apple-id).')
    return (f"icloudpd exited with code {entry.get('exit_code', '?')}. See the run log in this "
            'execution.')


def classify(outcome):
    """Give each failed account a specific reason from its log; sum up the run."""
    if 'accounts' not in outcome:
        return outcome
    failed = []
    for entry in outcome['accounts']:
        if entry.get('status') == 'success':
            continue
        text = '\n'.join(entry.get('log_tail') or [])
        for reason, needle in LOG_REASONS:
            if needle in text:
                entry['reason'] = reason
                break
        entry['message'] = account_message(entry)
        failed.append(entry)
    notes = [f"{e['account']}: {e['message']}" for e in failed]
    for bad in outcome.get('rejected') or []:
        notes.append(f"Ignored account file {bad.get('file')}: {bad.get('reason')}.")
    if failed:
        outcome.update(status='failure', reason=failed[0].get('reason', 'unknown'))
    elif outcome.get('rejected'):
        outcome.update(status='failure', reason='bad_account_file')
    if notes:
        outcome['message'] = ' '.join(notes)
    return outcome


def read_accounts(state):
    """{name: last-run.json} for the configured accounts (all, before the first scan)."""
    names = configured(state)
    found = {}
    for path in sorted((state / 'accounts').glob('*/last-run.json')):
        data = read_json(path)
        if data and (names is None or path.parent.name in names):
            found[path.parent.name] = data
    return found


def immich_line(entry):
    if entry.get('status') == 'skipped':
        return 'not uploaded (no Immich key)'
    if entry.get('status') != 'success':
        return 'failed: ' + str(entry.get('message', ''))[:160]
    totals = entry.get('totals') or {}
    user = f" → {entry['immich_user']}" if entry.get('immich_user') else ''
    trouble = ''
    if entry.get('failed') or entry.get('unreadable'):
        trouble = (f"; {entry.get('failed', 0)} failed, {entry.get('unreadable', 0)} unreadable "
                   '(retried next pass)')
    if entry.get('mode') != 'upload':
        held = (f" (+{entry['held']} Live Photo video(s) with them)"
                if entry.get('held') else '')
        return (f"report only: {entry.get('would_upload', 0)} would be uploaded{held}, "
                f"{totals.get('present', 0)} already in Immich{trouble}{user}")
    return (f"{entry.get('uploaded', 0)} uploaded this pass; all time {totals.get('uploaded', 0)} "
            f"uploaded, {totals.get('present', 0)} already there, "
            f"{totals.get('rejected', 0)} refused{trouble}{user}")


def account_metrics(accounts, immich):
    """One backup line per account, plus its Immich line when there is one."""
    metrics = []
    immich_accounts = (immich or {}).get('accounts') or {}
    for name in sorted(accounts):
        run = accounts.get(name)
        if run:
            ok = run.get('status') == 'success'
            word = 'OK' if ok else FAILURE_TITLES.get(run.get('reason'), 'Failed')
            full = run.get('last_full_success')
            metrics.append({'label': name, 'value': (
                f"{word} · {run.get('downloaded', 0)} new {human_time(run.get('completed_at'))} · "
                f"last full pass {human_epoch(full) if full else 'never'}")})
        if name in immich_accounts:
            metrics.append({'label': f'{name} in Immich', 'value': immich_line(immich_accounts[name])})
    return metrics


def build_result(rid, outcome, history=None, accounts=None, latest_immich=None, rejected=None):
    """The Aerie card. `accounts`/`latest_immich` are each account's latest state on disk."""
    history = history or {}
    accounts = accounts or {}
    ok = outcome.get('status') == 'success'
    reason = outcome.get('reason', 'unknown')
    completed_at = outcome.get('completed_at') or now_iso()
    downloaded = outcome.get('downloaded')
    immich = outcome.get('immich')
    metrics = [{'label': 'Downloaded this run',
                'value': str(downloaded) if downloaded is not None else 'unknown'}]
    metrics += account_metrics(accounts, immich or latest_immich)
    for bad in rejected or []:
        metrics.append({'label': 'Ignored account file',
                        'value': f"{bad.get('file')}: {bad.get('reason')}"})
    immich_done = (immich or latest_immich or {}).get('completed_at')
    if immich_done:
        metrics.append({'label': 'Last Immich pass', 'value': human_time(immich_done)})
    last_success = history.get('last_success_at')
    metrics.append({'label': 'Last successful run',
                    'value': human_time(last_success) if last_success else 'never'})

    if ok:
        title = 'Still downloading' if reason == 'still_running' else 'Backed up'
        names = [a.get('account') for a in outcome.get('accounts') or []]
        text = outcome.get('message') or (
            f"{downloaded or 0} new file(s) saved to the backups in "
            f"/mnt/user/photos/icloud/library ({', '.join(names) or 'no accounts'}).")
        if immich is None and reason != 'still_running':
            text += ' The Immich upload has not finished yet; the next run reports it.'
        elif immich and immich.get('message'):
            text += f" Immich: {immich['message']}"
        errors = int(outcome.get('errors') or 0)
        if errors:
            text += (f' {errors} error line(s) were logged; nothing was lost, the next full pass '
                     'retries missing files.')
        if history.get('recovered_after'):
            text += f" Recovered after {history['recovered_after']} failed run(s)."
        summary = {'label': 'New', 'value': f'{downloaded or 0} file(s)'}
    else:
        failed = [a for a in outcome.get('accounts') or [] if a.get('status') != 'success']
        reasons = {a.get('reason') for a in failed}
        if failed and len(reasons) == 1:
            title = (f"{FAILURE_TITLES.get(reason, 'Backup failed')}: "
                     + ', '.join(a['account'] for a in failed))
        elif failed:
            title = f'Backup failed for {len(failed)} accounts'
        else:
            title = FAILURE_TITLES.get(reason, 'Backup failed')
            if outcome.get('account'):
                title += f": {outcome['account']}"
        streak = int(history.get('consecutive_failures') or 1)
        since = history.get('failing_since') or completed_at
        text = (f"{outcome.get('message', '')} Failing since {human_time(since)} ({streak} run(s) "
                f"in a row); last successful run: "
                f"{human_time(last_success) if last_success else 'never'}.")
        summary = {'label': 'Error', 'value': f'{title} · failing since {human_time(since)}'}
        metrics.insert(0, {'label': 'Failing since', 'value': human_time(since)})
        metrics.insert(1, {'label': 'Failed runs in a row', 'value': str(streak)})
    blocks = [
        {'type': 'message', 'title': title, 'text': text.strip()},
        {'type': 'metrics', 'metrics': metrics},
    ]
    if outcome.get('sign_in_open'):
        blocks.append({'type': 'links', 'links': [
            {'label': f"Sign in: {outcome['sign_in_open']}", 'url': SIGN_IN_URL}]})
    return {
        'schema': 'aerie.automation.result.v1',
        'automation_id': AUTOMATION_ID,
        'execution_id': rid,
        'status': 'success' if ok else 'failure',
        'completed_at': completed_at,
        'summary': summary,
        'blocks': blocks,
    }


def verify_last_request(root, rid):
    """Reconcile a late answer after the job returned a sign-in link."""
    state = root / 'state'
    if not re.fullmatch(r'[0-9]+', rid):
        raise SyncError('unverified', 'No failed request to verify.')
    answer = read_json(state / 'responses' / f'{rid}.json') or {}
    completed = parse_iso(answer.get('completed_at'))
    if (not completed or not 0 <= time.time() - completed.timestamp() < 26 * 3600
            or not answer.get('run_id') or not answer.get('accounts')
            or answer != read_json(state / 'last-run.json') or (state / 'active.json').exists()
            or waiting_accounts(state)):
        raise SyncError('unverified', 'No matching recent, finished backup. Check the runner.')
    upload = read_json(state / 'immich.json') or {}
    if upload.get('after_run') != answer['run_id'] or upload.get('status') != 'success':
        raise SyncError('unverified', 'No successful Immich pass for this backup.')
    outcome = classify(answer)
    if outcome.get('status') == 'success':
        outcome['message'] = (f"Verified backup from request {rid}, completed "
                              f"{human_time(answer['completed_at'])}. No new backup requested.")
    return apply_immich(outcome, upload)


def main(root=ROOT):
    rid = request_id()
    state = root / 'state'
    verify = os.environ.get('RD_OPTION_MODE') == 'verify'
    source_id = ''
    try:
        if verify:
            previous = read_json(root / 'results' / 'latest.json') or {}
            if previous.get('status') == 'failure':
                source_id = str(previous.get('source_execution_id', previous.get('execution_id', '')))
            outcome = verify_last_request(root, source_id)
        else:
            sign_in = wants_sign_in()
            print(f"Execution type: {os.environ.get('RD_JOB_EXECUTIONTYPE', 'unknown')} "
                  f"(sign-in pages {'allowed' if sign_in else 'not opened'}).", flush=True)
            outcome = classify(request_sync(root, rid, sign_in=sign_in))
            if outcome.get('status') == 'success' and outcome.get('run_id') \
                    and outcome.get('reason') != 'still_running':
                immich = wait_for_immich(root, outcome['run_id'])
                apply_immich(outcome, immich)
                stale = immich_stale(state) if immich is None else None
                if stale and outcome.get('status') == 'success':
                    outcome.update(status='failure', reason='immich_stale', message=stale)
    except SyncError as exc:
        outcome = {'status': 'failure', 'reason': exc.reason, 'message': str(exc),
                   'account': exc.account, 'sign_in_open': exc.sign_in_open}
    except Exception as exc:  # still publish a failure artifact
        outcome = {'status': 'failure', 'reason': 'error',
                   'message': f'{type(exc).__name__}: {exc}'}
    outcome.setdefault('completed_at', now_iso())
    # A failed verification is not another failed backup. Keep its request ID for retries.
    if outcome.get('reason') == 'still_running' or (verify and outcome.get('status') != 'success'):
        history = read_json(state / 'history.json') or {}
    else:
        history = update_history(state / 'history.json', outcome.get('status') == 'success',
                                 outcome.get('reason'), outcome['completed_at'])
    rejected = outcome.get('rejected')
    if rejected is None:
        rejected = (read_json(state / 'accounts.json') or {}).get('rejected') or []
    result = build_result(rid, outcome, history, read_accounts(state),
                          read_json(state / 'immich.json'), rejected)
    if verify:
        result['source_execution_id'] = source_id
    atomic_json(root / 'results' / 'latest.json', result)
    if result['status'] != 'success':
        print(f"FAILED ({outcome.get('reason')}): {outcome.get('message')}", file=sys.stderr)
        for entry in outcome.get('accounts') or []:
            for line in entry.get('log_tail') or []:
                print(f"{entry.get('account')}: {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
