import argparse
import json
import os
import sys
import traceback
from contextlib import ExitStack

from checks import compare_object_inventories, run_postchecks, run_prechecks, verify_schema_drift
from db import connect
from replicator import (
    assert_clean_state,
    create_publications_and_slots,
    create_subscriptions,
    emergency_rollback,
    find_orchestrator_objects,
    lock_source_writes,
    capture_source_change_counter,
    verify_no_source_changes,
    teardown_upgrade_replication,
    unlock_source_writes,
    verify_source_is_locked,
    verify_origin_lsn_not_behind_slots,
)
from schema_sync import reindex_database, sync_schema, sync_sequences
from seeding.pgbackrest_seed import restore_command, validate_pgbackrest_compatibility
from utils import max_lsn, redact, sub_for_pub
from verify_parity import verify_data_parity
from migration_state import append_audit_event, new_migration_run, validate_cutover_resume, write_migration_state

MODES = ["precheck", "setup-replication", "postcheck", "verify-parity", "upgrade-cutover", "rollback"]


def build_parser():
    p = argparse.ArgumentParser(description="Universal PostgreSQL Logical Replication & Upgrade Orchestrator")
    p.add_argument("--mode", required=True, choices=MODES)
    p.add_argument("--seeding", default="logical-copy", choices=["logical-copy", "pgbackrest-pitr", "cloud-snapshot-clone"])
    p.add_argument("--seed-phase", choices=["prepare", "attach"],
                   help="Physical seeding only. prepare: create publications+slots and print the LSN. "
                        "attach: after the target was restored/cloned, create the subscriptions.")
    p.add_argument("--origin-lsn", help="attach phase: LSN the restored/cloned target is consistent with")
    p.add_argument("--sync-schema", action="store_true", help="logical-copy: pg_dump/psql the schema first")
    p.add_argument("--keep-owner-acl", action="store_true", help="schema sync keeps owners/GRANTs (roles must exist)")
    p.add_argument("--lock-source", action="store_true", help="cutover: make source read-only and terminate client sessions")
    p.add_argument("--confirm", action="store_true", help="required for destructive modes (upgrade-cutover, rollback)")
    p.add_argument("--reindex", action="store_true", help="cutover: REINDEX the target afterwards (blocking)")
    p.add_argument("--pgbackrest-stanza", default="main")
    p.add_argument("--target-pgdata", default="/var/lib/postgresql/data")
    p.add_argument("--threshold-gb", type=float, default=500.0)
    p.add_argument("--large-sample-rows", type=int, default=None, help="optional row sample cap for large-table checksums")
    p.add_argument("--catchup-timeout", type=int, default=None,
                   help="seconds to wait for replication to become healthy (default: 600 for cutover, 0 otherwise)")
    p.add_argument("--debug", action="store_true", help="print tracebacks")
    p.add_argument("--dry-run", action="store_true", help="validate arguments and print the action plan without database changes")
    p.add_argument("--state-file", default=os.environ.get("MIGRATION_STATE_FILE"),
                   help="optional JSON file used to persist cutover stage state")
    p.add_argument("--audit-log", default=os.environ.get("MIGRATION_AUDIT_LOG"),
                   help="optional JSON Lines file for migration audit events")
    p.add_argument("--resume-cutover", action="store_true",
                   help="resume an interrupted cutover after confirming persisted recovery state")
    p.add_argument("--manifest-file", default=os.environ.get("MIGRATION_MANIFEST_FILE"),
                   help="optional JSON file containing source/target object inventory and findings")
    p.add_argument("--seeding-plan-file", default=os.environ.get("SEEDING_PLAN_FILE"),
                   help="optional JSON file containing the fast-seeding channel plan")
    p.add_argument("--large-table-channel-concurrency", type=int, default=4,
                   help="maximum large-table snapshot/replication channels prepared concurrently")
    return p


