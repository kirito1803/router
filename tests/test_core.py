import json
import unittest
from pathlib import Path

from core.checkpoints import create_checkpoint, restore_checkpoint
from core.compiler import compile_task
from core.context import load_project
from core.context_compiler import build_context_plan
from core.errors import RouterError
from core.indexer import RepositoryIndexer
from core.router import ROUTES, validate_route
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
            store.add_memory("constraint", "Critical", "Never edit source files.")
            plan = build_context_plan(
                "Inspect the assembly", project, [], store, token_budget=1
            )
        self.assertTrue(plan.over_budget)
        self.assertTrue(any(section.name == "mandatory constraint" for section in plan.sections))
        self.assertTrue(any(section.name == "current user request" for section in plan.sections))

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
        module.write_text("class Carriage:\n    def move(self, distance):\n        return distance\n", encoding="utf-8")
        note = self.fixture.source / "notes.md"
        note.write_text("Carriage travel is 50 mm.", encoding="utf-8")
        project = load_project(self.fixture.projects, "demo")
        with SQLiteStore(project.project_dir) as store:
            indexer = RepositoryIndexer()
            first = indexer.refresh(project.source_workspace, store)
            self.assertGreaterEqual(first.changed, 2)
            self.assertGreaterEqual(first.symbols_found, 2)
            self.assertTrue(any(row["name"] == "Carriage" for row in store.symbols_for("mechanism.py")))

            second = indexer.refresh(project.source_workspace, store)
            self.assertEqual(second.changed, 0)
            self.assertEqual(second.file_reads, 0)
            self.assertGreaterEqual(second.unchanged, 2)

            module.write_text("class Carriage:\n    def move(self, distance, speed=1):\n        return distance * speed\n", encoding="utf-8")
            third = indexer.refresh(project.source_workspace, store)
            self.assertEqual(third.changed, 1)
            self.assertGreater(third.file_reads, 0)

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


if __name__ == "__main__":
    unittest.main()
