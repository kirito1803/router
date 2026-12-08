"""Opt-in, same-revision live comparison of baseline, Router, and native resume.

Run with ROUTER_LIVE_ACCEPTANCE=1 python -m unittest tests.test_live_acceptance -v.
This makes two or three real Codex requests using the configured CLI account.
"""

import hashlib
import json
import os
import re
import random
import subprocess
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from core.checkpoints import create_checkpoint, restore_checkpoint
from core.compiler import compile_task
from core.context import load_project
from core.context_compiler import build_context_plan
from core.executor import CodexAdapter
from core.indexer import RepositoryIndexer
from core.store import SQLiteStore
from core.workspace import git_revision
from tests.helpers import ProjectFixture


@unittest.skipUnless(os.environ.get("ROUTER_LIVE_ACCEPTANCE") == "1", "set ROUTER_LIVE_ACCEPTANCE=1 to use the Codex account")
class LiveResumeAcceptance(unittest.TestCase):
    def test_same_revision_workflow_comparison_and_portable_checkpoint_resume(self):
        fixture = ProjectFixture()
        try:
            noise = "\n".join(
                f"Archive entry {number:04}: legacy dimension note and unrelated inventory record."
                for number in range(350)
            )
            (fixture.project_dir / "context.md").write_text("# Background archive\n\n" + noise, encoding="utf-8")
            requirements = fixture.source / "requirements.md"
            requirements.write_text(
                """# Lift attachment requirements

- Service payload: 25.0 kg
- Design factor: 2.0
- Gravitational acceleration: 9.81 m/s^2
- Two bolts share the axial load
- Rated capacity per bolt: 600 N

Compute factored load, combined rated capacity, utilization, and pass/fail.
""",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-q"], cwd=fixture.source, check=True)
            subprocess.run(["git", "config", "user.name", "Router Acceptance"], cwd=fixture.source, check=True)
            subprocess.run(["git", "config", "user.email", "router@example.invalid"], cwd=fixture.source, check=True)
            subprocess.run(["git", "add", "requirements.md"], cwd=fixture.source, check=True)
            subprocess.run(["git", "commit", "-qm", "acceptance fixture"], cwd=fixture.source, check=True)

            project_started = time.perf_counter()
            project = load_project(fixture.projects, "demo")
            project_load_seconds = time.perf_counter() - project_started
            objective = (
                "Using requirements.md, calculate factored load, combined bolt capacity, utilization, and pass/fail. "
                "Return JSON with numeric fields factored_load_n, capacity_n, utilization_percent, and result."
            )
            task_id = "acceptance-" + uuid.uuid4().hex[:8]
            rubric = "PASS only when output reports 490.5 N, 1200 N, approximately 40.9 percent utilization, and PASS."
            adapter = CodexAdapter(
                os.environ.get("CODEX_EXECUTABLE", "codex"), os.environ.get("ROUTER_LIVE_MODEL")
            )
            capabilities = adapter.inspect()
            model = os.environ.get("ROUTER_LIVE_MODEL") or "Codex CLI configured default"
            with TemporaryDirectory(prefix="router-live-runs-") as run_root, SQLiteStore(project.project_dir) as store:
                checkpoint_started = time.perf_counter()
                checkpoint = create_checkpoint(
                    store,
                    project.source_workspace,
                    project="demo",
                    task_id=task_id,
                    objective=objective,
                    route="calculate",
                    mode="read-only",
                    completed=[],
                    pending=["Use requirements.md to calculate the requested load comparison."],
                    decisions=["Use the stated service load, factor, gravity and two-bolt rating."],
                    assumptions=["The two bolt capacities may be summed for the stated shared axial load."],
                    modified_files=[],
                    validation_results=["Fixture files committed; checkpoint metadata saved."],
                    next_action="Calculate and compare the factored load with combined rated capacity.",
                    run_artifacts=[],
                )
                checkpoint = restore_checkpoint(store, checkpoint["id"])
                checkpoint_overhead_seconds = time.perf_counter() - checkpoint_started

                index_started = time.perf_counter()
                indexed = RepositoryIndexer().refresh(project.source_workspace, store)
                plan = build_context_plan(
                    objective,
                    project,
                    [],
                    store,
                    token_budget=6000,
                    checkpoint=checkpoint,
                    workspace_identity=indexed.workspace_identity,
                    workspace_revision=indexed.git_revision,
                    router_file_reads=project.files_read + indexed.file_reads + indexed.hashes_calculated,
                )
                plan = replace(
                    plan,
                    preparation_seconds=project_load_seconds + time.perf_counter() - index_started,
                )
                router_packet = compile_task(
                    objective, "calculate", "read-only", project, [], context_plan=plan,
                    task_id=task_id, objective=objective,
                    workspace_identity=indexed.workspace_identity,
                    workspace_revision=indexed.git_revision,
                )
                baseline_packet = compile_task(objective, "calculate", "read-only", project, [])
                repository_revision = git_revision(project.source_workspace)
                requirement_hash_before = hashlib.sha256(requirements.read_bytes()).hexdigest()

                packets = {"baseline": baseline_packet, "router_checkpoint": router_packet}
                execution_order = list(packets)
                random.Random(task_id).shuffle(execution_order)
                results = {}
                for variant in execution_order:
                    results[variant] = adapter.execute(
                        packets[variant], Path(run_root) / variant, store, session_strategy="portable"
                    )
                baseline = results["baseline"]
                router = results["router_checkpoint"]
                native_stage_one = None
                native_stage_two = None
                native_status = "unavailable: installed resume help lacks a verified sandbox/workspace option"
                if capabilities.native_resume_compatible:
                    setup_prompt = (
                        "Read requirements.md and state the given values and assumptions only. "
                        "Do not calculate the final comparison yet."
                    )
                    setup_packet = compile_task(
                        setup_prompt, "calculate", "read-only", project, [],
                        task_id=task_id, objective=objective,
                        workspace_identity=indexed.workspace_identity,
                        workspace_revision=indexed.git_revision,
                    )
                    native_stage_one = adapter.execute(
                        setup_packet, Path(run_root) / "native-setup", store, session_strategy="native"
                    )
                    if native_stage_one.session_id and native_stage_one.returncode == 0:
                        native_stage_two = adapter.execute(
                            baseline_packet,
                            Path(run_root) / "native-resume",
                            store,
                            session_strategy="native",
                            resume_session_id=native_stage_one.session_id,
                            resume_requested=True,
                        )
                        results["native_continuation"] = native_stage_two
                        native_status = "measured"
                    else:
                        native_status = "failed to establish a native session"

                requirement_hash_after = hashlib.sha256(requirements.read_bytes()).hexdigest()
                self.assertEqual(requirement_hash_before, requirement_hash_after, "fixture repository changed during comparison")
                self.assertEqual(git_revision(project.source_workspace), repository_revision)
                for label, result in results.items():
                    if result.returncode != 0 or result.error:
                        self.fail(f"{label} Codex request failed: {result.error}")

                def score(output: str) -> dict[str, bool]:
                    normalized = output.casefold().replace(",", "")
                    return {
                        "factored_load_490_5n": bool(re.search(r"490(?:\.5|\.50)?", normalized)),
                        "capacity_1200n": bool(re.search(r"1200(?:\.0+)?", normalized)),
                        "utilization_about_40_9_percent": "40.9" in normalized or "40.8" in normalized or "40.875" in normalized,
                        "pass": "pass" in normalized,
                    }

                def total(metric: dict, field: str) -> int | None:
                    values = [result.metrics[field]["value"] for result in metric if result.metrics[field]["value"] is not None]
                    return sum(values) if values else None

                native_results = [item for item in (native_stage_one, native_stage_two) if item is not None]
                report = {
                    "repository_revision": repository_revision,
                    "requirements_sha256": requirement_hash_before,
                    "model": model,
                    "acceptance_rubric": rubric,
                    "same_objective_for_fresh_variants": objective,
                    "fresh_variant_execution_order": execution_order,
                    "checkpoint_id": checkpoint["id"],
                    "checkpoint_task_id": task_id,
                    "checkpoint_local_preparation_seconds": round(checkpoint_overhead_seconds, 4),
                    "router_context_preparation_seconds": round(plan.preparation_seconds, 4),
                    "router_context_file_reads": indexed.file_reads + indexed.hashes_calculated + project.files_read,
                    "context_size_estimates_are_approximate": True,
                    "variants": {
                        "fresh_baseline": {
                            "estimated_prompt_tokens": baseline_packet.estimated_tokens,
                            "measured_input_tokens": baseline.metrics["input_tokens"],
                            "cached_input_tokens": baseline.metrics["cached_input_tokens"],
                            "output_tokens": baseline.metrics["output_tokens"],
                        "execution_duration_seconds": baseline.metrics["execution_duration_seconds"],
                        "codex_file_reads": baseline.metrics["codex_file_reads"],
                            "quality_rubric": score(baseline.output),
                            "run_id": baseline.run_id,
                        },
                        "fresh_router_checkpoint": {
                            "estimated_prompt_tokens": router_packet.estimated_tokens,
                            "measured_input_tokens": router.metrics["input_tokens"],
                            "cached_input_tokens": router.metrics["cached_input_tokens"],
                            "output_tokens": router.metrics["output_tokens"],
                        "execution_duration_seconds": router.metrics["execution_duration_seconds"],
                        "codex_file_reads": router.metrics["codex_file_reads"],
                            "quality_rubric": score(router.output),
                            "run_id": router.run_id,
                        },
                        "native_continuation": {
                            "status": native_status,
                            "workflow_input_tokens": total(native_results, "input_tokens") if native_results else None,
                            "workflow_cached_input_tokens": total(native_results, "cached_input_tokens") if native_results else None,
                            "workflow_output_tokens": total(native_results, "output_tokens") if native_results else None,
                            "workflow_execution_duration_seconds": total(native_results, "execution_duration_seconds") if native_results else None,
                            "workflow_codex_file_reads": total(native_results, "codex_file_reads") if native_results else None,
                            "quality_rubric": score(native_stage_two.output) if native_stage_two else None,
                            "run_ids": [item.run_id for item in native_results],
                            "summary_setup_usage_included": bool(native_stage_one),
                        },
                    },
                    "token_savings_claim": "none; measurements from this run do not generalize",
                }
                print(json.dumps(report, indent=2))
                self.assertTrue(all(score(router.output).values()), "Router checkpoint execution missed the acceptance rubric")
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
