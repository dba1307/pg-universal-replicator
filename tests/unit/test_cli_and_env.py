import unittest

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src"))


try:
    import psycopg  # noqa: F401
    HAVE_PSYCOPG = True
except ImportError:  # pragma: no cover
    HAVE_PSYCOPG = False


@unittest.skipUnless(HAVE_PSYCOPG, "psycopg not installed")
class CliTests(unittest.TestCase):
    def setUp(self):
        import os
        self._saved = {k: os.environ.pop(k, None) for k in ("SOURCE_DB_URI", "TARGET_DB_URI")}

    def tearDown(self):
        import os
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v

    def test_destructive_modes_need_flags_before_any_connection(self):
        import os
        import main
        os.environ["SOURCE_DB_URI"] = "postgresql://u:p@localhost:1/x"
        os.environ["TARGET_DB_URI"] = "postgresql://u:p@localhost:1/y"
        # Fails fast on argument validation, before any connection attempt.
        self.assertEqual(main.main(["--mode", "rollback"]), 1)
        self.assertEqual(main.main(["--mode", "setup-replication", "--seeding", "pgbackrest-pitr"]), 1)

    def test_missing_env(self):
        import main
        self.assertEqual(main.main(["--mode", "precheck"]), 1)

    def test_pg_env_hides_credentials_from_argv(self):
        from schema_sync import pg_env
        env = pg_env("postgresql://app:s3cret@db.example.com:6432/prod?sslmode=require")
        self.assertEqual(env["PGHOST"], "db.example.com")
        self.assertEqual(env["PGPORT"], "6432")
        self.assertEqual(env["PGUSER"], "app")
        self.assertEqual(env["PGPASSWORD"], "s3cret")
        self.assertEqual(env["PGDATABASE"], "prod")
        self.assertEqual(env["PGSSLMODE"], "require")


@unittest.skipUnless(HAVE_PSYCOPG, "psycopg not installed")
class CutoverOrderingTests(unittest.TestCase):
    """Verifies the safety ordering of cutover() with every database call mocked out."""

    def _args(self, **over):
        import main
        argv = ["--mode", "upgrade-cutover", "--confirm", "--lock-source"]
        args = main.build_parser().parse_args(argv)
        for k, v in over.items():
            setattr(args, k, v)
        return args

    def _patched(self, **overrides):
        from unittest import mock
        import main
        report = {
            "standard_tables": [("public", "t", 1, False)], "large_tables": [],
            "src_meta": {"version": 130000}, "tgt_meta": {"version": 170000}, "cross_os_warning": False,
        }
        names = ["lock_source_writes", "verify_source_is_locked", "capture_source_change_counter", "verify_no_source_changes", "verify_schema_drift", "unlock_source_writes", "run_postchecks", "run_prechecks",
                 "verify_data_parity", "sync_sequences", "teardown_upgrade_replication", "reindex_database"]
        patches = {n: mock.patch.object(main, n) for n in names}
        mocks = {n: p.start() for n, p in patches.items()}
        self.addCleanup(lambda: [p.stop() for p in patches.values()])
        mocks["run_prechecks"].return_value = report
        for name, exc in overrides.items():
            mocks[name].side_effect = exc
        return mocks

    def test_happy_path_order(self):
        import main
        from unittest import mock
        m = self._patched()
        order = []
        m["capture_source_change_counter"].return_value = 100
        for name in ("lock_source_writes", "verify_source_is_locked", "capture_source_change_counter", "run_postchecks", "verify_schema_drift", "verify_no_source_changes", "verify_data_parity", "sync_sequences",
                     "teardown_upgrade_replication"):
            m[name].side_effect = (lambda n: lambda *a, **k: order.append(n))(name)
        main.cutover(self._args(), mock.Mock(), mock.Mock(), 1)
        self.assertEqual(order, ["lock_source_writes", "verify_source_is_locked", "capture_source_change_counter", "run_postchecks", "verify_schema_drift", "verify_no_source_changes", "verify_data_parity", "verify_no_source_changes",
                                 "sync_sequences", "teardown_upgrade_replication"])
        m["unlock_source_writes"].assert_not_called()
        self.assertEqual(m["run_postchecks"].call_args.kwargs["max_allowed_lag_bytes"], 0)
        self.assertTrue(m["sync_sequences"].call_args.kwargs["strict"])

    def test_failure_before_teardown_unlocks_source(self):
        import main
        from unittest import mock
        m = self._patched(verify_data_parity=RuntimeError("mismatch"))
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(), mock.Mock(), mock.Mock(), 1)
        m["unlock_source_writes"].assert_called_once()
        m["teardown_upgrade_replication"].assert_not_called()

    def test_lock_failure_attempts_to_unlock_source(self):
        import main
        from unittest import mock
        m = self._patched(lock_source_writes=RuntimeError("lock partially failed"))
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(), mock.Mock(), mock.Mock(), 1)
        m["unlock_source_writes"].assert_called_once()

    def test_lock_verification_failure_attempts_to_unlock_source(self):
        import main
        from unittest import mock
        m = self._patched(verify_source_is_locked=RuntimeError("active application session remains"))
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(), mock.Mock(), mock.Mock(), 1)
        m["unlock_source_writes"].assert_called_once()

    def test_failure_after_teardown_keeps_source_locked(self):
        import main
        from unittest import mock
        m = self._patched(teardown_upgrade_replication=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(), mock.Mock(), mock.Mock(), 1)
        m["unlock_source_writes"].assert_not_called()

    def test_refuses_without_confirm_or_lock(self):
        import main
        from unittest import mock
        self._patched()
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(confirm=False), mock.Mock(), mock.Mock(), 1)
        with self.assertRaises(RuntimeError):
            main.cutover(self._args(lock_source=False), mock.Mock(), mock.Mock(), 1)

    def test_cutover_always_uses_exact_parity(self):
        import main
        from unittest import mock
        m = self._patched()
        main.cutover(self._args(large_sample_rows=100), mock.Mock(), mock.Mock(), 1)
        self.assertIsNone(m["verify_data_parity"].call_args.kwargs["large_table_sample_rows"])


