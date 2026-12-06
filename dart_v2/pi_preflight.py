"""DART-011C: read-only checks on the Pi before the parallel run starts (standard library only, no network).

    python3 -X utf8 -B -m dart_v2.pi_preflight [--db PATH] [--key-file PATH] [--v1-root PATH] [--json]

Each check prints OK, NG or INFO; the exit code is 0 when no check is NG, 1 otherwise. Nothing is written and
the key file is never opened: only its type, owner-only mode and size are looked at, so no key can be printed.
"""
import argparse
import json
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

from . import parallel as pl

MIN_PYTHON = (3, 11)
MIN_FREE_MB = 1024
V1_STATE = Path('.local') / 'state' / 'invest-monitor'
V1_CONFIG = Path('.config') / 'invest-monitor'


def _mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def _private(path, expected, *, posix):
    """(ok, detail) for owner-only permission bits; on Windows permission bits do not apply (INFO)."""
    if not posix:
        return None, 'permission bits not checked on Windows'
    mode = _mode(path)
    return (mode & 0o077) == 0, f'mode {mode:o} (expected {expected:o})'


def check_python(version=None):
    version = tuple(version or sys.version_info[:3])
    return version[:2] >= MIN_PYTHON, '.'.join(map(str, version)) + f' (need {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+)'


def check_sqlite():
    with sqlite3.connect(':memory:') as source, sqlite3.connect(':memory:') as target:
        source.execute('CREATE TABLE t (x)')
        source.execute('INSERT INTO t VALUES (1)')
        source.commit()
        source.backup(target)
        copied = target.execute('SELECT x FROM t').fetchone() == (1,)
    source.close()
    target.close()
    return copied, f'sqlite {sqlite3.sqlite_version}, backup {"works" if copied else "failed"}'


def check_timezone():
    """The timer names Asia/Seoul, so systemd needs the zone; the runner itself does not."""
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo('Asia/Seoul')
        ZoneInfo('America/Los_Angeles')
    except Exception as exc:  # noqa: BLE001 - any failure means the zone is missing
        return False, f'Asia/Seoul unavailable ({type(exc).__name__}); the timer needs it'
    local = os.environ.get('TZ') or (os.path.realpath('/etc/localtime') if os.path.exists('/etc/localtime') else '-')
    return True, f'Asia/Seoul and America/Los_Angeles available; local zone {local}'


def check_disk(folder, min_free_mb=MIN_FREE_MB):
    probe = Path(folder)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free // (1024 * 1024)
    return free >= min_free_mb, f'{free:,} MB free at {probe} (need {min_free_mb:,} MB)'


def check_folder(path, *, posix):
    path = Path(path)
    if not path.exists():
        return False, f'{path} missing'
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        return False, f'{path} is not a plain folder'
    ok, detail = _private(path, 0o700, posix=posix)
    return (True if ok is None else ok), f'{path}: {detail}'


def check_key_file(path, *, home, posix):
    """Type, owner-only mode, size and place only. The file is not opened."""
    path = Path(path)
    if pl.v1_area(path.parent) or _inside(path, Path(home) / V1_CONFIG):
        return False, 'key file is in the v1 settings folder'
    if not path.exists():
        return False, f'{path} missing'
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_nlink != 1:
        return False, f'{path} is not a plain file'
    if not 1 <= info.st_size <= 1024:
        return False, f'size {info.st_size} bytes (expected one key line, 1-1024 bytes)'
    ok, detail = _private(path, 0o600, posix=posix)
    return (True if ok is None else ok), f'{path}: {detail}, {info.st_size} bytes'


def _inside(child, parent):
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def check_db_path(db, *, home):
    db = Path(db)
    if _inside(db, Path(home) / V1_STATE):
        return False, 'database is inside the v1 state folder'
    try:
        path, exists = pl.checked_db(db)
    except ValueError as exc:
        return False, str(exc)
    return True, f'{path} ({"exists" if exists else "not created yet"})'


def check_v1_root(root):
    root = Path(root)
    missing = [name for name in pl.V1_MODULES + pl.V1_LISTS if not (root / name).is_file()]
    if missing:
        return False, f'{root}: missing {", ".join(missing)}'
    differ = pl.v1_module_differences(root)
    if differ:
        return False, f'{root}: v1 filter modules differ from this checkout: {", ".join(differ)}'
    return True, f'{root}: {len(pl.V1_MODULES)} filter modules match, {len(pl.V1_LISTS)} list files present'


def check_pins():
    try:
        record = pl.pins()['record']
    except ValueError as exc:
        return False, str(exc)
    return True, f"policy {record['policy_file_sha256'][:16]}… ({record['policy_version']}), rules, criteria, prompts"


def check_rules(root):
    try:
        rules = pl.V1Rules(root)
    except (ValueError, OSError, KeyError) as exc:
        return False, f'{type(exc).__name__}: {exc}'
    return True, f'{len(rules.companies)} companies, groups ' + ', '.join(f'{g} {len(n)}' for g, n in rules.groups.items())


def run_checks(*, db, key_file, v1_root, home=None, posix=None, min_free_mb=MIN_FREE_MB):
    home = Path(home or Path.home())
    posix = os.name != 'nt' if posix is None else posix
    db = Path(db)
    checks = [
        ('python', check_python()),
        ('sqlite_backup', check_sqlite()),
        ('time_zone', check_timezone()),
        ('disk', check_disk(db.parent, min_free_mb)),
        ('state_folder', check_folder(db.parent, posix=posix)),
        ('database_path', check_db_path(db, home=home)),
        ('key_folder', check_folder(Path(key_file).parent, posix=posix)),
        ('key_file', check_key_file(key_file, home=home, posix=posix)),
        ('v1_root', check_v1_root(v1_root)),
        ('v1_rules', check_rules(v1_root)),
        ('pins', check_pins()),
    ]
    return [{'check': name, 'result': 'OK' if ok else 'NG', 'detail': detail} for name, (ok, detail) in checks]


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m dart_v2.pi_preflight', description=__doc__.splitlines()[0])
    parser.add_argument('--db', default=os.environ.get('DART_V2_PARALLEL_DB') or str(pl.default_db()))
    parser.add_argument('--key-file', default=str(pl.default_key_file()))
    parser.add_argument('--v1-root', default=str(pl.v1_root()))
    parser.add_argument('--min-free-mb', type=int, default=MIN_FREE_MB)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    results = run_checks(db=args.db, key_file=args.key_file, v1_root=args.v1_root, min_free_mb=args.min_free_mb)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"{r['result']:2}  {r['check']:14} {r['detail']}")
    failed = [r['check'] for r in results if r['result'] == 'NG']
    print(f"preflight: {'OK' if not failed else 'NG ' + ', '.join(failed)}")
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
