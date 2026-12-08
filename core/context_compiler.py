"""Build a small, task-specific context packet under an estimated token budget."""

import re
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
}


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


def terms_for(text: str) -> list[str]:
    return [
        term.lower()
        for term in dict.fromkeys(re.findall(r"[A-Za-z0-9_]{3,}", text))
        if term.lower() not in STOP_WORDS
    ][:60]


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
    approved = "approved" if record["approved"] else "unconfirmed"
    source = f"\nSource: {record['source_ref']}" if record["source_ref"] else ""
    return f"{record['title']} ({approved})\n{record['content']}{source}"


def build_context_plan(
    task: str,
    project: ProjectContext,
    skills: list[Skill],
    store: SQLiteStore,
    *,
    token_budget: int,
    checkpoint: dict[str, Any] | None = None,
    router_file_reads: int | None = None,
) -> ContextPlan:
    started = time.perf_counter()
    terms = terms_for(task)
    required: list[ContextSection] = []
    optional: list[tuple[int, int, ContextSection]] = []

    for record in store.list_memory("constraint"):
        required.append(ContextSection("mandatory constraint", _memory_content(record), 1, f"memory:{record['id']}"))
    yaml_constraints = _text(project.metadata.get("constraints"))
    if yaml_constraints:
        required.append(ContextSection("project YAML constraints", yaml_constraints, 1, "project.yaml:constraints"))

    required.append(ContextSection("current user request", task.strip(), 2, "user request"))
    for skill in skills:
        required.append(
            ContextSection(
                f"skill: {skill.name}",
                f"{skill.description}\n\n{skill.content}",
                3,
                str(skill.path),
            )
        )
    if checkpoint:
        required.append(
            ContextSection(
                f"latest valid checkpoint: {checkpoint['id']}", checkpoint_context(checkpoint), 4,
                f"checkpoint:{checkpoint['id']}",
            )
        )

    for doc in project.documents:
        if doc.path.name == "project.yaml":
            continue
        score = _score(doc.content + " " + doc.relative_path, terms)
        if score:
            optional.append((5, score, ContextSection("project file", doc.content, 5, doc.relative_path)))
    for result in store.search_repository(terms, limit=30):
        content = result["content"]
        symbols = store.symbols_for(result["path"])
        symbol_text = "\n".join(
            f"{symbol['kind']} {symbol['name']}({symbol['signature']}) at line {symbol['line']}"
            for symbol in symbols
        )
        body = content[:12000]
        if len(content) > len(body):
            body += "\n[content truncated in context packet]"
        score = _score(result["path"] + " " + body + " " + symbol_text, terms)
        optional.append((5, score, ContextSection("indexed repository file", symbol_text + "\n\n" + body, 5, result["path"])))

    for record in store.list_memory():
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
