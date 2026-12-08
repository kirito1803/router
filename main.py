"""Engineering Router V0 command line."""

import argparse
import hashlib
import json
import sqlite3
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from core.checkpoints import create_checkpoint, latest_valid_checkpoint, restore_checkpoint, validate_checkpoint
from core.compiler import TaskPacket, compile_task
from core.config import AppConfig, load_config
from core.context import load_project
from core.context_compiler import ContextPlan, build_context_plan
from core.errors import RouterError
from core.executor import CodexAdapter
from core.indexer import RepositoryIndexer
from core.leases import TaskLease
from core.manifest import refresh_workspace_manifest
from core.router import ROUTES
from core.scaffold import ensure_project, initialize
from core.skills import Skill, discover_skills, select_skills
from core.store import SQLiteStore
from core.validator import load_validation, write_validation
from core.workspace import workspace_identity
from core.security import require_safe_text

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except OSError:
            pass


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local engineering task router for the Codex CLI.")
    default_config = Path(__file__).resolve().parent / "config.yaml"
    parser.add_argument("--config", default=str(default_config), help="Router YAML config path")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Create missing starter directories and project context")
    init.add_argument("--project", default="default", help="Project name to initialize")
    init.add_argument("--workspace", help="Existing source workspace directory")

    projects = commands.add_parser("projects", help="List, add, or show projects")
    projects.add_argument("action", choices=("list", "add", "show"), nargs="?", default="list")
    projects.add_argument("name", nargs="?")
    projects.add_argument("--workspace", help="Source workspace for `projects add`")

    skills = commands.add_parser("skills", help="List or show discovered SKILL.md files")
    skills.add_argument("action", choices=("list", "show"), nargs="?", default="list")
    skills.add_argument("name", nargs="?")

    for command_name, help_text in (("plan", "Compile and show a complete task packet"), ("run", "Compile and optionally execute a task")):
        task_parser = commands.add_parser(command_name, help=help_text)
        task_parser.add_argument("task", nargs="+", help="Task request")
        task_parser.add_argument("--route", choices=ROUTES, required=True)
        task_parser.add_argument("--project", default=None)
        task_parser.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only")
        task_parser.add_argument("--budget", type=int, help="Override estimated context token budget")
        task_parser.add_argument("--task-id", help="Stable task ID for exact checkpoint restoration")
        if command_name == "run":
            task_parser.add_argument("--dry-run", action="store_true", help="Print compiled task without calling Codex")

    history = commands.add_parser("history", help="List or inspect local run artifacts")
    history.add_argument("run_id", nargs="?")
    history.add_argument("--limit", type=int, default=20)

    doctor = commands.add_parser("doctor", help="Check Python, SQLite, YAML, and Codex CLI capabilities")
    doctor.add_argument("--json", action="store_true", dest="json_output")

    index = commands.add_parser("index", help="Incrementally index a project's repository")
    index.add_argument("--project", default=None)
    index.add_argument("--force", action="store_true", help="Reread and reindex every supported file")
    index.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only")
    index.add_argument("--ignore-file", help="Override the .routerignore file for this index operation")

    context = commands.add_parser("context", help="Compile context or manage durable project records")
    context.add_argument("--project", default=None)
    context.add_argument("--task", nargs="+", help="Task used to select context")
    context.add_argument("--route", choices=ROUTES, default="inspect")
    context.add_argument("--budget", type=int)
    context.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only")
    context.add_argument("--task-id", help="Include a checkpoint only for this exact task ID")
    context.add_argument("--list", action="store_true", help="List persistent context records")
    context.add_argument("--add-kind", choices=("constraint", "decision", "assumption", "module_relationship", "reference"))
    context.add_argument("--title")
    context.add_argument("--content")
    context.add_argument("--source", default="")
    context.add_argument("--approved", action="store_true")
    context.add_argument("--stable-key")
    context.add_argument("--value")
    context.add_argument("--unit")
    context.add_argument("--revision")
    context.add_argument("--supersedes", type=int)

    checkpoint = commands.add_parser("checkpoint", help="Create, list, or show durable task checkpoints")
    checkpoint.add_argument("action", choices=("create", "list", "show"))
    checkpoint.add_argument("checkpoint_id", nargs="?")
    checkpoint.add_argument("--project", default=None)
    checkpoint.add_argument("--task-id")
    checkpoint.add_argument("--objective")
    checkpoint.add_argument("--route", choices=ROUTES)
    checkpoint.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only")
    checkpoint.add_argument("--completed", action="append", default=[])
    checkpoint.add_argument("--pending", action="append", default=[])
    checkpoint.add_argument("--decision", action="append", default=[])
    checkpoint.add_argument("--assumption", action="append", default=[])
    checkpoint.add_argument("--modified-file", action="append", default=[])
    checkpoint.add_argument("--validation", action="append", default=[])
    checkpoint.add_argument("--next-action")

    resume = commands.add_parser("resume", help="Restore a checkpoint into a new Codex invocation")
    resume.add_argument("checkpoint_id")
    resume.add_argument("--project", default=None)
    resume.add_argument("--dry-run", action="store_true")
    resume.add_argument("--budget", type=int)
    resume.add_argument("--strategy", choices=("auto", "portable", "native"), help="Resume strategy override")

    usage = commands.add_parser("usage", help="Show measured and estimated run usage")
    usage.add_argument("--project", default=None)
    usage.add_argument("--limit", type=int, default=100)

    return parser


