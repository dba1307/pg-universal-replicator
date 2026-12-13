# Universal PostgreSQL Logical Replication & Zero-Downtime Upgrade Orchestrator

Automates logical replication from one PostgreSQL (10+) to another (same or newer major version) and a
user-controlled cutover, for self-hosted and managed (RDS, Cloud SQL, Azure) servers.

> **Status:** see [PRODUCTION_READINESS.md](PRODUCTION_READINESS.md). The logical-copy path is the supported
> one. The physical seeding paths (pgBackRest / cloud snapshot) are semi-manual and experimental.
> Rehearse the whole procedure on a production-like copy before touching production.

## What it does
* **Pre-flight guardrails:** PG version, `wal_level=logical`, privileges, OS/arch and collation drift, primary keys,
  replica identity, unlogged tables, large objects, long transactions, `max_replication_slots` / `max_wal_senders` /
  target `max_logical_replication_workers` capacity (including table-sync workers), missing roles/extensions.
* **Large-table isolation:** tables (partition trees summed) at or above `--threshold-gb` (default 500) get their own
  publication, slot and subscription. Object names are hash-suffixed so they are valid slot names for any table name.
* **Safe cutover:** locks the source (read-only **and** terminates existing sessions), waits for zero replication lag,
  verifies table/column schema drift and exact row counts + row checksums, checks for source write activity after locking,
  syncs sequences, then reconciles and drops replication. If anything fails before
  teardown the source is unlocked automatically and replication is left intact.
* **Seeding:** `logical-copy` (default), or physical seeding via pgBackRest / cloud snapshot in two explicit phases.

## Safety switches
| Action | Required flag |
|---|---|
| `upgrade-cutover` | `--confirm` and `--lock-source` |
| `rollback` | `--confirm` |
| `make cutover` / `make rollback` | `CONFIRM=yes` (cutover also `LOCK_FLAG="--lock-source"`) |

Use `--dry-run` to validate a mode and print its action plan. Precheck, setup, and parity modes open read-only
database connections and report the replication-ready table count and primary-key/replica-identity issues.
No data or replication objects are changed. The cutover dry-run refuses to proceed unless confirmation and a
source-locking policy are supplied.

For incident-safe operation, pass `--state-file /secure/path/migration-state.json` (or set
`MIGRATION_STATE_FILE`). The tool atomically records cutover stages and failure state in JSON; no credentials
or connection strings are written.

Use `--audit-log /secure/path/migration-audit.jsonl` (or set `MIGRATION_AUDIT_LOG`) to append
timestamped, JSON Lines audit events for cutover start, completion, and failure. Audit records contain no
database credentials or connection strings.

Use `--manifest-file /secure/path/migration-manifest.json` (or set `MIGRATION_MANIFEST_FILE`) to write
the source/target object comparison. The manifest identifies missing target extensions, roles, sequences,
views, triggers, functions, grants, and objects that require separate migration.

Use `--seeding-plan-file /secure/path/seeding-plan.json` (or set `SEEDING_PLAN_FILE`) to generate a
large-database seeding plan. Small tables remain on the standard logical-copy channel. Tables above the
configured threshold are assigned dedicated physical-seed plus logical-catch-up channels.

Migration state also records a unique run ID and a bounded stage history. Audit events reuse the same run ID,
allowing state and audit records to be correlated without storing database credentials.

When `--state-file` is used, interrupted cutover stages are validated before retry:

- Completed or post-teardown failures are not repeated automatically.
- Re-running during an active cutover stage requires `--resume-cutover`.
- A source unlocked after pre-teardown failure can be retried normally.

## Architecture

```mermaid
flowchart LR
    subgraph Source["Source PostgreSQL"]
        App[("Application")]
        SourceDB[("Source database")]
        App -->|"Read/write"| SourceDB
    end

    subgraph Orchestrator["Migration orchestrator"]
        Precheck["Prechecks"]
        State[("Migration state")]
        Audit[("Audit log")]
        Precheck --> State
        Precheck --> Audit
    end

    subgraph Target["Target PostgreSQL"]
        TargetDB[("Target database")]
        AppTarget[("Application after cutover")]
        TargetDB --> AppTarget
    end

    SourceDB -->|"Catalog and WAL"| Precheck
    SourceDB -->|"Logical replication"| TargetDB
    Precheck -->|"Schema and parity checks"| TargetDB
    TargetDB -.->|"Postcutover telemetry"| Orchestrator
    Orchestrator -.->|"Lock and cutoff"| SourceDB
```

