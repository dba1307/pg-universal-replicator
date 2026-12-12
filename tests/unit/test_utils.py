import re
import unittest

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

from utils import (
    large_pub_name,
    large_sub_name,
    max_lsn,
    object_name,
    parse_lsn,
    pub_for_sub,
    redact,
    sequence_target,
    sub_for_pub,
)

SLOT_RE = re.compile(r"^[a-z0-9_]+$")


class NamingTests(unittest.TestCase):
    def test_names_are_slot_safe_and_short(self):
        for schema, table in [("public", "users"), ("Sales", "Order Items"), ("x" * 80, "y" * 80), ("a-b", "c.d")]:
            name = large_sub_name(schema, table)
            self.assertLessEqual(len(name), 63)
            self.assertRegex(name, SLOT_RE)

    def test_deterministic_and_collision_free(self):
        self.assertEqual(large_sub_name("public", "t"), large_sub_name("public", "t"))
        self.assertNotEqual(large_sub_name("a_b", "c"), large_sub_name("a", "b_c"))
        self.assertNotEqual(large_sub_name("x" * 80, "one"), large_sub_name("x" * 80, "two"))

    def test_pub_sub_mapping(self):
        sub = large_sub_name("public", "events")
        self.assertEqual(pub_for_sub(sub), large_pub_name("public", "events"))
        self.assertEqual(sub_for_pub(pub_for_sub(sub)), sub)
        self.assertEqual(pub_for_sub("sub_standard"), "pub_standard")
        with self.assertRaises(ValueError):
            pub_for_sub("other")

    def test_prefix_budget(self):
        self.assertTrue(object_name("sub_large", "s", "t").startswith("sub_large_"))


class LsnTests(unittest.TestCase):
    def test_numeric_not_lexicographic(self):
        self.assertLess(parse_lsn("0/9"), parse_lsn("0/1A"))
        self.assertEqual(max_lsn(["0/9", "0/1A", "0/F"]), "0/1A")
        self.assertEqual(max_lsn(["1/0", "0/FFFFFFFF"]), "1/0")

    def test_invalid(self):
        for bad in ["", "abc", "0/", "g/1", None]:
            with self.assertRaises(ValueError):
                parse_lsn(bad)


class SequenceTests(unittest.TestCase):
    def test_clamped(self):
        self.assertEqual(sequence_target(100, 10000, 1, 1, 2**63 - 1), 10100)
        self.assertEqual(sequence_target(32760, 10000, 1, 1, 32767), 32767)
        self.assertEqual(sequence_target(-5, 10, -1, -100, -1), -15)
        self.assertEqual(sequence_target(-95, 10, -1, -100, -1), -100)


class RedactTests(unittest.TestCase):
    def test_uri_and_keyword(self):
        self.assertNotIn("s3cret", redact("failed: postgresql://app:s3cret@db.example.com:5432/x"))
        self.assertNotIn("s3cret", redact("host=db password=s3cret dbname=x"))
        self.assertNotIn("s3cret", redact("password='s3cret'"))
        self.assertIn("db.example.com", redact("postgresql://app:s3cret@db.example.com/x"))


if __name__ == "__main__":
    unittest.main()