def _project_name(config: AppConfig, value: str | None) -> str:
    return value or config.default_project


def _project_path(config: AppConfig, name: str) -> Path:
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in name):
        raise RouterError("Project name may contain only letters, numbers, hyphens, and underscores.")
    return (config.projects_dir / name).resolve()


def _selected_skills(config: AppConfig, route: str, store: SQLiteStore | None = None) -> tuple[list[Skill], int]:
    discovered = discover_skills(config.skills_dir, store)
    disk_reads = sum(skill.disk_read for skill in discovered)
    return select_skills(discovered, route), disk_reads


def _build_packet(
    config: AppConfig,
    *,
    name: str,
    task: str,
    route: str,
    mode: str,
    store: SQLiteStore,
    budget: int | None = None,
    checkpoint: dict[str, Any] | None = None,
    task_id: str | None = None,
    objective: str | None = None,
) -> tuple[TaskPacket, ContextPlan]:
    effective_budget = config.default_token_budget if budget is None else budget
    if effective_budget < 1:
        raise RouterError("Context token budget must be a positive integer.")
    started = time.perf_counter()
    require_safe_text(task, "user task")
    project = load_project(config.projects_dir, name, store)
    workspace = project.source_workspace if mode == "read-only" else project.write_workspace
    if workspace is None:
        raise RouterError("Workspace-write requires write_workspace in project.yaml.")
    index_result = RepositoryIndexer().refresh(
        workspace,
        store,
        exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
        ignore_file=config.routerignore_file,
    )
    skills, skill_disk_reads = _selected_skills(config, route, store)
    if checkpoint is None:
        checkpoint = latest_valid_checkpoint(store, task_id)
    if checkpoint and task_id and task.strip() != checkpoint["objective"].strip():
        raise RouterError("This task ID is already bound to a different objective; use the original task objective to resume it.")
    revision = index_result.git_revision
    context_plan = build_context_plan(
        task,
        project,
        skills,
        store,
        token_budget=effective_budget,
        checkpoint=checkpoint,
        router_file_reads=(
            project.files_read + skill_disk_reads + index_result.file_reads + index_result.hashes_calculated
        ),
        workspace_identity=index_result.workspace_identity,
        module_aliases=config.module_aliases,
        workspace_revision=revision,
    )
    context_plan = replace(context_plan, preparation_seconds=time.perf_counter() - started)
    dependency_fingerprints: dict[str, str] = {}
    for document in project.documents:
        dependency_fingerprints[str(document.path.resolve())] = (
            "text:" + hashlib.sha256(document.content.encode("utf-8")).hexdigest()
        )
    for skill in skills:
        dependency_fingerprints[str(skill.path.resolve())] = (
            "text:" + hashlib.sha256(skill.content.encode("utf-8")).hexdigest()
        )
    for reference in context_plan.references:
        reference_path = reference.get("path", "").split("#L", 1)[0]
        candidate = Path(reference_path)
        if candidate.is_absolute():
            continue
        indexed_path = f"{index_result.workspace_identity}::{reference_path}"
        indexed = store.indexed_file(indexed_path)
        if indexed and indexed.get("sha256"):
            dependency_fingerprints[str((workspace / reference_path).resolve())] = indexed["sha256"]
    packet = compile_task(
        task,
        route,
        mode,
        project,
        skills,
        context_plan=context_plan,
        token_budget=effective_budget,
        task_id=task_id,
        objective=objective or (checkpoint["objective"] if checkpoint else task),
        workspace_identity=index_result.workspace_identity,
        workspace_revision=revision,
        dependency_fingerprints=dependency_fingerprints,
    )
    return packet, context_plan


