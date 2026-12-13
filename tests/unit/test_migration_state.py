import json
import os
import tempfile
import unittest

import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from migration_state import append_audit_event, write_migration_state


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
            append_audit_event(path, "upgrade-cutover", "lock_started")
            append_audit_event(path, "upgrade-cutover", "cutover_complete")

            with open(path, "r", encoding="utf-8") as handle:
                lines = [json.loads(line) for line in handle if line.strip()]

            self.assertEqual([line["event"] for line in lines], ["lock_started", "cutover_complete"])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
