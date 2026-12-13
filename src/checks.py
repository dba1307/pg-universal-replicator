import re
import time

SIZE_THRESHOLD_BYTES = 500 * 1024**3  # 500 GB

# Catalog filters for objects owned by this tool (no LIKE, so '_' is never a wildcard).
OUR_SUBS_SQL = "(subname = 'sub_standard' OR left(subname, 10) = 'sub_large_')"
OUR_SLOTS_SQL = "(slot_name = 'sub_standard' OR left(slot_name, 10) = 'sub_large_')"

_SETTING_NAMES = (
    "max_wal_senders",
    "max_replication_slots",
    "max_logical_replication_workers",
    "max_worker_processes",
    "max_sync_workers_per_subscription",
)


def has_valid_replica_identity(has_pk: bool, replident: str) -> bool:
    """A primary key or an explicit FULL/INDEX replica identity can support logical replication."""
    return bool(has_pk or replident in ("f", "i"))


def parse_os_arch(version_banner: str):
    """Extracts OS family and CPU architecture from PostgreSQL version() banner."""
    arch_match = re.search(r"on\s+([a-zA-Z0-9_]+)-", version_banner)
    os_match = re.search(r"-(linux-gnu|linux-musl|apple-darwin|mingw64|freebsd)", version_banner)
    arch = arch_match.group(1) if arch_match else "unknown"
    os_type = os_match.group(1) if os_match else "unknown"
    return os_type, arch


def get_db_metadata(conn):
    """Detects PG version, OS/Arch, WAL level, extensions, privileges, locale and capacity settings."""
    with conn.cursor() as cur:
        cur.execute("SHOW server_version_num;")
        version_num = int(cur.fetchone()[0])

        cur.execute("SELECT version();")
        version_banner = cur.fetchone()[0]
        os_type, arch = parse_os_arch(version_banner)

        cur.execute(
            """
            SELECT rolsuper, rolreplication,
                   ARRAY(
                       SELECT oid::regrole::text
                       FROM pg_roles
                       WHERE pg_has_role(current_user, oid, 'member')
                   )
            FROM pg_roles WHERE rolname = current_user;
            """
        )
        is_super, is_rep, roles = cur.fetchone()

        provider = "self-hosted"
        if "rds_superuser" in roles:
            provider = "aws-rds"
        elif "cloudsqlsuperuser" in roles:
            provider = "gcp-cloudsql"
        elif "azure_pg_admin" in roles:
            provider = "azure"

        cur.execute("SHOW wal_level;")
        wal_level = cur.fetchone()[0]

        cur.execute("SELECT extname FROM pg_extension WHERE extname != 'plpgsql';")
        extensions = {row[0] for row in cur.fetchall()}

        cur.execute("SELECT name, setting FROM pg_settings WHERE name = ANY(%s);", [list(_SETTING_NAMES)])
        settings = {name: int(value) for name, value in cur.fetchall()}

        cur.execute(
            "SELECT pg_encoding_to_char(encoding), datcollate, datctype "
            "FROM pg_database WHERE datname = current_database();"
        )
        encoding, collate, ctype = cur.fetchone()

    return {
        "version": version_num,
        "banner": version_banner,
        "os_type": os_type,
        "arch": arch,
        "provider": provider,
        "is_super": bool(is_super),
        "roles": set(roles),
        "can_replicate": bool(is_super or is_rep or provider != "self-hosted"),
        # CREATE SUBSCRIPTION needs superuser, or pg_create_subscription on PG16+.
        "can_subscribe": bool(is_super or provider != "self-hosted" or "pg_create_subscription" in roles),
        "wal_level": wal_level,
        "extensions": extensions,
        "settings": settings,
        "encoding": encoding,
        "collate": collate,
        "ctype": ctype,
    }


