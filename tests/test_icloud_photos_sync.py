import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'icloud_sync', Path(__file__).parents[1] / 'scripts/icloud-photos-sync.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_root(tmp):
    root = Path(tmp)
    for sub in ('requests', 'responses', 'logs'):
        (root / 'state' / sub).mkdir(parents=True)
    return root


def mark(root, name, files):
    """Write state/accounts/<name>/<file> entries (dicts as JSON)."""
    folder = root / 'state' / 'accounts' / name
    folder.mkdir(parents=True, exist_ok=True)
    for filename, content in files.items():
        if isinstance(content, dict):
            m.atomic_json(folder / filename, content)
        else:
            (folder / filename).write_text(str(content))


class Runner:
    """Fake icloud-photos runner: adopts the request, runs accounts, then answers."""

    def __init__(self, root, rid, outcome=None, steps=None):
        # steps: active.json contents shown one per sleep after adoption
        self.root, self.rid, self.outcome = root, rid, outcome
        self.steps = steps or [{'account': 'me', 'phase': 'backup', 'mode': 'incremental'}]
        self.clock, self.n = Clock(), 0

    def sleep(self, _):
        self.clock.t += m.POLL_S
        self.n += 1
        state = self.root / 'state'
        req = state / 'requests' / f'{self.rid}.json'
        if req.exists():
            req.unlink()
        if self.n <= len(self.steps):
            step = dict(self.steps[self.n - 1])
            log = f"logs/R1-{step['account']}.log"
            (state / log).write_text(f"x INFO     Downloaded /data/{step['account']}/IMG.HEIC\n")
            m.atomic_json(state / 'active.json', {'run_id': 'R1', 'log': log, 'heartbeat': 1000,
                                                  'requests': [self.rid], **step})
        elif self.outcome is not None:
            if (state / 'active.json').exists():
                (state / 'active.json').unlink()
            m.atomic_json(state / 'responses' / f'{self.rid}.json', self.outcome)


class VerifyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = make_root(tmp.name)
        self.state = self.root / 'state'
        self.latest = self.root / 'results' / 'latest.json'
        m.atomic_json(self.latest, {'execution_id': '12', 'status': 'failure'})
        self.answer = {'run_id': 'R1', 'completed_at': m.now_iso(), 'status': 'success',
                       'accounts': [{'account': 'me', 'status': 'success'}], 'downloaded': 2}
        m.atomic_json(self.state / 'responses/12.json', self.answer)
        m.atomic_json(self.state / 'last-run.json', self.answer)
        m.atomic_json(self.state / 'immich.json', {'after_run': 'R1', 'status': 'success'})

    def test_late_success_updates_history_without_prompting_apple(self):
        with patch.dict('os.environ', RD_OPTION_MODE='verify', RD_JOB_EXECID='13'), \
                patch.object(m, 'request_sync') as sync:
            self.assertEqual(m.main(self.root), 0)
            sync.assert_not_called()
        self.assertEqual(m.read_json(self.latest)['execution_id'], '13')
        self.assertEqual(m.read_json(self.state / 'history.json')['last_success_at'],
                         self.answer['completed_at'])

    def test_early_check_can_be_retried_without_counting_another_failure(self):
        upload = self.state / 'immich.json'
        upload.unlink()
        with patch.dict('os.environ', RD_OPTION_MODE='verify', RD_JOB_EXECID='13'):
            self.assertEqual(m.main(self.root), 1)
        self.assertFalse((self.state / 'history.json').exists())
        m.atomic_json(upload, {'after_run': 'R1', 'status': 'success'})
        with patch.dict('os.environ', RD_OPTION_MODE='verify', RD_JOB_EXECID='14'):
            self.assertEqual(m.main(self.root), 0)

    def test_never_credit_another_backup_or_an_unconfirmed_upload(self):
        for path, change in [('last-run.json', {'run_id': 'R2'}),
                             ('immich.json', {'after_run': 'R2'}),
                             ('immich.json', {'status': 'failure'}),
                             ('active.json', {'run_id': 'R2'})]:
            with self.subTest(path):
                target = self.state / path
                old = m.read_json(target)
                m.atomic_json(target, {**(old or {}), **change})
                with self.assertRaises(m.SyncError):
                    m.verify_last_request(self.root, '12')
                if old:
                    m.atomic_json(target, old)
                else:
                    target.unlink()