def _print_packet(packet: TaskPacket) -> None:
    print(_json(packet.to_dict()))


def _auto_checkpoint(
    store: SQLiteStore,
    packet: TaskPacket,
    run_id: str,
    run_dir: Path,
    status: str,
    returncode: int | None,
    error: str | None,
    *,
    session_id: str | None = None,
    previous: dict[str, Any] | None = None,
    observed_changes: dict[str, set[str]] | None = None,
    exclude_paths: tuple[Path, ...] = (),
) -> str:
    store.update_task_status(packet.task_id, status, run_id)
    detail = error or f"Codex process status: {status} (return code {returncode})."
    prior_files = previous.get("modified_files", []) if previous else []
    workspace = Path(packet.workspace).resolve()
    scan = refresh_workspace_manifest(workspace, store, exclude_paths=exclude_paths)
    if observed_changes is not None:
        for action, paths in (("created", scan.created), ("modified", scan.modified), ("deleted", scan.deleted)):
            for path in paths:
                observed_changes.setdefault(path, set()).add(action)
    changed_files = set(observed_changes or {})
    modified = sorted(set(prior_files) | changed_files)
    pending = list(previous.get("pending", [])) if previous else []
    if not pending:
        pending = ["Review the saved Codex output and validate the engineering result."]
    completed = list(previous.get("completed", [])) if previous else []
    decisions = list(previous.get("decisions", [])) if previous else []
    assumptions = list(previous.get("assumptions", [])) if previous else []
    if error:
        assumption = "The Codex attempt did not complete successfully; no new engineering progress is inferred."
    else:
        assumption = "No additional engineering steps are inferred from process output."
    if assumption not in assumptions:
        assumptions.append(assumption)
    dependencies = dict(previous.get("dependency_fingerprints", {})) if previous else {}
    inputs = dict(previous.get("input_fingerprints", {})) if previous else {}
    for path, fingerprint in packet.dependency_fingerprints.items():
        candidate = Path(path).expanduser().resolve()
        if workspace == candidate or workspace in candidate.parents:
            inputs.setdefault(candidate.relative_to(workspace).as_posix(), fingerprint)
        else:
            dependencies.setdefault(str(candidate), fingerprint)
    for external_path in [*packet.project_context_files, *(item.get("path", "") for item in packet.skills)]:
        candidate = Path(external_path).expanduser()
        if candidate.is_absolute() and candidate.resolve().is_file():
            dependencies.setdefault(str(candidate.resolve()), None)
    for reference in packet.context_references:
        reference_path = reference.get("path", "").split("#L", 1)[0]
        candidate = Path(reference_path)
        if candidate.is_absolute():
            if candidate.resolve().is_file():
                dependencies.setdefault(str(candidate.resolve()), None)
            continue
        full_path = (workspace / candidate).resolve()
        if workspace in full_path.parents and full_path.is_file():
            dependencies.setdefault(str(full_path), None)
    artifact_paths = list(previous.get("run_artifacts", [])) if previous else []
    artifact_paths.extend([
        str(run_dir), str(run_dir / "task.json"), str(run_dir / "packet.json"),
        str(run_dir / "context_references.json"), str(run_dir / "events.jsonl"),
        str(run_dir / "stdout.jsonl"), str(run_dir / "stderr.txt"),
        str(run_dir / "partial_output.txt"), str(run_dir / "output.txt"),
        str(run_dir / "usage.json"), str(run_dir / "validation.json"),
        str(run_dir / "workspace_changes.json"),
    ])
    for optional_artifact in ("handoff.json", "handoff_validation.json"):
        if (run_dir / optional_artifact).is_file():
            artifact_paths.append(str(run_dir / optional_artifact))
    checkpoint = create_checkpoint(
        store,
        workspace,
        project=packet.project,
        task_id=packet.task_id,
        objective=packet.objective,
        route=packet.route,
        mode=packet.mode,
        completed=completed,
        pending=pending,
        decisions=decisions,
        assumptions=assumptions,
        modified_files=modified,
        validation_results=(list(previous.get("validation_results", [])) if previous else []) + [detail],
        next_action=(previous.get("next_action") if previous else "Review the saved Codex output and validate the engineering result."),
        dependency_fingerprints=dependencies,
        input_fingerprints=inputs,
        prior_checkpoint_fingerprints=(
            previous.get("checkpoint_fingerprints", previous.get("file_hashes", {})) if previous else None
        ),
        prior_checkpoint_metadata=previous.get("checkpoint_file_metadata") if previous else None,
        force_rehash_files=set(scan.modified),
        run_artifacts=list(dict.fromkeys(artifact_paths)),
        status=status,
        session_id=session_id,
    )
    (run_dir / "workspace_changes.json").write_text(
        _json({
            "created": list(scan.created),
            "modified": list(scan.modified),
            "deleted": list(scan.deleted),
            "run_changes": {path: sorted(actions) for path, actions in sorted((observed_changes or {}).items())},
            "files_scanned": scan.files_scanned,
            "scan_duration_seconds": scan.scan_duration_seconds,
            "hashes_calculated": scan.hashes_calculated,
        }),
        encoding="utf-8",
    )
    return checkpoint["id"]


