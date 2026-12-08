import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from core.scaffold import initialize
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
                    "--dry-run", "Inspect the approved decision",
                ])
            self.assertEqual(code, 0)
            packet = json.loads(output.getvalue())
            self.assertIn("Keep this decision unchanged", packet["prompt"])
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


if __name__ == "__main__":
    unittest.main()
