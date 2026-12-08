import json
import hashlib
import sqlite3
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import core.checkpoints as checkpoints_module
from core.checkpoints import create_checkpoint, latest_valid_checkpoint, restore_checkpoint
from core.compiler import compile_task
from core.context import load_project
from core.context_compiler import build_context_plan
from core.errors import RouterError
from core.indexer import RepositoryIndexer
from core.handoff import validate_handoff
from core.leases import TaskLease
from core.manifest import refresh_workspace_manifest
from core.router import ROUTES, validate_route
from core.security import sensitive_reasons
from core.skills import discover_skills, select_skills
from core.store import SQLiteStore

from tests.helpers import ProjectFixture


class RouterCoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ProjectFixture()

    def tearDown(self):
        self.fixture.close()

    def test_manual_routes_are_limited_and_normalized(self):
        self.assertEqual(ROUTES, ("inspect", "design", "motion", "calculate", "research", "review"))
        self.assertEqual(validate_route(" REVIEW "), "review")
        with self.assertRaises(RouterError):
            validate_route("automatic")

    def test_project_yaml_markdown_and_route_skills_compile(self):
        skill_dir = self.fixture.root / "skills" / "calculations"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: Calculation notes\ndescription: Unit-safe checks\nroutes: [calculate]\n---\nShow units.\n",
            encoding="utf-8",
        )
        project = load_project(self.fixture.projects, "demo")
        found = discover_skills(self.fixture.root / "skills")
        selected = select_skills(found, "calculate")
        self.assertEqual([skill.name for skill in selected], ["Calculation notes"])
        self.assertEqual(len(project.documents), 2)
        self.assertEqual(project.source_workspace, self.fixture.source.resolve())

        with SQLiteStore(project.project_dir) as store:
            store.add_memory("constraint", "Fastener rule", "Use standard fasteners.", approved=True)
            plan = build_context_plan(
                "Calculate the alpha bracket load", project, selected, store, token_budget=5000
            )
            packet = compile_task(
                "Calculate the alpha bracket load", "calculate", "read-only", project, selected,
                context_plan=plan,
            )
        self.assertIn("Use standard fasteners", packet.prompt)
        self.assertIn("Preserve the source workspace", packet.prompt)
        self.assertIn("Calculation notes", packet.prompt)
        self.assertIn("12 mm", packet.prompt)
        self.assertLessEqual(plan.estimated_tokens, 5000)
        self.assertGreater(packet.estimated_tokens, 0)
        self.assertTrue(any(ref["kind"] == "skill: Calculation notes" for ref in packet.context_references))

    def test_persistent_text_cache_reuses_unchanged_context_and_skills(self):
        skill_dir = self.fixture.root / "skills" / "review"
        skill_dir.mkdir(parents=True)
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text(
            "---\nname: Review cache\ndescription: Review notes\nroutes: [review]\n---\nReview carefully.\n",
            encoding="utf-8",
        )
        with SQLiteStore(self.fixture.project_dir) as store:
            first_project = load_project(self.fixture.projects, "demo", store)
            first_skills = discover_skills(self.fixture.root / "skills", store)
            self.assertEqual(first_project.files_read, 2)
            self.assertEqual(sum(skill.disk_read for skill in first_skills), 1)

            second_project = load_project(self.fixture.projects, "demo", store)
            second_skills = discover_skills(self.fixture.root / "skills", store)
            self.assertEqual(second_project.files_read, 0)
            self.assertEqual(sum(skill.disk_read for skill in second_skills), 0)

            (self.fixture.project_dir / "context.md").write_text("# Updated context with a longer changed note.\n", encoding="utf-8")
            updated_project = load_project(self.fixture.projects, "demo", store)
            self.assertEqual(updated_project.files_read, 1)
            self.assertIn("Updated context", updated_project.documents[1].content)

    def test_context_budget_keeps_mandatory_content_and_reports_overflow(self):
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            store.add_memory("constraint", "Critical", "Never edit source files.", approved=True)
            plan = build_context_plan(
                "Inspect the assembly", project, [], store, token_budget=1
            )
        self.assertTrue(plan.over_budget)
        self.assertTrue(any(section.name == "mandatory approved constraint" for section in plan.sections))
        self.assertTrue(any(section.name == "current user request" for section in plan.sections))

    def test_constraint_memory_conflicts_require_explicit_supersession_and_revision_review(self):
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            old_id = store.add_memory(
                "constraint", "Carrier load limit", "Approved limit for carrier load.", approved=True,
                stable_key="carrier.max_load", value="20", unit="kg", revision="rev-old",
            )
            with self.assertRaisesRegex(RouterError, "conflicts"):
                store.add_memory(
                    "constraint", "Carrier load limit", "Updated load limit.", approved=True,
                    stable_key="carrier.max_load", value="30", unit="kg", revision="rev-new",
                )
            store.add_memory(
                "constraint", "Carrier load limit", "Updated load limit.", approved=True,
                stable_key="carrier.max_load", value="30", unit="kg", revision="rev-new",
                supersedes_id=old_id,
            )
            store.add_memory(
                "constraint", "Unconfirmed pulley ratio", "Candidate ratio only.", approved=False,
                stable_key="pulley.ratio", value="3", unit="1", revision="rev-new",
            )
            store.add_memory(
                "constraint", "Prior bracket envelope", "Older revision envelope for bracket.", approved=True,
                stable_key="bracket.envelope", value="500", unit="mm", revision="rev-old",
            )
            plan = build_context_plan(
                "Review carrier load limit, pulley ratio and bracket envelope", project, [], store, token_budget=5000,
                workspace_revision="rev-new",
            )
        names = [section.name for section in plan.sections]
        contents = "\n".join(section.content for section in plan.sections)
        self.assertEqual(names.count("mandatory approved constraint"), 1)
        self.assertIn("historical superseded constraint", names)
        self.assertIn("unconfirmed constraint for review", names)
        self.assertIn("revision-mismatched constraint for review", names)
        self.assertIn("30 kg", contents)
        self.assertIn("20 kg", contents)

    def test_workspace_write_requires_a_disjoint_directory(self):
        project_yaml = self.fixture.project_dir / "project.yaml"
        data = {
            "name": "demo",
            "workspace": str(self.fixture.source),
            "write_workspace": str(self.fixture.source / "nested-copy"),
        }
        (self.fixture.source / "nested-copy").mkdir()
        project_yaml.write_text(__import__("yaml").safe_dump(data), encoding="utf-8")
        with self.assertRaisesRegex(RouterError, "separate directory"):
            load_project(self.fixture.projects, "demo")

    def test_workspace_write_packet_targets_the_designated_copy(self):
        project = load_project(self.fixture.projects, "demo")
        packet = compile_task("Create a draft", "design", "workspace-write", project, [])
        self.assertEqual(packet.mode, "workspace-write")
        self.assertEqual(Path(packet.workspace), self.fixture.write.resolve())

    def test_indexer_skips_unchanged_content_and_maps_python_ast(self):
        module = self.fixture.source / "mechanism.py"
        module.write_text(
            "import math\nclass Carriage:\n    def move(self, distance):\n        return math.ceil(distance)\n",
            encoding="utf-8",
        )
        note = self.fixture.source / "notes.md"
        note.write_text("Carriage travel is 50 mm.", encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexer = RepositoryIndexer()
            first = indexer.refresh(project.source_workspace, store)
            self.assertGreaterEqual(first.changed, 2)
            self.assertGreaterEqual(first.symbols_found, 2)
            mapped = store.symbols_for("mechanism.py")
            self.assertTrue(any(row["name"] == "Carriage" for row in mapped))
            method = next(row for row in mapped if row["name"] == "move")
            self.assertEqual(method["qualified_name"], "Carriage.move")
            self.assertEqual(method["start_line"], method["line"])
            self.assertGreaterEqual(method["end_line"], method["line"])
            self.assertEqual(method["dependencies"], ["math"])

            second = indexer.refresh(project.source_workspace, store)
            self.assertEqual(second.changed, 0)
            self.assertEqual(second.file_reads, 0)
            self.assertEqual(second.hashes_calculated, 0)
            self.assertGreaterEqual(second.unchanged, 2)

            module.write_text("class Carriage:\n    def move(self, distance, speed=1):\n        return distance * speed\n", encoding="utf-8")
            third = indexer.refresh(project.source_workspace, store)
            self.assertEqual(third.changed, 1)
            self.assertGreater(third.file_reads, 0)

    def test_non_git_workspace_manifest_reports_created_modified_and_deleted_cad_files(self):
        with TemporaryDirectory(prefix="router-manifest-test-") as temporary:
            root = Path(temporary)
            workspace = root / "workspace"
            workspace.mkdir()
            stable = workspace / "stable.step"
            stable.write_bytes(b"CAD geometry " * 4096)
            for index in range(128):
                (workspace / f"assembly_{index:03}.step").write_bytes(b"CAD geometry " * 1024)
            with SQLiteStore(root / "project") as store:
                indexer = RepositoryIndexer()
                first = indexer.refresh(workspace, store)
                self.assertIn("stable.step", first.created_files)
                self.assertGreaterEqual(first.files_scanned, 129)
                self.assertGreaterEqual(first.scan_duration_seconds, 0)
                self.assertLess(first.scan_duration_seconds, 5)
                self.assertEqual(first.hashes_calculated, 0)

                second = indexer.refresh(workspace, store)
                self.assertEqual(second.changed, 0)
                self.assertEqual(second.hashes_calculated, 0)
                self.assertLess(second.scan_duration_seconds, 5)

                created = workspace / "new.step"
                created.write_bytes(b"new geometry")
                stable.write_bytes(b"changed geometry " * 2048)
                third = indexer.refresh(workspace, store)
                self.assertIn("new.step", third.created_files)
                self.assertIn("stable.step", third.modified_files)

                created.unlink()
                fourth = indexer.refresh(workspace, store)
                self.assertIn("new.step", fourth.deleted_files)

                (workspace / ".gitignore").write_text("*.step\n", encoding="utf-8")
                ignored = workspace / "ignored.step"
                ignored.write_bytes(b"manufacturing output")
                manifest_first = refresh_workspace_manifest(workspace, store)
                self.assertIn("stable.step", manifest_first.created)
                self.assertIn("ignored.step", manifest_first.created)
                self.assertEqual(manifest_first.hashes_calculated, 0)
                ignored.write_bytes(b"updated manufacturing output")
                manifest_second = refresh_workspace_manifest(workspace, store)
                self.assertIn("ignored.step", manifest_second.modified)
                self.assertEqual(manifest_second.hashes_calculated, 1)
                ignored.unlink()
                manifest_third = refresh_workspace_manifest(workspace, store)
                self.assertIn("ignored.step", manifest_third.deleted)

    def test_quoted_structured_credential_assignments_are_screened(self):
        samples = (
            '{"password": "fakePassword123456"}',
            '{"password": "fake password 123456"}',
            'password: "fakePassword123456"',
            'password = "fakePassword123456"',
        )
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertIn("credential-like assignment", sensitive_reasons(sample))
        names = ("settings.json", "application.yaml", "config.toml")
        for name, sample in zip(names, (samples[0], samples[2], samples[3])):
            (self.fixture.source / name).write_text(sample, encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            result = RepositoryIndexer().refresh(project.source_workspace, store)
            indexed_names = {
                path.split("::", 1)[1] for path in store.index_paths(result.workspace_identity)
            }
        self.assertTrue(set(names).isdisjoint(indexed_names))

    def test_short_vietnamese_engineering_terms_retrieve_indexed_files(self):
        source = self.fixture.source / "fastener.md"
        source.write_text("Ốc M6 giữ nắp gá vào thân.", encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexed = RepositoryIndexer().refresh(project.source_workspace, store)
            plan = build_context_plan(
                "Kiểm tra ốc",
                project,
                [],
                store,
                token_budget=5000,
                workspace_identity=indexed.workspace_identity,
            )
        self.assertTrue(any(section.reference.startswith("fastener.md#L") for section in plan.sections))

    def test_indexer_reuses_unchanged_files_across_git_revisions(self):
        with TemporaryDirectory(prefix="router-index-revision-") as temporary:
            root = Path(temporary) / "workspace"
            root.mkdir()
            (root / "stable.md").write_text("stable bearing dimensions", encoding="utf-8")
            (root / "changed.md").write_text("old screw length is 20 mm", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Router Test"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "router@example.invalid"], cwd=root, check=True)
            subprocess.run(["git", "add", "stable.md", "changed.md"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-qm", "initial"], cwd=root, check=True)
            with SQLiteStore(Path(temporary) / "project") as store:
                indexer = RepositoryIndexer()
                first = indexer.refresh(root, store)
                (root / "changed.md").write_text("new screw length is 24 mm", encoding="utf-8")
                subprocess.run(["git", "add", "changed.md"], cwd=root, check=True)
                subprocess.run(["git", "commit", "-qm", "update changed file"], cwd=root, check=True)
                second = indexer.refresh(root, store)
                self.assertEqual(first.workspace_identity, second.workspace_identity)
                self.assertNotEqual(first.git_revision, second.git_revision)
                self.assertEqual(second.changed, 1)
                self.assertEqual(second.file_reads, 1)
                rows = store.search_repository(["screw"], workspace_identity=second.workspace_identity)
                self.assertEqual(rows[0]["content"], "new screw length is 24 mm")
                self.assertNotIn("old screw length is 20 mm", [row["content"] for row in rows])

    def test_index_security_honors_ignores_screens_secrets_and_contains_symlinks(self):
        with TemporaryDirectory(prefix="router-index-security-") as temporary:
            root = Path(temporary) / "workspace"
            outside = Path(temporary) / "outside.txt"
            root.mkdir()
            outside.write_text("outside marker must never enter index", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".gitignore").write_text("ignored.md\n", encoding="utf-8")
            (root / ".routerignore").write_text("private/\n", encoding="utf-8")
            (root / ".env").write_text("TOKEN=sk-abcdefghijklmnopqrstuvwxyz123456789", encoding="utf-8")
            (root / "ignored.md").write_text("ignored marker", encoding="utf-8")
            (root / "private").mkdir()
            (root / "private" / "notes.md").write_text("routerprivate-marker", encoding="utf-8")
            (root / "module.py").write_text(
                'ROUTER_SECRET_MARKER = "routersecretmarker"\n'
                'API_KEY = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"\n',
                encoding="utf-8",
            )
            try:
                (root / "external-link.txt").symlink_to(outside)
            except (OSError, NotImplementedError):
                pass

            with SQLiteStore(Path(temporary) / "project") as store:
                result = RepositoryIndexer().refresh(root, store)
                paths = store.index_paths(result.workspace_identity)
                normalized_paths = {path.split("::", 1)[1] for path in paths}
                self.assertNotIn(".env", normalized_paths)
                self.assertNotIn("ignored.md", normalized_paths)
                self.assertNotIn("private/notes.md", normalized_paths)
                self.assertNotIn("external-link.txt", normalized_paths)
                self.assertNotIn("module.py", normalized_paths)
                self.assertIn(".gitignore", normalized_paths)
                self.assertEqual(store.search_repository(["routersecretmarker"], workspace_identity=result.workspace_identity), [])

    def test_gitignore_patterns_are_used_for_non_git_workspaces_too(self):
        with TemporaryDirectory(prefix="router-ignore-fallback-") as temporary:
            root = Path(temporary)
            (root / ".gitignore").write_text("*.secret\nprivate/\n", encoding="utf-8")
            (root / "ignored.secret").write_text("do not index", encoding="utf-8")
            (root / "visible.md").write_text("safe project notes", encoding="utf-8")
            (root / "private").mkdir()
            (root / "private" / "notes.md").write_text("private note", encoding="utf-8")
            with SQLiteStore(root / "project") as store:
                result = RepositoryIndexer().refresh(root, store)
                paths = {item.split("::", 1)[1] for item in store.index_paths(result.workspace_identity)}
            self.assertNotIn("ignored.secret", paths)
            self.assertNotIn("private/notes.md", paths)
            self.assertIn("visible.md", paths)

    def test_index_search_never_crosses_workspace_identity(self):
        with TemporaryDirectory(prefix="router-index-isolation-") as temporary:
            root = Path(temporary)
            first = root / "source"
            second = root / "write"
            first.mkdir()
            second.mkdir()
            (first / "notes.md").write_text("assembly uses copper bearings", encoding="utf-8")
            (second / "notes.md").write_text("assembly uses cobalt bearings", encoding="utf-8")
            with SQLiteStore(root / "project") as store:
                indexer = RepositoryIndexer()
                first_result = indexer.refresh(first, store)
                second_result = indexer.refresh(second, store)
                first_rows = store.search_repository(["bearings"], workspace_identity=first_result.workspace_identity)
                second_rows = store.search_repository(["bearings"], workspace_identity=second_result.workspace_identity)
                self.assertEqual([row["content"] for row in first_rows], ["assembly uses copper bearings"])
                self.assertEqual([row["content"] for row in second_rows], ["assembly uses cobalt bearings"])

    def test_unicode_and_bilingual_aliases_retrieve_vietnamese_module(self):
        source_file = self.fixture.source / "bearing.py"
        source_file.write_text(
            "class BearingCarrier:\n    def inspect_race(self):\n        return 'roller bearing interface'\n",
            encoding="utf-8",
        )
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexed = RepositoryIndexer().refresh(project.source_workspace, store)
            plan = build_context_plan(
                "Kiểm tra bạc đạn của cụm dẫn hướng",
                project,
                [],
                store,
                token_budget=5000,
                workspace_identity=indexed.workspace_identity,
                module_aliases={"bearing": ("bạc đạn", "ổ lăn")},
            )
        self.assertTrue(any(section.reference.startswith("bearing.py#L") for section in plan.sections))

    def test_python_context_uses_relevant_symbol_excerpt_not_file_prefix(self):
        lines = [
            "import math",
            "class Carriage:",
            "    def move(self, travel_mm):",
            "        return math.ceil(travel_mm)",
            "    def park(self):",
            "        return 'parked'",
        ]
        lines.extend(["# irrelevant tail marker that should stay out of context"] * 500)
        (self.fixture.source / "mechanism.py").write_text("\n".join(lines), encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexed = RepositoryIndexer().refresh(project.source_workspace, store)
            plan = build_context_plan(
                "Inspect Carriage move travel_mm", project, [], store, token_budget=5000,
                workspace_identity=indexed.workspace_identity,
            )
        repository_context = "\n".join(
            section.content for section in plan.sections if section.name == "indexed Python symbol"
        )
        self.assertIn("Carriage.move", repository_context)
        self.assertIn("math.ceil", repository_context)
        self.assertNotIn("irrelevant tail marker", repository_context)

    def test_credential_text_does_not_enter_compiled_context(self):
        secret_file = self.fixture.source / "module.py"
        secret_file.write_text(
            'ROUTER_CREDENTIAL_MARKER = "routercredentialmarker"\n'
            'API_KEY = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"\n',
            encoding="utf-8",
        )
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            index_result = RepositoryIndexer().refresh(project.source_workspace, store)
            plan = build_context_plan(
                "Inspect the module loader", project, [], store, token_budget=5000,
                workspace_identity=index_result.workspace_identity,
            )
            packet = compile_task(
                "Inspect the module loader", "inspect", "read-only", project, [], context_plan=plan,
                workspace_identity=index_result.workspace_identity,
            )
        self.assertNotIn("routercredentialmarker", packet.prompt)
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz1234567890", packet.prompt)

    def test_checkpoint_restores_from_a_fresh_store_and_detects_stale_hash(self):
        source_file = self.fixture.source / "part.py"
        source_file.write_text("VALUE = 1\n", encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as first_store:
            checkpoint = create_checkpoint(
                first_store,
                project.source_workspace,
                task_id="task-a",
                objective="Inspect part.py",
                route="inspect",
                mode="read-only",
                completed=["Opened file"],
                pending=["Check value"],
                decisions=["No changes"],
                assumptions=["Text file"],
                modified_files=["part.py"],
                validation_results=["File exists"],
                next_action="Check the value definition",
            )
            checkpoint_id = checkpoint["id"]

        with SQLiteStore(project.project_dir) as fresh_store:
            restored = restore_checkpoint(fresh_store, checkpoint_id)
        self.assertTrue(restored["valid"])
        self.assertEqual(restored["task_id"], "task-a")
        self.assertEqual(restored["pending"], ["Check value"])
        self.assertEqual(restored["git_commit"], None)

        source_file.write_text("VALUE = 2\n", encoding="utf-8")
        with SQLiteStore(project.project_dir) as fresh_store:
            with self.assertRaisesRegex(RouterError, "stale"):
                restore_checkpoint(fresh_store, checkpoint_id)

    def test_checkpoint_lookup_uses_exact_task_id_only(self):
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            create_checkpoint(
                store, project.source_workspace, task_id="task-bearing-a", objective="Inspect bearing load",
                route="inspect", mode="read-only", completed=[], pending=["Review result"], decisions=[],
                assumptions=[], modified_files=[], validation_results=[], next_action="Review result",
            )
            self.assertIsNone(latest_valid_checkpoint(store, "task-bearing-b"))
            self.assertEqual(latest_valid_checkpoint(store, "task-bearing-a")["task_id"], "task-bearing-a")

    def test_checkpoint_requires_review_after_git_revision_changes(self):
        with TemporaryDirectory(prefix="router-checkpoint-revision-") as temporary:
            workspace = Path(temporary) / "workspace"
            workspace.mkdir()
            (workspace / "design.md").write_text("Version one", encoding="utf-8")
            subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
            subprocess.run(["git", "config", "user.name", "Router Test"], cwd=workspace, check=True)
            subprocess.run(["git", "config", "user.email", "router@example.invalid"], cwd=workspace, check=True)
            subprocess.run(["git", "add", "design.md"], cwd=workspace, check=True)
            subprocess.run(["git", "commit", "-qm", "v1"], cwd=workspace, check=True)
            with SQLiteStore(Path(temporary) / "project") as store:
                checkpoint = create_checkpoint(
                    store, workspace, task_id="revision-task", objective="Review design", route="review",
                    mode="read-only", completed=[], pending=["Review evidence"], decisions=[], assumptions=[],
                    modified_files=[], validation_results=[], next_action="Review evidence",
                )
                (workspace / "other.md").write_text("Unrelated committed revision", encoding="utf-8")
                subprocess.run(["git", "add", "other.md"], cwd=workspace, check=True)
                subprocess.run(["git", "commit", "-qm", "v2"], cwd=workspace, check=True)
                with self.assertRaisesRegex(RouterError, "Git revision changed"):
                    restore_checkpoint(store, checkpoint["id"])

    def test_checkpoint_validates_external_project_context_fingerprint(self):
        project = load_project(self.fixture.projects, "demo")
        context_file = self.fixture.project_dir / "context.md"
        expected = "text:" + hashlib.sha256(context_file.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
        with SQLiteStore(project.project_dir) as store:
            checkpoint = create_checkpoint(
                store, project.source_workspace, task_id="context-dependency-task", objective="Review context",
                route="review", mode="read-only", completed=[], pending=["Use approved context"],
                decisions=[], assumptions=[], modified_files=[], validation_results=[], next_action="Review context",
                dependency_fingerprints={str(context_file): expected},
            )
            context_file.write_text("# Changed approved context\n", encoding="utf-8")
            with self.assertRaisesRegex(RouterError, "Dependency file changed"):
                restore_checkpoint(store, checkpoint["id"])

    def test_checkpoint_resume_accepts_modified_indexed_python_input(self):
        source_file = self.fixture.write / "part.py"
        source_file.write_text("VALUE = 1\n", encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexed = RepositoryIndexer().refresh(project.write_workspace, store)
            original_hash = store.indexed_file(f"{indexed.workspace_identity}::part.py")["sha256"]
            source_file.write_text("VALUE = 2\n", encoding="utf-8")
            checkpoint = create_checkpoint(
                store,
                project.write_workspace,
                task_id="modified-input-task",
                objective="Inspect and adjust part.py",
                route="design",
                mode="workspace-write",
                completed=["Read and adjusted part.py"],
                pending=["Review the result"],
                decisions=[],
                assumptions=[],
                modified_files=["part.py"],
                validation_results=[],
                next_action="Review the modified value",
                dependency_fingerprints={"part.py": original_hash},
            )
            restored = restore_checkpoint(store, checkpoint["id"])
        self.assertTrue(restored["valid"])
        self.assertEqual(restored["input_fingerprints"]["part.py"], original_hash)
        self.assertEqual(restored["checkpoint_fingerprints"]["part.py"], hashlib.sha256(
            source_file.read_bytes()
        ).hexdigest())

    def test_checkpoint_reuses_hash_for_unchanged_modified_cad_file(self):
        cad_file = self.fixture.write / "assembly.step"
        cad_file.write_bytes(b"geometry " * 10000)
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            first = create_checkpoint(
                store, project.write_workspace, task_id="cad-hash-task", objective="Review the assembly",
                route="review", mode="workspace-write", completed=[], pending=[], decisions=[],
                assumptions=[], modified_files=["assembly.step"], validation_results=[],
                next_action="Review the assembly",
            )
            with patch(
                "core.checkpoints._hash_file", wraps=checkpoints_module._hash_file
            ) as hash_file:
                second = create_checkpoint(
                    store, project.write_workspace, task_id="cad-hash-task", objective="Review the assembly",
                    route="review", mode="workspace-write", completed=[], pending=[], decisions=[],
                    assumptions=[], modified_files=["assembly.step"], validation_results=[],
                    next_action="Review the assembly",
                    prior_checkpoint_fingerprints=first["checkpoint_fingerprints"],
                    prior_checkpoint_metadata=first["checkpoint_file_metadata"],
                )
            self.assertEqual(hash_file.call_count, 0)
            self.assertEqual(
                second["checkpoint_fingerprints"]["assembly.step"],
                first["checkpoint_fingerprints"]["assembly.step"],
            )

    def test_handoff_schema_marks_progress_unverified_and_rejects_bad_paths(self):
        workspace = self.fixture.source.resolve()
        (workspace / "result.step").write_text("geometry", encoding="utf-8")
        payload = {
            "completed_steps": ["Measured the interface"],
            "pending_steps": ["Review tolerance stack"],
            "proposed_decisions": ["Use a 6 mm pin"],
            "confirmed_decisions": [],
            "rejected_variants": ["Press fit"],
            "relevant_artifacts": ["result.step"],
            "validation_evidence": [{"claim": "File exists", "path": "result.step"}],
            "next_action": "Review the tolerance stack",
        }
        validated, issues = validate_handoff(payload, workspace)
        self.assertFalse(issues)
        self.assertEqual(validated["progress_source"], "agent-reported")
        self.assertEqual(validated["evidence_status"], "not independently verified")
        payload["relevant_artifacts"] = ["../outside.step"]
        rejected, issues = validate_handoff(payload, workspace)
        self.assertIsNone(rejected)
        self.assertTrue(any("escapes the workspace" in issue for issue in issues))

    def test_task_lease_rejects_live_owner_and_recovers_expired_owner_safely(self):
        with TemporaryDirectory(prefix="router-lease-test-") as temporary:
            with SQLiteStore(Path(temporary) / "project") as store:
                first = TaskLease(store, "same-task", ttl_seconds=9)
                first.__enter__()
                with self.assertRaisesRegex(RouterError, "already owned"):
                    TaskLease(store, "same-task", ttl_seconds=9).__enter__()
                store.connection.execute(
                    "UPDATE task_leases SET expires_at=0 WHERE task_id=?", ("same-task",)
                )
                store.connection.commit()
                second = TaskLease(store, "same-task", ttl_seconds=9)
                second.__enter__()
                first.release()
                second.assert_owned()
                second.release()

    def test_existing_sqlite_state_migrates_without_losing_memory_or_checkpoints(self):
        with TemporaryDirectory(prefix="router-sqlite-migration-") as temporary:
            project_dir = Path(temporary) / "demo"
            state_dir = project_dir / ".router"
            state_dir.mkdir(parents=True)
            database = state_dir / "state.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(
                """
                CREATE TABLE memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, title TEXT NOT NULL,
                    content TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '', approved INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO memory(kind,title,content,approved,created_at,updated_at)
                    VALUES('constraint','Legacy approved','Keep the rail width at 40 mm',1,'old','old');
                CREATE TABLE checkpoints (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, objective TEXT NOT NULL, route TEXT NOT NULL,
                    mode TEXT NOT NULL, workspace TEXT NOT NULL, completed_json TEXT NOT NULL, pending_json TEXT NOT NULL,
                    decisions_json TEXT NOT NULL, assumptions_json TEXT NOT NULL, modified_files_json TEXT NOT NULL,
                    git_commit TEXT, validation_json TEXT NOT NULL, next_action TEXT NOT NULL, created_at TEXT NOT NULL
                );
                INSERT INTO checkpoints VALUES(
                    'legacy-id','legacy-task','Review rail','review','read-only','C:/legacy',
                    '[]','[]','[]','[]','[]',NULL,'[]','Review later','old'
                );
                CREATE TABLE repo_files (
                    path TEXT PRIMARY KEY, sha256 TEXT, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                    kind TEXT NOT NULL, indexed_at TEXT NOT NULL, git_changed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE repo_documents (path TEXT PRIMARY KEY, content TEXT NOT NULL);
                CREATE TABLE repo_symbols (
                    path TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, line INTEGER NOT NULL,
                    signature TEXT NOT NULL DEFAULT '', PRIMARY KEY(path,name,kind,line)
                );
                CREATE TABLE repo_imports(path TEXT NOT NULL,module TEXT NOT NULL,line INTEGER NOT NULL);
                INSERT INTO repo_files VALUES('old.py',NULL,0,0,'python','old',0);
                INSERT INTO repo_documents VALUES('old.py','legacy indexed data');
                """
            )
            connection.commit()
            connection.close()

            with SQLiteStore(project_dir) as migrated:
                memory = migrated.list_memory()[0]
                checkpoint = migrated.get_checkpoint("legacy-id")
                checkpoint_columns = {
                    row[1] for row in migrated.connection.execute("PRAGMA table_info(checkpoints)")
                }
                file_columns = {
                    row[1] for row in migrated.connection.execute("PRAGMA table_info(checkpoint_files)")
                }
                tables = {
                    row[0] for row in migrated.connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                self.assertEqual(memory["approval_state"], "approved")
                self.assertEqual(memory["content"], "Keep the rail width at 40 mm")
                self.assertEqual(checkpoint["objective"], "Review rail")
                self.assertEqual(checkpoint["status"], "legacy")
                self.assertEqual(migrated.repository_stats()["files"], 0)
                self.assertTrue({
                    "workspace_identity", "input_fingerprints_json", "run_artifacts_json", "session_id"
                } <= checkpoint_columns)
                self.assertTrue({"size", "mtime_ns"} <= file_columns)
                self.assertTrue({"workspace_manifest", "task_leases"} <= tables)
                self.assertEqual(migrated.connection.execute("PRAGMA user_version").fetchone()[0], 6)


if __name__ == "__main__":
    unittest.main()
