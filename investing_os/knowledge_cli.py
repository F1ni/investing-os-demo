"""Explicit local owner terminal for private knowledge records."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from .knowledge import approve_knowledge, query_knowledge
from .paths import external_path


def main():
    parser = argparse.ArgumentParser(description="Read or approve private knowledge in an owner terminal.")
    parser.add_argument("--store", type=Path, required=True, help="Knowledge SQLite file outside the checkout.")
    commands = parser.add_subparsers(dest="command", required=True)
    query = commands.add_parser("query")
    for field in ("scope", "kind"):
        query.add_argument(f"--{field}", required=True)
    for field in ("issuer", "record-id", "as-of", "since"):
        query.add_argument(f"--{field}")
    query.add_argument("--history", action="store_true")
    query.add_argument("--limit", type=int, default=25)
    approve = commands.add_parser("approve")
    approve.add_argument("draft", type=Path, help="Exact outside-checkout proposal reviewed by the local owner.")
    args = parser.parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
        parser.exit(1, "Use an interactive local owner terminal for private knowledge.\n")
    try:
        path = external_path(args.store)
        if args.command == "query":
            result = query_knowledge(path, scope=args.scope, kind=args.kind, issuer=args.issuer,
                                     record_id=args.record_id, as_of=args.as_of, since=args.since,
                                     history=args.history, limit=args.limit)
        else:
            draft_path = external_path(args.draft)
            with draft_path.open("rb") as stream:
                encoded = stream.read(65_537)
            if len(encoded) > 65_536:
                raise ValueError("The proposal exceeds the maximum size.")
            result = approve_knowledge(path, json.loads(encoded))
    except (OSError, sqlite3.Error):
        parser.exit(1, "The private knowledge store or proposal could not be read.\n")
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
