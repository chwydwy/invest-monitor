"""DART-011C: write the DPAPI-stored Gemini key to the Pi key file over SSH standard input (prepared, not run).

    python -X utf8 -B -m dart_v2.key_push --host pi5 --confirm-user-approved

Only for option (b) in docs/DART-011C-RESULT.md, and only after the user approves it in chat. The key goes from
DPAPI to the ssh process's standard input and nowhere else: it is not in any command line, environment variable,
file on this PC, shell history or output. The Pi side writes a temporary file under umask 077, sets mode 600,
renames it into place and prints only `mode:size`. An existing key file is never replaced (exit 3) unless
--replace is given.
"""
import argparse
import re
import shlex
import subprocess
import sys

KEY_DIR = '.config/invest-monitor-v2'
KEY_NAME = 'gemini.key'
HOST = re.compile(r'[A-Za-z0-9_.-]{1,64}')
REMOTE = r'''set -eu
umask 077
dir="$HOME/{dir}"; file="$dir/{name}"
case "$dir" in *"/.config/invest-monitor/"*|*"/.config/invest-monitor") exit 4;; esac
mkdir -p "$dir"; chmod 700 "$dir"
if [ -e "$file" ] && [ "{replace}" != yes ]; then exit 3; fi
tmp=$(mktemp "$dir/.{name}.XXXXXX")
cat > "$tmp"
chmod 600 "$tmp"
mv -f "$tmp" "$file"
stat -c '%a:%s' "$file"
'''


def remote_script(replace=False):
    return REMOTE.format(dir=KEY_DIR, name=KEY_NAME, replace='yes' if replace else 'no')


def push(key, host, *, replace=False, run=subprocess.run):
    """Returns 'written' or a reason. `key` is passed to ssh on standard input only."""
    if not HOST.fullmatch(host or ''):
        raise ValueError('host must be an SSH alias')
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,512}', key or ''):
        raise ValueError('key missing or invalid')
    # ssh joins its arguments into one remote command line, so the script goes as one quoted word.
    argv = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host, 'sh -c ' + shlex.quote(remote_script(replace))]
    # Bytes, not text: text mode on Windows would turn the line end into CRLF on the Pi.
    done = run(argv, input=(key + '\n').encode('ascii'), capture_output=True, timeout=60)
    stdout = done.stdout.decode('ascii', errors='replace') if isinstance(done.stdout, bytes) else done.stdout
    if done.returncode == 3:
        return 'exists_not_replaced'
    if done.returncode == 4:
        return 'refused_v1_settings_folder'
    if done.returncode != 0:
        return f'ssh_failed_{done.returncode}'
    expected = f'600:{len(key) + 1}'
    return 'written' if stdout.strip() == expected else 'unexpected_remote_report'


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m dart_v2.key_push', description=__doc__.splitlines()[0])
    parser.add_argument('--host', default='pi5')
    parser.add_argument('--replace', action='store_true')
    parser.add_argument('--confirm-user-approved', action='store_true', required=True,
                        help='state that the user approved this transfer in chat')
    args = parser.parse_args(argv)
    from .trial_key import load_key
    try:
        result = push(load_key(), args.host, replace=args.replace)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        result = f'error_{type(exc).__name__}'
    print(f'key_push: {result}')   # never the key, its length or a hash of it
    return 0 if result == 'written' else 1


if __name__ == '__main__':
    sys.exit(main())
