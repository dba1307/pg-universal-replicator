import json
import os
import tempfile
import unittest

import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from migration_state import (
    append_audit_event,
    new_migration_run,
    read_migration_state,
    validate_cutover_resume,
    write_migration_state,
)


class MigrationStateTests(unittest.TestCase):
    def test_writes_atomic_json_without_extra_details(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "migration-state.json")
            write_migration_state(path, "upgrade-cutover", "locking_source")

            with open(path, "r", encoding="utf-8") as handle:
                state = json.load(handle)

            self.assertEqual(state["mode"], "upgrade-cutover")
            self.assertEqual(state["stage"], "locking_source")
            self.assertIn("updated_at", state)

    def test_no_op_without_path(self):
        write_migration_state(None, "upgrade-cutover", "complete")

    def test_appends_private_json_lines_audit_event(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "audit.jsonl")
            os.chmod(directory, 0o700)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("")
            os.chmod(path, 0o644)
            append_audit_event(path, "upgrade-cutover", "lock_started")
            append_audit_event(path, "upgrade-cutover", "cutover_complete")

            with open(path, "r", encoding="utf-8") as handle:
                lines = [json.loads(line) for line in handle if line.strip()]

            self.assertEqual([line["event"] for line in lines], ["lock_started", "cutover_complete"])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_tightens_existing_state_file_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "migration-state.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "mode": "upgrade-cutover",
                    "stage": "failed_before_lock",
                    "updated_at": "2026-01-01T00:00:00+00:00",
                }, handle)
            os.chmod(path, 0o644)

            write_migration_state(path, "upgrade-cutover", "locking_source")

            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_complete_state_blocks_repeat_cutover(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_migration_state(path, "upgrade-cutover", "complete")
            with self.assertRaisesRegex(RuntimeError, "already complete"):
                validate_cutover_resume(path, resume_requested=False)

    def test_active_state_requires_explicit_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_migration_state(path, "upgrade-cutover", "verifying_exact_parity")
            with self.assertRaisesRegex(RuntimeError, "resume-cutover"):
                validate_cutover_resume(path, resume_requested=False)
            validate_cutover_resume(path, resume_requested=True)

    def test_post_teardown_failure_requires_manual_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_migration_state(path, "upgrade-cutover", "failed_after_teardown_started")
            with self.assertRaisesRegex(RuntimeError, "Manual recovery"):
                validate_cutover_resume(path, resume_requested=True)

    def test_reads_valid_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            write_migration_state(path, "upgrade-cutover", "aborted_source_unlocked")
            state = read_migration_state(path)
            self.assertEqual(state["stage"], "aborted_source_unlocked")

    def test_run_id_is_reused_and_history_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "state.json")
            run_id = new_migration_run("upgrade-cutover")
            write_migration_state(path, "upgrade-cutover", "locking_source", run_id=run_id)
            write_migration_state(path, "upgrade-cutover", "waiting_for_replication")
            state = read_migration_state(path)
            self.assertEqual(state["run_id"], run_id)
            self.assertEqual(
                [entry["stage"] for entry in state["history"]],
                ["locking_source", "waiting_for_replication"],
            )


if __name__ == "__main__":
    unittest.main()
