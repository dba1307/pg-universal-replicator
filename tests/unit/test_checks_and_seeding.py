import unittest

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from checks import has_valid_replica_identity, parse_os_arch
from seeding.pgbackrest_seed import parse_stanza_info, restore_command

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


if __name__ == "__main__":
    unittest.main()
