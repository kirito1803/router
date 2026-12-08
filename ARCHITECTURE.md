# Engineering Router V0.1 Architecture

## Purpose and boundaries

Router is a local Python CLI for engineering work. It turns a manually routed request into a reviewable task packet, selects local project context and reusable skills, and delegates execution to the installed Codex CLI. Project memory lives in the repository and SQLite, independent of Codex authentication or provider accounts.

There is no separate routing model, GUI, vector store, agent framework, paid model API, account rotation, or sandbox bypass. Approved YAML/Markdown project context is read-only to Router. A Codex workspace-write task must use a separate user-designated copy.

## Modules

| Component | Module | Responsibility |
| --- | --- | --- |
| CLI and command flow | `main.py` | Validate arguments, load state, refresh the selected workspace index, compile, execute, checkpoint, and report. |
| Intent Router | `core/router.py` | Validate the manual route: inspect, design, motion, calculate, research, or review. |
| Context Manager | `core/context.py` | Load project YAML/Markdown through the sensitive-text-checked SQLite cache and resolve source/write workspaces. |
| Skill Registry | `core/skills.py` | Discover `SKILL.md` files and select route-compatible guidance. |
| Persistent Context Store | `core/store.py` | SQLite memory, task/checkpoint state, workspace-scoped repository index with revision tracking, FTS5, text cache, and usage. |
| Checkpoint Manager | `core/checkpoints.py` | Save structured handoffs, dependency hashes, Git revision, workspace identity, artifact paths, and restore validation. |
| Repository Indexer | `core/indexer.py` | Incrementally map a workspace with Git status, ignore rules, file hashes/stat data, Python AST, and SQLite FTS5. |
| Workspace identity | `core/workspace.py` | Derive an opaque workspace-path identity; Git HEAD is tracked separately for incremental refresh and checkpoint validation. |
| Context Compiler | `core/context_compiler.py` | Select a minimal task-specific context packet, Unicode terms, bilingual aliases, approved memory, and symbol excerpts. |
| Prompt Compiler | `core/compiler.py` | Assemble a serializable packet with stable task ID, original objective, route, workspace revision, and prompt. |
| Codex CLI Adapter | `core/executor.py` | Inspect CLI capabilities, select portable/native strategy, stream JSONL and stderr, stop cleanly, and collect exposed metrics. |
| Execution Logger | `core/runs.py` | Create a unique run directory and flush stream/event artifacts as the process runs. |
| Usage Tracker | `core/usage.py` | Store measured Codex token/file-read fields separately from Router estimates and clocks. |
| Validation Interface | `core/validator.py` | Check process and artifact completion; it does not claim engineering correctness. |
| Sensitive input screening | `core/security.py` | Exclude credential paths and reject credential-like text before context caching or prompt submission. |

## Context and indexing flow

1. `plan`, `run`, `context --task`, and `resume` load the project and choose the source workspace for `read-only` or its configured disjoint copy for `workspace-write`.
2. Before context compilation, Router refreshes the selected workspace index. The index key includes the canonical path, so source and write workspaces cannot share search results. Current Git HEAD is tracked separately; `git diff` between indexed and current revisions limits reindexing to changed files.
3. Discovery skips known generated directories, Git-ignored paths, secret/credential paths, `.routerignore` matches, excluded Router state/skills/runs, and symlinks resolving outside the selected workspace. `.routerignore` is exclusion-only; `!` negation patterns are ignored so they cannot re-include protected paths. An alternate ignore file can be set with `routerignore_file` or `index --ignore-file`.
4. Sensitive text screening excludes credential-like file contents from the index and blocks sensitive content from project/skill caches, persistent memory, compiled prompts, and the final Codex adapter boundary. Files that pass path and text checks are indexed under `workspace_identity::relative/path`.
5. Unchanged files use metadata and cached index data. Git-changed files are hashed to catch same-size, same-mtime edits. Changed text is read only when required; Python files are parsed with `ast`. FTS5 is used when available, with a local lexical fallback.
6. Context selection prioritizes mandatory project constraints and active, approved, revision-valid constraints; then the current request, exact-task valid checkpoint, selected skills, relevant repository symbols/excerpts, and matching historical context. Unconfirmed, superseded, and revision-mismatched constraints are labeled for review and never silently become mandatory facts.
7. Python retrieval carries qualified symbol names, line ranges, signatures, and import dependencies. It includes relevant symbol bodies rather than an arbitrary leading character slice. Other text files contribute short matching line windows. The compiler reports a rough character-based token estimate and a budget-overflow flag.

## Durable task state and restoration

