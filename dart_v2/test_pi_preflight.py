"""DART-011C Pi preflight checks, offline (temporary home folder, no sockets, key file never opened)."""
import builtins
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from . import parallel as pl
from . import pi_preflight as pf

KEY = 'NOTAREALKEY123'


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fake_temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(pl, 'gettempdir', return_value=str(fake_temp)))
        self.state = self.home / '.local' / 'state' / 'invest-monitor-v2'
        self.config = self.home / '.config' / 'invest-monitor-v2'
        self.state.mkdir(parents=True)
        self.config.mkdir(parents=True)
        self.key = self.config / 'gemini.key'
        self.key.write_text(KEY + '\n', encoding='ascii')
        self.db = self.state / 'parallel.sqlite3'
        self.modes = {self.state: 0o700, self.config: 0o700, self.key: 0o600}
        self.enterContext(patch.object(pf, '_mode', side_effect=lambda p: self.modes.get(Path(p), 0o755)))

    def run_checks(self, **kw):
        args = dict(db=self.db, key_file=self.key, v1_root=pl.ROOT, home=self.home, posix=True, min_free_mb=1)
        args.update(kw)
        return {r['check']: r for r in pf.run_checks(**args)}

    def test_all_ok_without_opening_the_key(self):
        real_open = builtins.open

        def guarded(file, *a, **k):
            if Path(str(file)).name == 'gemini.key':
                raise AssertionError('key file opened')
            return real_open(file, *a, **k)
        with patch('builtins.open', guarded), patch.object(Path, 'read_bytes', autospec=True,
                                                            side_effect=self._no_key_read(Path.read_bytes)):
            results = self.run_checks()
        self.assertEqual({k: r['result'] for k, r in results.items() if r['result'] != 'OK'}, {})
        self.assertNotIn(KEY, repr(results))
        self.assertEqual(set(results), {'python', 'sqlite_backup', 'time_zone', 'disk', 'state_folder', 'database_path',
                                        'key_folder', 'key_file', 'v1_root', 'v1_rules', 'pins'})

    @staticmethod
    def _no_key_read(original):
        def read(path):
            if path.name == 'gemini.key':
                raise AssertionError('key file read')
            return original(path)
        return read

    def test_permissions_and_missing_files_are_ng(self):
        self.modes[self.key] = 0o644
        self.modes[self.state] = 0o755
        results = self.run_checks()
        self.assertEqual(results['key_file']['result'], 'NG')
        self.assertEqual(results['state_folder']['result'], 'NG')
        self.key.unlink()
        self.assertEqual(self.run_checks()['key_file']['result'], 'NG')
        self.assertEqual(self.run_checks(db=self.home / 'missing' / 'parallel.sqlite3')['state_folder']['result'], 'NG')

    def test_key_in_v1_settings_and_db_in_v1_state_are_ng(self):
        v1_config = self.home / '.config' / 'invest-monitor'
        v1_config.mkdir(parents=True)
        (v1_config / 'gemini.key').write_text(KEY, encoding='ascii')
        self.assertEqual(self.run_checks(key_file=v1_config / 'gemini.key')['key_file']['result'], 'NG')
        v1_state = self.home / '.local' / 'state' / 'invest-monitor'
        v1_state.mkdir(parents=True)
        self.assertEqual(self.run_checks(db=v1_state / 'parallel.sqlite3')['database_path']['result'], 'NG')
        self.assertEqual(self.run_checks(db=self.state / 'analysis.sqlite3')['database_path']['result'], 'NG')

    def test_oversized_key_file_and_python_version(self):
        self.key.write_bytes(b'x' * 2000)
        self.assertEqual(self.run_checks()['key_file']['result'], 'NG')
        self.assertEqual(pf.check_python((3, 10, 12))[0], False)
        self.assertEqual(pf.check_python((3, 11, 2))[0], True)

    def test_v1_root_missing_files_or_changed_module(self):
        root = self.home / 'workspace'
        self.assertEqual(self.run_checks(v1_root=root)['v1_root']['result'], 'NG')
        for name in pl.V1_MODULES + pl.V1_LISTS:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes((pl.ROOT / name).read_bytes())
        self.assertEqual(self.run_checks(v1_root=root)['v1_root']['result'], 'OK')
        (root / pl.V1_MODULES[1]).write_bytes(b'# other\n')
        results = self.run_checks(v1_root=root)
        self.assertEqual((results['v1_root']['result'], results['v1_rules']['result']), ('NG', 'NG'))

    def test_disk_and_windows_permission_info(self):
        self.assertEqual(pf.check_disk(self.state, min_free_mb=10 ** 12)[0], False)
        ok, detail = pf.check_folder(self.state, posix=False)
        self.assertTrue(ok)
        self.assertIn('not checked on Windows', detail)

    def test_cli_exit_codes(self):
        argv = ['--db', str(self.db), '--key-file', str(self.key), '--v1-root', str(pl.ROOT), '--min-free-mb', '1']
        with patch.object(pf.os, 'name', 'nt'), redirect_stdout(StringIO()) as out:
            self.assertEqual(pf.main(argv), 0)
        self.assertIn('preflight: OK', out.getvalue())
        self.assertNotIn(KEY, out.getvalue())
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(pf.main(argv[:2] + ['--key-file', str(self.home / 'none.key')] + argv[4:]), 1)
        self.assertIn('preflight: NG', out.getvalue())


if __name__ == '__main__':
    unittest.main()
