import unittest
from unittest import mock

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from checks import (
    collect_object_inventory,
    compare_object_inventories,
    has_valid_replica_identity,
    parse_os_arch,
    verify_schema_drift,
)
from seeding.pgbackrest_seed import parse_stanza_info, restore_command, validate_restore_target

DEBIAN = "PostgreSQL 13.14 (Debian 13.14-1.pgdg120+2) on x86_64-pc-linux-gnu, compiled by gcc, 64-bit"
ALPINE = "PostgreSQL 16.2 on aarch64-unknown-linux-musl, compiled by gcc, 64-bit"
RDS = "PostgreSQL 15.4 on aarch64-unknown-linux-gnu, compiled by gcc (GCC) 7.3.1, 64-bit"


class ReplicaIdentityTests(unittest.TestCase):
    def test_primary_key_is_valid(self):
        self.assertTrue(has_valid_replica_identity(True, "d"))

    def test_full_replica_identity_is_valid(self):
        self.assertTrue(has_valid_replica_identity(False, "f"))

    def test_index_replica_identity_is_valid(self):
        self.assertTrue(has_valid_replica_identity(False, "i"))

    def test_nothing_replica_identity_is_not_valid(self):
        self.assertFalse(has_valid_replica_identity(False, "n"))


class ObjectInventoryTests(unittest.TestCase):
    def test_collects_special_object_categories(self):
        cursor = mock.MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchall.side_effect = [
            [("12",), ("13",)],
            [("public", "scratch", "r", "u"), ("public", "orders_mv", "m", "p"), ("public", "remote", "f", "p")],
            [("app_reader",), ("app_writer",)],
            [("public", "users", "app_reader", "SELECT", True)],
            [("public", "users", "users_pkey")],
            [("public", "users", "users_pkey", "p")],
            [("public", "users", "users_updated")],
            [("public", "normalize_user",)],
            [("public", "active_users",)],
            [("public", "users_id_seq",)],
            [("pgcrypto",)],
        ]
        connection = mock.MagicMock()
        connection.cursor.return_value = cursor

        inventory = collect_object_inventory(connection)

        self.assertEqual(inventory["large_objects"], ["12", "13"])
        self.assertEqual(inventory["unlogged_tables"], ["public.scratch"])
        self.assertEqual(inventory["materialized_views"], ["public.orders_mv"])
        self.assertEqual(inventory["foreign_tables"], ["public.remote"])
        self.assertEqual(inventory["roles"], ["app_reader", "app_writer"])
        self.assertEqual(inventory["grants"][0]["role"], "app_reader")
        self.assertEqual(inventory["indexes"], ["public.users.users_pkey"])
        self.assertEqual(inventory["constraints"][0]["name"], "users_pkey")
        self.assertEqual(inventory["triggers"], ["public.users.users_updated"])
        self.assertEqual(inventory["functions"], ["public.normalize_user"])
        self.assertEqual(inventory["views"], ["public.active_users"])
        self.assertEqual(inventory["sequences"], ["public.users_id_seq"])
        self.assertEqual(inventory["extensions"], ["pgcrypto"])