def _handle_init(args: argparse.Namespace, config_path: Path) -> int:
    root = config_path.parent.resolve()
    created = initialize(root, config_path, args.project, args.workspace)
    print(f"Initialized project {args.project!r} at {_project_path(load_config(config_path), args.project)}")
    if created:
        print("Created missing files:")
        for path in created:
            print(f"  {path}")
    else:
        print("No files needed creation; existing project context was preserved.")
    return 0


def _handle_projects(args: argparse.Namespace, config: AppConfig) -> int:
    if args.action == "list":
        names = sorted(
            child.name for child in config.projects_dir.iterdir()
            if child.is_dir() and (child / "project.yaml").is_file()
        ) if config.projects_dir.exists() else []
        print("\n".join(names) if names else "No projects. Use `python main.py projects add NAME`.")
        return 0
    if not args.name:
        raise RouterError(f"projects {args.action} requires a project name.")
    if args.action == "add":
        project_dir, created = ensure_project(config.projects_dir, config.root, args.name, args.workspace)
        print(f"Project: {project_dir}")
        for path in created:
            print(f"Created: {path}")
        if not created:
            print("Existing project files preserved.")
        return 0
    project = load_project(config.projects_dir, args.name)
    print(_json({
        "name": project.name,
        "project_dir": project.project_dir,
        "workspace": project.source_workspace,
        "write_workspace": project.write_workspace,
        "metadata": project.metadata,
        "context_references": [doc.relative_path for doc in project.documents],
    }))
    return 0


def _handle_skills(args: argparse.Namespace, config: AppConfig) -> int:
    skills = discover_skills(config.skills_dir)
    if args.action == "show":
        if not args.name:
            raise RouterError("skills show requires a name.")
        matches = [skill for skill in skills if skill.name.lower() == args.name.lower() or skill.path.parent.name == args.name]
        if not matches:
            raise RouterError(f"Skill not found: {args.name}")
        print("\n\n".join(skill.content for skill in matches))
        return 0
    for skill in skills:
        print(f"{skill.name} [{', '.join(skill.routes)}] - {skill.description}")
    if not skills:
        print("No SKILL.md files found.")
    return 0


