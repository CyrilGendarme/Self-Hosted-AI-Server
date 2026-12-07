"""Administration: python -m jarvis.cli <command>

    create-key <name> [--admin]   create an API key (printed once)
    list-keys                     list keys
    revoke-key <name>             revoke a key
    init-db                       create the tables
"""

import argparse
import sys

from sqlalchemy import select

from jarvis.auth import create_api_key
from jarvis.db import ApiKey, get_sessionmaker, init_db


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis")
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-key")
    c.add_argument("name")
    c.add_argument("--admin", action="store_true", help="may send raw ComfyUI workflows and see every job")
    sub.add_parser("list-keys")
    r = sub.add_parser("revoke-key")
    r.add_argument("name")
    sub.add_parser("init-db")
    args = parser.parse_args(argv)

    init_db()
    with get_sessionmaker()() as db:
        if args.cmd == "create-key":
            if db.scalar(select(ApiKey).where(ApiKey.name == args.name)):
                print(f"A key named {args.name!r} already exists", file=sys.stderr)
                return 1
            row, plain = create_api_key(db, args.name, args.admin)
            print(f"API key for {row.name} ({'admin' if row.is_admin else 'standard'}), shown once:\n{plain}")
        elif args.cmd == "list-keys":
            for k in db.scalars(select(ApiKey).order_by(ApiKey.created_at)):
                flags = ("admin " if k.is_admin else "") + ("REVOKED" if k.revoked else "")
                print(f"{k.name:30} {k.prefix}...  last used: {k.last_used_at or '-'}  {flags}")
        elif args.cmd == "revoke-key":
            k = db.scalar(select(ApiKey).where(ApiKey.name == args.name))
            if not k:
                print("No such key", file=sys.stderr)
                return 1
            k.revoked = True
            db.commit()
            print(f"Revoked {args.name}")
        elif args.cmd == "init-db":
            print("Tables ready")
    return 0


if __name__ == "__main__":
    sys.exit(main())
