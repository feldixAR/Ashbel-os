"""Verification wrapper must fail closed and never inherit live credentials."""
import importlib.util
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "verify_runner", Path(__file__).resolve().parents[1] / "scripts" / "verify.py"
)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class VerifyRunnerTests(unittest.TestCase):
    def test_isolated_environment(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "DATABASE_URL": "postgresql://forbidden", "ANTHROPIC_API_KEY": "dummy-secret",
            "TELEGRAM_BOT_TOKEN": "dummy-secret", "ASHBEL_AI_SPECIALISTS_ENABLED": "true",
        }):
            env = verify.isolated_env(Path(tmp))
        self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
        self.assertEqual(env["ASHBEL_AI_SPECIALISTS_ENABLED"], "false")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)

    def test_dotenv_blocks_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").touch()
            with patch.object(verify, "run_stage") as run:
                self.assertEqual(verify.main(["quick", "tests/test_example.py"], root), 1)
                run.assert_not_called()

    def test_quick_requires_target_and_runs_only_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(SystemExit):
                verify.main(["quick"], root)
            with patch.object(verify, "check_syntax") as syntax, patch.object(
                verify, "run_stage", return_value=0
            ) as run:
                self.assertEqual(verify.main(["quick", "tests/test_example.py::test_x"], root), 0)
                syntax.assert_not_called()
                self.assertEqual(run.call_args.args[1][-1], "tests/test_example.py::test_x")

    def test_full_fails_closed_when_dependencies_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(verify, "check_syntax"), patch.object(
                verify, "run_stage", return_value=2
            ) as run:
                self.assertEqual(verify.main(["full"], Path(tmp)), 2)
                run.assert_called_once()

    def test_full_runs_all_tests_once_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(verify, "check_syntax"), patch.object(
                verify, "run_stage", side_effect=[0, 3]
            ) as run:
                self.assertEqual(verify.main(["full", "--junitxml=result.xml"], Path(tmp)), 3)
                self.assertEqual(run.call_count, 2)
                cmd = run.call_args.args[1]
                self.assertEqual(cmd[-1], "tests/")
                self.assertIn("--junitxml=result.xml", cmd)


if __name__ == "__main__":
    unittest.main()