def run_safety_guardrails(
    src_conn, tgt_conn, total_db_bytes: int, required_slots: int, src_meta: dict, tgt_meta=None,
    seeding_method: str = "logical-copy",
):
    """Enforces blocking-transaction, WAL disk, slot/sender/worker capacity, decoding memory and trigger checks."""
    src_version = src_meta["version"]
    with src_conn.cursor() as cur:
        # 1. Long-running client transactions (>5 mins) block logical slot creation
        cur.execute(
            """
            SELECT pid, usename, now() - xact_start AS duration, left(query, 80)
            FROM pg_stat_activity
            WHERE xact_start IS NOT NULL
              AND backend_type = 'client backend'
              AND state != 'idle'
              AND pid != pg_backend_pid()
              AND now() - xact_start > interval '5 minutes';
            """
        )
        long_txs = cur.fetchall()
        if long_txs:
            raise RuntimeError(f"Long-running transactions (>5m) will block slot creation: {long_txs}")

        # 2. WAL disk exhaustion protection (max_slot_wal_keep_size exists on PG13+ only)
        if src_version >= 130000:
            cur.execute("SHOW max_slot_wal_keep_size;")
            wal_keep = cur.fetchone()[0]
            if total_db_bytes > (2 * 1024**4) and wal_keep == "-1":
                print(
                    "[WARN] Source DB is >2TB and max_slot_wal_keep_size is unlimited (-1). "
                    "A stalled subscriber will make WAL fill the disk; set a cap."
                )
        else:
            print(
                "[WARN] Source is PG<13: replication slots retain WAL without any cap. "
                "Monitor pg_wal disk usage and slot lag closely."
            )

        # 3. Replication slot / walsender capacity. During the initial copy every subscription may
        # additionally run `max_sync_workers_per_subscription` table-sync workers, each of which
        # takes its own temporary slot + walsender on the source.
        needed = required_slots
        if seeding_method == "logical-copy" and tgt_meta:
            tgt_settings = tgt_meta["settings"]
            sync_per_sub = tgt_settings.get("max_sync_workers_per_subscription", 2)
            spare_workers = max(tgt_settings.get("max_logical_replication_workers", 4) - required_slots, 0)
            needed = required_slots + min(required_slots * sync_per_sub, spare_workers)

        src_settings = src_meta["settings"]
        cur.execute("SELECT count(*) FROM pg_replication_slots;")
        used_slots = int(cur.fetchone()[0])
        free_slots = src_settings["max_replication_slots"] - used_slots
        if free_slots < needed:
            raise RuntimeError(
                f"Insufficient replication slots on source: {free_slots} free, {needed} needed at peak "
                f"({required_slots} subscriptions + table-sync workers). Raise max_replication_slots."
            )

        cur.execute("SELECT count(*) FROM pg_stat_replication;")
        used_senders = int(cur.fetchone()[0])
        free_senders = src_settings["max_wal_senders"] - used_senders
        if free_senders < needed:
            raise RuntimeError(
                f"Insufficient WAL senders on source: {free_senders} free, {needed} needed at peak. "
                "Raise max_wal_senders."
            )

        # 4. Logical decoding memory check (PG 13+) for large TOAST/JSONB tables
        if src_version >= 130000 and total_db_bytes > SIZE_THRESHOLD_BYTES:
            cur.execute("SELECT setting::bigint FROM pg_settings WHERE name = 'logical_decoding_work_mem';")
            decoding_mem_kb = int(cur.fetchone()[0])
            if decoding_mem_kb < 262144:  # 256 MB
                print(
                    f"[WARN] logical_decoding_work_mem is {decoding_mem_kb // 1024}MB. "
                    "Recommend >= 256MB for >500GB tables."
                )

        # 5. Objects that logical replication does not carry
        cur.execute(
            """
            SELECT n.nspname || '.' || c.relname, c.relkind, c.relpersistence
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
              AND (c.relkind = 'm' OR (c.relkind IN ('r', 'p') AND c.relpersistence = 'u'));
            """
        )
        non_rep_objects = cur.fetchall()
        if non_rep_objects:
            print(
                "[WARN] Unlogged tables are EXCLUDED from replication and Materialized Views are not "
                f"replicated (refresh them on target after cutover): {non_rep_objects}"
            )

        cur.execute("SELECT count(*) FROM pg_largeobject_metadata;")
        if int(cur.fetchone()[0]) > 0:
            print(
                "[WARN] Source contains Large Objects (pg_largeobject). They are NOT replicated by "
                "logical replication; migrate them separately (pg_dump --blobs / lo_export)."
            )

    if tgt_conn and tgt_meta:
        # 6. Subscriptions silently never start if the target has too few logical replication workers.
        workers = tgt_meta["settings"].get("max_logical_replication_workers", 4)
        if workers < required_slots:
            raise RuntimeError(
                f"Target max_logical_replication_workers={workers} but {required_slots} subscriptions are "
                "required (1 apply worker each). Raise it (and max_worker_processes) on the target."
            )
        if workers < required_slots + 1:
            print(
                f"[WARN] Target max_logical_replication_workers={workers} leaves no room for table-sync "
                "workers; the initial copy will not start. Raise it."
            )

        # 7. Apply workers run with session_replication_role=replica, so only ENABLE REPLICA / ALWAYS
        # triggers fire during replication and can cause duplicated side effects.
        with tgt_conn.cursor() as t_cur:
            t_cur.execute(
                """
                SELECT tgrelid::regclass::text, tgname
                FROM pg_trigger
                WHERE NOT tgisinternal AND tgenabled IN ('R', 'A');
                """
            )
            firing = t_cur.fetchall()
            if firing:
                print(f"[WARN] Target triggers that WILL fire during logical apply (ENABLE REPLICA/ALWAYS): {firing}.")


