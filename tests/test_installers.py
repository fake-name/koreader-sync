"""Exercise the real installers with temporary paths and a fake systemd manager.

Package installation, service control and account switching are mocked; SQLite,
file installation and the migration code run for real. No root access is needed.
"""
from pathlib import Path
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import sync_storage
import test_import as fixtures

REPOSITORY = Path(__file__).resolve().parents[1]
API = 'koreader-sync.service'
SCAN = 'koreader-sync-mappings.service'
TIMER = 'koreader-sync-mappings.timer'

FAKE_TOOLS = r'''
import json, os, pathlib, subprocess, sys
state_path = pathlib.Path(os.environ['TEST_STATE'])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
tool = pathlib.Path(sys.argv[0]).name

def save():
    state_path.write_text(json.dumps(state))

def event(*items):
    state['events'].append(list(items))
    save()

def stopped():
    if any(value not in ('inactive', 'failed') for value in state['units'].values()):
        sys.exit('Database operation attempted while services are running')

if tool == 'systemctl':
    action, unit = args[0], args[-1]
    if state.get('manager_failure'):
        sys.exit(1)
    if action == 'show':
        if '--property=LoadState' in args:
            print('loaded' if unit in state['units'] else 'not-found')
            sys.exit(0 if unit in state['units'] else 4)
        print(state['units'].get(unit, 'inactive'))
    elif action == 'stop':
        event('stop', unit)
        if state.get('stop_failure') == unit:
            sys.exit(1)
        if state.get('stuck') != unit:
            state['units'][unit] = 'inactive'
            save()
    elif action in ('start', 'restart'):
        event(action, unit)
        state['units'][unit] = 'active'
        save()
    elif action == 'is-active':
        sys.exit(0 if state['units'].get(unit) == 'active' else 3)
    elif action == 'daemon-reload':
        for path in pathlib.Path(os.environ['TEST_UNITS']).glob('*.service'):
            state['units'].setdefault(path.name, 'inactive')
        for path in pathlib.Path(os.environ['TEST_UNITS']).glob('*.timer'):
            state['units'].setdefault(path.name, 'inactive')
        save()
    elif action == 'enable':
        event('enable', unit)
        if '--now' in args:
            state['units'][unit] = 'active'
            save()
    else:
        sys.exit('Unexpected systemctl command: ' + repr(args))
elif tool in ('python3', 'python'):
    if args[:2] == ['-m', 'venv']:
        target = pathlib.Path(args[2]) / 'bin' / 'python'
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.symlink_to(os.environ['TEST_TOOL'])
    elif args[:2] == ['-m', 'pip']:
        pass
    else:
        data = sys.stdin.read() if args and args[0] == '-' else None
        if data and 'source.backup(destination)' in data:
            stopped()
            event('backup')
        if '-c' in args and 'initDb(migrate=True)' in args[args.index('-c') + 1]:
            stopped()
            event('migrate')
        sys.exit(subprocess.run([sys.executable, *args], input=data, text=True).returncode)
elif tool == 'runuser':
    command = args[args.index('--') + 1:]
    os.execvp(command[0], command)
elif tool == 'id':
    print('root' if '-gn' in args else 'uid=0(root) gid=0(root)')
elif tool == 'install':
    filtered = []
    while args:
        arg = args.pop(0)
        if arg in ('-o', '-g'):
            args.pop(0)
        else:
            filtered.append(arg)
    sys.exit(subprocess.run(['/usr/bin/install', *filtered]).returncode)
elif tool in ('apt-get', 'chown', 'systemd-analyze'):
    pass
elif tool == 'curl':
    print('401' if args[-1].endswith('/users/auth') else '{"state":"OK"}', end='')
else:
    sys.exit('Unexpected tool: ' + tool)
'''


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.source = self.base / 'checkout'
        self.source.mkdir()
        self.app = self.base / 'app'
        self.app.mkdir()
        self.data = self.base / 'data'
        self.data.mkdir()
        self.database = self.data / 'sync.sqlite3'
        self.units = self.base / 'units'
        self.units.mkdir()
        self.commands = self.base / 'commands'
        self.commands.mkdir()
        self.installed_bin = self.base / 'installed-bin'
        self.installed_bin.mkdir()
        defaults = self.base / 'defaults'
        defaults.mkdir()
        replacements = {
            '/opt/koreader-sync': str(self.app),
            '/var/lib/koreader-sync': str(self.data),
            '/etc/systemd/system': str(self.units),
            '/usr/local/bin': str(self.installed_bin),
            '/etc/default': str(defaults),
            '/run/systemd/system': str(self.units),
            # Only bypass the CLI root check in the disposable test copy.
            '[[ $EUID -eq 0 ]]': '[[ 1 -eq 1 ]]',
        }
        for name in ('setup-koreader-sync.sh', 'install-kosync-import.sh', 'service-control.sh',
                     'koreader_sync.py', 'sync_storage.py', 'scan_cache.py', 'wsgi.py',
                     'koreader-flask.py', 'import_sidecars.py', 'requirements.txt'):
            contents = (REPOSITORY / name).read_text()
            if name.endswith('.sh'):
                for old, new in replacements.items():
                    contents = contents.replace(old, new)
            (self.source / name).write_text(contents)
        for name in ('bin', 'systemd', 'docs', 'templates'):
            shutil.copytree(REPOSITORY / name, self.source / name)
        for name in ('koreader_sync.py', 'wsgi.py', 'requirements.txt'):
            shutil.copy2(self.source / name, self.app / name)
        (self.app / 'sync_storage.py').write_text('# old helper on disk\n')
        self.state_path = self.base / 'state.json'
        self.set_state({API: 'active', SCAN: 'activating', TIMER: 'active'})
        tool = self.commands / 'tool'
        tool.write_text('#!' + sys.executable + '\n' + FAKE_TOOLS)
        tool.chmod(0o755)
        for name in ('systemctl', 'python3', 'runuser', 'id', 'install', 'apt-get',
                     'chown', 'systemd-analyze', 'curl'):
            (self.commands / name).symlink_to(tool)
        self.environment = {
            **os.environ, 'PATH': str(self.commands) + os.pathsep + os.environ['PATH'],
            'TEST_STATE': str(self.state_path), 'TEST_UNITS': str(self.units),
            'TEST_TOOL': str(tool), 'PYTHONDONTWRITEBYTECODE': '1',
        }

    def set_state(self, units, **options):
        self.state_path.write_text(json.dumps(dict(units=units, events=[], **options)))

    def state(self):
        return json.loads(self.state_path.read_text())

    def run_installer(self, name):
        return subprocess.run(['bash', str(self.source / name)], env=self.environment,
                              cwd=self.base, capture_output=True, text=True, timeout=30)

    def test_importer_reloads_active_server_and_resumes_scanner(self):
        sync_storage.init_db(self.database)
        before = self.database.read_bytes()
        result = self.run_installer('install-kosync-import.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.state()['events'], [
            ['stop', TIMER], ['stop', SCAN], ['stop', API],
            ['start', API], ['start', SCAN], ['start', TIMER],
        ])
        self.assertEqual((self.app / 'sync_storage.py').read_bytes(),
                         (self.source / 'sync_storage.py').read_bytes())
        self.assertTrue((self.installed_bin / 'kosync-import').is_file())

    def test_importer_preserves_intentionally_stopped_services(self):
        sync_storage.init_db(self.database)
        self.set_state({API: 'inactive', SCAN: 'inactive', TIMER: 'inactive'})
        result = self.run_installer('install-kosync-import.sh')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(event[0] == 'stop' for event in self.state()['events']))

    def test_incompatible_server_requires_full_setup_before_changes(self):
        sync_storage.init_db(self.database)
        (self.app / 'koreader_sync.py').write_text('# outdated server\n')
        before = (self.app / 'sync_storage.py').read_bytes()
        result = self.run_installer('install-kosync-import.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Run setup-koreader-sync.sh', result.stderr)
        self.assertEqual(self.state()['events'], [])
        self.assertEqual((self.app / 'sync_storage.py').read_bytes(), before)

    def test_stop_failure_or_unstopped_service_prevents_replacement(self):
        sync_storage.init_db(self.database)
        for failure in ('stop_failure', 'stuck', 'manager_failure'):
            with self.subTest(failure=failure):
                self.set_state({API: 'active', SCAN: 'active', TIMER: 'active'},
                               **{failure: API})
                before = (self.app / 'sync_storage.py').read_bytes()
                result = self.run_installer('install-kosync-import.sh')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual((self.app / 'sync_storage.py').read_bytes(), before)
                self.assertNotIn('start', [event[0] for event in self.state()['events']])

    def test_full_setup_stops_everything_before_backup_and_migration(self):
        with sqlite3.connect(self.database) as db:
            db.executescript(fixtures.SCHEMA)
            db.execute("INSERT INTO progress VALUES ('reader', 'book', '/body/p[2]', .4, 'Tablet', 't', 100)")
        result = self.run_installer('setup-koreader-sync.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events = self.state()['events']
        self.assertEqual(events[:5], [
            ['stop', TIMER], ['stop', SCAN], ['stop', API], ['backup'], ['migrate'],
        ])
        self.assertGreater(events.index(['restart', API]), events.index(['migrate']))
        self.assertGreater(events.index(['start', SCAN]), events.index(['restart', API]))
        self.assertTrue(all(value == 'active' for value in self.state()['units'].values()))
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], sync_storage.SCHEMA_VERSION)
            self.assertEqual(db.execute('SELECT progress FROM progress').fetchone()[0], '/body/p[2]')
        backups = list((self.data / 'setup-backups').glob('*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT progress FROM progress').fetchone()[0], '/body/p[2]')

    def test_fresh_full_setup_accepts_missing_units(self):
        self.set_state({})
        result = self.run_installer('setup-koreader-sync.sh')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.state()['units'][API], 'active')
        self.assertEqual(self.state()['units'][TIMER], 'active')

    def test_migration_failure_leaves_services_stopped_and_backup_intact(self):
        with sqlite3.connect(self.database) as db:
            db.executescript("CREATE TABLE progress (unexpected TEXT); INSERT INTO progress VALUES ('keep');")
        before = self.database.read_bytes()
        result = self.run_installer('setup-koreader-sync.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(all(value == 'inactive' for value in self.state()['units'].values()))
        self.assertEqual(self.database.read_bytes(), before)
        self.assertIn(['migrate'], self.state()['events'])
        self.assertNotIn('restart', [event[0] for event in self.state()['events']])
        backups = list((self.data / 'setup-backups').glob('*.bak'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as db:
            self.assertEqual(db.execute('SELECT unexpected FROM progress').fetchone()[0], 'keep')

    def test_full_setup_cannot_migrate_if_a_daemon_refuses_to_stop(self):
        with sqlite3.connect(self.database) as db:
            db.executescript(fixtures.SCHEMA)
        before = self.database.read_bytes()
        self.set_state({API: 'active', SCAN: 'active', TIMER: 'active'}, stuck=SCAN)
        result = self.run_installer('setup-koreader-sync.sh')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertNotIn(['migrate'], self.state()['events'])
        self.assertFalse((self.data / 'setup-backups').exists())
