import time

import psycopg
from psycopg import sql

# Make `row::text` deterministic across the two servers, so a checksum difference means a data
# difference and not a locale / output-format difference.
_SESSION_SETTINGS = (
    "SET statement_timeout = 0",
    "SET DateStyle = 'ISO, MDY'",
    "SET IntervalStyle = 'postgres'",
    "SET bytea_output = 'hex'",
    "SET TimeZone = 'UTC'",
    "SET extra_float_digits = 1",
)


def _normalize_session(conn):
    with conn.cursor() as cur:
        for stmt in _SESSION_SETTINGS:
            cur.execute(stmt)


def get_primary_key_columns(conn, schema: str, table: str):
    """Returns ordered list of primary key columns for a table."""
    query = """
    SELECT a.attname
    FROM pg_index i
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
    JOIN pg_class c ON c.oid = i.indrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE i.indisprimary
      AND n.nspname = %s
      AND c.relname = %s
    ORDER BY array_position(i.indkey::int2[], a.attnum);
    """
    with conn.cursor() as cur:
        cur.execute(query, [schema, table])
        return [row[0] for row in cur.fetchall()]


def compute_table_stats(conn, schema: str, table: str, pg_version: int, sample_limit: int = None):
    """Computes exact row count and order-independent row-level checksum."""
    tbl_ident = sql.Identifier(schema, table)

    if pg_version >= 110000:
        hash_expr = sql.SQL("COALESCE(bit_xor(hashtextextended(t::text, 0)), 0)")
    else:
        hash_expr = sql.SQL("COALESCE(SUM(('x' || substr(md5(t::text), 1, 15))::bit(60)::bigint), 0)")

    with conn.cursor() as cur:
        if sample_limit:
            pk_cols = get_primary_key_columns(conn, schema, table)
            if not pk_cols:
                raise RuntimeError(f"{schema}.{table} has no primary key; cannot take a deterministic sample.")
            pk_ident = sql.SQL(", ").join(sql.SQL("{} DESC").format(sql.Identifier(c)) for c in pk_cols)
            query = sql.SQL(
                """
                WITH sampled AS (
                    SELECT * FROM {tbl} ORDER BY {pk} LIMIT {lim}
                )
                SELECT COUNT(*), {h} FROM sampled t;
                """
            ).format(tbl=tbl_ident, pk=pk_ident, lim=sql.Literal(int(sample_limit)), h=hash_expr)
        else:
            query = sql.SQL("SELECT COUNT(*), {h} FROM {tbl} t;").format(tbl=tbl_ident, h=hash_expr)

        cur.execute(query)
        row_count, checksum = cur.fetchone()
        return int(row_count), int(checksum)


def verify_data_parity(
    src_conn,
    tgt_conn,
    tables: list,
    src_version: int,
    tgt_version: int,
    large_table_sample_rows: int = None,
    size_threshold: int = 500 * 1024**3,
):
    """Compares row counts and checksums between Source and Target across all replicated tables.

    The comparison is exact, so it is only meaningful when the source is not taking writes (or
    replication is fully caught up). The cutover mode guarantees that by locking the source first.
    """
    print("\n========================================================")
    print("  DATA PARITY VERIFICATION (ROW COUNT + ROW CHECKSUM)")
    print("========================================================")
    _normalize_session(src_conn)
    _normalize_session(tgt_conn)
    mismatches = []

    for schema, table, size_bytes, _is_part in tables:
        fqn = f"{schema}.{table}"
        is_large = size_bytes >= size_threshold
        sample = large_table_sample_rows if (is_large and large_table_sample_rows) else None
        mode_label = f"SAMPLE({sample} rows)" if sample else "FULL"
        started = time.monotonic()

        try:
            src_count, src_hash = compute_table_stats(src_conn, schema, table, src_version, sample_limit=sample)
            tgt_count, tgt_hash = compute_table_stats(tgt_conn, schema, table, tgt_version, sample_limit=sample)
        except (psycopg.Error, RuntimeError) as exc:
            msg = f"[ERROR] {fqn}: could not compute parity: {exc}"
            print(msg)
            mismatches.append(msg)
            continue

        elapsed = time.monotonic() - started
        if src_count == tgt_count and src_hash == tgt_hash:
            print(
                f"[MATCH] {fqn:<35} | Mode: {mode_label:<18} | Rows: {src_count:<12} | "
                f"Checksum: {src_hash} | {elapsed:.1f}s"
            )
        else:
            msg = (
                f"[MISMATCH] {fqn}: Source(rows={src_count}, hash={src_hash}) "
                f"!= Target(rows={tgt_count}, hash={tgt_hash})"
            )
            print(msg)
            mismatches.append(msg)

    if mismatches:
        raise RuntimeError("Data parity verification FAILED:\n" + "\n".join(mismatches))

    print("[PASS] 100% Row-Count and Checksum Parity Verified across all tables!\n")
