"""Regression tests for the environment check's first-install path."""

import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import check_env


class CheckEnvTests(unittest.TestCase):
    def test_unconfigured_auth_reports_setup(self):
        result = subprocess.CompletedProcess([], 3, '{"ok":false,"error":{"subtype":"not_configured"}}', "")
        with patch.object(check_env.Runner, "run", return_value=result):
            report = check_env.check_auth("lark-cli", "user", check_env.Runner(1))
        self.assertEqual(report["fix"], "lark-cli config init --new")

    def test_unwritable_output_is_not_ready(self):
        with (
            patch("check_env.resolve_lark_cli", return_value="lark-cli"),
            patch("check_env.check_lark_cli", return_value={"status": "ok", "name": "lark-cli"}),
            patch("check_env.check_auth", return_value={"available": True, "status": "ok"}),
            patch("check_env.check_output_dir", return_value={"status": "fail", "fix": "choose directory"}),
        ):
            report, code = check_env.build_report(check_env.parse_args([]))
        self.assertEqual(code, 2)
        self.assertFalse(report["ready"])
        self.assertIn("choose directory", report["next_steps"])

    def test_missing_cli_text_report(self) -> None:
        output = io.StringIO()
        with patch("check_env.resolve_lark_cli", return_value=None), redirect_stdout(output):
            exit_code = check_env.main([])

        self.assertEqual(exit_code, 2)
        self.assertIn("[fail] lark-cli:", output.getvalue())
        self.assertIn("auth: not checked", output.getvalue())
        self.assertIn("npm install -g @larksuite/cli", output.getvalue())
        self.assertIn("Result: not ready yet.", output.getvalue())
        self.assertNotIn("--login", output.getvalue())

    def test_missing_cli_json_report(self) -> None:
        for identity in ("user", "bot"):
            with self.subTest(identity=identity):
                output = io.StringIO()
                with patch("check_env.resolve_lark_cli", return_value=None), redirect_stdout(output):
                    exit_code = check_env.main(["--json", "--identity", identity])

                report = json.loads(output.getvalue())
                self.assertEqual(exit_code, 2)
                self.assertEqual(report["exit_code"], 2)
                self.assertFalse(report["ready"])
                self.assertIsNone(report["lark_cli"])
                self.assertIsNone(report["auth_status"])
                auth = next(check for check in report["checks"] if check["name"] == "auth")
                self.assertEqual(auth["status"], check_env.FAIL)
                self.assertFalse(auth["available"])
                self.assertEqual(auth["identity"], identity)
                self.assertIn("not checked", auth["detail"])
                self.assertIn("npm install -g @larksuite/cli", auth["fix"])
                for field in ("account", "token_status", "expires_at", "note"):
                    self.assertIsNone(auth[field])
                self.assertEqual(report["next_steps"], [report["checks"][1]["fix"]])


if __name__ == "__main__":
    unittest.main()