def _handle_plan_or_run(args: argparse.Namespace, config: AppConfig, *, execute: bool) -> int:
    name = _project_name(config, args.project)
    with SQLiteStore(_project_path(config, name)) as store:
        packet, _ = _build_packet(
            config,
            name=name,
            task=" ".join(args.task),
            route=args.route,
            mode=args.mode,
            store=store,
            budget=args.budget,
            task_id=args.task_id,
        )
        if not execute or args.dry_run:
            _print_packet(packet)
            return 0
        with TaskLease(store, packet.task_id) as lease:
            store.ensure_task({
                "task_id": packet.task_id, "project": packet.project, "objective": packet.objective,
                "route": packet.route, "mode": packet.mode, "workspace": packet.workspace,
                "workspace_identity": packet.workspace_identity,
            })
            refresh_workspace_manifest(
                Path(packet.workspace), store,
                exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            )
            previous = latest_valid_checkpoint(store, packet.task_id)
            observed_changes: dict[str, set[str]] = {}

            def periodic_checkpoint(run_id: str, run_dir: Path, status: str, session_id: str | None) -> None:
                nonlocal previous
                checkpoint_id = _auto_checkpoint(
                    store, packet, run_id, run_dir, status, None, None,
                    session_id=session_id, previous=previous, observed_changes=observed_changes,
                    exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
                )
                previous = store.get_checkpoint(checkpoint_id)

            result = CodexAdapter(config.codex_executable, config.codex_model).execute(
                packet, config.runs_dir, store, checkpoint_callback=periodic_checkpoint,
                session_strategy=config.codex_session_strategy, ownership_check=lease.assert_owned,
            )
            report = write_validation(result)
            checkpoint_id = _auto_checkpoint(
                store, packet, result.run_id, result.run_dir, result.status, result.returncode,
                result.error, session_id=result.session_id if result.native_resumable else None, previous=previous,
                observed_changes=observed_changes,
                exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            )
            store.update_task_status(packet.task_id, result.status, result.run_id)
        print(f"Run: {result.run_id}")
        print(f"Task ID: {packet.task_id}")
        print(f"Checkpoint: {checkpoint_id}")
        print(f"Artifacts: {result.run_dir}")
        print(f"Validation: {report['status']} (process/artifact checks only)")
        if result.error:
            print(f"Error: {result.error}", file=sys.stderr)
        if result.output:
            print("\n--- Codex output ---\n" + result.output)
        return 0 if result.returncode == 0 and result.error is None else 1


def _handle_history(args: argparse.Namespace, config: AppConfig) -> int:
    if not config.runs_dir.is_dir():
        print("No runs found.")
        return 0
    if args.run_id:
        if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in args.run_id):
            raise RouterError("Run ID may contain only letters, numbers, hyphens, and underscores.")
        run_dir = config.runs_dir / args.run_id
        if not run_dir.is_dir():
            raise RouterError(f"Run not found: {args.run_id}")
        data: dict[str, Any] = {"run_id": args.run_id, "files": sorted(path.name for path in run_dir.iterdir())}
        for filename in ("task.json", "validation.json", "usage.json"):
            path = run_dir / filename
            if path.is_file():
                data[filename.removesuffix(".json")] = json.loads(path.read_text(encoding="utf-8"))
        output = run_dir / "output.txt"
        if output.is_file():
            data["output"] = output.read_text(encoding="utf-8", errors="replace")
        error = run_dir / "error.txt"
        if error.is_file():
            data["error"] = error.read_text(encoding="utf-8", errors="replace")
        print(_json(data))
        return 0
    run_dirs = sorted((path for path in config.runs_dir.iterdir() if path.is_dir()), reverse=True)[: max(args.limit, 0)]
    for run_dir in run_dirs:
        task_path = run_dir / "task.json"
        task = json.loads(task_path.read_text(encoding="utf-8")) if task_path.is_file() else {}
        validation = load_validation(run_dir) or {}
        usage_path = run_dir / "usage.json"
        usage = json.loads(usage_path.read_text(encoding="utf-8")) if usage_path.is_file() else {}
        status = usage.get("execution_status", validation.get("status", "incomplete"))
        print(f"{run_dir.name} | {status} | {task.get('project', '?')} | {task.get('route', '?')} | {task.get('user_task', '')}")
    if not run_dirs:
        print("No runs found.")
    return 0


