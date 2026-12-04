import argparse
import json
import sqlite3
from pathlib import Path
from xml.etree import ElementTree

from .replay import default_db, inspect_db, replay


def main():
    parser = argparse.ArgumentParser(description='Replay a local DART RSS file into a test SQLite database.')
    commands = parser.add_subparsers(dest='command', required=True)
    ingest = commands.add_parser('replay', help='Store pre-filter items from a local RSS file')
    ingest.add_argument('--rss', type=Path, required=True)
    inspect = commands.add_parser('inspect', help='Read the stored items without creating a database')
    for command in (ingest, inspect):
        command.add_argument('--db', type=Path, default=default_db(), help='Test SQLite path')
    args = parser.parse_args()
    try:
        result = replay(args.rss, args.db) if args.command == 'replay' else inspect_db(args.db)
    except ElementTree.ParseError as exc:
        parser.exit(2, f'error: Invalid RSS XML: {exc}\n')
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f'error: {exc}\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