def run_prechecks(
    src_conn,
    tgt_conn=None,
    seeding_method="logical-copy",
    size_threshold=SIZE_THRESHOLD_BYTES,
    guardrails: bool = True,
):
    """Validates versions, OS compatibility, extensions, PKs, sequences, partitions and safety guardrails.

    guardrails=False skips the capacity / long-transaction checks. Use it for modes that run AFTER
    replication exists (verify-parity, cutover), where our own slots would otherwise be counted
    against the free-slot budget and a running initial copy would trip the long-transaction check.
    """
    src_meta = get_db_metadata(src_conn)

    if src_meta["version"] < 100000:
        raise RuntimeError("Native logical replication requires PostgreSQL 10+.")
    if src_meta["wal_level"] != "logical":
        raise RuntimeError(f"Source wal_level is '{src_meta['wal_level']}'. Must be 'logical'.")
    if not src_meta["can_replicate"]:
        raise RuntimeError("Current user lacks replication privileges on Source DB.")

    tgt_meta = None
    cross_os_warning = False

    if tgt_conn:
        tgt_meta = get_db_metadata(tgt_conn)
        if tgt_meta["version"] < src_meta["version"]:
            raise RuntimeError(
                f"Downgrade unsupported: Source ({src_meta['version']}) > Target ({tgt_meta['version']})."
            )
        if not tgt_meta["can_subscribe"]:
            raise RuntimeError(
                "Current user cannot CREATE SUBSCRIPTION on Target DB (needs superuser, or pg_create_subscription on PG16+)."
            )

        missing_exts = src_meta["extensions"] - tgt_meta["extensions"]
        if missing_exts:
            print(
                f"[WARN] Extensions on Source missing on Target: {missing_exts}. "
                "Ensure CREATE EXTENSION runs before sync."
            )

        if (src_meta["encoding"], src_meta["collate"], src_meta["ctype"]) != (
            tgt_meta["encoding"], tgt_meta["collate"], tgt_meta["ctype"],
        ):
            print(
                f"[WARN] Database encoding/collation differs: Source ({src_meta['encoding']}, {src_meta['collate']}, "
                f"{src_meta['ctype']}) vs Target ({tgt_meta['encoding']}, {tgt_meta['collate']}, {tgt_meta['ctype']}). "
                "Sort order and unique-index semantics may differ after cutover."
            )

        with src_conn.cursor() as s_cur, tgt_conn.cursor() as t_cur:
            role_query = (
                "SELECT rolname FROM pg_roles "
                "WHERE rolname !~ '^(pg_|rds|cloudsql|azure_)' AND rolname <> 'postgres' ORDER BY 1;"
            )
            s_cur.execute(role_query)
            t_cur.execute(role_query)
            missing_roles = {r[0] for r in s_cur.fetchall()} - {r[0] for r in t_cur.fetchall()}
            if missing_roles:
                print(
                    f"[WARN] Roles present on Source but missing on Target: {sorted(missing_roles)[:20]}. "
                    "Roles/grants are cluster-level and are NOT migrated by logical replication or --no-acl schema sync."
                )

        if src_meta["provider"] == "self-hosted" or tgt_meta["provider"] == "self-hosted":
            same_os = src_meta["os_type"] == tgt_meta["os_type"]
            same_arch = src_meta["arch"] == tgt_meta["arch"]

            if seeding_method == "pgbackrest-pitr" and (not same_os or not same_arch):
                raise RuntimeError(
                    f"OS/Arch mismatch blocks physical pgBackRest restore: "
                    f"Source ({src_meta['os_type']}/{src_meta['arch']}) != "
                    f"Target ({tgt_meta['os_type']}/{tgt_meta['arch']}). Use 'logical-copy' instead."
                )
            elif not same_os or not same_arch:
                cross_os_warning = True
                print(
                    f"[WARN] Cross-OS/Arch replication detected "
                    f"({src_meta['os_type']}/{src_meta['arch']} -> {tgt_meta['os_type']}/{tgt_meta['arch']})."
                )

    # Only permanent, non-partition-child tables can be published (unlogged tables cannot).
    query = """
    SELECT
        n.nspname AS schema_name,
        c.relname AS table_name,
        c.relkind AS relkind,
        CASE
            WHEN c.relkind = 'p' THEN (
                SELECT COALESCE(SUM(pg_total_relation_size(pt.relid)), 0)
                FROM pg_partition_tree(c.oid) pt
                WHERE pt.isleaf
            )
            ELSE pg_total_relation_size(c.oid)
        END AS total_bytes,
        EXISTS (
            SELECT 1 FROM pg_index i
            WHERE i.indrelid = c.oid AND i.indisprimary
        ) AS has_pk,
        EXISTS (
            SELECT 1 FROM pg_attribute a
            WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
              AND (
                  a.attidentity != ''
                  OR pg_get_serial_sequence(format('%I.%I', n.nspname, c.relname), a.attname) IS NOT NULL
              )
        ) AS has_auto,
        c.relreplident AS replident
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p')
      AND c.relpersistence = 'p'
      AND NOT c.relispartition
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg\\_toast%'
    ORDER BY 1, 2;
    """

    standard_tables = []
    large_tables = []
    seq_tables = []
    errors = []
    has_partitions = False
    total_db_bytes = 0

    with src_conn.cursor() as cur:
        cur.execute(query)
        for schema, table, relkind, size, has_pk, has_auto, replident in cur.fetchall():
            fqn = f"{schema}.{table}"
            size = int(size)
            total_db_bytes += size
            is_partitioned = relkind == "p"
            if is_partitioned:
                has_partitions = True
                if src_meta["version"] < 130000:
                    errors.append(f"PARTITIONED TABLE {fqn}: publish_via_partition_root requires PostgreSQL 13+.")

            if not has_valid_replica_identity(bool(has_pk), replident):
                errors.append(
                    f"MISSING PRIMARY KEY / REPLICA IDENTITY: {fqn}; "
                    "set a primary key or configure REPLICA IDENTITY FULL or INDEX."
                )
            if replident == "n":
                errors.append(f"REPLICA IDENTITY NOTHING on {fqn}: UPDATE/DELETE would fail once published.")
            if has_auto:
                seq_tables.append(fqn)

            table_info = (schema, table, size, is_partitioned)
            if size >= size_threshold:
                large_tables.append(table_info)
            else:
                standard_tables.append(table_info)

    if errors:
        raise RuntimeError("Pre-flight validation failed:\n" + "\n".join(errors))

    required_slots = len(large_tables) + (1 if standard_tables else 0)
    if guardrails:
        run_safety_guardrails(
            src_conn, tgt_conn, total_db_bytes, required_slots, src_meta, tgt_meta, seeding_method=seeding_method
        )

    return {
        "src_meta": src_meta,
        "tgt_meta": tgt_meta,
        "standard_tables": standard_tables,
        "large_tables": large_tables,
        "seq_tables": seq_tables,
        "has_partitions": has_partitions,
        "cross_os_warning": cross_os_warning,
        "total_db_bytes": total_db_bytes,
        "object_inventory": collect_object_inventory(src_conn),
    }


