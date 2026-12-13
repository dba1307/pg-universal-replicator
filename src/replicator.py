import psycopg
from psycopg import sql

from utils import (
    STANDARD_PUB,
    STANDARD_SUB,
    large_pub_name,
    large_sub_name,
    parse_lsn,
    pub_for_sub,
)

_OUR_PUBS = "(pubname = 'pub_standard' OR left(pubname, 10) = 'pub_large_')"
_OUR_SUBS = "(subname = 'sub_standard' OR left(subname, 10) = 'sub_large_')"
_OUR_SLOTS = "(slot_name = 'sub_standard' OR left(slot_name, 10) = 'sub_large_')"


def find_orchestrator_objects(src_conn, tgt_conn=None):
    """Discovers what this tool created, from the catalogs (never from recomputed table sizes)."""
    objs = {"publications": [], "slots": [], "subscriptions": []}
    with src_conn.cursor() as cur:
        cur.execute(f"SELECT pubname FROM pg_publication WHERE {_OUR_PUBS} ORDER BY 1;")
        objs["publications"] = [r[0] for r in cur.fetchall()]
        cur.execute(f"SELECT slot_name, active FROM pg_replication_slots WHERE {_OUR_SLOTS} ORDER BY 1;")
        objs["slots"] = [(r[0], r[1]) for r in cur.fetchall()]
    if tgt_conn:
        with tgt_conn.cursor() as cur:
            cur.execute(f"SELECT subname FROM pg_subscription WHERE {_OUR_SUBS} ORDER BY 1;")
            objs["subscriptions"] = [r[0] for r in cur.fetchall()]
    return objs


def assert_clean_state(src_conn, tgt_conn=None):
    """Refuses to start if a previous (possibly failed) run left objects behind."""
    objs = find_orchestrator_objects(src_conn, tgt_conn)
    leftovers = {k: v for k, v in objs.items() if v}
    if leftovers:
        raise RuntimeError(
            "Existing replication objects from a previous run were found: "
            f"{leftovers}. Inspect them, then run the 'rollback' mode (with --confirm) to clean up."
        )


def create_publications_and_slots(
    src_conn, standard_tables, large_tables, src_version: int, create_slots: bool = False
):
    """Creates publications (partition-root aware) and isolates >=threshold tables.

    Returns {subscription_name: slot_lsn_or_None}.
    """
    slots_info = {}

    with src_conn.cursor() as cur:
        if standard_tables:
            tbl_list = sql.SQL(", ").join(sql.Identifier(s, t) for s, t, _, _ in standard_tables)
            std_has_part = any(is_part for _, _, _, is_part in standard_tables)

            if std_has_part and src_version >= 130000:
                cur.execute(
                    sql.SQL("CREATE PUBLICATION {} FOR TABLE {} WITH (publish_via_partition_root = true);").format(
                        sql.Identifier(STANDARD_PUB), tbl_list
                    )
                )
            else:
                cur.execute(
                    sql.SQL("CREATE PUBLICATION {} FOR TABLE {};").format(sql.Identifier(STANDARD_PUB), tbl_list)
                )
            print(f"[OK] Publication '{STANDARD_PUB}' created ({len(standard_tables)} tables).")

            if create_slots:
                cur.execute("SELECT lsn FROM pg_create_logical_replication_slot(%s, 'pgoutput');", [STANDARD_SUB])
                slots_info[STANDARD_SUB] = cur.fetchone()[0]
            else:
                slots_info[STANDARD_SUB] = None

        for schema, table, _, is_part in large_tables:
            pub_name = large_pub_name(schema, table)
            sub_name = large_sub_name(schema, table)

            if is_part and src_version >= 130000:
                cur.execute(
                    sql.SQL("CREATE PUBLICATION {} FOR TABLE {} WITH (publish_via_partition_root = true);").format(
                        sql.Identifier(pub_name), sql.Identifier(schema, table)
                    )
                )
            else:
                cur.execute(
                    sql.SQL("CREATE PUBLICATION {} FOR TABLE {};").format(
                        sql.Identifier(pub_name), sql.Identifier(schema, table)
                    )
                )
            print(f"[OK] Publication '{pub_name}' created for {schema}.{table}.")

            if create_slots:
                cur.execute("SELECT lsn FROM pg_create_logical_replication_slot(%s, 'pgoutput');", [sub_name])
                slots_info[sub_name] = cur.fetchone()[0]
            else:
                slots_info[sub_name] = None

    return slots_info


