import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))

import verify_parity


class TableStatsTests(unittest.TestCase):
    def test_checksum_query_uses_version_independent_aggregate(self):
        queries = []

        for _ in range(2):
            cursor = mock.MagicMock()
            cursor.fetchone.return_value = (2, 123)
            cursor.__enter__.return_value = cursor
            connection = mock.MagicMock()
            connection.cursor.return_value = cursor

            self.assertEqual(
                verify_parity.compute_table_stats(connection, "public", "users"),
                (2, 123),
            )
            queries.append(repr(cursor.execute.call_args.args[0]))

        self.assertEqual(queries[0], queries[1])
        self.assertIn("md5", queries[0])
        self.assertNotIn("bit_xor", queries[0])


if __name__ == "__main__":
    unittest.main()
