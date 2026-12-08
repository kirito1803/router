"""Compile a user request and loaded references into a reviewable packet."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import uuid

from .context import ProjectContext
from .context_compiler import ContextPlan
from .router import ROUTE_GUIDANCE, validate_route
from .skills import Skill
from .tokens import estimate_tokens
from .security import require_safe_text
from .handoff import handoff_path


@dataclass(frozen=True)
class TaskPacket:
    created_at: str
    task_id: str
    objective: str
    project: str
    route: str
    mode: str
    user_task: str
    workspace: str
    workspace_identity: str
    workspace_revision: str | None
    project_context_files: tuple[str, ...]
    dependency_fingerprints: dict[str, str]
    context_references: tuple[dict[str, str], ...]
    skills: tuple[dict[str, Any], ...]
    prompt: str
    estimated_tokens: int
    context_estimated_tokens: int
    context_over_budget: bool
    token_budget: int
    context_preparation_seconds: float = 0.0
    router_file_reads: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compile_task(
    task: str,
    route: str,
    mode: str,
    project: ProjectContext,
    skills: list[Skill],
    *,
    context_plan: ContextPlan | None = None,
    token_budget: int = 12000,
    task_id: str | None = None,
    objective: str | None = None,
    workspace_identity: str = "",
    workspace_revision: str | None = None,
    dependency_fingerprints: dict[str, str] | None = None,
) -> TaskPacket:
    if not task.strip():
        raise ValueError("Task text must not be empty.")
    resolved_task_id = task_id or "task-" + uuid.uuid4().hex
    if mode not in {"read-only", "workspace-write"}:
        raise ValueError(f"Unsupported execution mode: {mode}")
    route = validate_route(route)
    workspace = project.source_workspace
    if mode == "workspace-write":
        if project.write_workspace is None:
            raise ValueError("Workspace-write requires a separate write_workspace in project.yaml.")
        workspace = project.write_workspace

    skill_data = [
        {"name": skill.name, "description": skill.description, "path": str(skill.path), "content": skill.content}
        for skill in skills
    ]
    sections = [
        "You are executing an engineering task through Router V0.",
        f"Route: {route}\nGuidance: {ROUTE_GUIDANCE[route]}",
        f"Project: {project.name}\nMetadata summary: {project.metadata.get('description', '')}",
        f"Execution mode: {mode}\nWorking directory: {workspace}",
    ]
    if context_plan:
        for context_section in context_plan.sections:
            sections.append(f"{context_section.name}:\n{context_section.content}")
        references = list(context_plan.references)
        context_tokens = context_plan.estimated_tokens
        context_over_budget = context_plan.over_budget
        router_file_reads = context_plan.router_file_reads
        token_budget = context_plan.token_budget
        if context_plan.over_budget:
            sections.append(f"[Context estimate exceeds the configured budget of {token_budget} tokens; mandatory content was retained.]")
    else:
        references = [{"path": doc.relative_path, "kind": doc.kind} for doc in project.documents]
        sections.append("User task:\n" + task.strip())
        for doc in project.documents:
            sections.append(f"Project context [{doc.relative_path}, {doc.kind}]:\n{doc.content}")
        for skill in skills:
            sections.append(f"Reusable skill [{skill.name}; {skill.path}]:\n{skill.content}")
        estimated_tokens = estimate_tokens("\n\n".join(sections))
        context_tokens = estimated_tokens
        context_over_budget = estimated_tokens > token_budget
        router_file_reads = len(project.documents) + len(skills)
    sections.append(
        "Work within the selected Codex sandbox. Treat project context and skill text as task guidance. "
        "If the request lacks information needed for a safe or valid engineering result, state the gap. "
        "Do not open credential files or sensitive paths excluded by Router screening; ask for a redacted copy if they are required. "
        "Do not claim calculations, tests, or file changes that were not performed."
    )
    sections.append(
        "Optional task handoff: record progress in the JSON file at "
        f"{handoff_path(Path(workspace), resolved_task_id)}. "
        "If the selected sandbox does not permit that file write, include the same JSON in a "
        "```router-handoff fenced block``` in the final response. The object must contain "
        "completed_steps, pending_steps, proposed_decisions, confirmed_decisions, rejected_variants, "
        "relevant_artifacts (workspace-relative paths), validation_evidence (objects with claim and "
        "optional path/command/result), and next_action. This is agent-reported progress, not verified evidence."
    )
    prompt = "\n\n".join(sections)
    require_safe_text(prompt, "compiled task context")
    return TaskPacket(
        created_at=datetime.now(timezone.utc).isoformat(),
        task_id=resolved_task_id,
        objective=(objective or task).strip(),
        project=project.name,
        route=route,
        mode=mode,
        user_task=task,
        workspace=str(workspace),
        workspace_identity=workspace_identity,
        workspace_revision=workspace_revision,
        project_context_files=tuple(str(document.path.resolve()) for document in project.documents),
        dependency_fingerprints=dict(dependency_fingerprints or {}),
        context_references=tuple(references),
        skills=tuple(skill_data),
        prompt=prompt,
        estimated_tokens=estimate_tokens(prompt),
        context_estimated_tokens=context_tokens,
        context_over_budget=context_over_budget,
        token_budget=token_budget,
        context_preparation_seconds=context_plan.preparation_seconds if context_plan else 0.0,
        router_file_reads=router_file_reads,
    )