def create_subscriptions(tgt_conn, src_conninfo: str, sub_names, copy_data: bool = True, origin_lsn: str = None):
    """Creates subscriptions on the target.

    copy_data=True  : normal logical copy (subscription creates its own slot and copies data).
    copy_data=False : target was seeded physically; attach to the pre-created slots and move each
                      subscription's replication origin to `origin_lsn` (the LSN the seeded copy is
                      consistent with) so already-present changes are not replayed.
    """
    if not copy_data and not origin_lsn:
        raise ValueError("origin_lsn is required when copy_data=False")

    with tgt_conn.cursor() as cur:
        for sub_name in sub_names:
            pub_name = pub_for_sub(sub_name)
            # CREATE SUBSCRIPTION is a utility statement: it cannot take bind parameters, so the
            # connection string must be embedded as a properly-quoted literal.
            conn_literal = sql.Literal(src_conninfo)
            if copy_data:
                cur.execute(
                    sql.SQL("CREATE SUBSCRIPTION {} CONNECTION {} PUBLICATION {} WITH (copy_data = true);").format(
                        sql.Identifier(sub_name), conn_literal, sql.Identifier(pub_name)
                    )
                )
            else:
                cur.execute(
                    sql.SQL(
                        "CREATE SUBSCRIPTION {} CONNECTION {} PUBLICATION {} "
                        "WITH (copy_data = false, create_slot = false, enabled = false);"
                    ).format(sql.Identifier(sub_name), conn_literal, sql.Identifier(pub_name))
                )
                # The replication origin is named pg_<subscription OID>, not pg_<subscription name>.
                cur.execute("SELECT oid FROM pg_subscription WHERE subname = %s;", [sub_name])
                sub_oid = cur.fetchone()[0]
                cur.execute("SELECT pg_replication_origin_advance(%s, %s::pg_lsn);", [f"pg_{sub_oid}", origin_lsn])
                cur.execute(sql.SQL("ALTER SUBSCRIPTION {} ENABLE;").format(sql.Identifier(sub_name)))

            print(f"[OK] Subscription '{sub_name}' initialized (copy_data={copy_data}).")


def verify_origin_lsn_not_behind_slots(src_conn, origin_lsn: str):
    """A seeded copy older than a slot's start point would silently miss data."""
    with src_conn.cursor() as cur:
        cur.execute(f"SELECT slot_name, confirmed_flush_lsn::text FROM pg_replication_slots WHERE {_OUR_SLOTS};")
        for slot_name, flush_lsn in cur.fetchall():
            if flush_lsn and parse_lsn(origin_lsn) < parse_lsn(flush_lsn):
                raise RuntimeError(
                    f"--origin-lsn {origin_lsn} is behind slot '{slot_name}' ({flush_lsn}); "
                    "the seeded copy predates the slot and would be missing changes."
                )


def lock_source_writes(src_conn, terminate_sessions: bool = True):
    """Makes the source read-only to prevent split-brain writes.

    ALTER DATABASE ... SET only affects NEW sessions, so existing application connections (pools!)
    would keep writing. Unless disabled, other client sessions on this database are terminated so
    they reconnect into the read-only default.
    """
    with src_conn.cursor() as cur:
        cur.execute("SELECT current_database();")
        db_name = cur.fetchone()[0]
        cur.execute(sql.SQL("ALTER DATABASE {} SET default_transaction_read_only = on;").format(sql.Identifier(db_name)))
        print(f"[LOCKED] Source database '{db_name}' default_transaction_read_only=on for new sessions.")

        if terminate_sessions:
            cur.execute(
                """
                SELECT pid, pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND backend_type = 'client backend'
                  AND pid <> pg_backend_pid()
                  AND application_name <> 'pg-universal-replicator';
                """
            )
            killed = cur.fetchall()
            failed = [pid for pid, terminated in killed if not terminated]
            if failed:
                raise RuntimeError(
                    f"Could not terminate source client session(s): {failed}. "
                    "The source may still accept writes."
                )
            print(f"[LOCKED] Terminated {len(killed)} existing client session(s) so they reconnect read-only.")
        else:
            print("[WARN] Existing sessions were NOT terminated; they can still write until they reconnect.")


def unlock_source_writes(src_conn):
    with src_conn.cursor() as cur:
        cur.execute("SELECT current_database();")
        db_name = cur.fetchone()[0]
        cur.execute(sql.SQL("ALTER DATABASE {} RESET default_transaction_read_only;").format(sql.Identifier(db_name)))
        print(f"[UNLOCKED] Source database '{db_name}' is writable again.")