def _handle_doctor(config: AppConfig, json_output: bool) -> int:
    capabilities = CodexAdapter(config.codex_executable, config.codex_model).inspect()
    with tempfile.TemporaryDirectory(prefix="router-doctor-") as temporary:
        try:
            with SQLiteStore(Path(temporary) / "probe") as store:
                fts_available = store.fts_available
        except OSError:
            fts_available = False
    report = {
        "python_version": sys.version.split()[0],
        "python_supported": sys.version_info >= (3, 11),
        "pyyaml_available": yaml.__version__,
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_fts5_available": fts_available,
        "codex": capabilities.to_dict(),
        "codex_model": config.codex_model or "Codex CLI configured default",
        "configuration": str(config.root / "config.yaml"),
        "projects_dir": str(config.projects_dir),
        "skills_dir": str(config.skills_dir),
        "runs_dir": str(config.runs_dir),
    }
    if json_output:
        print(_json(report))
    else:
        print(f"Python {report['python_version']}: {'ok' if report['python_supported'] else 'requires 3.11+'}")
        print(f"PyYAML {yaml.__version__}: ok")
        print(f"SQLite {sqlite3.sqlite_version}, FTS5: {'available' if fts_available else 'unavailable (lexical fallback)'}")
        print(f"Codex {capabilities.version or 'unavailable'}: {'ready' if capabilities.available else 'not ready'}")
        print(f"Native resume with current workspace and sandbox: {'yes' if capabilities.native_resume_compatible else 'no'}")
        for option, available in capabilities.options.items():
            print(f"  {option}: {'yes' if available else 'no'}")
        for option, available in (capabilities.resume_options or {}).items():
            print(f"  resume {option}: {'yes' if available else 'no'}")
        if capabilities.detail:
            print(f"  detail: {capabilities.detail}")
    return 0 if report["python_supported"] and capabilities.available else 1


def _handle_index(args: argparse.Namespace, config: AppConfig) -> int:
    name = _project_name(config, args.project)
    project = load_project(config.projects_dir, name)
    with SQLiteStore(project.project_dir) as store:
        workspace = project.source_workspace if args.mode == "read-only" else project.write_workspace
        if workspace is None:
            raise RouterError("Workspace-write indexing requires write_workspace in project.yaml.")
        result = RepositoryIndexer().refresh(
            workspace,
            store,
            force=args.force,
            exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            ignore_file=Path(args.ignore_file).expanduser().resolve() if args.ignore_file else config.routerignore_file,
        )
        print(_json(result.to_dict()))
    return 0