- A task packet has a stable task ID and an immutable original objective. `run --task-id ID` reuses the ID only for the same objective, route, mode, workspace, and workspace identity. New IDs are generated otherwise.
- Automatic checkpoint restoration uses only an exact task ID. No objective-word similarity or substring match is used for identity.
- A checkpoint records completed and pending steps, decisions, assumptions, modified-file hashes, dependency fingerprints, Git revision, workspace identity, validation evidence, explicit run artifact paths, status, and an optional native session ID.
- Router records an initial running checkpoint after process start and refreshes it every 30 seconds. Automatic checkpoints preserve known user-recorded progress and never infer additional completed engineering steps from partial model output. Process success still leaves human engineering validation pending.
- Restore checks the workspace identity, Git revision, modified-file hashes, and dependency fingerprints. A mismatch requires review. Similarity-based suggestions are not used for automatic restoration.
- Portable restoration compiles the valid checkpoint into a fresh `codex exec` invocation. Native continuation is selected only when the installed resume help exposes the required JSON, output, model, sandbox, workspace, and Git-check options and the checkpoint has a stored session ID.

## Codex session strategy

Authentication is owned by the installed Codex CLI. Router stores no credentials and does not rotate accounts or retry usage exhaustion.

`codex_session_strategy` accepts `auto`, `portable`, or `native`. In `auto`, Router uses native sessions only when capability inspection confirms that `codex exec resume` can explicitly preserve the workspace and sandbox; otherwise it uses an ephemeral portable session. `resume --strategy` can override this choice. A forced native request fails closed if required flags or a saved session ID are missing.

The installed CLI checked for this implementation advertises `codex exec resume`, JSON output, final-message output, and model selection, but its resume help does not advertise `--cd` or `--sandbox`. `doctor` therefore reports native resume as incompatible and `auto` selects portable restoration on this machine. A forced native resume fails closed when the required flags or a saved session ID are missing; a native session can be started only when the inspected resume command is compatible.

## Streaming, artifacts, and usage

Each invocation uses `subprocess.Popen` with concurrent stdin/stdout/stderr handling. Codex JSONL events and stderr are written line-by-line; stream files flush regularly and sync to disk periodically. The adapter preserves partial assistant text if the final-message file was not produced. Ctrl+C stops the process group, then terminates/kills after a grace period if needed.

Each run directory includes the task/packet, context references, capabilities, `events.jsonl`, `stdout.jsonl`, `stderr.txt`, `partial_output.txt`, `output.txt`, `usage.json`, `validation.json`, and `error.txt` on failure. Task checkpoints reference these paths. Status is `completed`, `failed`, `interrupted`, or `usage_exhausted`; automatic retries are always zero.

Codex input, cached-input, output, and file-read values are measured only when the installed JSON interface emits them. Prompt/context token estimates use character count divided by four and remain explicitly labeled estimates. Router measures run duration, context preparation, selected-file reads, and retries. Codex-internal retries and file reads remain unavailable when the CLI does not expose them.

## Local state and migration

Each project stores state in `projects/<name>/.router/state.sqlite3`. Human-authored constraints remain in YAML/Markdown; structured memory can additionally hold stable keys, values, units, approval state, source reference, Git revision, and supersession links. Conflicting values for one active stable key require an explicit `--supersedes` choice after review.

The database applies additive migrations automatically and sets `PRAGMA user_version=5`. It retains memory, usage, text cache, and checkpoint records. The old global relative-path index is derived data; migration removes it so it cannot leak across source/write workspaces, then the next context compilation rebuilds the selected workspace index. Pre-migration checkpoints lack workspace identity and are marked legacy; they cannot be automatically restored and must be reviewed/recreated. See [README.md](README.md#sqlite-migration) for the operator steps.

## Known limitations

- The credential screen is heuristic. It catches common key/token forms and credential-like assignments but cannot guarantee detection of every secret format.
- Index filtering controls Router context injection. The Codex CLI still has whatever file access the selected sandbox grants; Router cannot enforce `.gitignore` or `.routerignore` as a filesystem deny list. The compiled prompt tells Codex not to open credential paths.
- Git HEAD is the revision anchor. Relevant uncommitted files are checked by dependency and modified-file fingerprints; a changed HEAD requires review even if the change appears unrelated.
- SQLite is a local single-user store. There is no job queue, database encryption, cloud sync, or semantic/vector retrieval.
- Token estimates are approximate. A benchmark report describes only that measured run; Router makes no general savings or quality claim without repeated comparable measurements.
- Process/artifact validation does not verify engineering calculations, CAD geometry, safety, standards compliance, or manufacturability.
