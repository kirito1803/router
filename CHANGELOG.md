# Changelog

## 0.1.0 — Reliability, context efficiency, and continuity

- Replaced buffered Codex execution with concurrent `Popen` streaming and durable JSONL/stdout/stderr/partial-output logs.
- Added process cleanup, interruption evidence, usage-exhaustion classification, and no-retry behavior.
- Added stable task IDs, exact-ID checkpoint restoration, original-objective preservation, periodic checkpoints, run artifact references, and task state.
- Added checkpoint workspace/revision identity and dependency fingerprints.
- Added workspace-scoped repository indexes with revision-aware incremental refresh, Git ignore and `.routerignore` support, secret screening, and symlink containment.
- Added Unicode/Vietnamese retrieval, configurable bilingual module aliases, revision-aware approved memory, conflict/supersession support, and Python symbol-level excerpts.
- Added automatic SQLite migrations and legacy checkpoint review behavior.
- Added capability-gated native session resume with portable checkpoint fallback.
- Replaced the synthetic live marker test with an opt-in same-revision engineering calculation comparison. It reports measurements without generalizing token savings.
- Added `REVIEW_V0.md`, `ARCHITECTURE.md`, and `BENCHMARK_METHODOLOGY.md` updates and SQLite migration instructions.
- Added `IMPLEMENTATION_PLAN.md` documenting the staged V0.1 delivery and verification order.
