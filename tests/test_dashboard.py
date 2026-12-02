import hashlib
import sqlite3
import unittest
from unittest.mock import patch

import koreader_sync as server
import sync_storage as storage
import test_import as fixtures


class DashboardTests(unittest.TestCase):
    def setUp(self):
        fixtures.ImportTests.setUp(self)
        self.addCleanup(self.temp.cleanup)
        original = server.USERSDB
        self.addCleanup(setattr, server, 'USERSDB', original)
        server.USERSDB = str(self.database)
        self.client = server.app.test_client()
        self.password = 'páss:word'
        self.key = hashlib.md5(self.password.encode()).hexdigest()
        self.auth = ('reader', self.password)
        self.headers = {'x-auth-user': 'reader', 'x-auth-key': self.key}
        with storage.database(self.database) as db:
            db.execute('UPDATE users SET userkey=? WHERE username=?', (self.key, 'reader'))

    book = fixtures.ImportTests.book
    run_import = fixtures.ImportTests.run_import

    def push(self, document, position, percentage, stamp):
        with patch('koreader_sync.time.time', return_value=stamp):
            result = self.client.put('/syncs/progress', headers=self.headers, json={
                'document': document, 'progress': position, 'percentage': percentage, 'device': 'phone'})
        self.assertEqual(result.status_code, 200)

    def pull(self, document):
        result = self.client.get('/syncs/progress/' + document, headers=self.headers)
        self.assertEqual(result.status_code, 200)
        return result.json

    def test_basic_login_scopes_data_to_reader(self):
        for credentials in (None, ('reader', 'wrong'), ('reader', self.key), ('missing', self.password)):
            response = self.client.get('/', auth=credentials)
            self.assertEqual(response.status_code, 401)
            self.assertTrue(response.headers['WWW-Authenticate'].startswith('Basic '))
        self.assertEqual(self.client.get('/', headers=self.headers).status_code, 401)
        self.assertEqual(self.client.get('/syncs/progress/key', auth=self.auth).status_code, 401)
        self.client.post('/users/create', json={'username': 'other', 'password': self.key})
        self.push('private-document', 'private-location', .67, 100)
        response = self.client.get('/', auth=('other', self.password))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.cache_control.no_store)
        self.assertIn('Authorization', response.vary)
        self.assertNotIn('private-', response.text)
        self.assertIn('No saved reading progress', response.text)

    def test_pull_misses_and_alternating_keys_keep_the_actual_result(self):
        name = 'A very long <serial> - 01 & Book.epub'
        self.book(name=name, content_id='a' * 32)
        filename_key = hashlib.md5(name.encode()).hexdigest()
        self.assertEqual(self.pull(filename_key), {})
        self.assertEqual(self.run_import(apply=True, mappings_only=True)[0], 0)
        self.assertEqual(self.pull(filename_key), {})
        self.push('a' * 32, '/body/p[9]', .75, self.saved + 10)
        self.assertEqual(self.pull(filename_key)['progress'], '/body/p[9]')
        self.push(filename_key, '<location>', .25, self.saved + 20)
        # An unrelated later book sorts first. Reads do not move books up.
        self.push('second-book', '7', .5, self.saved + 30)
        response = self.client.get('/', auth=self.auth)
        self.assertEqual(response.status_code, 200)
        html = response.text
        for expected in ('A very long &lt;serial&gt; - 01 &amp; Book.epub', '&lt;location&gt;',
                         '75.0%', '25.0%', 'Pull · Unknown key', 'Pull · No saved position',
                         'Pull · Returned progress', 'Content hash', 'Filename'):
            self.assertIn(expected, html)
        self.assertNotIn('<location>', html)
        with storage.database(self.database) as db:
            books, requests, aliases = storage.dashboard_rows(db, 'reader')
        self.assertEqual(len(books), 2)
        self.assertEqual([b['document'] for b in books], ['second-book', filename_key])
        self.assertEqual(books[1]['key_types'], storage.FILENAME_KEY)
        self.assertIn('a' * 32, [row['document'] for row in aliases[books[1]['book_id']]])
        self.assertEqual(len(requests), 6)
        self.assertEqual([r['timestamp'] for r in requests], sorted((r['timestamp'] for r in requests), reverse=True))
        saved = [r for r in requests if r['outcome'] == 'saved']
        self.assertEqual([(r['key_types'], r['progress']) for r in saved], [
            (0, '7'), (storage.FILENAME_KEY, '<location>'), (storage.CONTENT_KEY, '/body/p[9]')])
        self.assertEqual([r['outcome'] for r in reversed(requests) if r['outcome'] != 'saved'],
                         ['unknown_key', 'no_position', 'returned'])

    def test_read_still_returns_progress_while_scanner_holds_writer_lock(self):
        self.push('key', '12', .5, 100)
        with storage.database(self.database) as writer:
            writer.execute('BEGIN IMMEDIATE')
            with self.assertLogs(server.app.logger, level='WARNING'):
                self.assertEqual(self.pull('key')['progress'], '12')

    def test_request_retention_is_per_account(self):
        server.addUser('other', self.key)
        with storage.database(self.database) as db:
            storage.record_request(db, 'other', 'private', 1, 'unknown_key', {})
            for stamp in range(storage.HISTORY_LIMIT + 3):
                storage.record_request(db, 'reader', str(stamp), stamp, 'unknown_key', {})
            _, events, _ = storage.dashboard_rows(db, 'reader')
            self.assertEqual(len(events), storage.HISTORY_LIMIT)
            self.assertEqual(events[-1]['timestamp'], 3)
            self.assertEqual(len(storage.dashboard_rows(db, 'other')[1]), 1)

    def test_original_v1_database_needs_explicit_setup_and_scan_preserves_position(self):
        path = self.base / 'original.sqlite3'
        with sqlite3.connect(path) as db:
            db.executescript(fixtures.SCHEMA)
            db.row_factory = sqlite3.Row
            key = 'a' * 32
            db.execute('INSERT INTO progress VALUES (?, ?, ?, ?, ?, ?, ?)',
                       ('reader', key, 'saved-location', .5, 'tablet', 't', self.saved))
            storage._create_identity_schema(db)
            db.execute('PRAGMA user_version=1')
        before = path.read_bytes()
        with self.assertRaisesRegex(sqlite3.DatabaseError, 'setup-koreader-sync.sh'):
            storage.init_db(path)
        self.assertEqual(before, path.read_bytes())
        storage.init_db(path, migrate=True)
        self.database = path
        self.book(content_id=key)
        self.assertEqual(self.run_import(apply=True, mappings_only=True)[0], 0)
        with storage.database(path) as db:
            books, requests, _ = storage.dashboard_rows(db, 'reader')
        self.assertEqual((books[0]['filename'], books[0]['progress'], books[0]['timestamp']),
                         ('Book.epub', 'saved-location', self.saved))
        self.assertIsNone(books[0]['key_types'])
        self.assertEqual(requests, [])