## Workflow

```mermaid
flowchart TB
    Start(["Migration started"]) --> Precheck{"Prechecks pass?"}

    subgraph Preparation["1. Preparation"]
        Precheck -->|"Yes"| Freeze["Freeze DDL"]
        Freeze --> Create["Create publications and replication slots"]
        Create --> Copy[/"Run initial copy"/]
        Copy --> Catchup["Wait for source and target to catch up"]
        Catchup --> Ready{"Replication ready?"}
        Ready -->|"No"| Diagnose["Diagnose subscription or slot health"]
        Diagnose --> Catchup
    end

    Ready -->|"Yes"| Window["2. Begin cutover window"]

    subgraph Cutover["3. Cutover"]
        Window --> Drain["Drain application connections"]
        Drain --> Lock[("Lock source database")]
        Lock --> Lag{"Lag is zero?"}
        Lag -->|"No"| Wait["Continue waiting"]
        Wait --> Lag
        Lag -->|"Yes"| Parity{"Exact row and checksum parity?"}
        Parity -->|"No"| Unlock["Unlock source"]
        Unlock --> Retry["Fix mismatch and retry"]
        Retry --> Drain
        Parity -->|"Yes"| Sequence["Sync sequence values"]
        Sequence --> Teardown[/"Remove replication objects"/]
    end

    subgraph Completion["4. Completion"]
        Teardown --> Complete(["Cutover complete"])
        Complete --> Repoint["Repoint application to target"]
        Repoint --> Target[("Target database")]
    end

    Teardown -.->|"Failure"| Locked(["Source remains locked"])
    Locked --> Recover["Investigate teardown state manually"]

    Precheck -->|"No"| Stop(["Stop migration"])
```

1. `make precheck` – audit source/target.
2. `make replicate SYNC_FLAG="--sync-schema"` – create publications, subscriptions, initial copy.
3. `make postcheck` – subscriptions ready, apply workers running, lag acceptable.
4. Run `vacuumdb --analyze-in-stages` on the target (logical replication does not carry planner statistics).
5. *(optional rehearsal)* `make verify-parity` – exact comparison; with live writes expect transient mismatches.
6. Stop/drain the application, then `make cutover LOCK_FLAG="--lock-source" CONFIRM=yes`.
   - Cutover always performs full exact row-count/checksum parity verification; `--large-sample-rows` is
     rehearsal-only and cannot be used to weaken cutover.
7. Repoint the application. Full checklist: [RUNBOOK.md](RUNBOOK.md).

### Physical seeding (experimental)
```
--mode setup-replication --seeding pgbackrest-pitr --seed-phase prepare     # creates slots, prints restore LSN + command
# restore/clone the target at or after that LSN, start it (pg_upgrade it first if the major version must change)
--mode setup-replication --seeding pgbackrest-pitr --seed-phase attach --origin-lsn <LSN>
```

## Configuration
Environment variables (see `.env.example`): `SOURCE_DB_URI`, `TARGET_DB_URI`, `SUBSCRIPTION_SOURCE_URI`
(how the *target server* reaches the source; defaults to `SOURCE_DB_URI`), `SLACK_WEBHOOK_URL`, `TEAMS_WEBHOOK_URL`.
Use `sslmode=verify-full` in production URIs. Passwords are never put on command lines and are redacted in error output.

## Development
```bash
pip install -r requirements-dev.txt
make test        # unit tests, no database needed
make lint
make test-e2e    # Docker: PG13 -> PG17 end to end (needs docker + psql)
make test-down
```
`docker build -t pg-replicator .` builds a runner image with a matching PG17 client.

## Known limits
Not replicated by logical replication: DDL, sequences (handled at cutover), large objects, unlogged tables,
materialized view contents, roles/grants. Checksum parity depends on `row::text`, which can differ for
`float` columns when a pre-12 source is compared with a 12+ target.
