import os
import tempfile
import unittest
from pathlib import Path

from .trial_key import KeyStoreError, dpapi, load_key, store_key


class TrialKeyTest(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = work / 'profile' / 'test.dpapi'

    @staticmethod
    def transform(value, *, decrypt):
        if decrypt and value == b'fake_encrypted_key':
            return b'mock.key'
        if not decrypt and value == b'mock.key':
            return b'fake_encrypted_key'
        raise KeyStoreError('dpapi_failed')

    def test_fake_registration_and_overwrite_refusal(self):
        with self.assertRaises(FileNotFoundError):
            load_key(path=self.path, transform=self.transform)
        store_key('mock.key', path=self.path, transform=self.transform)
        self.assertNotIn(b'mock.key', self.path.read_bytes())
        self.assertEqual(load_key(path=self.path, transform=self.transform), 'mock.key')
        with self.assertRaises(FileExistsError):
            store_key('mock.key', path=self.path, transform=self.transform)

    def test_invalid_secret_and_unreadable_store(self):
        with self.assertRaises(KeyStoreError):
            store_key('not\na-key', path=self.path, transform=self.transform)
        self.path.parent.mkdir()
        self.path.write_bytes(b'damaged')
        with self.assertRaises(KeyStoreError):
            load_key(path=self.path, transform=self.transform)

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI required')
    def test_native_dpapi_roundtrip_with_placeholder(self):
        store_key('fake.dpapi-placeholder', path=self.path)
        self.assertNotIn(b'fake.dpapi-placeholder', self.path.read_bytes())
        self.assertEqual(load_key(path=self.path), 'fake.dpapi-placeholder')
        with self.assertRaises(KeyStoreError):
            dpapi(b'damaged ciphertext', decrypt=True)
