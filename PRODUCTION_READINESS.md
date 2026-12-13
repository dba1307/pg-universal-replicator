# Production Readiness Assessment

**Verdict (original upload): NOT production ready.** The first run of `setup-replication` or `upgrade-cutover`
would have crashed, and several paths could cause data loss or duplicate IDs.
**After the implemented changes:** the logical-copy path has passed unit tests and the PostgreSQL 13-to-17
Docker E2E migration test. It includes cutover locking, source-write detection, schema-drift checks,
teardown reconciliation, migration recovery state, audit events, and special-object inventory.
It remains a *release candidate pending production-volume and managed-provider rehearsals*.

## Production checklist

### Implemented

- [x] Unit test suite and lint
- [x] PostgreSQL 13-to-17 Docker E2E migration test
- [x] Logical replication setup and cutover commands
- [x] Source database lock and application-session termination
- [x] Source write-change detection during cutover
- [x] Exact row-count and checksum parity verification
- [x] Schema drift detection before cutover
- [x] Replica identity FULL/INDEX support
- [x] Partial setup automatic cleanup
- [x] Teardown reconciliation and remaining-object verification
- [x] Cutover recovery state and `--resume-cutover`
- [x] Private migration state and audit JSON Lines files
- [x] Migration run IDs and stage history
- [x] Dry-run validation for precheck, setup, and parity modes
- [x] Large-object, unlogged-table, materialized-view, foreign-table, role, and grant inventory
- [x] Sequence synchronization
- [x] GitHub Actions unit and E2E CI
- [x] Mermaid migration workflow documentation
- [x] Full schema object inventory for indexes, constraints, foreign keys, triggers, functions, views, sequences, and extensions
- [x] Source/target migration manifest export
- [x] Large-table dedicated seeding plan
- [x] pgBackRest restore-target validation
- [x] Source write-change verification
- [x] PR-driven CI and manual migration workflow

### Pending implementation

- [ ] Automatic role/grant migration or strict target ACL verification
- [ ] Large-object migration workflow
- [ ] Standalone and cyclic/descending sequence verification
- [ ] Partial teardown staged resume
- [ ] Metrics endpoint and structured operational logging
- [ ] Centralized audit storage and alert integration
- [ ] External firewall/proxy/IAM/application write fencing verification
- [ ] AWS RDS provider validation
- [ ] Cloud SQL provider validation
- [ ] Azure PostgreSQL provider validation
- [ ] Live pgBackRest restore/PITR validation
- [ ] Cloud snapshot/clone restore validation

### Pending operator and production validation

- [ ] Production-volume multi-TB rehearsal
- [ ] Network interruption and subscription restart rehearsal
- [ ] Partial setup and teardown failure rehearsal
- [ ] Reverse-cutover and application rollback rehearsal
- [ ] Managed-provider migration rehearsal
- [ ] DDL freeze and schema drift rehearsal
- [ ] WAL retention and slot disk-exhaustion rehearsal
- [ ] Long-running initial-copy rehearsal
- [ ] Production approval and required-review configuration

### PR-driven operation model

- [x] Pull requests remain the change approval and code review boundary.
- [x] Unit and E2E CI checks block unvalidated code changes.
- [x] Destructive migration operations require explicit CLI confirmation.
- [x] Source locking is required for cutover.
- [ ] Production database environment requires required reviewers.
- [ ] A migration run must require separate operator approval outside PR merge.
- [ ] CI success must not trigger automatic cutover or data migration.

## Blocking defects found and fixed
| # | Defect | Effect | Fix |
|---|---|---|---|
| 1 | `autocommit = True` set after queries had run | psycopg 3 raises; setup and cutover crash | connect with autocommit from the start (`db.py`) |
| 2 | `CREATE SUBSCRIPTION ... CONNECTION %s` used a bind parameter | syntax error on every subscription | embed as `sql.Literal` |
| 3 | `setval(format(...))` passed text where regclass is required | sequence sync fails | `%s::regclass` |
| 4 | Origin advance used `pg_<subname>` | wrong origin; physical-seed attach fails | look up `pg_<subscription oid>` |
| 5 | `max()` over LSN strings | wrong restore point (lexicographic) | numeric LSN compare |
| 6 | Prechecks re-run after setup counted our own slots / copy transactions | verify-parity and cutover fail spuriously | `guardrails=False` after setup |
| 7 | `default_transaction_read_only` only affects new sessions | app pools keep writing after "lock" | terminate client sessions; unlock on failure |
| 8 | Lag required to be exactly 0 on first read | flaky cutover | polling with timeout |
| 9 | Cutover allowed on a writable source | parity/sequences untrustworthy | require `--lock-source` or explicit override; `--confirm` |
| 10 | Teardown recomputed names from current table sizes | could drop wrong/no objects | discover objects from catalogs |
| 11 | Unlogged tables were put into publications | `CREATE PUBLICATION` fails | excluded, warned |
| 12 | Raw `<prefix>_<schema>_<table>` names | invalid slot names / >63 chars / collisions | slug + hash naming |
| 13 | Slot check not filtered to our slots | unrelated slots (Debezium...) fail checks | filtered |
| 14 | pgBackRest JSON: version read from backup entry | KeyError | read from stanza `db` list |
| 15 | Physical paths assumed restore+start+promote happen inside one call, and target both running and stopped | unusable | explicit `prepare` / `attach` phases |
| 16 | Workflow: shell-injectable inputs, no concurrency lock, preflight blocked rollback, `SUBSCRIPTION_SOURCE_URI` missing | security / ops | rewritten |
| 17 | Passwords on the pg_dump/psql command line | leak via `ps` | libpq env vars; error redaction |
| 18 | Auto `REINDEX DATABASE` after logical copy | hours of needless downtime | opt-in (`--reindex`) / physical only |
| 19 | `ORDER BY a, b DESC` sampling; `array_position(int2vector)` | wrong sample / SQL error | corrected |
| 20 | Cloud SDK packages (some beta) installed and imported by default | bloat, import failures | moved to `requirements-cloud.txt`, lazy imports |

## Added
Capacity guardrails (senders, slots incl. table-sync, target workers), replica-identity and large-object checks,
collation/role/trigger warnings, clean-state check, `--confirm` gates, auto-unlock on pre-teardown failure,
schema-sync safety (single transaction, refuses non-empty target), notifier that cannot fail a job, `ci.yml`,
Dockerfile, `.env.example`, runbook, object inventory, full schema inventory, write-fencing checks,
seeding plan, pgBackRest restore-target validation, migration state/audit, and expanded cutover/recovery coverage.

## Still required before production (not something code alone can fix)
1. Complete a full rehearsal on a production-sized copy.
2. Verify pgBackRest (`--type=lsn`, JSON layout) and cloud helpers against real systems.
3. Complete managed-provider, role/grant, large-object, DDL, and reverse-replication rehearsals.
4. Add structured metrics, centralized audit storage, and alert integration.
5. Choose a license and add `CODEOWNERS`/branch protection.
6. Configure required reviewers on the `production-database` environment.
7. Verify the cloud package pins in `requirements-cloud.txt`.
