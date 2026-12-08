# Router V0 Reliability Review

## Scope

The V0.1.1 hotfix starts from external review baseline `f89f2f8b5fe73b74e017a82b801e872a7a6926d2`. The independent baseline verification reported 27 passed, 0 failed, and 1 live test skipped. The original V0 review below is retained as historical context; V0.1.1 corrections are listed separately.

## Confirmed findings

| ID | Severity | Confirmed issue in baseline | V0.1 correction |
| --- | --- | --- | --- |
| R1 | High | `core/executor.py` used buffered `subprocess.run(capture_output=True)`, so long tasks had no durable incremental stream evidence and Ctrl+C did not explicitly clean up the Codex process group. Partial final output could be lost. | `Popen` now drains both pipes concurrently, writes each line to durable run artifacts, captures partial assistant text, handles process interruption/cleanup, and reports four distinct outcomes without retries. Mock tests cover partial output, interruption, and usage exhaustion. |
| R2 | High | `latest_valid_checkpoint()` matched objective words or task-ID substrings. `_auto_checkpoint()` minted a new task ID and replaced the objective with attempt text, so interrupted work was not a stable task. | Checkpoint lookup requires an exact task ID; packets retain task ID and original objective. Run/resume attempts keep one ID and structured checkpoints include workspace/revision, dependency hashes, status, and artifact paths. Tests prove unrelated shared terms do not restore a checkpoint. |
| R3 | High | Repository discovery used `os.walk` without Git ignore rules, custom ignores, credential screening, or symlink containment. Relative-path-only SQLite keys could mix source and write-workspace results. | Indexing now applies Git ignore and `.routerignore`, sensitive-path/content screening, resolved-path containment, and per-workspace identities. Git revision changes use `git diff` to update only changed files. Context compilation refreshes the selected workspace first and searches only that identity. Regression tests cover ignored credentials, sensitive source text, symlink escape, source/write isolation, and unchanged-file reuse across revisions. |
| R4 | High | Context compilation could use old index data without refreshing the active workspace, and one global relative-path index did not identify the source revision. | `plan`, `run`, `context --task`, and `resume` refresh before compiling. Index identity includes canonical workspace path; Git diff incrementally refreshes changed files between revisions. Checkpoints validate Git revision, workspace identity, modified files, and dependency fingerprints. |
| R5 | Medium | Automatic checkpoints contained only a basic file-hash list; no task table, periodic handoff, run artifact list, or conservative distinction between recorded progress and inferred progress existed. | Tasks are persisted in SQLite; initial and 30-second checkpoints preserve only explicitly recorded progress; automatic checkpoints record run artifacts and process/validation evidence while leaving engineering review pending. |
| R6 | Medium | Retrieval tokenization used ASCII-only terms, Python symbols omitted qualified names/end lines, and context included the first 12,000 characters of a matching file. | Retrieval is Unicode-aware with configurable bilingual aliases. AST records now carry qualified names, line ranges, signatures, and imports; context includes matching symbol bodies or short text excerpts. |
| R7 | Medium | All stored `constraint` records were included as mandatory, even when unapproved; there was no stable-key conflict or supersession model. | Memory records carry stable keys, values/units, approval state, revision, and supersession. Only active approved revision-valid constraints are mandatory; conflicts require explicit supersession. |
| R8 | Medium | SQLite used `CREATE TABLE IF NOT EXISTS` but had no schema migration or index namespace version. | Additive migrations run automatically. Legacy global index rows are dropped as rebuildable data; existing memory/usage/checkpoints remain. Legacy checkpoints are retained but flagged for review. |
| R9 | Medium | The opt-in live test compared a checkpoint containing a random answer marker with an intentionally uninformed baseline, so it did not provide equivalent task information or a meaningful engineering-quality comparison. | The live test now uses a fixed engineering calculation task and rubric, the same model and committed fixture revision, randomized fresh-variant order, measured usage fields, and conditional native continuation. It remains opt-in and reports unavailable metrics honestly. |

