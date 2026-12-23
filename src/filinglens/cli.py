"""`filinglens` command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import sys

from filinglens import __version__
from filinglens.config import get_settings, load_tickers


def _cmd_db_migrate(_: argparse.Namespace) -> int:
    from filinglens.db.migrate import migrate

    applied = migrate()
    print(f"applied {len(applied)} migration(s): {', '.join(applied) or 'none pending'}")
    return 0


def _cmd_storage_init(_: argparse.Namespace) -> int:
    from filinglens.storage.object_store import ensure_bucket

    created = ensure_bucket()
    bucket = get_settings().s3_bucket
    print(f"bucket {bucket!r} {'created' if created else 'already exists'}")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    return _cmd_db_migrate(args) or _cmd_storage_init(args)


def _cmd_config_show(_: argparse.Namespace) -> int:
    settings = get_settings()
    out = settings.safe_dump()
    out["tickers"] = load_tickers(settings)
    print(json.dumps(out, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="filinglens")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="apply DB migrations and create the bucket").set_defaults(
        func=_cmd_init
    )

    db = sub.add_parser("db").add_subparsers(dest="db_command", required=True)
    db.add_parser("migrate", help="apply pending migrations").set_defaults(func=_cmd_db_migrate)

    storage = sub.add_parser("storage").add_subparsers(dest="storage_command", required=True)
    storage.add_parser("init", help="create the bucket if missing").set_defaults(
        func=_cmd_storage_init
    )

    config = sub.add_parser("config").add_subparsers(dest="config_command", required=True)
    config.add_parser("show", help="print settings (secrets masked)").set_defaults(
        func=_cmd_config_show
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
