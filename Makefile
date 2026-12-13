.PHONY: help install precheck replicate postcheck verify-parity cutover rollback test lint test-up test-seed test-e2e test-down

PYTHON ?= python3
PIP ?= pip
THRESHOLD_GB ?= 500
SEEDING ?= logical-copy
STANZA ?= main
CONFIRM ?= no
CONFIRM_FLAG = $(if $(filter yes,$(CONFIRM)),--confirm,)
DRY_RUN_FLAG = $(if $(filter yes,$(DRY_RUN)),--dry-run,)
STATE_FILE ?=
STATE_FILE_FLAG = $(if $(STATE_FILE),--state-file $(STATE_FILE),)

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-18s\033[0m %s\n", $$1, $$2}'

install: ## Install Python dependencies
	$(PIP) install -r requirements.txt

precheck: ## Run pre-flight checks (Version, OS/Arch, pgBackRest, PKs, Sequences, >500GB isolation)
	$(PYTHON) src/main.py --mode precheck --seeding $(SEEDING) --pgbackrest-stanza $(STANZA) --threshold-gb $(THRESHOLD_GB)

replicate: ## Initialize logical replication
	$(PYTHON) src/main.py --mode setup-replication --seeding $(SEEDING) --pgbackrest-stanza $(STANZA) --threshold-gb $(THRESHOLD_GB) $(SYNC_FLAG)

postcheck: ## Verify subscription state ('r' ready) and WAL replication lag
	$(PYTHON) src/main.py --mode postcheck

verify-parity: ## Verify exact row counts and cryptographic checksums between Source and Target
	$(PYTHON) src/main.py --mode verify-parity --threshold-gb $(THRESHOLD_GB)

cutover: ## Manual cutover. Needs CONFIRM=yes and LOCK_FLAG="--lock-source" (locks source, verifies 0 lag + parity, syncs sequences, drops slots)
	$(PYTHON) src/main.py --mode upgrade-cutover --seeding $(SEEDING) --threshold-gb $(THRESHOLD_GB) $(LOCK_FLAG) $(CONFIRM_FLAG) $(DRY_RUN_FLAG) $(STATE_FILE_FLAG)

rollback: ## Emergency cleanup of all publications, subscriptions, slots, and read-only locks (needs CONFIRM=yes)
	$(PYTHON) src/main.py --mode rollback $(CONFIRM_FLAG)

test: ## Run unit tests (no database needed)
	$(PYTHON) -m pytest -q tests/unit

lint: ## Static checks
	$(PYTHON) -m ruff check src tests

test-up: ## Spin up PG 13 (Source) and PG 17 (Target) Docker containers
	docker compose -f tests/docker-compose.yml up -d --wait

test-seed: ## Load sample tables into PG 13
	@set -e; \
	attempt=1; \
	while [ $$attempt -le 10 ]; do \
		if PGPASSWORD=testpassword psql "host=127.0.0.1 port=5433 dbname=appdb user=postgres sslmode=disable connect_timeout=5" -v ON_ERROR_STOP=1 -c "DROP TABLE IF EXISTS events, users CASCADE;" >/dev/null 2>&1 \
		&& PGPASSWORD=testpassword psql "host=127.0.0.1 port=5433 dbname=appdb user=postgres sslmode=disable connect_timeout=5" -v ON_ERROR_STOP=1 -f tests/seed_test_data.sql; then exit 0; fi; \
		echo "PostgreSQL source not ready; attempt $$attempt/10"; \
		attempt=$$((attempt + 1)); \
		sleep 2; \
	done; \
	echo "--- pg-source-13 logs ---"; \
	docker compose -f tests/docker-compose.yml logs pg-source || true; \
	exit 1

test-e2e: test-up test-seed ## Run full local end-to-end test including parity verification and manual cutover
	@set -e; \
	export SOURCE_DB_URI="postgresql://postgres:testpassword@localhost:5433/appdb"; \
	export TARGET_DB_URI="postgresql://postgres:testpassword@localhost:5434/appdb"; \
	export SUBSCRIPTION_SOURCE_URI="postgresql://postgres:testpassword@pg-source:5432/appdb"; \
	echo "--- 1. Pre-Check ---"; \
	$(PYTHON) src/main.py --mode precheck --threshold-gb 0.001; \
	echo "--- 2. Setup Replication ---"; \
	$(PYTHON) src/main.py --mode setup-replication --sync-schema --threshold-gb 0.001; \
	echo "--- 3. Post-Check & Row-Count/Checksum Parity Verification ---"; \
	$(PYTHON) src/main.py --mode verify-parity --threshold-gb 0.001 --catchup-timeout 120; \
	echo "--- 4. Live CDC Insert & User-Initiated Cutover ---"; \
	psql "$$SOURCE_DB_URI" -c "INSERT INTO users (username) VALUES ('live_cdc_user');"; \
	$(PYTHON) src/main.py --mode upgrade-cutover --threshold-gb 0.001 --lock-source --confirm; \
	echo "--- 5. Verify Target Data & Sequence Continuity ---"; \
	psql "$$TARGET_DB_URI" -c "SELECT * FROM users WHERE username = 'live_cdc_user';"; \
	psql "$$TARGET_DB_URI" -c "INSERT INTO users (username) VALUES ('post_cutover_write') RETURNING id;"

test-down: ## Tear down local Docker test containers
	docker compose -f tests/docker-compose.yml down -v
