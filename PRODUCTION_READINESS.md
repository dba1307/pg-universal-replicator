# Production Readiness Assessment

**Verdict (original upload): NOT production ready.** The first run of `setup-replication` or `upgrade-cutover`
would have crashed, and several paths could cause data loss or duplicate IDs.
**After the changes below:** the logical-copy path has passed unit tests and the PostgreSQL 13-to-17 Docker
E2E migration test. It remains a *release candidate pending a rehearsal on a production-sized copy*.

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
Dockerfile, `.env.example`, runbook, 41 unit tests (including cutover ordering, lock-failure, schema-drift,
and teardown-reconciliation coverage).

## Still required before production (not something code alone can fix)
1. **Complete a full rehearsal on a production-sized copy.** The Docker E2E test covers PostgreSQL 13-to-17
   logical replication and cutover, but does not replace production-volume testing.
2. Verify pgBackRest (`--type=lsn`, JSON layout) and cloud helpers against real systems; the physical modes remain experimental.
3. Roles/grants, DDL freeze, large objects, planner statistics and reverse-replication/rollback are operator tasks (see RUNBOOK).
4. Structured logging/metrics are not implemented; add them for production audit and monitoring.
5. Choose a license and add `CODEOWNERS`/branch protection; configure required reviewers on the `production-database` environment.
6. The cloud package pins in `requirements-cloud.txt` were not verified.
