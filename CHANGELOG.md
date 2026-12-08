# Changelog

## 0.1.1 — Reliability hotfix

- Separated original workspace input fingerprints, current checkpoint file fingerprints, and external dependency fingerprints. Authorized workspace edits no longer invalidate their own checkpoint; untouched inputs and external dependencies remain validated.
- Added a metadata-first workspace manifest independent of context ignore rules, with per-run created/modified/deleted deltas including CAD files. Index and run artifacts report scan duration, files scanned, and hash work; unchanged binary artifacts reuse metadata and cached hashes.
- Expanded heuristic secret screening to recognize quoted credential keys in JSON, YAML, and TOML-style assignments. Context exclusion is explicitly not represented as a filesystem access boundary.
- Added the optional task-scoped `handoff.json` contract, fenced-response fallback, schema/path validation, and explicit agent-reported/unverified provenance.
- Added SQLite task leases with heartbeat, stale-owner recovery, owner-checked release, and execution-time ownership checks.
- Fixed explicit native-session initialization when there is no prior session to resume.
- Usage extraction now prefers Codex cumulative total snapshots and refuses to add multiple per-turn records when no total is exposed.
- Preserved short Vietnamese engineering terms in retrieval and added a non-destructive checkpoint-retention design.
- Added focused regression tests for the reported failures and migrated local SQLite state to schema version 6.
- No automatic cleanup or file deletion was introduced.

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
