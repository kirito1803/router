import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.executor import ExecutionResult
from core.scaffold import initialize
from core.store import SQLiteStore
from main import main


class RouterCliTests(unittest.TestCase):
    def test_init_preserves_existing_context_and_dry_run_resume_restores_checkpoint(self):
        with tempfile.TemporaryDirectory(prefix="router-cli-test-") as temporary:
            root = Path(temporary)
            config_path = root / "config.yaml"
            config_path.write_text(
                "codex_executable: codex\nprojects_dir: projects\nskills_dir: .agents/skills\nruns_dir: runs\n"
                "default_project: demo\ncontext_token_budget: 10000\n",
                encoding="utf-8",
            )
            created = initialize(root, config_path, "demo")
            self.assertTrue(created)
            project_dir = root / "projects" / "demo"
            context_file = project_dir / "context.md"
            context_file.write_text("# Approved\n\nKeep this decision unchanged.\n", encoding="utf-8")
            initialize(root, config_path, "demo")
            self.assertIn("Keep this decision unchanged", context_file.read_text(encoding="utf-8"))
            (root / "source.txt").write_text("Tracked for checkpoint hash.\n", encoding="utf-8")

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main([
                    "--config", str(config_path), "run", "--project", "demo", "--route", "review",
                    "--dry-run", "--task-id", "planned-task", "Inspect the approved decision",
                ])
            self.assertEqual(code, 0)
            packet = json.loads(output.getvalue())
            self.assertIn("Keep this decision unchanged", packet["prompt"])
            self.assertEqual(packet["task_id"], "planned-task")
            self.assertEqual(packet["objective"], "Inspect the approved decision")
            self.assertEqual(list((root / "runs").glob("*/")), [])

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main([
                    "--config", str(config_path), "checkpoint", "create", "--project", "demo",
                    "--task-id", "cli-task", "--objective", "Review the decision", "--route", "review",
                    "--pending", "Compare with acceptance criteria", "--next-action", "Compare before release",
                    "--modified-file", "source.txt",
                ])
            self.assertEqual(code, 0)
            checkpoint = json.loads(output.getvalue())

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main([
                    "--config", str(config_path), "resume", checkpoint["id"], "--project", "demo", "--dry-run",
                ])
            self.assertEqual(code, 0)
            restored_packet = json.loads(output.getvalue())
            self.assertIn("Compare with acceptance criteria", restored_packet["prompt"])
            self.assertIn("Compare before release", restored_packet["prompt"])
            self.assertEqual(restored_packet["route"], "review")
            self.assertEqual(restored_packet["task_id"], "cli-task")
            self.assertEqual(restored_packet["objective"], "Review the decision")

    def test_run_persists_stable_task_checkpoint_and_artifact_paths(self):
        with tempfile.TemporaryDirectory(prefix="router-cli-run-test-") as temporary:
            root = Path(temporary)
            workspace = root / "source"
            workspace.mkdir()
            config_path = root / "config.yaml"
            config_path.write_text(
                "codex_executable: codex\nprojects_dir: projects\nskills_dir: .agents/skills\nruns_dir: runs\n"
                "default_project: demo\ncontext_token_budget: 5000\n",
                encoding="utf-8",
            )
            initialize(root, config_path, "demo", str(workspace))

            def fake_execute(packet, runs_dir, store, *, checkpoint_callback=None, **kwargs):
                run_dir = runs_dir / "mock-interrupted-run"
                run_dir.mkdir(parents=True)
                for filename, content in {
                    "packet.json": "{}", "events.jsonl": "", "stdout.jsonl": "{}\n",
                    "stderr.txt": "", "partial_output.txt": "partial", "output.txt": "partial",
                    "task.json": "{}", "context_references.json": "[]", "usage.json": "{}",
                }.items():
                    (run_dir / filename).write_text(content, encoding="utf-8")
                if checkpoint_callback:
                    checkpoint_callback("mock-interrupted-run", run_dir, "running", None)
                return ExecutionResult(
                    "mock-interrupted-run", run_dir, 130, "partial", "interrupted by test", {}, "interrupted"
                )

            output = io.StringIO()
            with patch("main.CodexAdapter.execute", side_effect=fake_execute):
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                    code = main([
                        "--config", str(config_path), "run", "--project", "demo", "--route", "review",
                        "--task-id", "durable-task", "Review the source evidence",
                    ])
            self.assertEqual(code, 1)
            self.assertIn("Task ID: durable-task", output.getvalue())
            self.assertIn("Checkpoint:", output.getvalue())
            with SQLiteStore(root / "projects" / "demo") as store:
                checkpoints = store.list_checkpoints("durable-task")
                latest = checkpoints[0]
                task = store.list_tasks()[0]
            self.assertEqual(latest["objective"], "Review the source evidence")
            self.assertEqual(latest["status"], "interrupted")
            expected_artifact = str(root / "runs" / "mock-interrupted-run" / "output.txt").casefold()
            self.assertIn(expected_artifact, {path.casefold() for path in latest["run_artifacts"]})
            self.assertEqual(task["task_id"], "durable-task")
            self.assertEqual(task["latest_run"], "mock-interrupted-run")


if __name__ == "__main__":
    unittest.main()