SCHEMA_SIGNATURE_QUERY = """
SELECT
    n.nspname,
    c.relname,
    c.relkind,
    a.attnum,
    a.attname,
    pg_catalog.format_type(a.atttypid, a.atttypmod),
    a.attnotnull,
    COALESCE(pg_get_expr(d.adbin, d.adrelid), ''),
    a.attidentity,
    c.relispartition
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_attribute a ON a.attrelid = c.oid
LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p')
  AND a.attnum > 0
  AND NOT a.attisdropped
  AND NOT c.relispartition
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_toast%'
ORDER BY n.nspname, c.relname, a.attnum;
"""


def collect_object_inventory(src_conn):
    """Collects objects that logical replication does not migrate or requires separate handling."""
    inventory = {
        "large_objects": [],
        "unlogged_tables": [],
        "materialized_views": [],
        "foreign_tables": [],
        "roles": [],
        "grants": [],
        "indexes": [],
        "constraints": [],
        "triggers": [],
        "functions": [],
        "views": [],
        "sequences": [],
        "extensions": [],
    }
    with src_conn.cursor() as cur:
        cur.execute("SELECT oid::text FROM pg_largeobject_metadata ORDER BY oid;")
        inventory["large_objects"] = [row[0] for row in cur.fetchall()]

        cur.execute(
            """
            SELECT n.nspname, c.relname, c.relkind, c.relpersistence
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
              AND (
                  c.relkind = 'm'
                  OR c.relkind = 'f'
                  OR (c.relkind IN ('r', 'p') AND c.relpersistence = 'u')
              )
            ORDER BY n.nspname, c.relname;
            """
        )
        for schema, table, relkind, persistence in cur.fetchall():
            if relkind == "m":
                inventory["materialized_views"].append(f"{schema}.{table}")
            elif relkind == "f":
                inventory["foreign_tables"].append(f"{schema}.{table}")
            elif persistence == "u":
                inventory["unlogged_tables"].append(f"{schema}.{table}")

        cur.execute(
            """
            SELECT rolname
            FROM pg_roles
            WHERE rolname !~ '^(pg_|rds_|cloudsql_|azure_)'
              AND rolname <> 'postgres'
            ORDER BY rolname;
            """
        )
        inventory["roles"] = [row[0] for row in cur.fetchall()]

        cur.execute(
            """
            SELECT n.nspname, c.relname, r.rolname, acl.privilege_type,
                   acl.is_grantable
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            CROSS JOIN LATERAL aclexplode(c.relacl) acl
            LEFT JOIN pg_roles r ON r.oid = acl.grantee
            WHERE c.relkind IN ('r', 'p')
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
              AND c.relacl IS NOT NULL
            ORDER BY n.nspname, c.relname, r.rolname, acl.privilege_type;
            """
        )
        inventory["grants"] = [
            {
                "schema": schema,
                "table": table,
                "role": role or "PUBLIC",
                "privilege": privilege,
                "grantable": grantable,
            }
            for schema, table, role, privilege, grantable in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT n.nspname, c.relname, i.relname
            FROM pg_index x
            JOIN pg_class c ON c.oid = x.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_class i ON i.oid = x.indexrelid
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
            ORDER BY n.nspname, c.relname, i.relname;
            """
        )
        inventory["indexes"] = [f"{schema}.{table}.{index}" for schema, table, index in cur.fetchall()]

        cur.execute(
            """
            SELECT n.nspname, c.relname, con.conname, con.contype
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
            ORDER BY n.nspname, c.relname, con.conname;
            """
        )
        inventory["constraints"] = [
            {"schema": schema, "table": table, "name": name, "type": kind}
            for schema, table, name, kind in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT n.nspname, c.relname, tg.tgname
            FROM pg_trigger tg
            JOIN pg_class c ON c.oid = tg.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE NOT tg.tgisinternal
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY n.nspname, c.relname, tg.tgname;
            """
        )
        inventory["triggers"] = [f"{schema}.{table}.{trigger}" for schema, table, trigger in cur.fetchall()]

        cur.execute(
            """
            SELECT n.nspname, p.proname
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
            ORDER BY n.nspname, p.proname;
            """
        )
        inventory["functions"] = [f"{schema}.{name}" for schema, name in cur.fetchall()]

        cur.execute(
            """
            SELECT n.nspname, c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'v'
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
              AND n.nspname NOT LIKE 'pg\\_toast%'
            ORDER BY n.nspname, c.relname;
            """
        )
        inventory["views"] = [f"{schema}.{name}" for schema, name in cur.fetchall()]

        cur.execute(
            """
            SELECT schemaname, sequencename
            FROM pg_sequences
            WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY schemaname, sequencename;
            """
        )
        inventory["sequences"] = [f"{schema}.{name}" for schema, name in cur.fetchall()]

        cur.execute(
            """
            SELECT extname
            FROM pg_extension
            WHERE extname != 'plpgsql'
            ORDER BY extname;
            """
        )
        inventory["extensions"] = [row[0] for row in cur.fetchall()]
    return inventory


