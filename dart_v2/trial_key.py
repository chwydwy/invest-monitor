"""DPAPI storage for the current Windows user's pi5dart Gemini trial key."""

import argparse
import ctypes
import getpass
import os
import re
import stat
import sys
import warnings
try:  # importable on Linux (Pi5) too; DPAPI itself still requires Windows
    from ctypes import wintypes
except (ImportError, ValueError):
    wintypes = None
from pathlib import Path


KEY_PATTERN = re.compile(r'[A-Za-z0-9_.-]{1,512}')
PROTECTION_CONTEXT = b'invest-monitor/pi5dart/gemini-trial/v1'
CRYPTPROTECT_UI_FORBIDDEN = 1


class KeyStoreError(ValueError):
    pass


def key_path():
    return Path.home() / 'AppData' / 'Local' / 'invest-monitor' / 'dart-v2-gemini.dpapi'


def verify_node(path, *, directory=False):
    info = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected_type(info.st_mode) or
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
            (not directory and info.st_nlink != 1)):
        raise KeyStoreError('unsafe_key_path')


class Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.POINTER(ctypes.c_ubyte))]  # DWORD


def dpapi(content, *, decrypt):
    if os.name != 'nt':
        raise KeyStoreError('windows_required')
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    local_free = ctypes.WinDLL('kernel32').LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    source_buffer = (ctypes.c_ubyte * len(content)).from_buffer_copy(content)
    context_buffer = (ctypes.c_ubyte * len(PROTECTION_CONTEXT)).from_buffer_copy(PROTECTION_CONTEXT)
    source = Blob(len(content), source_buffer)
    context = Blob(len(PROTECTION_CONTEXT), context_buffer)
    target = Blob()
    # No LOCAL_MACHINE flag: protection is bound to the current Windows user.
    action = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    action.restype = wintypes.BOOL
    action.argtypes = [ctypes.POINTER(Blob),
                       ctypes.c_void_p if decrypt else wintypes.LPCWSTR,
                       ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                       wintypes.DWORD, ctypes.POINTER(Blob)]
    try:
        if not action(ctypes.byref(source), None, ctypes.byref(context), None, None,
                      CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(target)):
            raise KeyStoreError('dpapi_failed')
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.memset(source_buffer, 0, len(content))
        if target.data:
            ctypes.memset(target.data, 0, target.size)
            local_free(ctypes.cast(target.data, ctypes.c_void_p))


def load_key(*, path=None, transform=dpapi):
    path = key_path() if path is None else path
    verify_node(path.parent, directory=True)
    verify_node(path)
    with path.open('rb') as f:
        protected = f.read(8193)
    if not protected or len(protected) > 8192:
        raise KeyStoreError('invalid_key_file')
    key = transform(protected, decrypt=True).decode('ascii')
    if not KEY_PATTERN.fullmatch(key):
        raise KeyStoreError('invalid_key_file')
    return key


def store_key(key, *, path=None, transform=dpapi):
    if not KEY_PATTERN.fullmatch(key):
        raise KeyStoreError('invalid_key')
    path = key_path() if path is None else path
    path.parent.mkdir(exist_ok=True)
    verify_node(path.parent, directory=True)
    protected = transform(key.encode('ascii'), decrypt=False)
    with path.open('xb') as f:
        f.write(protected)


def main():
    parser = argparse.ArgumentParser(description='Manage the pi5dart Gemini trial key')
    parser.add_argument('command', choices=('register', 'check'))
    args = parser.parse_args()
    try:
        if args.command == 'register':
            try:
                load_key()
            except FileNotFoundError:
                if not sys.stdin.isatty():
                    raise KeyStoreError('interactive_terminal_required')
                with warnings.catch_warnings():
                    warnings.simplefilter('error', getpass.GetPassWarning)
                    key = getpass.getpass('pi5dart Gemini trial key (hidden): ').strip()
                store_key(key)
                del key
            except (KeyStoreError, OSError, UnicodeError):
                print('saved_key_unreadable')
                return 2
        load_key()
    except FileNotFoundError:
        print('key_registered=false')
        return 2
    except (OSError, KeyStoreError, UnicodeError, getpass.GetPassWarning):
        print('key_readable=false')
        return 2
    print('key_readable=true')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