class RequestSyncTests(unittest.TestCase):
    def test_success_streams_every_account_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            outcome = {'status': 'success', 'downloaded': 2, 'run_id': 'R1', 'accounts': [
                {'account': 'me', 'status': 'success', 'log': 'logs/R1-me.log'},
                {'account': 'mom', 'status': 'success', 'log': 'logs/R1-mom.log'}]}
            fake = Runner(root, 'r1', outcome, steps=[
                {'account': 'me', 'phase': 'backup', 'mode': 'incremental'},
                {'account': 'mom', 'phase': 'backup', 'mode': 'full'}])
            out = io.StringIO()
            got = m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep, out=out,
                                 wall=lambda: 1000)
            self.assertEqual(got['downloaded'], 2)
            text = out.getvalue()
            self.assertIn('--- run R1, me: incremental pass (backup phase) ---', text)
            self.assertIn('Downloaded /data/me/IMG.HEIC', text)
            self.assertIn('Downloaded /data/mom/IMG.HEIC', text)
            self.assertFalse((root / 'state' / 'responses' / 'r1.json').exists())

    def test_sign_in_phase_fails_naming_the_waiting_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            m.atomic_json(root / 'state' / 'accounts.json', {'accounts': ['dad', 'me', 'mom']})
            for name in ('mom', 'dad', 'gone'):          # 'gone' is no longer configured
                mark(root, name, {'sign-in-needed': 1})
            fake = Runner(root, 'r1', steps=[
                {'account': 'me', 'phase': 'backup', 'mode': 'incremental'},
                {'account': 'dad', 'phase': 'signin', 'mode': 'incremental',
                 'waiting_for_sign_in_since': 999}])
            with self.assertRaises(m.SyncError) as ctx:
                m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                               out=io.StringIO(), wall=lambda: 1000)
            self.assertEqual(ctx.exception.reason, 'sign_in_needed')
            self.assertEqual(ctx.exception.account, 'dad, mom')
            self.assertIn(m.SIGN_IN_URL, str(ctx.exception))

    def test_sign_in_phase_without_a_wait_is_not_a_failure(self):
        # A marked account whose session turned out fine just backs up.
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            outcome = {'status': 'success', 'run_id': 'R1', 'accounts': []}
            fake = Runner(root, 'r1', outcome, steps=[
                {'account': 'mom', 'phase': 'signin', 'mode': 'full',
                 'waiting_for_sign_in_since': None}])
            got = m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                                 out=io.StringIO(), wall=lambda: 1000)
            self.assertEqual(got['status'], 'success')

    def test_sign_in_phase_waits_while_only_the_iphone_approval_is_missing(self):
        # 2026-12-23: the job failed 2 s in, though the backup finished a minute later.
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            mark(root, 'me', {'sign-in-needed': 1})
            step = {'account': 'me', 'phase': 'signin', 'mode': 'signin',
                    'waiting_for_sign_in_since': 999}
            fake = Runner(root, 'r1', {'status': 'success', 'run_id': 'R1', 'accounts': []}, steps=[
                {**step, 'page_state': ''}, {**step, 'page_state': 'syncing'},
                {'account': 'me', 'phase': 'backup', 'mode': 'incremental'}])
            got = m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                                 out=io.StringIO(), wall=lambda: 1000)
            self.assertEqual(got['status'], 'success')

    def test_sign_in_phase_fails_once_the_page_needs_someone(self):
        for page_state in ('need_password', 'need_mfa'):
            with self.subTest(page_state), tempfile.TemporaryDirectory() as tmp:
                root = make_root(tmp)
                step = {'account': 'me', 'phase': 'signin', 'mode': 'signin',
                        'waiting_for_sign_in_since': 999}
                fake = Runner(root, 'r1', steps=[
                    {**step, 'page_state': ''}, {**step, 'page_state': page_state}])
                with self.assertRaises(m.SyncError) as ctx:
                    m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                                   out=io.StringIO(), wall=lambda: 1000)
                self.assertEqual(ctx.exception.sign_in_open, 'me')
                self.assertEqual(fake.n, 2)

    def test_long_run_with_a_marked_account_is_red_not_still_downloading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            mark(root, 'mom', {'sign-in-needed': 1})
            fake = Runner(root, 'r1', steps=[{'account': 'me', 'phase': 'backup',
                                              'mode': 'full'}] * 100)
            with self.assertRaises(m.SyncError) as ctx:
                m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                               out=io.StringIO(), total_timeout=60, wall=lambda: 1000)
            self.assertEqual(ctx.exception.account, 'mom')

    def test_long_first_backup_reports_still_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            fake = Runner(root, 'r1', steps=[{'account': 'me', 'phase': 'backup',
                                              'mode': 'full'}] * 100)
            got = m.request_sync(root, 'r1', clock=fake.clock, sleep=fake.sleep,
                                 out=io.StringIO(), total_timeout=60, wall=lambda: 1000)
            self.assertEqual((got['status'], got['reason']), ('success', 'still_running'))
            self.assertIn('me now', got['message'])

    def test_not_picked_up_without_a_live_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            clock = Clock()

            def sleep(_):
                clock.t += 10

            with self.assertRaises(m.SyncError) as ctx:
                m.request_sync(root, 'r1', clock=clock, sleep=sleep, out=io.StringIO(),
                               wall=lambda: 1000)
            self.assertEqual(ctx.exception.reason, 'not_picked_up')
            self.assertFalse((root / 'state' / 'requests' / 'r1.json').exists())

    def test_queued_behind_another_runs_sign_in_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            # Another request's run is holding a sign-in page; ours waits for the next run.
            m.atomic_json(root / 'state' / 'active.json',
                          {'run_id': 'R0', 'heartbeat': 1000, 'requests': ['other'],
                           'phase': 'signin', 'waiting_for_sign_in_since': 1,
                           'account': 'mom'})
            clock = Clock()

            def sleep(_):
                clock.t += 30

            with self.assertRaises(m.SyncError) as ctx:
                m.request_sync(root, 'r1', clock=clock, sleep=sleep, out=io.StringIO(),
                               total_timeout=300, wall=lambda: 1010)
            self.assertEqual(ctx.exception.sign_in_open, 'mom')
            self.assertIn('starts once that page closes', str(ctx.exception))
            # Our request stays queued for the run after the sign-in page.
            self.assertTrue((root / 'state' / 'requests' / 'r1.json').exists())

    def test_request_says_whether_a_sign_in_page_may_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            seen = []

            def sleep(_):
                seen.append(json.loads((root / 'state' / 'requests' / 'r1.json').read_text()))
                raise StopIteration

            with self.assertRaises(StopIteration):
                m.request_sync(root, 'r1', sleep=sleep, out=io.StringIO(), sign_in=True)
            self.assertIs(seen[0]['sign_in'], True)
        with patch.dict('os.environ', {'RD_JOB_EXECUTIONTYPE': 'scheduled'}):
            self.assertFalse(m.wants_sign_in())
        with patch.dict('os.environ', {'RD_JOB_EXECUTIONTYPE': 'user'}):
            self.assertTrue(m.wants_sign_in())
        with patch.dict('os.environ', {}, clear=True):
            self.assertFalse(m.wants_sign_in())

    def test_request_adopted_at_the_pickup_deadline_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            clock = Clock()
            req = root / 'state' / 'requests' / 'r1.json'
            outcome = {'status': 'success', 'run_id': 'R1', 'accounts': []}

            def sleep(_):
                clock.t += 200

            real_unlink = Path.unlink

            def adopted_first(path, *a, **kw):
                if path == req:                  # the runner took it a moment earlier
                    real_unlink(path)
                    m.atomic_json(root / 'state' / 'responses' / 'r1.json', outcome)
                return real_unlink(path, *a, **kw)

            with patch.object(Path, 'unlink', adopted_first):
                got = m.request_sync(root, 'r1', clock=clock, sleep=sleep, out=io.StringIO(),
                                     wall=lambda: 1000)
            self.assertEqual(got['status'], 'success')

    def test_missing_shared_folder_is_not_set_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(m.SyncError) as ctx:
                m.request_sync(Path(tmp), 'r1', out=io.StringIO())
            self.assertEqual(ctx.exception.reason, 'not_set_up')

    def test_log_path_outside_logs_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            outcome = {'status': 'success', 'accounts': [
                {'account': 'me', 'status': 'success', 'log': '../../../etc/passwd'}]}
            m.atomic_json(root / 'state' / 'responses' / 'r1.json', outcome)
            got = m.request_sync(root, 'r1', out=io.StringIO(), sleep=lambda _: None)
            self.assertEqual(got['accounts'][0]['log_tail'], [])


