"""Build a small, task-specific context packet under an estimated token budget."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any
import time

from .checkpoints import checkpoint_context
from .context import ProjectContext
from .skills import Skill
from .store import SQLiteStore
from .tokens import estimate_tokens

STOP_WORDS = {
    "about", "after", "also", "and", "are", "for", "from", "have", "into", "need", "that", "the",
    "this", "with", "you", "your", "task", "please", "using", "work", "what", "when", "where",
    "của", "cho", "với", "trong", "các", "những", "này", "đó", "và", "là", "một", "được",
    "từ", "theo", "khi", "nào", "nên", "cần", "hãy", "giúp", "kiểm", "tra",
}
SHORT_ENGINEERING_TERMS = {"ốc", "trục", "vít", "ổ", "ray", "bạc", "đai", "cữ"}


@dataclass(frozen=True)
class ContextSection:
    name: str
    content: str
    priority: int
    reference: str = ""


@dataclass(frozen=True)
class ContextPlan:
    sections: tuple[ContextSection, ...]
    references: tuple[dict[str, str], ...]
    estimated_tokens: int
    token_budget: int
    over_budget: bool
    router_file_reads: int
    preparation_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sections": [section.__dict__ for section in self.sections],
            "references": list(self.references),
            "estimated_tokens": self.estimated_tokens,
            "token_budget": self.token_budget,
            "over_budget": self.over_budget,
            "router_file_reads": self.router_file_reads,
            "preparation_seconds": self.preparation_seconds,
            "estimate_method": "characters divided by four; approximate only",
        }


def _tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return [
        term for term in re.findall(r"[\w]+", normalized, flags=re.UNICODE)
        if len(term) >= 3 or term in SHORT_ENGINEERING_TERMS
    ]


def terms_for(text: str, module_aliases: dict[str, tuple[str, ...]] | None = None) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms = list(dict.fromkeys(_tokens(text)))
    for canonical, aliases in (module_aliases or {}).items():
        group = [canonical, *aliases]
        normalized_group = [unicodedata.normalize("NFKC", item).casefold() for item in group]
        if any(alias and alias in normalized for alias in normalized_group):
            for name in group:
                terms.extend(_tokens(name))
    return list(dict.fromkeys(term for term in terms if term not in STOP_WORDS))[:60]


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(f"- {item}" if not isinstance(item, dict) else f"- {item!r}" for item in value)
    if isinstance(value, dict):
        return "\n".join(f"- {key}: {item}" for key, item in value.items())
    return ""


def _score(text: str, terms: list[str]) -> int:
    lowered = text.lower()
    return sum(lowered.count(term) for term in terms)


def _memory_content(record: dict[str, Any]) -> str:
    approved = record.get("approval_state") or ("approved" if record["approved"] else "unconfirmed")
    source = f"\nSource: {record['source_ref']}" if record["source_ref"] else ""
    key = f"\nStable key: {record['stable_key']}" if record.get("stable_key") else ""
    value = ""
    if record.get("value") is not None:
        value = f"\nValue: {record['value']} {record.get('unit') or ''}".rstrip()
    revision = f"\nRevision: {record['revision']}" if record.get("revision") else ""
    if record.get("superseded_by") is not None:
        revision += f"\nSuperseded by record: {record['superseded_by']}"
    return f"{record['title']} ({approved}){key}{value}\n{record['content']}{source}{revision}"


def _repository_sections(result: dict[str, Any], store: SQLiteStore, terms: list[str]) -> list[tuple[int, ContextSection]]:
    content = result["content"]
    lines = content.splitlines()
    index_path = result.get("index_path", result["path"])
    indexed = store.indexed_file(index_path) or {}
    symbols = store.symbols_for(index_path)
    if indexed.get("kind") == "python" and symbols:
        ranked: list[tuple[int, ContextSection]] = []
        for symbol in symbols:
            start = max(1, symbol.get("start_line") or symbol["line"])
            end = max(start, symbol.get("end_line") or start)
            excerpt = "\n".join(lines[start - 1:end])
            qualified = symbol.get("qualified_name") or symbol["name"]
            dependencies = symbol.get("dependencies", [])
            heading = (
                f"{symbol['kind']} {qualified}({symbol['signature']}) "
                f"at lines {start}-{end}"
            )
            if dependencies:
                heading += "\nDependencies: " + ", ".join(dependencies)
            score = _score(heading + " " + excerpt, terms)
            if score:
                ranked.append(
                    (score, ContextSection("indexed Python symbol", heading + "\n" + excerpt, 5,
                                           f"{result['path']}#L{start}-L{end}"))
                )
        return sorted(ranked, key=lambda item: (-item[0], item[1].reference))[:4]

    matching = [index for index, line in enumerate(lines) if any(term in line.casefold() for term in terms)]
    selected: set[int] = set()
    for index in matching[:8]:
        selected.update(range(max(0, index - 2), min(len(lines), index + 3)))
    if not selected:
        return []
    excerpt = "\n".join(f"{line_number + 1}: {lines[line_number]}" for line_number in sorted(selected))
    score = _score(result["path"] + " " + excerpt, terms)
    if not score:
        return []
    first, last = min(selected) + 1, max(selected) + 1
    return [(score, ContextSection("indexed repository excerpt", excerpt, 5,
                                   f"{result['path']}#L{first}-L{last}"))]


def build_context_plan(
    task: str,
    project: ProjectContext,
    skills: list[Skill],
    store: SQLiteStore,
    *,
    token_budget: int,
    checkpoint: dict[str, Any] | None = None,
    router_file_reads: int | None = None,
    workspace_identity: str | None = None,
    module_aliases: dict[str, tuple[str, ...]] | None = None,
    workspace_revision: str | None = None,
) -> ContextPlan:
    started = time.perf_counter()
    terms = terms_for(task, module_aliases)
    required: list[ContextSection] = []
    optional: list[tuple[int, int, ContextSection]] = []

    for record in store.list_memory("constraint", include_superseded=True):
        current_revision = workspace_revision
        revision_valid = not record.get("revision") or record.get("revision") == current_revision
        is_active_approved = (
            record.get("superseded_by") is None
            and record.get("approved")
            and record.get("approval_state", "approved" if record.get("approved") else "unconfirmed") == "approved"
            and revision_valid
        )
        if is_active_approved:
            required.append(ContextSection("mandatory approved constraint", _memory_content(record), 1, f"memory:{record['id']}"))
        else:
            content = _memory_content(record)
            score = _score(record["title"] + " " + content, terms)
            if score:
                if record.get("superseded_by") is not None:
                    label = "historical superseded constraint"
                elif not revision_valid:
                    label = "revision-mismatched constraint for review"
                else:
                    label = "unconfirmed constraint for review"
                optional.append((6, score, ContextSection(label, content, 6, f"memory:{record['id']}")))
    yaml_constraints = _text(project.metadata.get("constraints"))
    if yaml_constraints:
        required.append(ContextSection("project YAML constraints", yaml_constraints, 1, "project.yaml:constraints"))

    required.append(ContextSection("current user request", task.strip(), 2, "user request"))
    if checkpoint:
        required.append(
            ContextSection(
                f"latest valid checkpoint: {checkpoint['id']}", checkpoint_context(checkpoint), 3,
                f"checkpoint:{checkpoint['id']}",
            )
        )
    for skill in skills:
        required.append(
            ContextSection(
                f"skill: {skill.name}",
                f"{skill.description}\n\n{skill.content}",
                4,
                str(skill.path),
            )
        )

    for doc in project.documents:
        if doc.path.name == "project.yaml":
            continue
        score = _score(doc.content + " " + doc.relative_path, terms)
        if score:
            optional.append((5, score, ContextSection("project file", doc.content, 5, doc.relative_path)))
    for result in store.search_repository(terms, limit=30, workspace_identity=workspace_identity):
        optional.extend((5, score, section) for score, section in _repository_sections(result, store, terms))

    for record in store.list_memory(include_superseded=True):
        if record["kind"] in {"constraint"}:
            continue
        content = _memory_content(record)
        score = _score(record["title"] + " " + content, terms)
        if score:
            optional.append((6, score, ContextSection(f"historical {record['kind']}", content, 6, f"memory:{record['id']}")))

    sections = list(required)
    used = sum(estimate_tokens(section.content) for section in required)
    optional.sort(key=lambda item: (item[0], -item[1], item[2].reference))
    for _, score, section in optional:
        if score <= 0 or any(existing.reference == section.reference for existing in sections):
            continue
        cost = estimate_tokens(section.content)
        if used + cost <= token_budget:
            sections.append(section)
            used += cost

    references = tuple(
        {"path": section.reference, "kind": section.name} for section in sections if section.reference
    )
    return ContextPlan(
        sections=tuple(sections),
        references=references,
        estimated_tokens=used,
        token_budget=token_budget,
        over_budget=used > token_budget,
        router_file_reads=router_file_reads if router_file_reads is not None else project.files_read + sum(skill.disk_read for skill in skills),
        preparation_seconds=time.perf_counter() - started,
    )
