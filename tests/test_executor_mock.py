import json
import io
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from core.compiler import compile_task
from core.context import ProjectContext
from core.executor import CodexAdapter
from core.store import SQLiteStore
from core.usage import collect_usage


class MockExecutorTests(unittest.TestCase):
    def test_codex_execution_records_packet_events_output_and_usage(self):
        with TemporaryDirectory(prefix="router-exec-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            (workspace / "result.step").write_text("geometry", encoding="utf-8")
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect the demo", "inspect", "read-only", project, [])
            observed_command = {}

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(returncode=0, stdout="--json --output-last-message --model --ephemeral", stderr="")
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class FakeProcess:
                def __init__(self, command, **kwargs):
                    observed_command["command"] = command
                    output_file = Path(command[command.index("--output-last-message") + 1])
                    handoff = {
                        "completed_steps": ["Inspected geometry"],
                        "pending_steps": [],
                        "proposed_decisions": [],
                        "confirmed_decisions": [],
                        "rejected_variants": [],
                        "relevant_artifacts": ["result.step"],
                        "validation_evidence": [{"claim": "Geometry file exists", "path": "result.step"}],
                        "next_action": "Review the model",
                    }
                    output_file.write_text(
                        "Mock completed.\n```router-handoff\n"
                        + json.dumps(handoff)
                        + "\n```",
                        encoding="utf-8",
                    )
                    event = {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 84, "cached_input_tokens": 21, "output_tokens": 13},
                    }
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO(json.dumps(event) + "\n")
                    self.stderr = io.StringIO()
                    self.returncode = 0

                def wait(self, timeout=None):
                    return self.returncode

                def poll(self):
                    return self.returncode

            with SQLiteStore(project_dir) as store:
                with patch("core.executor.subprocess.run", side_effect=fake_run), patch(
                    "core.executor.subprocess.Popen", side_effect=FakeProcess
                ):
                    result = CodexAdapter("codex-mock", "test-model").execute(packet, root / "runs", store)
                self.assertTrue(store.list_usage())

            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.status, "completed")
            self.assertIn("Mock completed.", result.output)
            self.assertIn("--sandbox", observed_command["command"])
            self.assertIn("read-only", observed_command["command"])
            self.assertIn("--ephemeral", observed_command["command"])
            self.assertIn("--skip-git-repo-check", observed_command["command"])
            self.assertIn("--model", observed_command["command"])
            self.assertIn("test-model", observed_command["command"])
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", observed_command["command"])
            self.assertTrue((result.run_dir / "task.json").is_file())
            self.assertTrue((result.run_dir / "packet.json").is_file())
            handoff = json.loads((result.run_dir / "handoff.json").read_text(encoding="utf-8"))
            self.assertEqual(handoff["progress_source"], "agent-reported")
            self.assertEqual(handoff["evidence_status"], "not independently verified")
            self.assertTrue((result.run_dir / "context_references.json").is_file())
            self.assertTrue((result.run_dir / "events.jsonl").is_file())
            self.assertEqual(result.metrics["input_tokens"]["value"], 84)
            self.assertEqual(result.metrics["cached_input_tokens"]["value"], 21)
            self.assertEqual(result.metrics["output_tokens"]["value"], 13)
            self.assertEqual(result.metrics["estimated_input_tokens"]["status"], "estimated")
            self.assertEqual((result.run_dir / "stdout.jsonl").read_text(encoding="utf-8").count("turn.completed"), 1)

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
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(returncode=0, stdout="--json --output-last-message --model --ephemeral", stderr="")
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class FakeProcess:
                def __init__(self, command, **kwargs):
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO()
                    self.stderr = io.StringIO("usage limit reached\n")
                    self.returncode = 1

                def wait(self, timeout=None):
                    return self.returncode

                def poll(self):
                    return self.returncode

            with SQLiteStore(project_dir) as store:
                with patch("core.executor.subprocess.run", side_effect=fake_run) as mocked, patch(
                    "core.executor.subprocess.Popen", side_effect=FakeProcess
                ) as mocked_popen:
                    result = CodexAdapter("codex-mock").execute(packet, root / "runs", store)
                self.assertEqual(mocked.call_count, 3)
                self.assertEqual(mocked_popen.call_count, 1)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.status, "usage_exhausted")
            self.assertIn("exhausted usage", result.error or "")
            self.assertTrue((result.run_dir / "error.txt").is_file())
            self.assertIn("usage limit reached", (result.run_dir / "stderr.txt").read_text(encoding="utf-8"))
            self.assertEqual(result.metrics["adapter_retries"]["value"], 0)

    def test_streaming_persists_partial_output_and_periodic_checkpoint(self):
        with TemporaryDirectory(prefix="router-exec-stream-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect stream", "inspect", "read-only", project, [])

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(returncode=0, stdout="--json --output-last-message --model --ephemeral", stderr="")
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class SlowFakeProcess:
                def __init__(self, command, **kwargs):
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO(
                        '{"type":"thread.started","thread_id":"session-123"}\n'
                        '{"type":"response.output_text.delta","delta":"partial evidence"}\n'
                    )
                    self.stderr = io.StringIO()
                    self.returncode = None
                    self.wait_calls = 0

                def wait(self, timeout=None):
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        time.sleep(0.02)
                        raise subprocess.TimeoutExpired("codex-mock", timeout)
                    self.returncode = 1
                    return self.returncode

                def poll(self):
                    return self.returncode

            callbacks = []
            with SQLiteStore(project_dir) as store, patch(
                "core.executor.subprocess.run", side_effect=fake_run
            ), patch("core.executor.subprocess.Popen", side_effect=SlowFakeProcess):
                result = CodexAdapter("codex-mock").execute(
                    packet,
                    root / "runs",
                    store,
                    checkpoint_callback=lambda *items: callbacks.append(items),
                    checkpoint_interval_seconds=0.001,
                )

            self.assertEqual(result.status, "failed")
            self.assertEqual(result.session_id, "session-123")
            self.assertEqual(result.output, "partial evidence")
            self.assertTrue(callbacks)
            self.assertEqual(callbacks[0][2], "running")
            self.assertEqual((result.run_dir / "partial_output.txt").read_text(encoding="utf-8"), "partial evidence")

    def test_keyboard_interrupt_terminates_process_and_records_interrupted_status(self):
        with TemporaryDirectory(prefix="router-exec-interrupt-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect interrupt", "inspect", "read-only", project, [])

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(returncode=0, stdout="--json --output-last-message --model --ephemeral", stderr="")
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class InterruptedFakeProcess:
                def __init__(self, command, **kwargs):
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO('{"type":"response.output_text.delta","delta":"partial"}\n')
                    self.stderr = io.StringIO()
                    self.returncode = None
                    self.pid = 987654321
                    self.wait_calls = 0

                def wait(self, timeout=None):
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        raise KeyboardInterrupt()
                    return self.returncode

                def poll(self):
                    return self.returncode

                def terminate(self):
                    self.returncode = -15

                def kill(self):
                    self.returncode = -9

            with SQLiteStore(project_dir) as store, patch(
                "core.executor.subprocess.run", side_effect=fake_run
            ), patch("core.executor.subprocess.Popen", side_effect=InterruptedFakeProcess):
                result = CodexAdapter("codex-mock").execute(packet, root / "runs", store)

            self.assertEqual(result.status, "interrupted")
            self.assertIn("interrupted", result.error or "")
            self.assertTrue((result.run_dir / "stdout.jsonl").is_file())
            self.assertTrue((result.run_dir / "error.txt").is_file())

    def test_native_resume_requires_and_uses_verified_workspace_capabilities(self):
        with TemporaryDirectory(prefix="router-native-resume-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            project_dir.mkdir()
            workspace.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Inspect native session", "inspect", "read-only", project, [])
            observed = []

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(
                        returncode=0,
                        stdout="--sandbox --cd --json --output-last-message --model --skip-git-repo-check",
                        stderr="",
                    )
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class NativeFakeProcess:
                def __init__(self, command, **kwargs):
                    observed.append(command)
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO('{"type":"thread.started","thread_id":"native-123"}\n')
                    self.stderr = io.StringIO()
                    self.returncode = 0
                    output_file = Path(command[command.index("--output-last-message") + 1])
                    output_file.write_text("done", encoding="utf-8")

                def wait(self, timeout=None):
                    return self.returncode

                def poll(self):
                    return self.returncode

            with SQLiteStore(project_dir) as store, patch(
                "core.executor.subprocess.run", side_effect=fake_run
            ), patch("core.executor.subprocess.Popen", side_effect=NativeFakeProcess):
                adapter = CodexAdapter("codex-mock")
                first = adapter.execute(packet, root / "runs", store, session_strategy="native")
                resumed = adapter.execute(
                    packet,
                    root / "runs",
                    store,
                    session_strategy="auto",
                    resume_session_id="native-123",
                    resume_requested=True,
                )

            self.assertTrue(first.native_resumable)
            self.assertEqual(first.session_id, "native-123")
            self.assertIn("--sandbox", observed[0])
            self.assertNotIn("--ephemeral", observed[0])
            self.assertEqual(observed[1][1:4], ["exec", "resume", "native-123"])
            self.assertIn("--cd", observed[1])
            self.assertTrue(resumed.native_resumable)

    def test_explicit_native_strategy_can_start_before_resume_capability_is_available(self):
        with TemporaryDirectory(prefix="router-native-start-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            project_dir = root / "project"
            workspace.mkdir()
            project_dir.mkdir()
            project = ProjectContext("mock", project_dir, workspace, None, {"name": "mock"}, ())
            packet = compile_task("Start a native session", "inspect", "read-only", project, [])
            commands = []

            def fake_run(command, **kwargs):
                if command[-1] == "--version":
                    return SimpleNamespace(returncode=0, stdout="codex-cli 99.0", stderr="")
                if command[1:3] == ["exec", "resume"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="resume options unavailable")
                return SimpleNamespace(
                    returncode=0,
                    stdout="--sandbox --json --output-last-message --cd --ephemeral --skip-git-repo-check --model",
                    stderr="",
                )

            class NativeStartProcess:
                def __init__(self, command, **kwargs):
                    commands.append(command)
                    output_file = Path(command[command.index("--output-last-message") + 1])
                    output_file.write_text("Started.", encoding="utf-8")
                    self.stdin = io.StringIO()
                    self.stdout = io.StringIO('{"type":"thread.started","thread_id":"native-start"}\n')
                    self.stderr = io.StringIO()
                    self.returncode = 0

                def wait(self, timeout=None):
                    return self.returncode

                def poll(self):
                    return self.returncode

            with SQLiteStore(project_dir) as store, patch(
                "core.executor.subprocess.run", side_effect=fake_run
            ), patch("core.executor.subprocess.Popen", side_effect=NativeStartProcess):
                result = CodexAdapter("codex-mock").execute(
                    packet, root / "runs", store, session_strategy="native"
                )
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.session_id, "native-start")
            self.assertFalse(result.native_resumable)
            self.assertNotIn("--ephemeral", commands[0])

    def test_usage_snapshots_are_not_added_to_per_turn_records(self):
        common = {
            "run_id": "usage-test",
            "duration_seconds": 1.0,
            "estimated_input_tokens": 10,
            "context_estimated_tokens": 5,
            "router_file_reads": 0,
            "context_preparation_seconds": 0.1,
            "process_returncode": 0,
        }
        multiple_turns = collect_usage(
            [
                {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 3}},
                {"type": "turn.completed", "usage": {"input_tokens": 25, "output_tokens": 4}},
            ],
            **common,
        )
        self.assertIsNone(multiple_turns["input_tokens"]["value"])
        self.assertIn("not aggregated", multiple_turns["input_tokens"]["source"])

        total_snapshot = collect_usage(
            [
                {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 3}},
                {"type": "thread.token_usage.updated", "token_usage": {
                    "total_token_usage": {"input_tokens": 45, "output_tokens": 7},
                    "last_token_usage": {"input_tokens": 25, "output_tokens": 4},
                }},
            ],
            **common,
        )
        self.assertEqual(total_snapshot["input_tokens"]["value"], 45)
        self.assertEqual(total_snapshot["output_tokens"]["value"], 7)


if __name__ == "__main__":
    unittest.main()
