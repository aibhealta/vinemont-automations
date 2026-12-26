import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('importer', Path(__file__).parents[1] / 'scripts/readest-import.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
BOOK = {'book_hash': 'a' * 32, 'title': '../../Escape', 'format': 'EPUB',
        'user_id': 'reader', 'uploaded_at': '2026-11-03'}


class Response(io.BytesIO):
    url = 'https://storage.example/book'


class ImportTests(unittest.TestCase):
    def test_refresh_uses_bundled_config_and_persists_rotation_before_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            session = directory / 'session.json'
            expired = {'user': {'id': 'reader'}, 'refresh_token': 'old', 'expires_at': 0}
            renewed = {**expired, 'refresh_token': 'new', 'access_token': 'access'}
            m.save(session, expired)
            config = json.loads((Path(m.__file__).parents[1] / 'config/readest-import-auth.json').read_text())

            def respond(req, timeout):
                if isinstance(req, str):
                    return Response(b'window.__READEST_RUNTIME_CONFIG={};try{}catch(e){}')
                if req.full_url == config['supabaseUrl'].rstrip('/') + '/auth/v1/token?grant_type=refresh_token':
                    self.assertEqual(req.get_header('Apikey'), config['supabaseAnonKey'])
                    self.assertEqual(json.loads(req.data), {'refresh_token': 'old'})
                    return Response(json.dumps(renewed).encode())
                self.assertEqual(req.full_url, m.BASE + '/api/sync?type=books&since=0')
                self.assertEqual(req.get_header('Authorization'), 'Bearer access')
                self.assertEqual(json.loads(session.read_text()), renewed)
                self.assertEqual(session.stat().st_mode & 0o777, 0o600)
                return Response(b'{"books": []}')

            with patch.object(m.urllib.request, 'urlopen', side_effect=respond) as fetch:
                m.run(session, directory / 'state', directory)
                self.assertEqual(fetch.call_count, 2)

    def test_download_never_overwrites_and_cleans_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'book.epub'
            path.write_bytes(b'existing')
            with patch.object(m.urllib.request, 'urlopen', return_value=Response(b'new')):
                with self.assertRaises(FileExistsError):
                    m.download(Response.url, path)
            self.assertEqual(path.read_bytes(), b'existing')
            self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_interrupted_download_not_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'book.epub'
            with patch.object(m.urllib.request, 'urlopen', return_value=Response(b'too large')), patch.object(m, 'MAX_BYTES', 3):
                with self.assertRaises(RuntimeError):
                    m.download(Response.url, path)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_download_is_readable_by_stump(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'book.epub'
            with patch.object(m.urllib.request, 'urlopen', return_value=Response(b'book')):
                m.download(Response.url, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_import_is_idempotent_and_failed_books_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state = directory / 'state.json'
            session = {'user': {'id': 'reader'}, 'access_token': 'test'}
            replies = [{'books': [BOOK]}, {'downloadUrl': Response.url}]
            with patch.object(m, 'refresh', return_value=session), patch.object(m, 'request', side_effect=replies), patch.object(m, 'download', side_effect=RuntimeError('offline')):
                with self.assertRaises(RuntimeError):
                    m.run(directory / 'session', state, directory)
            self.assertFalse(state.exists())
            with patch.object(m, 'refresh', return_value=session), patch.object(m, 'request', side_effect=replies), patch.object(m, 'download', return_value={'bytes': 4}) as transfer:
                m.run(directory / 'session', state, directory)
                self.assertEqual(transfer.call_count, 1)
            with patch.object(m, 'refresh', return_value=session), patch.object(m, 'request', return_value={'books': [BOOK]}), patch.object(m, 'download') as transfer:
                m.run(directory / 'session', state, directory)
                transfer.assert_not_called()
            self.assertIn(BOOK['book_hash'], json.loads(state.read_text())['books'])

    def test_paths_and_dry_run(self):
        self.assertNotIn('/', m.book_path(BOOK))
        with self.assertRaises(ValueError):
            m.book_path({**BOOK, 'book_hash': '../outside'})
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with patch.object(m, 'refresh', return_value={'user': {'id': 'reader'}, 'access_token': 'test'}), patch.object(m, 'request', return_value={'books': [BOOK]}), patch.object(m, 'download') as transfer:
                m.run(directory / 'session', directory / 'state', directory, True)
                transfer.assert_not_called()
                self.assertEqual(list(directory.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