def _handle_context(args: argparse.Namespace, config: AppConfig) -> int:
    name = _project_name(config, args.project)
    effective_budget = config.default_token_budget if args.budget is None else args.budget
    if effective_budget < 1:
        raise RouterError("Context token budget must be a positive integer.")
    with SQLiteStore(_project_path(config, name)) as store:
        project = load_project(config.projects_dir, name, store)
        if args.add_kind:
            if not args.title or args.content is None:
                raise RouterError("context --add-kind requires --title and --content.")
            record_id = store.add_memory(
                args.add_kind, args.title, args.content, args.source, args.approved,
                stable_key=args.stable_key, value=args.value, unit=args.unit, revision=args.revision,
                supersedes_id=args.supersedes,
            )
            print(f"Added {args.add_kind} record {record_id} to local project memory.")
            return 0
        if args.list:
            print(_json(store.list_memory()))
            return 0
        if not args.task:
            raise RouterError("context requires --task, --list, or --add-kind.")
        task = " ".join(args.task)
        require_safe_text(task, "context request")
        workspace = project.source_workspace if args.mode == "read-only" else project.write_workspace
        if workspace is None:
            raise RouterError("Workspace-write context requires write_workspace in project.yaml.")
        index_result = RepositoryIndexer().refresh(
            workspace, store,
            exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            ignore_file=config.routerignore_file,
        )
        skills, skill_disk_reads = _selected_skills(config, args.route, store)
        checkpoint = latest_valid_checkpoint(store, args.task_id)
        plan = build_context_plan(
            task, project, skills, store,
            token_budget=effective_budget,
            checkpoint=checkpoint,
            router_file_reads=(
                project.files_read + skill_disk_reads + index_result.file_reads + index_result.hashes_calculated
            ),
            workspace_identity=index_result.workspace_identity,
            module_aliases=config.module_aliases,
            workspace_revision=index_result.git_revision,
        )
        print(_json(plan.to_dict()))
    return 0


def _handle_checkpoint(args: argparse.Namespace, config: AppConfig) -> int:
    name = _project_name(config, args.project)
    with SQLiteStore(_project_path(config, name)) as store:
        if args.action == "list":
            checkpoints = store.list_checkpoints()
            for checkpoint in checkpoints:
                valid, issues = validate_checkpoint(checkpoint)
                checkpoint["valid"] = valid
                checkpoint["validation_issues"] = issues
            print(_json(checkpoints))
            return 0
        if args.action == "show":
            if not args.checkpoint_id:
                raise RouterError("checkpoint show requires a checkpoint ID.")
            checkpoint = store.get_checkpoint(args.checkpoint_id)
            if not checkpoint:
                raise RouterError(f"Checkpoint not found: {args.checkpoint_id}")
            valid, issues = validate_checkpoint(checkpoint)
            checkpoint["valid"] = valid
            checkpoint["validation_issues"] = issues
            print(_json(checkpoint))
            return 0

        required = {
            "task-id": args.task_id,
            "objective": args.objective,
            "route": args.route,
            "next-action": args.next_action,
        }
        missing = [key for key, value in required.items() if not value]
        if missing:
            raise RouterError("checkpoint create requires: " + ", ".join("--" + key for key in missing))
        project = load_project(config.projects_dir, name, store)
        if args.mode == "workspace-write":
            if project.write_workspace is None:
                raise RouterError("Workspace-write checkpoint requires write_workspace in project.yaml.")
            workspace = project.write_workspace
        else:
            workspace = project.source_workspace
        checkpoint = create_checkpoint(
            store,
            workspace,
            project=name,
            task_id=args.task_id,
            objective=args.objective,
            route=args.route,
            mode=args.mode,
            completed=args.completed,
            pending=args.pending,
            decisions=args.decision,
            assumptions=args.assumption,
            modified_files=args.modified_file,
            validation_results=args.validation,
            next_action=args.next_action,
        )
        print(_json(checkpoint))
        return 0


