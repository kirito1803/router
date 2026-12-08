import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from core.compiler import compile_task
from core.context import ProjectContext
from core.executor import CodexAdapter
from core.store import SQLiteStore


class MockExecutorTests(unittest.TestCase):
    def test_codex_execution_records_packet_events_output_and_usage(self):
        with TemporaryDirectory(prefix="router-exec-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect the demo", "inspect", "read-only", project, [])
            observed_command = {}

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[-1] == "--help":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                        stderr="",
                    )
                observed_command["command"] = command
                output_file = Path(command[command.index("--output-last-message") + 1])
                output_file.write_text("Mock completed.", encoding="utf-8")
                event = {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 84, "cached_input_tokens": 21, "output_tokens": 13},
                }
                return SimpleNamespace(returncode=0, stdout=json.dumps(event) + "\n", stderr="")

            with SQLiteStore(project_dir) as store:
                with patch("core.executor.subprocess.run", side_effect=fake_run):
                    result = CodexAdapter("codex-mock", "test-model").execute(packet, root / "runs", store)
                self.assertTrue(store.list_usage())

            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.output, "Mock completed.")
            self.assertIn("--sandbox", observed_command["command"])
            self.assertIn("read-only", observed_command["command"])
            self.assertIn("--ephemeral", observed_command["command"])
            self.assertIn("--skip-git-repo-check", observed_command["command"])
            self.assertIn("--model", observed_command["command"])
            self.assertIn("test-model", observed_command["command"])
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", observed_command["command"])
            self.assertTrue((result.run_dir / "task.json").is_file())
            self.assertTrue((result.run_dir / "packet.json").is_file())
            self.assertTrue((result.run_dir / "context_references.json").is_file())
            self.assertTrue((result.run_dir / "events.jsonl").is_file())
            self.assertEqual(result.metrics["input_tokens"]["value"], 84)
            self.assertEqual(result.metrics["cached_input_tokens"]["value"], 21)
            self.assertEqual(result.metrics["output_tokens"]["value"], 13)
            self.assertEqual(result.metrics["estimated_input_tokens"]["status"], "estimated")

    def test_failed_codex_attempt_saves_error_and_stops_without_retry(self):
        with TemporaryDirectory(prefix="router-exec-fail-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect the demo", "inspect", "read-only", project, [])

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[-1] == "--help":
                    return SimpleNamespace(
                        returncode=0,
                        stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                        stderr="",
                    )
                return SimpleNamespace(returncode=1, stdout="", stderr="usage limit reached")

            with SQLiteStore(project_dir) as store:
                with patch("core.executor.subprocess.run", side_effect=fake_run) as mocked:
                    result = CodexAdapter("codex-mock").execute(packet, root / "runs", store)
                self.assertEqual(mocked.call_count, 3)
            self.assertEqual(result.returncode, 1)
            self.assertIn("usage limit reached", result.error or "")
            self.assertTrue((result.run_dir / "error.txt").is_file())
            self.assertIn("usage limit reached", (result.run_dir / "stderr.txt").read_text(encoding="utf-8"))
            self.assertEqual(result.metrics["adapter_retries"]["value"], 0)


if __name__ == "__main__":
    unittest.main()
