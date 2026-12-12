import os
import subprocess

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from utils import sequence_target

_ENV_MAP = {
    "host": "PGHOST",
    "hostaddr": "PGHOSTADDR",
    "port": "PGPORT",
    "user": "PGUSER",
    "password": "PGPASSWORD",
    "dbname": "PGDATABASE",
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "passfile": "PGPASSFILE",
    "options": "PGOPTIONS",
}


def pg_env(uri: str) -> dict:
    """Environment for libpq CLI tools, so credentials never appear in `ps` output or CI logs."""
    env = dict(os.environ)
    for key, value in conninfo_to_dict(uri).items():
        if key in _ENV_MAP and value is not None:
            env[_ENV_MAP[key]] = str(value)
    return env


def target_has_user_tables(tgt_uri: str) -> bool:
    with psycopg.connect(tgt_uri, autocommit=True, connect_timeout=30) as conn:
        row = conn.execute(
            """
            SELECT count(*)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'
              );
            """
        ).fetchone()
    return row[0] > 0


def sync_schema(src_uri: str, tgt_uri: str, keep_owner_acl: bool = False):
    """Copies the schema (no data) from source to target using pg_dump | psql.

    By default ownership and GRANTs are dropped (--no-owner --no-acl) so the dump applies on managed
    services where the roles do not exist. Pass keep_owner_acl=True only after creating the same
    roles on the target, otherwise the restore aborts on the first missing role.
    """
    if target_has_user_tables(tgt_uri):
        raise RuntimeError(
            "Target already contains user tables; refusing to re-apply the schema. "
            "Drop them or run setup-replication without --sync-schema."
        )

    print("[INFO] Exporting schema from source...")
    dump_cmd = ["pg_dump", "--schema-only", "--no-publications", "--no-subscriptions"]
    if not keep_owner_acl:
        dump_cmd += ["--no-owner", "--no-acl"]
    psql_cmd = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction"]

    with subprocess.Popen(dump_cmd, stdout=subprocess.PIPE, env=pg_env(src_uri)) as dump_proc:
        try:
            subprocess.run(psql_cmd, stdin=dump_proc.stdout, env=pg_env(tgt_uri), check=True)
        finally:
            dump_proc.stdout.close()
            dump_proc.wait()
        if dump_proc.returncode != 0:
            raise RuntimeError("pg_dump failed during schema export.")
    print("[OK] Schema successfully applied to target (single transaction).")


def sync_sequences(src_conn, tgt_conn, buffer: int = 10000, strict: bool = False):
    """Synchronizes sequence values from source to target with a safety buffer.

    strict=True (used at cutover) turns every problem that would let the target hand out duplicate
    IDs after cutover into an error instead of a warning.
    """
    seq_query = """
    SELECT schemaname, sequencename, last_value, increment_by, min_value, max_value,
           has_sequence_privilege(format('%I.%I', schemaname, sequencename)::regclass, 'USAGE, SELECT') AS readable
    FROM pg_sequences
    WHERE schemaname NOT IN ('pg_catalog', 'information_schema');
    """
    problems = []
    with src_conn.cursor() as s_cur, tgt_conn.cursor() as t_cur:
        s_cur.execute(seq_query)
        for schema, seq_name, last_val, inc, min_v, max_v, readable in s_cur.fetchall():
            fqn = sql.Identifier(schema, seq_name).as_string(tgt_conn)
            if not readable:
                problems.append(f"{schema}.{seq_name}: no privilege to read its value on source")
                continue
            if last_val is None:  # never used
                continue
            t_cur.execute("SELECT to_regclass(%s);", [fqn])
            if t_cur.fetchone()[0] is None:
                problems.append(f"{schema}.{seq_name}: sequence does not exist on target")
                continue
            target_val = sequence_target(int(last_val), buffer, int(inc), int(min_v), int(max_v))
            t_cur.execute("SELECT setval(%s::regclass, %s, true);", [fqn, target_val])
            print(f"[OK] Sequence {schema}.{seq_name} set to {target_val} (buffer={buffer})")

    if problems:
        msg = "Sequence sync problems:\n  - " + "\n  - ".join(problems)
        if strict:
            raise RuntimeError(msg + "\nCutover aborted: the target could issue duplicate IDs.")
        print("[WARN] " + msg)


def reindex_database(tgt_conn):
    """Rebuilds all indexes on the target (blocking). Only needed after PHYSICAL seeding across
    different glibc/OS builds; logical replication builds target indexes with the target's own
    collation, so it is NOT needed after a logical copy."""
    with tgt_conn.cursor() as cur:
        cur.execute("SELECT current_database();")
        db_name = cur.fetchone()[0]
        print(f"[INFO] Running REINDEX DATABASE {db_name} ...")
        cur.execute(sql.SQL("REINDEX DATABASE {};").format(sql.Identifier(db_name)))
    print("[OK] Database REINDEX completed.")