class PartialSetupTests(unittest.TestCase):
    def test_subscription_failure_runs_automatic_rollback(self):
        import main
        from unittest import mock

        args = main.build_parser().parse_args([
            "--mode", "setup-replication",
        ])
        report = {
            "standard_tables": [("public", "users", 1, False)],
            "large_tables": [],
            "src_meta": {"version": 170000},
        }

        with mock.patch.object(main, "run_prechecks", return_value=report), \
             mock.patch.object(main, "assert_clean_state"), \
             mock.patch.object(main, "create_publications_and_slots", return_value={"sub_standard": None}), \
             mock.patch.object(main, "create_subscriptions", side_effect=RuntimeError("subscription failed")), \
             mock.patch.object(main, "sync_sequences"), \
             mock.patch.object(main, "emergency_rollback") as rollback:
            with self.assertRaisesRegex(RuntimeError, "subscription failed"):
                main.logical_setup(
                    args,
                    mock.Mock(),
                    mock.Mock(),
                    "postgresql://source",
                    "postgresql://target",
                    "postgresql://subscription-source",
                    500 * 1024**3,
                )

        rollback.assert_called_once()


class SourceWriteFenceTests(unittest.TestCase):
    def test_unchanged_counter_passes(self):
        from unittest import mock
        import replicator

        with mock.patch.object(replicator, "capture_source_change_counter", return_value=100):
            replicator.verify_no_source_changes(mock.Mock(), 100)

    def test_changed_counter_is_rejected(self):
        from unittest import mock
        import replicator

        with mock.patch.object(replicator, "capture_source_change_counter", return_value=101):
            with self.assertRaisesRegex(RuntimeError, "writes continued"):
                replicator.verify_no_source_changes(mock.Mock(), 100)


class SeedingPlanTests(unittest.TestCase):
    def test_separates_small_and_large_tables(self):
        import main
        report = {
            "standard_tables": [("public", "users", 10, False)],
            "large_tables": [
                ("public", "orders", 100 * 1024**3, False),
                ("public", "events", 200 * 1024**3, True),
            ],
        }
        plan = main.build_seeding_plan(report, concurrency=2)
        self.assertEqual(len(plan["small_tables"]), 1)
        self.assertEqual(len(plan["large_table_channels"]), 2)
        self.assertTrue(all(channel["logical_catchup"] for channel in plan["large_table_channels"]))


class DryRunTests(unittest.TestCase):
    def test_dry_run_requires_no_database_environment(self):
        import main
        self.assertEqual(main.main(["--mode", "postcheck", "--dry-run"]), 0)

    def test_dry_run_cutover_requires_confirmation_and_lock_policy(self):
        import main
        self.assertEqual(main.main(["--mode", "upgrade-cutover", "--dry-run"]), 1)
        self.assertEqual(
            main.main(["--mode", "upgrade-cutover", "--dry-run", "--confirm", "--lock-source"]),
            0,
        )

    def test_dry_run_setup_requires_target_database(self):
        import main
        import os
        saved = os.environ.pop("TARGET_DB_URI", None)
        os.environ["SOURCE_DB_URI"] = "postgresql://source"
        try:
            self.assertEqual(
                main.main(["--mode", "setup-replication", "--dry-run"]),
                1,
            )
        finally:
            os.environ.pop("SOURCE_DB_URI", None)
            if saved is not None:
                os.environ["TARGET_DB_URI"] = saved


if __name__ == "__main__":
    unittest.main()
