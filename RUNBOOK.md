# Operator Runbook

## 0. Prerequisites (verify before day 1)
**Source**
- `wal_level=logical`; free `max_replication_slots` and `max_wal_senders` >= subscriptions + table-sync workers.
- Migration user: `REPLICATION` + `SELECT` on all tables (RDS: `rds_replication`; Cloud SQL: `cloudsqlsuperuser`).
- Cap `max_slot_wal_keep_size` (PG13+) and alert on WAL disk usage: a stalled subscriber retains WAL indefinitely.
- Every table has a primary key (or REPLICA IDENTITY FULL/INDEX handled manually).
**Target**
- Same or newer major version, same extensions installed, same roles created (roles/grants are NOT migrated).
- `max_logical_replication_workers` >= subscriptions + 2, `max_worker_processes` large enough.
- User may `CREATE SUBSCRIPTION` (superuser, `rds_superuser`, or `pg_create_subscription` on PG16+).
**Network** – the *target server* must reach the source on `SUBSCRIPTION_SOURCE_URI`; use TLS.
**Runner** – PG17 `pg_dump`/`psql` client; for pgBackRest modes it must be the host holding the repo/target.

## 1. Freeze
No DDL on the source from `setup-replication` until after cutover (DDL is not replicated).

## 2. Replicate
`make precheck` -> `make replicate SYNC_FLAG="--sync-schema"` -> `make postcheck`.
Initial copy of multi-TB tables takes hours/days; watch `pg_stat_subscription`, source `pg_replication_slots`
and WAL disk. A failed setup leaves objects behind: inspect, then `make rollback CONFIRM=yes`.

## 3. Prepare the target (before the window)
- `vacuumdb --analyze-in-stages` on the target (no planner statistics arrive via logical replication).
- Refresh materialized views, recreate/copy unlogged tables and large objects if used.
- Confirm roles, grants, extensions, cron jobs, and parameter tuning on the target.
- Rehearse: `make verify-parity` during a quiet period.

## 4. Cutover window
1. Announce; stop/drain the application (pools included).
   - Optionally run `python3 src/main.py --mode upgrade-cutover --confirm --lock-source --dry-run` first.
   - For a durable audit trail, set `MIGRATION_STATE_FILE=/secure/path/migration-state.json`.
2. `make cutover LOCK_FLAG="--lock-source" CONFIRM=yes`
   - locks source, terminates remaining client sessions, waits for 0 lag (default 600s, `--catchup-timeout`),
     checks source/target table and column drift, source write activity, row-count/checksum parity, syncs sequences
     (aborts if any are unreadable/missing), and reconciles/drops replication.
   - Failure **before** teardown: source is unlocked automatically, replication stays; fix and re-run.
   - Failure **after** teardown starts: source stays locked on purpose; investigate before unlocking.
3. Repoint DNS/connection strings to the target; run smoke tests (a write, a sequence `nextval`).
4. Keep the old source read-only for the agreed retention period.

## 5. Rollback
- Before cutover completes: `make rollback CONFIRM=yes` removes subscriptions, publications, slots and the lock.
- After the application writes to the target there is no automatic reverse replication. Plan reverse replication
  separately if you need a fallback.

## 6. Physical seeding checklist (experimental)
`--seed-phase prepare` creates the slots and prints the minimum LSN. Seed the target consistent at or after that LSN,
make it the right major version (pg_upgrade), then `--seed-phase attach --origin-lsn <LSN>`. An LSN older than
the slots is rejected; an LSN that does not exactly match the clone's content will duplicate or lose changes.