def _handle_resume(args: argparse.Namespace, config: AppConfig) -> int:
    name = _project_name(config, args.project)
    with SQLiteStore(_project_path(config, name)) as store:
        checkpoint = restore_checkpoint(store, args.checkpoint_id)
        project = load_project(config.projects_dir, name, store)
        expected_workspace = project.source_workspace if checkpoint["mode"] == "read-only" else project.write_workspace
        if expected_workspace is None or Path(checkpoint["workspace"]).resolve() != expected_workspace.resolve():
            raise RouterError("Checkpoint workspace differs from current project.yaml; restore that workspace configuration first.")
        task = checkpoint["objective"]
        packet, _ = _build_packet(
            config,
            name=name,
            task=task,
            route=checkpoint["route"],
            mode=checkpoint["mode"],
            store=store,
            budget=args.budget,
            checkpoint=checkpoint,
            task_id=checkpoint["task_id"],
            objective=checkpoint["objective"],
        )
        if args.dry_run:
            _print_packet(packet)
            return 0
        with TaskLease(store, packet.task_id) as lease:
            store.ensure_task({
                "task_id": packet.task_id, "project": packet.project, "objective": packet.objective,
                "route": packet.route, "mode": packet.mode, "workspace": packet.workspace,
                "workspace_identity": packet.workspace_identity,
            })
            refresh_workspace_manifest(
                Path(packet.workspace), store,
                exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            )
            observed_changes: dict[str, set[str]] = {}

            def periodic_checkpoint(run_id: str, run_dir: Path, status: str, session_id: str | None) -> None:
                nonlocal checkpoint
                checkpoint_id = _auto_checkpoint(
                    store, packet, run_id, run_dir, status, None, None,
                    session_id=session_id, previous=checkpoint, observed_changes=observed_changes,
                    exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
                )
                checkpoint = store.get_checkpoint(checkpoint_id)

            result = CodexAdapter(config.codex_executable, config.codex_model).execute(
                packet, config.runs_dir, store, checkpoint_callback=periodic_checkpoint,
                session_strategy=args.strategy or config.codex_session_strategy,
                resume_session_id=checkpoint.get("session_id"),
                resume_requested=True,
                ownership_check=lease.assert_owned,
            )
            report = write_validation(result)
            next_checkpoint_id = _auto_checkpoint(
                store, packet, result.run_id, result.run_dir, result.status, result.returncode,
                result.error, session_id=result.session_id if result.native_resumable else None, previous=checkpoint,
                observed_changes=observed_changes,
                exclude_paths=(config.projects_dir, config.runs_dir, config.skills_dir),
            )
            store.update_task_status(packet.task_id, result.status, result.run_id)
        print(f"Resumed checkpoint {checkpoint['id']} in new run {result.run_id}")
        print(f"Task ID: {packet.task_id}")
        print(f"Checkpoint: {next_checkpoint_id}")
        print(f"Artifacts: {result.run_dir}")
        print(f"Validation: {report['status']} (process/artifact checks only)")
        if result.error:
            print(f"Error: {result.error}", file=sys.stderr)
        if result.output:
            print("\n--- Codex output ---\n" + result.output)
        return 0 if result.returncode == 0 and result.error is None else 1


def _handle_usage(args: argparse.Namespace, config: AppConfig) -> int:
    name = _project_name(config, args.project)
    with SQLiteStore(_project_path(config, name)) as store:
        records = store.list_usage(args.limit)
    for record in records:
        metrics = record["metrics"]
        print(f"{record['run_id']} ({record['created_at']})")
        for key in (
            "execution_status", "input_tokens", "cached_input_tokens", "output_tokens", "estimated_input_tokens",
            "estimated_context_tokens", "execution_duration_seconds", "context_preparation_seconds",
            "router_file_reads", "codex_file_reads", "adapter_retries", "codex_internal_retries",
        ):
            if key in metrics:
                item = metrics[key]
                print(f"  {key}: {item['value']} [{item['status']}; {item['source']}]")
    if not records:
        print("No usage records.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_path = Path(args.config).expanduser().resolve()
    try:
        if args.command == "init":
            return _handle_init(args, config_path)
        config = load_config(config_path)
        handlers = {
            "projects": lambda: _handle_projects(args, config),
            "skills": lambda: _handle_skills(args, config),
            "plan": lambda: _handle_plan_or_run(args, config, execute=False),
            "run": lambda: _handle_plan_or_run(args, config, execute=True),
            "history": lambda: _handle_history(args, config),
            "doctor": lambda: _handle_doctor(config, args.json_output),
            "index": lambda: _handle_index(args, config),
            "context": lambda: _handle_context(args, config),
            "checkpoint": lambda: _handle_checkpoint(args, config),
            "resume": lambda: _handle_resume(args, config),
            "usage": lambda: _handle_usage(args, config),
        }
        return handlers[args.command]()
    except (RouterError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Create a checkpoint before resuming if task state changed.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
