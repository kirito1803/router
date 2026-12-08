"""Opt-in live baseline/resume comparison using two fresh Codex CLI sessions.

Run with ROUTER_LIVE_ACCEPTANCE=1 python -m unittest tests.test_live_acceptance -v.
This makes two real Codex requests using the configured CLI account.
"""

import json
import os
import unittest
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from core.checkpoints import create_checkpoint
from core.compiler import compile_task
from core.context import load_project
from core.context_compiler import build_context_plan
from core.executor import CodexAdapter
from core.store import SQLiteStore
from tests.helpers import ProjectFixture


@unittest.skipUnless(os.environ.get("ROUTER_LIVE_ACCEPTANCE") == "1", "set ROUTER_LIVE_ACCEPTANCE=1 to use the Codex account")
class LiveResumeAcceptance(unittest.TestCase):
    def test_fresh_cli_session_resumes_checkpoint_and_compares_baseline(self):
        fixture = ProjectFixture()
        try:
            archive = "\n".join(
                f"Archive entry {number:03}: blue line, amber dot, and spare inventory note."
                for number in range(250)
            )
            (fixture.project_dir / "context.md").write_text("# Old archive\n\n" + archive, encoding="utf-8")
            project = load_project(fixture.projects, "demo")
            marker = "CHECKPOINT-" + uuid.uuid4().hex[:12].upper()
            task_id = "acceptance-" + uuid.uuid4().hex[:8]
            with TemporaryDirectory(prefix="router-live-runs-") as run_root, SQLiteStore(project.project_dir) as store:
                checkpoint = create_checkpoint(
                    store,
                    project.source_workspace,
                    task_id=task_id,
                    objective="Return the exact code saved before interruption.",
                    route="inspect",
                    mode="read-only",
                    completed=["Prepared the interrupted task state"],
                    pending=["Print the saved code exactly"],
                    decisions=["The code must be returned verbatim"],
                    assumptions=[],
                    modified_files=[],
                    validation_results=["Checkpoint saved and hash-checked"],
                    next_action=f"Print this exact code and nothing else: {marker}",
                )
                resume_task = f"Resume task {task_id}. Complete the saved pending step and output only its exact code."
                plan = build_context_plan(
                    resume_task, project, [], store, token_budget=12000, checkpoint=checkpoint
                )
                resumed_packet = compile_task(
                    resume_task, "inspect", "read-only", project, [], context_plan=plan
                )

                baseline_task = (
                    "Complete the interrupted task by returning its saved exact code. "
                    "The prior state is not included here; ask for the missing code instead of guessing."
                )
                baseline_packet = compile_task(baseline_task, "inspect", "read-only", project, [])
                adapter = CodexAdapter(
                    os.environ.get("CODEX_EXECUTABLE", "codex"), os.environ.get("ROUTER_LIVE_MODEL")
                )
                baseline = adapter.execute(baseline_packet, Path(run_root) / "baseline", store)
                resumed = adapter.execute(resumed_packet, Path(run_root) / "resumed", store)
                if baseline.returncode != 0 or baseline.error:
                    self.fail(f"Baseline Codex request failed: {baseline.error}")
                if resumed.returncode != 0 or resumed.error:
                    self.fail(f"Checkpoint resume Codex request failed: {resumed.error}")

                baseline_score = int(baseline.output.strip().strip("` ") == marker)
                resumed_score = int(resumed.output.strip().strip("` ") == marker)
                report = {
                    "baseline_prompt_estimated_tokens": baseline_packet.estimated_tokens,
                    "router_resume_prompt_estimated_tokens": resumed_packet.estimated_tokens,
                    "model_override": os.environ.get("ROUTER_LIVE_MODEL") or "Codex CLI configured default",
                    "context_estimates_are_approximate": True,
                    "baseline_completion_score": baseline_score,
                    "router_resume_completion_score": resumed_score,
                    "rubric": "1 only when the full trimmed output exactly equals the random checkpoint code; otherwise 0",
                    "baseline_run_id": baseline.run_id,
                    "resumed_run_id": resumed.run_id,
                    "measured_codex_input_tokens": {
                        "baseline": baseline.metrics["input_tokens"],
                        "resumed": resumed.metrics["input_tokens"],
                    },
                }
                print(json.dumps(report, indent=2))
                self.assertLess(resumed_packet.estimated_tokens, baseline_packet.estimated_tokens)
                self.assertEqual(resumed_score, 1, "fresh session did not complete from its saved checkpoint")
                self.assertEqual(baseline_score, 0, "baseline unexpectedly guessed the random checkpoint code")
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
