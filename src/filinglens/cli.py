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


INGEST_STEPS = ["list", "download", "stage", "extract", "publish"]


def _run_step(step: str, reprocess: bool = False) -> int:
    from filinglens.db.connection import connect
    from filinglens.pipeline import ingest

    status = "success"
    with connect(autocommit=True) as conn:
        if step == "stage":
            from filinglens.embed.embedder import get_embedder
            from filinglens.storage.object_store import ObjectStore

            result = ingest.stage_filings(conn, ObjectStore(), get_embedder(), reprocess=reprocess)
        elif step == "extract":
            from filinglens.extract.risk_factors import extract_risks
            from filinglens.llm.client import LlmClient

            cfg = ingest.pipeline_config()
            result = extract_risks(
                conn, LlmClient(), max_chars=int(cfg["risk_extraction_max_chars"])
            )
        elif step == "publish":
            from filinglens.pipeline.wap import audit_and_publish, run_status

            result = audit_and_publish(conn)
            status = run_status(result)
        else:
            from filinglens.edgar.client import EdgarClient

            fn = {"list": ingest.list_filings, "download": ingest.download_filings}[step]
            result = fn(conn, EdgarClient())
        ingest.record_run(conn, "cli", step, None, result, status=status)
    print(
        f"{step}: in={result.rows_in} out={result.rows_out} rejected={result.rows_rejected}"
        f" {json.dumps(result.detail, default=str)[:800]}"
    )
    return 0


def _cmd_ingest(args: argparse.Namespace) -> int:
    steps = {
        "all": INGEST_STEPS,
        "process": ["stage", "extract", "publish"],
    }.get(args.step, [args.step])
    for step in steps:
        _run_step(step, reprocess=args.reprocess)
    return 0


def _cmd_xbrl_refresh(_: argparse.Namespace) -> int:
    from filinglens.db.connection import connect
    from filinglens.edgar.client import EdgarClient
    from filinglens.pipeline.ingest import record_run
    from filinglens.pipeline.xbrl import refresh_xbrl

    with connect(autocommit=True) as conn:
        result = refresh_xbrl(conn, EdgarClient())
        record_run(conn, "cli", "xbrl_refresh", None, result)
    print(f"xbrl: raw={result.rows_in} loaded={result.rows_out} failed={result.rows_rejected}")
    return 1 if result.rows_rejected else 0


def _cmd_changes(args: argparse.Namespace) -> int:
    from filinglens.changes.detector import changes_config, detect_changes
    from filinglens.db.connection import connect
    from filinglens.pipeline.ingest import record_run

    cfg = changes_config()
    status = "success"
    with connect(autocommit=True) as conn:
        if args.changes_command == "detect":
            from filinglens.embed.embedder import get_embedder

            result = detect_changes(conn, get_embedder(), cfg)
        else:
            from filinglens.changes.explain import explain_changes
            from filinglens.llm.client import LlmClient

            result = explain_changes(
                conn, LlmClient(), cfg, latest_only=not args.all, retry_blocked=args.retry
            )
            status = "blocked" if result.rows_rejected else "success"
        record_run(conn, "cli", f"changes_{args.changes_command}", None, result, status=status)
    print(
        f"{args.changes_command}: in={result.rows_in} out={result.rows_out}"
        f" rejected={result.rows_rejected} {json.dumps(result.detail, default=str)[:1500]}"
    )
    return 0


def _cmd_wap(_: argparse.Namespace) -> int:
    import tempfile

    from filinglens.transform import dbt_wap

    with tempfile.TemporaryDirectory(prefix="dbt-") as target:
        result = dbt_wap(target_path=target)
    if result.ok:
        print(f"published {len(result.published)}: {', '.join(result.published)}")
        return 0
    print(f"BLOCKED at {result.stage}; gold and ref unchanged")
    for f in result.failures:
        print(f"  {f}")
    return 1


def _cmd_dbt(args: argparse.Namespace) -> int:
    from filinglens.transform import run_dbt

    return 0 if run_dbt(args.dbt_args) else 1


def _cmd_mf(args: argparse.Namespace) -> int:
    from filinglens.transform import run_mf

    proc = run_mf(args.mf_args)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    return proc.returncode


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

    ingest = sub.add_parser("ingest", help="run pipeline steps without Airflow")
    ingest.add_argument("step", choices=[*INGEST_STEPS, "process", "all"],
                        help="process = stage + extract + publish")  # fmt: skip
    ingest.add_argument("--reprocess", action="store_true", help="re-stage published filings")
    ingest.set_defaults(func=_cmd_ingest)

    xbrl = sub.add_parser("xbrl").add_subparsers(dest="xbrl_command", required=True)
    xbrl.add_parser(
        "refresh", help="download company facts and reload silver.financial_facts"
    ).set_defaults(func=_cmd_xbrl_refresh)

    changes = sub.add_parser("changes", help="what changed between consecutive 10-Ks")
    changes_sub = changes.add_subparsers(dest="changes_command", required=True)
    changes_sub.add_parser("detect", help="compare each 10-K with the previous one (no LLM)")
    explain = changes_sub.add_parser("explain", help="write the reports (Claude)")
    explain.add_argument("--all", action="store_true", help="every comparison, not just the latest")
    explain.add_argument("--retry", action="store_true", help="retry reports the guard blocked")
    changes.set_defaults(func=_cmd_changes)

    sub.add_parser(
        "wap", help="dbt Write-Audit-Publish: build + test in audit, publish to gold if all pass"
    ).set_defaults(func=_cmd_wap)

    dbt = sub.add_parser("dbt", help="run dbt in transform/ (e.g. filinglens dbt build)")
    dbt.add_argument("dbt_args", nargs=argparse.REMAINDER)
    dbt.set_defaults(func=_cmd_dbt)

    mf = sub.add_parser("mf", help="run MetricFlow (e.g. filinglens mf validate-configs)")
    mf.add_argument("mf_args", nargs=argparse.REMAINDER)
    mf.set_defaults(func=_cmd_mf)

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