class MigrationManifestTests(unittest.TestCase):
    def test_finds_missing_extension_role_grant_and_special_objects(self):
        source = {
            "large_objects": ["12"],
            "unlogged_tables": [],
            "materialized_views": [],
            "foreign_tables": [],
            "roles": ["app_writer"],
            "grants": [{"schema": "public", "table": "users", "role": "app_writer", "privilege": "SELECT", "grantable": False}],
            "indexes": [],
            "constraints": [],
            "triggers": [],
            "functions": [],
            "views": [],
            "sequences": [],
            "extensions": ["pgcrypto"],
        }
        target = {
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

        with mock.patch("checks.collect_object_inventory", side_effect=[source, target]):
            manifest = compare_object_inventories(mock.Mock(), mock.Mock())

        categories = {finding["category"] for finding in manifest["findings"]}
        self.assertIn("extensions", categories)
        self.assertIn("roles", categories)
        self.assertIn("grants", categories)
        self.assertIn("operator_managed_objects", categories)
        self.assertTrue(manifest["has_blocking_findings"])


class SchemaDriftTests(unittest.TestCase):
    def _connection(self, rows):
        cursor = mock.MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchall.return_value = rows
        connection = mock.MagicMock()
        connection.cursor.return_value = cursor
        return connection

    def test_matching_schema_signatures_pass(self):
        rows = [("public", "users", "r", 1, "id", "integer", True, "", "", False)]
        verify_schema_drift(self._connection(rows), self._connection(rows))

    def test_schema_drift_is_rejected(self):
        source = [("public", "users", "r", 1, "id", "integer", True, "", "", False)]
        target = [("public", "users", "r", 1, "id", "bigint", True, "", "", False)]
        with self.assertRaisesRegex(RuntimeError, "schema drift"):
            verify_schema_drift(self._connection(source), self._connection(target))


class TeardownRecoveryTests(unittest.TestCase):
    def test_reconciliation_rejects_remaining_objects(self):
        from replicator import reconcile_upgrade_replication
        source = mock.MagicMock()
        target = mock.MagicMock()
        target.cursor.return_value.__enter__.return_value = target.cursor.return_value

        with mock.patch("replicator.find_orchestrator_objects") as find, \
             mock.patch("replicator._drop_publications_and_slots"):
            find.side_effect = [
                {"subscriptions": [], "publications": ["pub_standard"], "slots": [("sub_standard", False)]},
                {"subscriptions": [], "publications": ["pub_standard"], "slots": [("sub_standard", False)]},
            ]
            with self.assertRaisesRegex(RuntimeError, "Teardown reconciliation incomplete"):
                reconcile_upgrade_replication(source, target)


class OsArchTests(unittest.TestCase):
    def test_banners(self):
        self.assertEqual(parse_os_arch(DEBIAN), ("linux-gnu", "x86_64"))
        self.assertEqual(parse_os_arch(ALPINE), ("linux-musl", "aarch64"))
        self.assertEqual(parse_os_arch(RDS), ("linux-gnu", "aarch64"))
        self.assertEqual(parse_os_arch("garbage"), ("unknown", "unknown"))


INFO = [
    {
        "name": "main",
        "status": {"code": 0, "message": "ok"},
        "db": [{"id": 1, "version": "12"}, {"id": 2, "version": "13"}],
        "backup": [
            {"label": "old", "database": {"id": 1}, "info": {"size": 10}},
            {"label": "20260101-000000F", "database": {"id": 2}, "info": {"size": 12345}},
        ],
    }
]


class PgBackRestTests(unittest.TestCase):
    def test_parse_uses_db_list(self):
        self.assertEqual(parse_stanza_info(INFO, "main"), ("13", 12345, "20260101-000000F"))

    def test_errors(self):
        with self.assertRaises(RuntimeError):
            parse_stanza_info([], "main")
        with self.assertRaises(RuntimeError):
            parse_stanza_info(INFO, "other")
        bad = [{**INFO[0], "status": {"code": 2, "message": "missing stanza path"}}]
        with self.assertRaises(RuntimeError):
            parse_stanza_info(bad, "main")
        empty = [{**INFO[0], "backup": []}]
        with self.assertRaises(RuntimeError):
            parse_stanza_info(empty, "main")

    def test_restore_command(self):
        cmd = restore_command("main", "0/1A", "/pgdata")
        self.assertIn("--type=lsn", cmd)
        self.assertIn("--target=0/1A", cmd)
        self.assertEqual(cmd[-1], "restore")


class RestoreTargetTests(unittest.TestCase):
    def test_relative_pgdata_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "absolute"):
            validate_restore_target("0/1A", "pgdata")

    def test_invalid_lsn_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_restore_target("not-an-lsn", "/pgdata")

    def test_running_postgres_is_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as pgdata:
            with open(os.path.join(pgdata, "postmaster.pid"), "w", encoding="utf-8") as handle:
                handle.write("123\n")
            with self.assertRaisesRegex(RuntimeError, "running"):
                validate_restore_target("0/1A", pgdata)

    def test_nonempty_pgdata_is_rejected(self):
        import tempfile
        with tempfile.TemporaryDirectory() as pgdata:
            with open(os.path.join(pgdata, "PG_VERSION"), "w", encoding="utf-8") as handle:
                handle.write("17\n")
            with self.assertRaisesRegex(RuntimeError, "not empty"):
                validate_restore_target("0/1A", pgdata)


if __name__ == "__main__":
    unittest.main()