def verify_source_is_locked(src_conn):
    """Confirms database-wide read-only state and that no application sessions remain."""
    with src_conn.cursor() as cur:
        cur.execute("SELECT current_database();")
        db_name = cur.fetchone()[0]

        cur.execute(
            """
            SELECT setconfig
            FROM pg_db_role_setting
            WHERE setdatabase = (SELECT oid FROM pg_database WHERE datname = %s)
              AND setrole = 0;
            """,
            [db_name],
        )
        row = cur.fetchone()
        settings = set(row[0]) if row and row[0] else set()
        if "default_transaction_read_only=on" not in settings:
            raise RuntimeError(
                f"Source database '{db_name}' does not have default_transaction_read_only=on."
            )

        cur.execute(
            """
            SELECT pid, usename, application_name
            FROM pg_stat_activity
            WHERE datname = %s
              AND backend_type = 'client backend'
              AND pid <> pg_backend_pid()
              AND application_name <> 'pg-universal-replicator';
            """,
            [db_name],
        )
        remaining = cur.fetchall()
        if remaining:
            raise RuntimeError(
                f"Source database '{db_name}' still has active application session(s): {remaining}"
            )


def capture_source_change_counter(src_conn):
    """Captures a lightweight source change marker for split-brain write detection."""
    with src_conn.cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(SUM(n_tup_ins + n_tup_upd + n_tup_del), 0)
            FROM pg_stat_user_tables;
            """
        )
        return int(cur.fetchone()[0])


def verify_no_source_changes(src_conn, previous_counter):
    """Refuses cutover if user-table DML activity continues after locking."""
    current = capture_source_change_counter(src_conn)
    if current != previous_counter:
        raise RuntimeError(
            f"Source writes continued after locking "
            f"(change counter {previous_counter} -> {current}); cutover aborted."
        )


def _drop_subscription(cur, sub_name: str):
    ident = sql.Identifier(sub_name)
    try:
        cur.execute(sql.SQL("DROP SUBSCRIPTION IF EXISTS {};").format(ident))
    except psycopg.Error as exc:
        # Typically the publisher is unreachable, so the remote slot cannot be dropped.
        print(f"[WARN] DROP SUBSCRIPTION '{sub_name}' failed ({exc}); detaching from its slot and retrying.")
        cur.execute(sql.SQL("ALTER SUBSCRIPTION {} DISABLE;").format(ident))
        cur.execute(sql.SQL("ALTER SUBSCRIPTION {} SET (slot_name = NONE);").format(ident))
        cur.execute(sql.SQL("DROP SUBSCRIPTION {};").format(ident))
    print(f"[OK] Dropped subscription '{sub_name}' on target.")


def _drop_publications_and_slots(src_conn, label: str):
    objs = find_orchestrator_objects(src_conn)
    with src_conn.cursor() as cur:
        for pub_name in objs["publications"]:
            cur.execute(sql.SQL("DROP PUBLICATION IF EXISTS {};").format(sql.Identifier(pub_name)))
            print(f"[{label}] Dropped publication '{pub_name}' on source.")
        for slot_name, _ in objs["slots"]:
            try:
                cur.execute("SELECT pg_drop_replication_slot(%s);", [slot_name])
                print(f"[{label}] Dropped leftover slot '{slot_name}' on source.")
            except psycopg.Error as exc:
                print(f"[WARN] Could not drop slot '{slot_name}': {exc}. Drop it manually to release WAL.")


def teardown_upgrade_replication(src_conn, tgt_conn):
    """Drops subscriptions (which drops their slots) and publications at final cutover."""
    reconcile_upgrade_replication(src_conn, tgt_conn)


def reconcile_upgrade_replication(src_conn, tgt_conn):
    """Finishes any partial subscription/publication/slot teardown and verifies it is complete."""
    objs = find_orchestrator_objects(src_conn, tgt_conn)
    with tgt_conn.cursor() as cur:
        for sub_name in objs["subscriptions"]:
            _drop_subscription(cur, sub_name)
    _drop_publications_and_slots(src_conn, "OK")

    remaining = find_orchestrator_objects(src_conn, tgt_conn)
    if remaining["subscriptions"] or remaining["publications"] or remaining["slots"]:
        raise RuntimeError(
            f"Teardown reconciliation incomplete: {remaining}. "
            "Source remains locked; inspect and run reconciliation again."
        )


def emergency_rollback(src_conn, tgt_conn):
    """Cleans up all orchestrator publications, subscriptions, slots and the read-only lock."""
    if tgt_conn:
        objs = find_orchestrator_objects(src_conn, tgt_conn)
        with tgt_conn.cursor() as cur:
            for sub_name in objs["subscriptions"]:
                _drop_subscription(cur, sub_name)
    else:
        print("[WARN] TARGET_DB_URI not set: target subscriptions were NOT dropped.")

    unlock_source_writes(src_conn)
    _drop_publications_and_slots(src_conn, "ROLLBACK")