class ResultTests(unittest.TestCase):
    def test_classify_web_access_off(self):
        got = m.classify({'status': 'failure', 'reason': 'exit_1', 'accounts': [
            {'account': 'me', 'status': 'success'},
            {'account': 'mom', 'status': 'failure', 'reason': 'exit_1', 'exit_code': 1,
             'log_tail': ['2026-12-22 10:00:00 ERROR    Web access to iCloud data is disabled']}]})
        self.assertEqual(got['reason'], 'web_access_off')
        self.assertTrue(got['message'].startswith('mom: '))
        self.assertIn('Access iCloud Data on the Web', got['message'])

    def test_classify_generic_exit(self):
        got = m.classify({'status': 'failure', 'reason': 'exit_2', 'accounts': [
            {'account': 'dad', 'status': 'failure', 'reason': 'exit_2', 'exit_code': 2}]})
        self.assertEqual(got['reason'], 'exit_2')
        self.assertIn('code 2', got['message'])

    def test_ignored_account_file_fails_an_otherwise_good_run(self):
        got = m.classify({'status': 'failure', 'reason': 'bad_account_file', 'accounts': [
            {'account': 'me', 'status': 'success'}],
            'rejected': [{'file': 'Mom.env', 'reason': 'the name must be lowercase'}]})
        self.assertEqual((got['status'], got['reason']), ('failure', 'bad_account_file'))
        result = m.build_result('r1', got, {}, rejected=got['rejected'])
        self.assertEqual(result['blocks'][0]['title'], 'Account file ignored')
        self.assertIn('Mom.env', result['blocks'][0]['text'])
        labels = {x['label']: x['value'] for x in result['blocks'][1]['metrics']}
        self.assertIn('Mom.env', labels['Ignored account file'])

    def test_mixed_failures_name_every_account(self):
        got = m.classify({'status': 'failure', 'reason': 'exit_1', 'accounts': [
            {'account': 'dad', 'status': 'failure', 'reason': 'exit_1', 'exit_code': 1},
            {'account': 'mom', 'status': 'failure', 'reason': 'sign_in_needed'}]})
        result = m.build_result('r1', got, {})
        self.assertEqual(result['blocks'][0]['title'], 'Backup failed for 2 accounts')
        self.assertIn('dad: ', got['message'])
        self.assertIn('mom: Needs to sign in', got['message'])

    def test_same_failure_names_accounts_in_title(self):
        got = m.classify({'status': 'failure', 'reason': 'apple_id_changed', 'accounts': [
            {'account': 'me', 'status': 'success'},
            {'account': 'mom', 'status': 'failure', 'reason': 'apple_id_changed'}]})
        result = m.build_result('r1', got, {})
        self.assertEqual(result['blocks'][0]['title'], 'Apple ID changed: mom')

    def test_failure_result_shows_streak(self):
        history = {'consecutive_failures': 3, 'failing_since': '2026-12-20T12:00:00Z',
                   'last_success_at': '2026-12-20T06:00:00Z'}
        result = m.build_result('r1', {'status': 'failure', 'reason': 'sign_in_needed',
                                       'message': 'Sign in.', 'account': 'mom'}, history)
        self.assertEqual(result['status'], 'failure')
        self.assertIn('Sign-in needed: mom', result['summary']['value'])
        self.assertEqual(result['blocks'][1]['metrics'][1]['value'], '3')

    def test_success_result_shows_each_account(self):
        accounts = {'me': {'status': 'success', 'downloaded': 4, 'last_full_success': 1766400000,
                           'completed_at': '2026-12-22T10:00:00Z'},
                    'mom': {'status': 'failure', 'reason': 'sign_in_needed', 'downloaded': 0,
                            'last_full_success': None}}
        result = m.build_result('r1', {'status': 'success', 'reason': 'ok', 'downloaded': 4,
                                       'errors': 2}, {}, accounts)
        self.assertEqual(result['summary']['value'], '4 file(s)')
        self.assertIn('2 error line(s)', result['blocks'][0]['text'])
        labels = {x['label']: x['value'] for x in result['blocks'][1]['metrics']}
        self.assertTrue(labels['me'].startswith('OK · 4 new'))
        self.assertNotIn('never', labels['me'])
        self.assertTrue(labels['mom'].startswith('Sign-in needed · 0 new'))
        self.assertIn('last full pass never', labels['mom'])

    def test_immich_pass_for_the_run_is_awaited(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            clock = Clock()

            def sleep(_):
                clock.t += 3
                if clock.t >= 9:
                    m.atomic_json(root / 'state' / 'immich.json',
                                  {'after_run': 'R1', 'status': 'success'})

            m.atomic_json(root / 'state' / 'immich.json', {'after_run': 'R0'})
            self.assertEqual(m.wait_for_immich(root, 'R1', clock=clock, sleep=sleep)['status'],
                             'success')
            self.assertIsNone(m.wait_for_immich(root, 'R9', clock=clock, sleep=sleep, timeout=6))

    def test_stopped_uploader_is_noticed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = make_root(tmp) / 'state'
            now = lambda: 2_000_000_000
            self.assertIn('has not finished a pass yet', m.immich_stale(state, now))
            m.atomic_json(state / 'immich.json', {'completed_at': '2033-05-18T03:00:00Z'})
            self.assertIsNone(m.immich_stale(state, now))           # 30 min ago
            m.atomic_json(state / 'immich.json', {'completed_at': '2033-05-16T03:00:00Z'})
            self.assertIn('since', m.immich_stale(state, now))
            m.atomic_json(state / 'immich-active.json', {'heartbeat': now() - 60})
            self.assertIsNone(m.immich_stale(state, now))           # a long pass is running

    def test_still_downloading_leaves_history_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            m.atomic_json(root / 'state' / 'history.json',
                          {'consecutive_failures': 2, 'failing_since': '2026-12-01T00:00:00Z'})
            running = {'status': 'success', 'reason': 'still_running', 'message': 'busy'}
            with patch.object(m, 'request_sync', return_value=running), \
                    patch('sys.stdout', io.StringIO()):
                self.assertEqual(m.main(root), 0)
            history = json.loads((root / 'state' / 'history.json').read_text())
            self.assertEqual(history['consecutive_failures'], 2)
            self.assertNotIn('last_success_at', history)

    def test_open_sign_in_page_gets_a_link(self):
        result = m.build_result('r1', {'status': 'failure', 'reason': 'sign_in_needed',
                                       'message': 'x', 'account': 'mom',
                                       'sign_in_open': 'mom'})
        self.assertEqual(result['blocks'][-1], {'type': 'links', 'links': [
            {'label': 'Sign in: mom', 'url': m.SIGN_IN_URL}]})

    def test_immich_failure_fails_a_successful_backup(self):
        got = m.apply_immich({'status': 'success', 'reason': 'ok'},
                             {'status': 'failure', 'message': 'mom: Immich unreachable.'})
        self.assertEqual((got['status'], got['reason']), ('failure', 'immich_failed'))
        self.assertIn('Immich unreachable.', got['message'])

    def test_result_shows_immich_lines_per_account(self):
        immich = {'status': 'success', 'accounts': {
            'me': {'status': 'success', 'mode': 'upload', 'uploaded': 5, 'immich_user': 'me@x',
                   'totals': {'uploaded': 900, 'present': 3000, 'rejected': 2}},
            'mom': {'status': 'success', 'mode': 'report', 'would_upload': 40,
                    'totals': {'present': 7, 'pending': 40}},
            'dad': {'status': 'skipped', 'message': 'no key'}}}
        accounts = {n: {'status': 'success'} for n in ('me', 'mom', 'dad')}
        result = m.build_result('r1', {'status': 'success', 'reason': 'ok', 'downloaded': 14,
                                       'immich': immich}, {}, accounts)
        labels = {x['label']: x['value'] for x in result['blocks'][1]['metrics']}
        self.assertEqual(labels['me in Immich'], '5 uploaded this pass; all time 900 uploaded, '
                                                 '3000 already there, 2 refused → me@x')
        self.assertEqual(labels['mom in Immich'],
                         'report only: 40 would be uploaded, 7 already in Immich')
        self.assertEqual(labels['dad in Immich'], 'not uploaded (no Immich key)')

    def test_main_shows_only_configured_accounts_from_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_root(tmp)
            m.atomic_json(root / 'state' / 'accounts.json', {'accounts': ['me', 'mom'],
                                                              'rejected': []})
            for name, status in (('me', 'success'), ('mom', 'failure'), ('old', 'success')):
                mark(root, name, {'last-run.json': {'account': name, 'status': status,
                                                    'reason': 'sign_in_needed',
                                                    'downloaded': 2}})
            err = m.SyncError('sign_in_needed', 'Sign in.', 'mom')
            with patch.object(m, 'request_sync', side_effect=err), \
                    patch('sys.stderr', io.StringIO()):
                self.assertEqual(m.main(root), 1)
            latest = json.loads((root / 'results' / 'latest.json').read_text())
            labels = {x['label'] for x in latest['blocks'][1]['metrics']}
            self.assertTrue({'me', 'mom'} <= labels)
            self.assertNotIn('old', labels)
            self.assertEqual(latest['blocks'][0]['title'], 'Sign-in needed: mom')
            history = json.loads((root / 'state' / 'history.json').read_text())
            self.assertEqual(history['consecutive_failures'], 1)


if __name__ == '__main__':
    unittest.main()