def compare_object_inventories(src_conn, tgt_conn):
    """Compares source and target migration objects and returns approval findings."""
    src_inventory = collect_object_inventory(src_conn)
    tgt_inventory = collect_object_inventory(tgt_conn)

    findings = []
    comparable = (
        "extensions",
        "roles",
        "sequences",
        "views",
        "triggers",
        "functions",
    )
    for category in comparable:
        missing = sorted(set(src_inventory[category]) - set(tgt_inventory[category]))
        if missing:
            findings.append(
                {
                    "category": category,
                    "status": "missing_on_target",
                    "objects": missing,
                }
            )

    src_grants = {
        (item["schema"], item["table"], item["role"], item["privilege"], item["grantable"])
        for item in src_inventory["grants"]
    }
    tgt_grants = {
        (item["schema"], item["table"], item["role"], item["privilege"], item["grantable"])
        for item in tgt_inventory["grants"]
    }
    missing_grants = sorted(src_grants - tgt_grants)
    if missing_grants:
        findings.append(
            {
                "category": "grants",
                "status": "missing_on_target",
                "objects": [
                    {
                        "schema": schema,
                        "table": table,
                        "role": role,
                        "privilege": privilege,
                        "grantable": grantable,
                    }
                    for schema, table, role, privilege, grantable in missing_grants
                ],
            }
        )

    special_source = {
        category: src_inventory[category]
        for category in ("large_objects", "unlogged_tables", "materialized_views", "foreign_tables")
        if src_inventory[category]
    }
    if special_source:
        findings.append(
            {
                "category": "operator_managed_objects",
                "status": "separate_migration_required",
                "objects": special_source,
            }
        )

    return {
        "source": src_inventory,
        "target": tgt_inventory,
        "findings": findings,
        "has_blocking_findings": bool(findings),
    }


