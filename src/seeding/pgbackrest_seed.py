import json
import os
import shutil
import subprocess
import time


def parse_stanza_info(info_list, stanza: str):
    """Extracts (pg_major_version, backup_size_bytes, backup_label) from `pgbackrest info --output=json`.

    The PostgreSQL version lives under the stanza's "db" list (matched through the backup's
    database id), not inside the backup entry itself.
    """
    if not info_list:
        raise RuntimeError(f"pgBackRest stanza '{stanza}' not found.")

    stanza_info = next((s for s in info_list if s.get("name") == stanza), None)
    if stanza_info is None:
        raise RuntimeError(f"pgBackRest stanza '{stanza}' not found in `pgbackrest info` output.")

    status = stanza_info.get("status", {})
    if status.get("code") != 0:
        raise RuntimeError(f"pgBackRest stanza '{stanza}' unhealthy: {status.get('message')}")

    backups = stanza_info.get("backup", [])
    if not backups:
        raise RuntimeError(f"No valid backups found in pgBackRest stanza '{stanza}'.")

    latest = backups[-1]
    db_id = (latest.get("database") or {}).get("id")
    db_entries = stanza_info.get("db", [])
    db_entry = next((d for d in db_entries if d.get("id") == db_id), db_entries[-1] if db_entries else {})
    version = str(db_entry.get("version", "")).split(".")[0]
    if not version:
        raise RuntimeError("Could not determine the PostgreSQL version of the latest pgBackRest backup.")

    return version, int(latest["info"]["size"]), latest["label"]


def validate_pgbackrest_compatibility(src_conn, stanza: str, target_pgdata: str):
    """Verifies pgBackRest stanza health, PG version, WAL archiving, and target disk space.

    Must run on a host that has the pgbackrest binary and repository access.
    """
    cmd = ["pgbackrest", f"--stanza={stanza}", "--output=json", "info"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError as exc:
        raise RuntimeError("`pgbackrest` binary not found on this runner; use a runner on the backup host.") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"`pgbackrest info` failed: {exc.stderr.strip()}") from exc

    backup_pg_version, backup_db_size, label = parse_stanza_info(json.loads(res.stdout), stanza)

    with src_conn.cursor() as cur:
        cur.execute("SHOW server_version;")
        src_major = cur.fetchone()[0].split(".")[0].split(" ")[0]
        if backup_pg_version != src_major:
            raise RuntimeError(f"pgBackRest backup PG version ({backup_pg_version}) != Source PG ({src_major}).")

        cur.execute("SHOW archive_mode;")
        if cur.fetchone()[0] not in ("on", "always"):
            raise RuntimeError("Source archive_mode is not 'on'; PITR to slot LSN will fail.")

        cur.execute("SELECT failed_count FROM pg_stat_archiver;")
        failed_wal = cur.fetchone()[0]
        if failed_wal > 0:
            print(f"[WARN] pg_stat_archiver reports {failed_wal} historical WAL archive failures.")

    if os.path.isdir(target_pgdata):
        _, _, free_bytes = shutil.disk_usage(target_pgdata)
        required_bytes = int(backup_db_size * 1.25)
        if free_bytes < required_bytes:
            raise RuntimeError(
                f"Insufficient target disk space at {target_pgdata}: "
                f"{free_bytes / (1024**4):.2f} TB free, {required_bytes / (1024**4):.2f} TB required."
            )
    else:
        print(f"[WARN] {target_pgdata} does not exist on this host; target disk headroom was NOT verified.")

    print(f"[OK] pgBackRest stanza '{stanza}' verified (PG {backup_pg_version}, backup: {label}).")


def validate_restore_target(target_lsn: str, pgdata: str):
    """Performs safety checks before pgBackRest lays down a restore target."""
    from utils import parse_lsn

    parse_lsn(target_lsn)
    if not pgdata or not os.path.isabs(pgdata):
        raise RuntimeError("--target-pgdata must be an absolute PostgreSQL data directory.")
    if os.path.exists(os.path.join(pgdata, "postmaster.pid")):
        raise RuntimeError("PostgreSQL appears to be running on the restore target. Stop it first.")
    if os.path.isdir(pgdata) and os.listdir(pgdata):
        raise RuntimeError(
            f"Restore target '{pgdata}' is not empty. Use pgBackRest --delta or an isolated data directory."
        )


def restore_command(stanza: str, target_lsn: str, pgdata: str, processes: int = 16) -> list:
    return [
        "pgbackrest",
        f"--stanza={stanza}",
        "--delta",
        f"--process-max={processes}",
        "--type=lsn",
        f"--target={target_lsn}",
        "--target-action=promote",
        f"--pg1-path={pgdata}",
        "restore",
    ]


def restore_with_pgbackrest(stanza: str, target_lsn: str, pgdata: str, processes: int = 16):
    """Runs the pgBackRest restore on THIS host (the target host). PostgreSQL must be stopped.

    This only lays down the data and recovery settings. You must then start PostgreSQL so it can
    replay WAL up to `target_lsn` and promote; the orchestrator does not do that for you.
    """
    validate_restore_target(target_lsn, pgdata)
    print(f"[INFO] Starting pgBackRest restore for stanza '{stanza}' to LSN {target_lsn}...")
    subprocess.run(restore_command(stanza, target_lsn, pgdata, processes), check=True)
    print("[OK] pgBackRest restore finished. Start PostgreSQL on the target to replay WAL and promote.")


def wait_for_postgres(uri: str, timeout_s: int = 3600, poll_s: int = 10):
    """Polls until the (restored) target accepts connections."""
    import psycopg

    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with psycopg.connect(uri, connect_timeout=10):
                return
        except psycopg.OperationalError as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Target did not become reachable within {timeout_s}s: {exc}") from exc
            time.sleep(poll_s)


def run_pg_upgrade_link(old_bindir: str, new_bindir: str, old_datadir: str, new_datadir: str, jobs: int = 16):
    """Performs a major-version upgrade of a restored cluster using hard links.

    Not called by the orchestrator: a physical restore yields the SAME major version as the source,
    so if you seed physically you must pg_upgrade the clone yourself before attaching subscriptions.
    """
    print("[INFO] Running pg_upgrade --link on restored target cluster...")
    cmd = [
        f"{new_bindir}/pg_upgrade",
        f"--old-bindir={old_bindir}",
        f"--new-bindir={new_bindir}",
        f"--old-datadir={old_datadir}",
        f"--new-datadir={new_datadir}",
        f"--jobs={jobs}",
        "--link",
    ]
    subprocess.run(cmd, check=True)
    print("[OK] Major version binary upgrade completed via --link.")