def build_seeding_plan(report, concurrency=4):
    """Separates small-table logical copy from large-table snapshot/PITR channels."""
    small_tables = report["standard_tables"]
    large_tables = report["large_tables"]
    channel_count = min(concurrency, max(1, len(large_tables)))
    return {
        "small_tables": [
            {"schema": schema, "table": table, "size_bytes": size}
            for schema, table, size, _ in small_tables
        ],
        "large_table_channels": [
            {
                "channel": index + 1,
                "schema": table[0],
                "table": table[1],
                "size_bytes": table[2],
                "method": "physical_snapshot_or_pgbackrest",
                "logical_catchup": True,
            }
            for index, table in enumerate(large_tables)
        ],
        "channel_count": channel_count,
        "recommended_strategy": (
            "Use a physical snapshot or pgBackRest restore for large tables, then attach dedicated "
            "logical subscriptions for catch-up. Keep small tables on the standard logical channel."
        ),
    }


def write_seeding_plan(path, plan):
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = __import__("tempfile").mkstemp(prefix=".seeding-plan-", dir=directory, text=True)
    try:
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(plan, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def write_manifest(path, manifest):
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = __import__("tempfile").mkstemp(prefix=".migration-manifest-", dir=directory, text=True)
    try:
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def require_env(name):
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Environment variable {name} is required.")
    return value


def print_prechecks(report):
    src, tgt = report["src_meta"], report["tgt_meta"]
    print(f"[PASS] Source PG {src['version']} ({src['provider']} | {src['os_type']}/{src['arch']})")
    if tgt:
        print(f"[PASS] Target PG {tgt['version']} ({tgt['provider']} | {tgt['os_type']}/{tgt['arch']})")
    print(
        f"[INFO] Partitioned Tables: {report['has_partitions']} | "
        f"Standard Tables: {len(report['standard_tables'])} | Large Tables: {len(report['large_tables'])}"
    )
    inventory = report.get("object_inventory", {})
    if inventory:
        print(
            "[INFO] Special objects: "
            f"{len(inventory['large_objects'])} large object(s), "
            f"{len(inventory['unlogged_tables'])} unlogged table(s), "
            f"{len(inventory['materialized_views'])} materialized view(s), "
            f"{len(inventory['foreign_tables'])} foreign table(s), "
            f"{len(inventory['indexes'])} index(es), "
            f"{len(inventory['constraints'])} constraint(s), "
            f"{len(inventory['triggers'])} trigger(s), "
            f"{len(inventory['functions'])} function(s), "
            f"{len(inventory['views'])} view(s), "
            f"{len(inventory['sequences'])} sequence(s), "
            f"{len(inventory['extensions'])} extension(s)"
        )


def physical_prepare(args, src_conn, threshold_bytes):
    report = run_prechecks(src_conn, None, seeding_method=args.seeding, size_threshold=threshold_bytes)
    if args.seeding == "pgbackrest-pitr":
        validate_pgbackrest_compatibility(src_conn, args.pgbackrest_stanza, args.target_pgdata)
    assert_clean_state(src_conn)
    slots = create_publications_and_slots(
        src_conn, report["standard_tables"], report["large_tables"],
        src_version=report["src_meta"]["version"], create_slots=True,
    )
    restore_lsn = max_lsn(slots.values())
    print(f"\n[ACTION REQUIRED] Slots created. Seed the target from a backup/snapshot that is consistent at "
          f"or after LSN {restore_lsn}.")
    if args.seeding == "pgbackrest-pitr":
        print("  Run on the TARGET host (PostgreSQL stopped), then start PostgreSQL and let it promote:")
        print("  " + " ".join(restore_command(args.pgbackrest_stanza, restore_lsn, args.target_pgdata)))
    else:
        print("  Take the cloud snapshot / clone and record the exact LSN it is consistent with.")
    print("  If the clone is a lower major version, pg_upgrade it before attaching.")
    print(f"  Then run: --mode setup-replication --seeding {args.seeding} --seed-phase attach --origin-lsn <LSN>")
    print(f"ORIGIN_LSN_MINIMUM={restore_lsn}")


def physical_attach(args, src_conn, tgt_conn, sub_src_uri, threshold_bytes):
    if not args.origin_lsn:
        raise RuntimeError("--origin-lsn is required for --seed-phase attach.")
    run_prechecks(src_conn, tgt_conn, seeding_method=args.seeding, size_threshold=threshold_bytes, guardrails=False)
    verify_origin_lsn_not_behind_slots(src_conn, args.origin_lsn)
    objs = find_orchestrator_objects(src_conn, tgt_conn)
    if not objs["publications"]:
        raise RuntimeError("No orchestrator publications on source; run --seed-phase prepare first.")
    if objs["subscriptions"]:
        raise RuntimeError(f"Subscriptions already exist on target: {objs['subscriptions']}")
    sub_names = [sub_for_pub(p) for p in objs["publications"]]
    create_subscriptions(tgt_conn, sub_src_uri, sub_names, copy_data=False, origin_lsn=args.origin_lsn)


def logical_setup(args, src_conn, tgt_conn, src_uri, tgt_uri, sub_src_uri, threshold_bytes):
    report = run_prechecks(src_conn, tgt_conn, seeding_method=args.seeding, size_threshold=threshold_bytes)
    assert_clean_state(src_conn, tgt_conn)
    if args.sync_schema:
        sync_schema(src_uri, tgt_uri, keep_owner_acl=args.keep_owner_acl)
    try:
        slots = create_publications_and_slots(
            src_conn, report["standard_tables"], report["large_tables"],
            src_version=report["src_meta"]["version"], create_slots=False,
        )
        create_subscriptions(tgt_conn, sub_src_uri, list(slots), copy_data=True)
        sync_sequences(src_conn, tgt_conn, buffer=10000, strict=False)
    except Exception:
        print("[ERROR] Setup failed part-way. Cleaning up publications, slots, subscriptions, and locks.", file=sys.stderr)
        try:
            emergency_rollback(src_conn, tgt_conn)
            print("[OK] Partial setup cleaned up automatically.", file=sys.stderr)
        except Exception as cleanup_exc:
            print(
                f"[ERROR] Automatic setup cleanup failed: {cleanup_exc}. "
                "Run --mode rollback --confirm.",
                file=sys.stderr,
            )
        raise


def cutover(args, src_conn, tgt_conn, threshold_bytes):
    if not args.confirm:
        raise RuntimeError("upgrade-cutover is destructive (drops replication). Re-run with --confirm.")
    if not args.lock_source:
        raise RuntimeError("Refusing to cut over with a writable source: re-run with --lock-source.")
    validate_cutover_resume(args.state_file, args.resume_cutover)
    run_id = new_migration_run("upgrade-cutover", args.state_file)

    timeout = args.catchup_timeout if args.catchup_timeout is not None else 600
    locked = False
    past_point_of_no_return = False
    try:
        if args.lock_source:
            write_migration_state(args.state_file, "upgrade-cutover", "locking_source", run_id=run_id)
            append_audit_event(args.audit_log, "upgrade-cutover", "lock_started", run_id=run_id)
            # Set before the lock call: it may fail after ALTER DATABASE changed source state.
            locked = True
            lock_source_writes(src_conn, terminate_sessions=True)
            verify_source_is_locked(src_conn)
            source_change_counter = capture_source_change_counter(src_conn)

        # 0 lag + exact row-count/checksum parity, evaluated AFTER writes stopped.
        write_migration_state(args.state_file, "upgrade-cutover", "waiting_for_replication", run_id=run_id)
        run_postchecks(src_conn, tgt_conn, max_allowed_lag_bytes=0, timeout_s=timeout)
        write_migration_state(args.state_file, "upgrade-cutover", "running_prechecks", run_id=run_id)
        report = run_prechecks(
            src_conn, tgt_conn, seeding_method=args.seeding, size_threshold=threshold_bytes, guardrails=False
        )
        verify_schema_drift(src_conn, tgt_conn)
        verify_no_source_changes(src_conn, source_change_counter)
        write_migration_state(args.state_file, "upgrade-cutover", "verifying_exact_parity", run_id=run_id)
        verify_data_parity(
            src_conn, tgt_conn, report["standard_tables"] + report["large_tables"],
            large_table_sample_rows=None, size_threshold=threshold_bytes,
        )
        verify_no_source_changes(src_conn, source_change_counter)
        write_migration_state(args.state_file, "upgrade-cutover", "syncing_sequences", run_id=run_id)
        sync_sequences(src_conn, tgt_conn, buffer=0, strict=True)

        write_migration_state(args.state_file, "upgrade-cutover", "tearing_down_replication", run_id=run_id)
        past_point_of_no_return = True
        teardown_upgrade_replication(src_conn, tgt_conn)
        physical = args.seeding != "logical-copy"
        if args.reindex or (physical and report["cross_os_warning"]):
            reindex_database(tgt_conn)
        write_migration_state(args.state_file, "upgrade-cutover", "complete", run_id=run_id)
        append_audit_event(args.audit_log, "upgrade-cutover", "cutover_complete", run_id=run_id)
        print("[COMPLETE] Cutover finished. Run ANALYZE if not done, then point the application at the Target DB.")
    except Exception:
        if locked and not past_point_of_no_return:
            try:
                unlock_source_writes(src_conn)
                write_migration_state(args.state_file, "upgrade-cutover", "aborted_source_unlocked", run_id=run_id)
                print("[INFO] Cutover aborted before teardown: source unlocked, replication left intact. Fix and retry.")
            except Exception as unlock_exc:  # noqa: BLE001
                print(f"[ERROR] Could not unlock source automatically: {unlock_exc}. Run --mode rollback --confirm.", file=sys.stderr)
        elif past_point_of_no_return:
            write_migration_state(args.state_file, "upgrade-cutover", "failed_after_teardown_started", run_id=run_id)
            print("[ERROR] Failed AFTER teardown started. Source stays LOCKED on purpose; inspect before unlocking.", file=sys.stderr)
        else:
            write_migration_state(args.state_file, "upgrade-cutover", "failed_before_lock", run_id=run_id)
        append_audit_event(
            args.audit_log,
            "upgrade-cutover",
            "cutover_failed",
            {"stage": "pre_teardown" if not past_point_of_no_return else "post_teardown"},
            run_id=run_id,
        )
        raise


def run(args):
    if args.dry_run:
        if args.mode == "rollback" and not args.confirm:
            raise RuntimeError("rollback drops all replication objects. Re-run with --confirm.")
        if args.mode == "upgrade-cutover":
            if not args.confirm:
                raise RuntimeError("upgrade-cutover is destructive (drops replication). Re-run with --confirm.")
            if not args.lock_source:
                raise RuntimeError("Refusing to cut over with a writable source: use --lock-source.")
        if args.mode == "setup-replication" and args.seeding != "logical-copy" and not args.seed_phase:
            raise RuntimeError(f"--seeding {args.seeding} requires --seed-phase prepare|attach.")

        actions = {
            "precheck": "Connect read-only and validate source/target compatibility.",
            "setup-replication": "Create publications and subscriptions; optionally sync schema and sequences.",
            "postcheck": "Inspect subscription, slot, apply-worker, and lag health.",
            "verify-parity": "Read source and target and compare full table counts/checksums.",
            "upgrade-cutover": "Lock source, verify exact parity, sync sequences, then tear down replication.",
            "rollback": "Drop orchestrator subscriptions, publications, slots, and reset the read-only source setting.",
        }
        print("[DRY-RUN] No database changes will be made.")
        print(f"[DRY-RUN] Mode: {args.mode}")
        print(f"[DRY-RUN] Planned action: {actions[args.mode]}")
        if args.mode == "upgrade-cutover":
            print(f"[DRY-RUN] Source lock: {'enabled' if args.lock_source else 'disabled'}")
            print("[DRY-RUN] Cutover parity: exact (sampling is not permitted)")
        if args.mode in {"precheck", "setup-replication", "verify-parity"}:
            src_uri = require_env("SOURCE_DB_URI")
            tgt_uri = os.environ.get("TARGET_DB_URI")
            if args.mode in {"setup-replication", "verify-parity"} and not tgt_uri:
                raise RuntimeError(f"TARGET_DB_URI is required for {args.mode} dry-run.")
            threshold_bytes = int(args.threshold_gb * (1024**3))
            with ExitStack() as stack:
                src_conn = stack.enter_context(connect(src_uri))
                tgt_conn = None
                if tgt_uri:
                    tgt_conn = stack.enter_context(connect(tgt_uri))
                report = run_prechecks(
                    src_conn,
                    tgt_conn,
                    seeding_method=args.seeding,
                    size_threshold=threshold_bytes,
                    guardrails=args.mode == "precheck",
                )
                plan = build_seeding_plan(report, args.large_table_channel_concurrency)
                write_seeding_plan(args.seeding_plan_file, plan)
                print(
                    f"[DRY-RUN] Seeding plan: {len(plan['small_tables'])} small table(s), "
                    f"{len(plan['large_table_channels'])} large-table channel(s)"
                )
                if tgt_conn:
                    manifest = compare_object_inventories(src_conn, tgt_conn)
                    write_manifest(args.manifest_file, manifest)
                    print(f"[DRY-RUN] Migration manifest findings: {len(manifest['findings'])}")
            print(f"[DRY-RUN] Replication-ready tables: {len(report['standard_tables']) + len(report['large_tables'])}")
            print("[DRY-RUN] Table primary-key and replica-identity validation passed.")
        return

    src_uri = require_env("SOURCE_DB_URI")
    tgt_uri = os.environ.get("TARGET_DB_URI")
    sub_src_uri = os.environ.get("SUBSCRIPTION_SOURCE_URI", src_uri)
    threshold_bytes = int(args.threshold_gb * (1024**3))

    physical = args.mode == "setup-replication" and args.seeding != "logical-copy"
    if physical and not args.seed_phase:
        raise RuntimeError(f"--seeding {args.seeding} requires --seed-phase prepare|attach.")
    if args.mode == "rollback" and not args.confirm:
        raise RuntimeError("rollback drops all replication objects. Re-run with --confirm.")
    needs_target = args.mode in {"setup-replication", "postcheck", "verify-parity", "upgrade-cutover"}
    if needs_target and not tgt_uri and not (physical and args.seed_phase == "prepare"):
        raise RuntimeError(f"TARGET_DB_URI is required for {args.mode}.")

    with ExitStack() as stack:
        src_conn = stack.enter_context(connect(src_uri))
        # In the physical 'prepare' phase the target is being rebuilt, so it is not connected.
        tgt_conn = None
        if tgt_uri and not (physical and args.seed_phase == "prepare"):
            tgt_conn = stack.enter_context(connect(tgt_uri))

        if args.mode == "rollback":
            emergency_rollback(src_conn, tgt_conn)
        elif args.mode == "precheck":
            report = run_prechecks(src_conn, tgt_conn, seeding_method=args.seeding, size_threshold=threshold_bytes)
            if args.seeding == "pgbackrest-pitr":
                validate_pgbackrest_compatibility(src_conn, args.pgbackrest_stanza, args.target_pgdata)
            print_prechecks(report)
            plan = build_seeding_plan(report, args.large_table_channel_concurrency)
            write_seeding_plan(args.seeding_plan_file, plan)
            print(
                f"[INFO] Seeding plan: {len(plan['small_tables'])} small table(s), "
                f"{len(plan['large_table_channels'])} large-table channel(s)"
            )
            if tgt_conn:
                manifest = compare_object_inventories(src_conn, tgt_conn)
                write_manifest(args.manifest_file, manifest)
                print(f"[INFO] Migration manifest findings: {len(manifest['findings'])}")
        elif args.mode == "setup-replication":
            if args.seeding == "logical-copy":
                logical_setup(args, src_conn, tgt_conn, src_uri, tgt_uri, sub_src_uri, threshold_bytes)
            elif args.seed_phase == "prepare":
                physical_prepare(args, src_conn, threshold_bytes)
            else:
                physical_attach(args, src_conn, tgt_conn, sub_src_uri, threshold_bytes)
        elif args.mode == "postcheck":
            run_postchecks(src_conn, tgt_conn, timeout_s=args.catchup_timeout or 0)
        elif args.mode == "verify-parity":
            print("[NOTE] Parity is exact; with live writes on the source expect transient mismatches. "
                  "The authoritative check runs inside upgrade-cutover after the source is locked.")
            run_postchecks(src_conn, tgt_conn, timeout_s=args.catchup_timeout or 0)
            report = run_prechecks(src_conn, tgt_conn, seeding_method=args.seeding,
                                   size_threshold=threshold_bytes, guardrails=False)
            verify_data_parity(
                src_conn, tgt_conn, report["standard_tables"] + report["large_tables"],
                large_table_sample_rows=args.large_sample_rows, size_threshold=threshold_bytes,
            )
        elif args.mode == "upgrade-cutover":
            cutover(args, src_conn, tgt_conn, threshold_bytes)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # keep CI logs ordered and live
    args = build_parser().parse_args(argv)
    try:
        run(args)
        return 0
    except KeyboardInterrupt:
        print("[ABORTED] Interrupted by user.", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {redact(str(exc))}", file=sys.stderr)
        if args.debug:
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