def verify_schema_drift(src_conn, tgt_conn):
    """Refuses cutover when source and target table/column DDL has drifted."""
    with src_conn.cursor() as src_cur, tgt_conn.cursor() as tgt_cur:
        src_cur.execute(SCHEMA_SIGNATURE_QUERY)
        tgt_cur.execute(SCHEMA_SIGNATURE_QUERY)
        src_signature = src_cur.fetchall()
        tgt_signature = tgt_cur.fetchall()

    if src_signature != tgt_signature:
        src_set = set(src_signature)
        tgt_set = set(tgt_signature)
        missing = sorted(src_set - tgt_set)[:20]
        extra = sorted(tgt_set - src_set)[:20]
        raise RuntimeError(
            "Source/Target schema drift detected before cutover. "
            f"Missing or changed on target: {missing}; extra or changed on source: {extra}"
        )


def _replication_problems(src_conn, tgt_conn, max_allowed_lag_bytes):
    """Returns (problems, ok_lines) describing the current health of this tool's replication."""
    problems, ok_lines = [], []

    with tgt_conn.cursor() as cur:
        cur.execute(f"SELECT subname, subenabled FROM pg_subscription WHERE {OUR_SUBS_SQL};")
        subs = cur.fetchall()
        if not subs:
            problems.append("No orchestrator subscriptions found on target.")

        cur.execute(
            f"""
            SELECT s.subname, r.srrelid::regclass::text, r.srsubstate
            FROM pg_subscription_rel r
            JOIN pg_subscription s ON s.oid = r.srsubid
            WHERE r.srsubstate != 'r' AND {OUR_SUBS_SQL.replace('subname', 's.subname')};
            """
        )
        pending = cur.fetchall()
        if pending:
            problems.append(f"Tables still syncing (not in 'r' ready state): {pending}")

        cur.execute("SELECT subname FROM pg_stat_subscription WHERE relid IS NULL AND pid IS NOT NULL;")
        running = {row[0] for row in cur.fetchall()}
        for name, enabled in subs:
            if not enabled:
                problems.append(f"Subscription '{name}' is DISABLED.")
            elif name not in running:
                problems.append(f"Subscription '{name}' has no running apply worker (see target server log).")

    with src_conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT slot_name, active,
                   pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS lag_bytes
            FROM pg_replication_slots
            WHERE slot_type = 'logical' AND {OUR_SLOTS_SQL};
            """
        )
        slots = cur.fetchall()

    slot_names = {s[0] for s in slots}
    for name, _ in subs:
        if name not in slot_names:
            problems.append(f"No replication slot '{name}' found on source for this subscription.")

    for slot_name, active, lag in slots:
        lag = int(lag) if lag is not None else None
        if not active:
            problems.append(f"Replication slot '{slot_name}' is INACTIVE.")
        elif lag is not None and lag > max_allowed_lag_bytes:
            problems.append(f"Slot '{slot_name}' lag ({lag} bytes) exceeds threshold ({max_allowed_lag_bytes}).")
        else:
            ok_lines.append(f"[OK] Slot '{slot_name}' active | Lag: {lag} bytes")

    return problems, ok_lines


def run_postchecks(src_conn, tgt_conn, max_allowed_lag_bytes=10485760, timeout_s: int = 0, poll_s: int = 5):
    """Verifies subscription state ('r' = ready), apply workers, slot status and WAL lag.

    With timeout_s > 0 it keeps polling until healthy (initial copy / catch-up takes time) instead of
    failing on the first transient reading.
    """
    deadline = time.monotonic() + max(timeout_s, 0)
    while True:
        problems, ok_lines = _replication_problems(src_conn, tgt_conn, max_allowed_lag_bytes)
        if not problems:
            for line in ok_lines:
                print(line)
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Replication is not healthy:\n  - " + "\n  - ".join(problems))
        print(f"[WAIT] {len(problems)} issue(s) outstanding, retrying in {poll_s}s: {problems[0]}")
        time.sleep(poll_s)
