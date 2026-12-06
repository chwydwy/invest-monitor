"""DART-011C key push: the key travels on ssh standard input only (fake runner, nothing is sent)."""
import shlex
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from . import key_push as kp

KEY = 'AQ.fakeKEY_123-x'


class KeyPushTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket', side_effect=AssertionError('No sockets')))
        self.enterContext(patch('subprocess.run', side_effect=AssertionError('No real ssh')))
        self.seen = []

    def runner(self, code=0, out=None):
        def run(argv, **kw):
            self.seen.append((argv, kw))
            stdout = out if out is not None else f'600:{len(KEY) + 1}\n'
            return subprocess.CompletedProcess(argv, code, stdout.encode('ascii'), b'')
        return run

    def test_key_only_on_standard_input(self):
        self.assertEqual(kp.push(KEY, 'pi5', run=self.runner()), 'written')
        argv, kw = self.seen[0]
        self.assertNotIn(KEY, ' '.join(argv))
        self.assertEqual(kw['input'], (KEY + '\n').encode('ascii'))   # bytes: no CRLF from Windows text mode
        self.assertNotIn('text', kw)
        self.assertEqual(argv[:6], ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', 'pi5'])
        self.assertEqual(len(argv), 7)
        self.assertTrue(argv[-1].startswith("sh -c 'set -eu"))
        self.assertEqual(shlex.split(argv[-1]), ['sh', '-c', kp.remote_script()])
        script = argv[-1]
        for part in ('umask 077', 'chmod 600 "$tmp"', 'mv -f "$tmp" "$file"', 'exit 3', '.config/invest-monitor-v2'):
            self.assertIn(part, script)

    def test_outcomes(self):
        self.assertEqual(kp.push(KEY, 'pi5', run=self.runner(3, '')), 'exists_not_replaced')
        self.assertEqual(kp.push(KEY, 'pi5', run=self.runner(4, '')), 'refused_v1_settings_folder')
        self.assertEqual(kp.push(KEY, 'pi5', run=self.runner(255, '')), 'ssh_failed_255')
        self.assertEqual(kp.push(KEY, 'pi5', run=self.runner(0, '644:17')), 'unexpected_remote_report')
        self.assertIn('[ "yes" != yes ]', kp.remote_script(replace=True))
        for host in ('pi5; rm -rf /', '', 'a b'):
            with self.assertRaises(ValueError):
                kp.push(KEY, host, run=self.runner())
        with self.assertRaises(ValueError):
            kp.push('bad key', 'pi5', run=self.runner())

    def test_cli_requires_confirmation_and_never_prints_the_key(self):
        with self.assertRaises(SystemExit), redirect_stdout(StringIO()), patch('sys.stderr', StringIO()):
            kp.main(['--host', 'pi5'])
        with patch('dart_v2.trial_key.load_key', return_value=KEY), \
                patch.object(kp, 'push', side_effect=lambda key, host, replace: 'written'), \
                redirect_stdout(StringIO()) as out:
            self.assertEqual(kp.main(['--host', 'pi5', '--confirm-user-approved']), 0)
        self.assertEqual(out.getvalue(), 'key_push: written\n')


if __name__ == '__main__':
    unittest.main()