## Verification status

- Offline regression suite: see the V0.1.1 verification section below; the authorized-account live comparison remains skipped unless `ROUTER_LIVE_ACCEPTANCE=1`.
- The installed Codex CLI's `exec resume --help` was inspected. It lacks `--cd` and `--sandbox`; native continuation is therefore not considered safe/compatible on this installation. `auto` uses portable checkpoint restoration.
- No live benchmark was run as part of the offline regression pass. No token savings or quality improvement are claimed from unmeasured executions.

## V0.1.1 hotfix findings and corrections

| ID | Priority | Finding | Correction and regression evidence |
| --- | --- | --- | --- |
| H1 | P0 | A workspace file could be both a dependency and an authorized task modification, so validation compared the new bytes against the original fingerprint and invalidated a fresh checkpoint. | Persist original input provenance separately from current checkpoint fingerprints and external dependency fingerprints. Validation checks untouched inputs and external dependencies, while modified files validate against their checkpoint state. A read/modify/checkpoint/restore test covers indexed Python. |
| H2 | P0 | Git-only status returned no changes for ordinary directories and did not report complete create/modify/delete deltas for CAD files. | A metadata-first workspace manifest, independent of context ignores, reports created, modified, and deleted paths regardless of Git presence, including ignored CAD files. Index/run output exposes files scanned, scan duration, and hash counts. Non-Git fixtures verify all three change kinds and reuse of unchanged metadata/hashes. |
| H3 | P0 | A quoted JSON key such as `"password"` did not match the assignment screen. | Credential-like keys with optional quotes are screened across JSON/YAML/TOML-style assignments. Tests cover each syntax. Screening remains heuristic and does not restrict Codex filesystem access. |
| H4 | P0 | Periodic process checkpoints did not capture fresh agent-reported task progress. | Added optional task-scoped handoff JSON/fenced-response contract with completed/pending steps, proposed/confirmed decisions, rejected variants, artifacts, validation evidence, and next action. Schema and referenced paths are checked; report and evidence provenance is marked agent-reported/unverified. No periodic model calls were added. |
| H5 | P0 | Two Router processes could execute the same task ID and race checkpoint/task updates. | Added transactional task leases, renewal, stale-owner recovery, owner-specific release, and execution-time ownership checks. Tests cover active conflict and safe stale recovery. |
| H6 | P1 | Explicit `native` strategy rejected a new session because it had no prior session ID and coupled startup to resume capability. | Native startup now works without a prior ID; Router only marks it resumable when the CLI passes safe resume capability checks. Explicit native resume still requires a saved ID. Mock tests cover both startup cases. |
| H7 | P1 | Usage extraction could treat multiple per-turn records as a single cumulative metric. | Prefer explicit Codex total snapshots; expose a single turn record as such, and mark multiple per-turn records unavailable rather than summing without an authoritative total. Regression tests cover both event patterns. |
| H8 | P1 | Short, meaningful Vietnamese engineering terms could be dropped by the three-character retrieval threshold. | Preserve a small allowlist of short engineering terms and verify a Vietnamese search for `ốc` returns the fastener document. |
| H9 | P1 | Checkpoint retention behavior had no forward design and cleanup risk was not explicit. | Document a dry-run/approval/pinning design only. No cleanup or file deletion is implemented or enabled. |

### V0.1.1 verification status

- Offline suite: 36 total, 35 passed, 0 failed, 1 live test skipped.
- A 1,000-file synthetic STEP workspace measured 0.616 s initial manifest scan, 0.648 s unchanged rescan, and 0.508 s after a single-file change. Initial/unchanged scans hashed 0 files; the changed-file scan hashed 1. This is a local synthetic measurement, not a general performance guarantee.
- Regression tests also assert bounded scanning for a 129-file CAD fixture and that unchanged files are not rehashed.
- SQLite schema version is 6. Existing checkpoint and memory migration behavior remains additive.
- No live Codex task, automatic artifact cleanup, or claim of engineering validation is part of this patch.
