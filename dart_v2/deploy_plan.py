"""DART-011C: what the recommended Pi layout would put on the Pi, as a read-only plan (git reads only, no network).

    python -X utf8 -B -m dart_v2.deploy_plan [--ref HEAD] [--main main]

Layout A (recommended): the v2 branch is checked out in its own Pi folder (`~/workspace-v2`); the v1 checkout
(`~/workspace`, branch main) and `deploy_pi.py` are untouched. The plan lists the v2 files with their sizes and
runs `deploy_pi.py`'s own restart rules over every path that differs from main, to show that no v1 service
would restart even if those paths ever reached the v1 checkout.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PI_V1 = '~/workspace'
PI_V2 = '~/workspace-v2'
V2_UNITS = ('dart-v2-parallel.service', 'dart-v2-parallel.timer')


def git(*args):
    return subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, encoding='utf-8',
                          check=True).stdout


def tree(ref):
    """[(path, size)] of every file in `ref`."""
    rows = []
    for line in git('ls-tree', '-r', '-l', '--full-tree', ref).splitlines():
        meta, path = line.split('\t', 1)
        size = meta.split()[3]
        rows.append((path, int(size) if size.isdigit() else 0))
    return rows


def plan(ref='HEAD', main='main'):
    import deploy_pi  # the v1 deploy tool's own rules (read only, nothing is run)
    files = tree(ref)
    v2 = [(p, s) for p, s in files if p.startswith('dart_v2/')]
    changed = [p for p in git('diff', '--name-only', main, ref).splitlines() if p]
    outside = [p for p in changed if not p.startswith('dart_v2/') and not p.startswith('docs/')]
    return {
        'layout': 'A: separate Pi checkout of the v2 branch',
        'ref': git('rev-parse', ref).strip(), 'branch': git('rev-parse', '--abbrev-ref', ref).strip(),
        'main': git('rev-parse', main).strip(),
        'pi_folders': {'v1 (untouched)': PI_V1, 'v2': PI_V2},
        'checkout': {'files': len(files), 'bytes': sum(s for _, s in files)},
        'v2_files': {'count': len(v2), 'bytes': sum(s for _, s in v2),
                     'runtime': sorted(p for p, _ in v2 if p.endswith('.py') and not p.split('/')[-1].startswith('test_')),
                     'fixtures': sum(1 for p, _ in v2 if p.startswith('dart_v2/fixtures/')),
                     'systemd': sorted(p for p, _ in v2 if p.startswith('dart_v2/systemd/'))},
        'differs_from_main_outside_dart_v2_and_docs': outside,
        'v1_restarts_if_these_paths_reached_v1': {
            'pipeline': sorted(deploy_pi.required_restarts(changed, pipeline=True)),
            'legacy': sorted(deploy_pi.required_restarts(changed, pipeline=False))},
        'v1_deploy_tool_change': 'none (deploy_pi.py only fetches origin/main into ~/workspace)',
        'v2_units_installed_by_hand': list(V2_UNITS),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m dart_v2.deploy_plan')
    parser.add_argument('--ref', default='HEAD')
    parser.add_argument('--main', default='main')
    args = parser.parse_args(argv)
    print(json.dumps(plan(args.ref, args.main), ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
