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

            fn = {
                "list": ingest.list_filings,
                "download": ingest.download_filings,
                "exhibits": ingest.download_exhibits,
            }[step]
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


ASK_OWNER_ABOVE_USD = 2  # build plan: ask the owner before a run that could cost more


def _cmd_batch(args: argparse.Namespace) -> int:
    from decimal import Decimal

    from filinglens.db.connection import connect
    from filinglens.llm import batch
    from filinglens.llm.client import LlmClient
    from filinglens.pipeline.ingest import pipeline_config, record_run

    llm = LlmClient()
    if args.batch_command == "list":
        with connect(autocommit=True) as conn:
            rows = conn.execute(
                "SELECT batch_id, task, n_requests, status, succeeded, failed, cost_usd,"
                " submitted_at FROM ops.llm_batches ORDER BY submitted_at DESC LIMIT 20"
            ).fetchall()
        for r in rows:
            print(" ".join(str(r[k]) for k in r))
        return 0
    if args.batch_command == "collect":
        b = batch.wait(llm, args.batch_id, poll_seconds=args.poll)
        out = batch.collect(llm, b.id)
        print(f"collected {b.id}: {out.succeeded} ok, {out.failed} failed, ${out.cost_usd:.4f}")
        return 0

    with connect(autocommit=True) as conn:
        if args.batch_command == "extract":
            from filinglens.extract.risk_factors import batch_requests

            cfg = pipeline_config()
            max_chars = int(cfg["risk_extraction_max_chars"])
            requests = batch_requests(conn, llm, max_chars=max_chars)
        else:
            from filinglens.changes.detector import changes_config
            from filinglens.changes.explain import batch_requests

            ccfg = changes_config()
            requests = batch_requests(conn, llm, ccfg, latest_only=not args.all)
        plan = batch.plan_batch(llm, requests)
        print(
            f"{args.batch_command}: {plan.n} requests to send, {plan.cached} already cached;"
            f" worst case ${plan.worst_case_usd:.2f} at the batch price"
        )
        if args.dry_run:
            return 0
        if plan.worst_case_usd > Decimal(ASK_OWNER_ABOVE_USD) and not args.yes:
            print(f"Over ${ASK_OWNER_ABOVE_USD}: rerun with --yes once the owner has agreed.")
            return 2
        out = batch.run_batch(llm, requests, poll_seconds=args.poll)
        print(
            f"batch: {out.succeeded} ok, {out.failed} failed, ${out.cost_usd:.4f}"
            f" ({', '.join(out.batch_ids) or 'nothing sent'})"
        )
        # the ordinary step: batch replies come from the cache, the rest go live
        if args.batch_command == "extract":
            from filinglens.extract.risk_factors import extract_risks

            result = extract_risks(conn, llm, max_chars=max_chars)
            step = "extract"
        else:
            from filinglens.changes.explain import explain_changes

            result = explain_changes(conn, llm, ccfg, latest_only=not args.all)
            step = "changes_explain"
        result.detail["batch"] = {"ids": out.batch_ids, "cost_usd": float(out.cost_usd)}
        record_run(conn, "cli", step, None, result)
    print(
        f"{step}: in={result.rows_in} out={result.rows_out} rejected={result.rows_rejected}"
        f" {json.dumps(result.detail, default=str)[:800]}"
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


def _cmd_alerts(args: argparse.Namespace) -> int:
    from filinglens.alerts.rules import AlertConfig
    from filinglens.alerts.run import run_alerts, send_test_alert
    from filinglens.alerts.sender import get_sender
    from filinglens.db.connection import connect
    from filinglens.pipeline.ingest import record_run

    cfg = AlertConfig.load()
    with connect(autocommit=True) as conn:
        if args.alerts_command == "list":
            rows = conn.execute(
                "SELECT alert_id, ticker, form, filed_at, status, channel, attempts, subject"
                " FROM ops.alerts ORDER BY alert_id DESC LIMIT %s",
                (args.limit,),
            ).fetchall()
            for r in rows:
                print(
                    f"{r['alert_id']:>5} {r['filed_at']} {r['ticker']:<6} {r['form']:<6}"
                    f" {r['status']:<7} {r['channel']:<4} {r['subject']}"
                )
            print(f"{len(rows)} alert(s)")
            return 0
        sender = get_sender()
        if args.alerts_command == "test":
            email = send_test_alert(
                conn, sender, cfg, ticker=args.ticker, accession_no=args.accession
            )
            print(f"test alert sent via {sender.channel}: {email.subject}")
            return 0
        result = run_alerts(conn, sender, cfg, dry_run=args.dry_run)
        if not args.dry_run:
            record_run(conn, "alerts", "send", "cli", result,
                       status="failed" if result.rows_rejected else "success")  # fmt: skip
    print(
        f"alerts: due={len(result.detail['alerts'])} sent={result.rows_out}"
        f" failed={result.rows_rejected} channel={result.detail['channel']}"
        f" waiting_for_report={len(result.detail['waiting_for_report'])}"
        + (" (dry run: nothing sent)" if args.dry_run else "")
    )
    for a in result.detail["alerts"]:
        print(f"  {a['accession_no']}  {a['subject']}")
    return 1 if result.rows_rejected else 0


def _cmd_config_show(_: argparse.Namespace) -> int:
    settings = get_settings()
    out = settings.safe_dump()
    out["tickers"] = load_tickers(settings)
    print(json.dumps(out, indent=2, default=str))
    return 0


def _cmd_cloud(args: argparse.Namespace) -> int:
    """Phase 6 helpers, run from the owner's machine with the owner's AWS credentials."""
    import boto3

    from filinglens import cloud

    region = args.region
    if args.cloud_command == "secrets":
        names = cloud.push_secrets(boto3.client("ssm", region_name=region), get_settings())
        print(f"wrote {len(names)} SecureString parameters: {', '.join(names)}")
        return 0
    if args.cloud_command == "seed":
        from pathlib import Path

        from filinglens.storage.object_store import s3_client

        settings = get_settings()
        dst = boto3.client("s3", region_name=region)
        res = cloud.mirror_bucket(
            s3_client(settings), settings.s3_bucket, dst, args.bucket, progress=print
        )
        print(f"objects: {res.copied} copied ({res.bytes_copied / 1e6:.1f} MB),"
              f" {res.skipped} already there")  # fmt: skip
        if args.dump:
            size = cloud.upload_seed_dump(dst, args.bucket, Path(args.dump))
            print(f"database dump: {size / 1e6:.1f} MB -> s3://{args.bucket}/{cloud.SEED_DUMP_KEY}")
        return 0
    if args.cloud_command == "release":
        sha, archive = cloud.git_archive(args.ref)
        key = cloud.upload_release(boto3.client("s3", region_name=region), args.bucket, sha,
                                   archive)  # fmt: skip
        print(f"release {sha}: s3://{args.bucket}/{key} ({len(archive) / 1e6:.1f} MB)")
        return 0
    if args.cloud_command == "deploy":
        out = cloud.deploy(boto3.client("ssm", region_name=region), args.instance)
        print(out["stdout"][-4000:])
        if out["stderr"].strip():
            print(out["stderr"][-2000:], file=sys.stderr)
        print(f"deploy: {out['status']}")
        return 0 if out["status"] == "Success" else 1
    ec2 = boto3.client("ec2", region_name=region)
    if args.cloud_command == "start":
        ec2.start_instances(InstanceIds=[args.instance])
    elif args.cloud_command == "stop":
        ec2.stop_instances(InstanceIds=[args.instance])
    inst = ec2.describe_instances(InstanceIds=[args.instance])["Reservations"][0]["Instances"][0]
    print(f"{args.instance}: {inst['State']['Name']} ({inst['InstanceType']})")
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
    ingest.add_argument("step", choices=[*INGEST_STEPS, "exhibits", "process", "all"],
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

    bt = sub.add_parser("batch", help="backfill LLM work as Message Batches (half price)")
    bt_sub = bt.add_subparsers(dest="batch_command", required=True)
    for name, text in (
        ("extract", "batch the pending risk extractions, then run the extract step"),
        ("explain", "batch the pending what-changed reports, then write them"),
    ):
        p = bt_sub.add_parser(name, help=text)
        p.add_argument("--dry-run", action="store_true", help="count and price; send nothing")
        p.add_argument("--yes", action="store_true", help="allow a worst case over $2")
        p.add_argument("--poll", type=float, default=60, help="seconds between status checks")
        if name == "explain":
            p.add_argument("--all", action="store_true", help="every comparison, not the latest")
    col = bt_sub.add_parser("collect", help="wait for a submitted batch and store its results")
    col.add_argument("batch_id")
    col.add_argument("--poll", type=float, default=60)
    bt_sub.add_parser("list", help="recent batches")
    bt.set_defaults(func=_cmd_batch)

    sub.add_parser(
        "wap", help="dbt Write-Audit-Publish: build + test in audit, publish to gold if all pass"
    ).set_defaults(func=_cmd_wap)

    dbt = sub.add_parser("dbt", help="run dbt in transform/ (e.g. filinglens dbt build)")
    dbt.add_argument("dbt_args", nargs=argparse.REMAINDER)
    dbt.set_defaults(func=_cmd_dbt)

    mf = sub.add_parser("mf", help="run MetricFlow (e.g. filinglens mf validate-configs)")
    mf.add_argument("mf_args", nargs=argparse.REMAINDER)
    mf.set_defaults(func=_cmd_mf)

    alerts = sub.add_parser("alerts", help="email alerts for watchlist filings")
    alerts_sub = alerts.add_subparsers(dest="alerts_command", required=True)
    run = alerts_sub.add_parser("run", help="send every alert that is due")
    run.add_argument("--dry-run", action="store_true", help="list them; send nothing")
    run.set_defaults(func=_cmd_alerts)
    test = alerts_sub.add_parser(
        "test", help="send the newest real 8-K with a watched item, marked [TEST]"
    )
    test.add_argument("--ticker", help="default: any watchlist company")
    test.add_argument("--accession", help="a specific 8-K accession number")
    test.set_defaults(func=_cmd_alerts)
    lst = alerts_sub.add_parser("list", help="show recent alerts")
    lst.add_argument("--limit", type=int, default=20)
    lst.set_defaults(func=_cmd_alerts)

    cloud = sub.add_parser("cloud", help="phase 6: the AWS server (see infra/)")
    cloud_sub = cloud.add_subparsers(dest="cloud_command", required=True)
    for name, text in [
        ("secrets", "copy the secrets in .env to SSM Parameter Store (SecureString)"),
        ("seed", "copy local objects (and a database dump) to the server's bucket"),
        ("release", "upload a git archive of a commit to the server's bucket"),
        ("deploy", "run the deploy script on the server through SSM and wait"),
        ("start", "start the server"),
        ("stop", "stop the server (the disk is kept; compute stops billing)"),
        ("status", "show the server's state"),
    ]:
        p = cloud_sub.add_parser(name, help=text)
        p.add_argument("--region", required=True)
        if name in ("seed", "release"):
            p.add_argument("--bucket", required=True)
        if name in ("deploy", "start", "stop", "status"):
            p.add_argument("--instance", required=True)
        if name == "seed":
            p.add_argument("--dump", help="pg_dump -Fc file to restore on an empty server")
        if name == "release":
            p.add_argument("--ref", default="HEAD")
        p.set_defaults(func=_cmd_cloud)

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
