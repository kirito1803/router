# Router V0 Architecture

## Purpose

Router is a local Python CLI that turns an explicitly routed engineering request into a reviewable task packet, gathers project context and reusable skills, then optionally sends the compiled prompt to the installed Codex CLI. It does not use a separate LLM for routing.

## Components

| Component | Module | Responsibility |
| --- | --- | --- |
| CLI | `main.py` | Parse commands and options; render results and errors. |
| Intent Router | `core/router.py` | Validate the manually selected route: inspect, design, motion, calculate, research, or review. |
| Context Manager | `core/context.py` | Load project YAML and Markdown without changing them; resolve the project workspaces. |
| Skill Registry | `core/skills.py` | Discover `SKILL.md` files, parse their small YAML front matter, and select skills matching the route. |
| Prompt Compiler | `core/compiler.py` | Combine task, route, project context, and selected skills into a serializable task packet. |
| Codex CLI Adapter | `core/executor.py` | Inspect the installed CLI capabilities and invoke only supported `codex exec` options with the chosen sandbox. |
| Execution Logger | `core/runs.py` | Create a unique run directory and persist input, packet, references, events, output, and errors. |
| Validation Interface | `core/validator.py` | Report checks and known limitations for completed or failed runs; it does not claim engineering correctness. |
| Persistent Context Store | `core/store.py` | Keep project knowledge, repository metadata, checkpoints, and usage records in local SQLite, with YAML/Markdown for human-authored context. |
| Checkpoint Manager | `core/checkpoints.py` | Save and validate task checkpoints and build restoration context for a fresh execution. |
| Repository Indexer | `core/indexer.py` | Incrementally map repository files and Python symbols using Git status, stat data, SHA-256, Python AST, and SQLite FTS5 when available. |
| Context Compiler | `core/context_compiler.py` | Select constraints, request, skills, checkpoint, and task-relevant indexed files within a configurable estimated token budget. |
| Usage Tracker | `core/usage.py` | Persist per-run token and duration metrics, clearly separating Codex-reported measurements from Router estimates. |

## Data flow

1. `index` updates the repository map, skipping files whose Git/stat metadata has not changed.
2. `context`, `plan`, `run`, and `resume` validate the user-provided route and project name, then load the latest valid task checkpoint when one applies.
3. The context manager reads `projects/<name>/project.yaml` and Markdown files in that project directory. It caches their UTF-8 content in project SQLite and rereads only when file size or modification time changes. The YAML can point at a read-only source workspace and, separately, a writable copy.
4. The skill registry discovers skill definitions under `.agents/skills/**/SKILL.md` and selects those whose `routes` include the chosen route (or `all`).
5. The context compiler includes mandatory constraints and the current request, then route-matched skills, latest valid checkpoint, and repository files/symbols selected by simple lexical relevance. It reports a rough token estimate and budget use.
6. `plan` or `context` prints the complete packet. `run --dry-run` and `resume --dry-run` print the packet and start no subprocess.
7. A real run is stored under `runs/<timestamp>-<uuid>/`. After checking the installed help, the adapter runs `codex exec` with `--sandbox read-only` or `--sandbox workspace-write`, `--cd`, `--json`, `--output-last-message`, `--ephemeral`, and `--skip-git-repo-check`; it passes `--model` only when configured.
8. Usage metrics are read from Codex JSON events when available. Router measures local duration and context preparation, and estimates tokens from text length when the CLI does not report tokens.
9. The validator summarizes process completion and files produced. Engineering results still require human review.

## Files and configuration

- `config.yaml` defines local paths and the Codex executable. Paths are resolved relative to the Router root unless absolute.
- `projects/<name>/project.yaml` defines project metadata, `workspace`, and optional `write_workspace`.
- `projects/<name>/*.md` supplies project context. Router reads these files and does not update them.
- `.agents/skills/<skill>/SKILL.md` contains YAML front matter (`name`, `description`, `routes`) followed by instructions.
- `projects/<name>/.router/state.sqlite3` stores project memory, checkpoints, repository index, and usage summaries. SQLite is local and provider/account independent. FTS5 is used when the bundled SQLite supports it; lexical fallback remains available.
- The same database has a stat-validated text cache for project YAML/Markdown and discovered skill files. Directory names are enumerated on each skill discovery so newly added skills are found.
- `runs/` contains immutable-per-run records. A run gets a new directory; Router does not reuse a run ID.

Project directories and run records are local data and are ignored by Git by default. The repository includes a placeholder so the expected project directory is present after checkout.

## Execution and safety boundaries

- Routing is manual. The route is required for planning and execution.
- Project memory is local and account/backend independent. There is no vector database. Context relevance uses indexed symbols, filenames, and text matched against request terms.
- Checkpoints store the requested task state, Git commit, and hashes for modified files. A checkpoint is considered stale if any recorded modified file has changed or disappeared.
- Index refresh uses Git change hints and file stat metadata to avoid rereading unchanged files; changed Python files are parsed with `ast`. FTS5 is optional at runtime.
- Token estimates use a documented character-based approximation and are never reported as measured token counts. Codex-reported counts are only recorded when present in JSONL events.
- Codex does not expose reliable file-read or internal retry counts in all versions. These fields remain unavailable unless an event exposes them; Router separately measures its own context file reads and retries.
- Authentication remains managed by the installed Codex CLI. Router does not store credentials, rotate accounts, or retry around usage limits. A failed or exhausted run is checkpointable and stops normally.
- The adapter uses only flags found in the installed `codex exec --help`; it uses `--skip-git-repo-check` for arbitrary project directories but never uses unrestricted sandbox bypass flags.
- Read-only mode runs in the configured `workspace` with the Codex read-only sandbox.
- Workspace-write mode requires a separately configured `write_workspace`. It must resolve to a directory disjoint from the source `workspace`; the adapter runs there with Codex's `workspace-write` sandbox. Users must designate that directory as a writable copy/scratch workspace, not the only copy of engineering source files.
- Codex's sandbox governs commands it launches. It is not a backup or a substitute for source control. Router keeps the configured source directory out of workspace-write mode, but cannot certify the contents of a user-designated writable copy.
- Task text, context, and skill definitions are instructions to Codex, not a guarantee that generated engineering work is valid. `review` and `validator` do not replace domain validation.
- The initial skills provide reusable guidance for Blender inspection/design/animation, mechanical calculations, and engineering design review. They are plain Markdown and can be edited by the user.

## V0 limitations

- One local user is assumed. SQLite uses WAL/busy timeouts and run directories are unique; there is no job queue.
- YAML support uses PyYAML, the only runtime dependency.
- Skill front matter supports a small mapping with scalar `name`, scalar `description`, and a list of scalar `routes`; it is not a general skill-package loader.
- Context loading is intentionally simple: project YAML plus top-level Markdown files and explicit persistent notes (not arbitrary recursive knowledge-base traversal).
- Text cache invalidation uses file size and modification time. Filesystems that preserve both values across a content edit may require touching the file or removing its matching cache entry.
- Run history is filesystem-based; no database, semantic search, GUI, or remote service is included.
- Codex authentication and model availability are managed by the installed Codex CLI and are not inspected beyond the executable's help/version capabilities.
- `codex_model` is a local model selection passed through the supported `--model` option. The starter config uses the model that passed the live check in this environment; availability varies by account/workspace, and Router does not silently switch models.
- Codex CLI versions may change. `doctor` and every real execution re-check required CLI options before running.
- Context relevance is lexical, not semantic. Token estimates vary by tokenizer; Router does not claim token savings or improved task quality without running and recording a measured comparison.
