# Engineering Router V0.1.1

Engineering Router is a local Python CLI for reusable engineering task routing, project context, durable checkpoints, and execution through the installed Codex CLI. It is a personal productivity tool. Routing is manual and does not require a separate LLM.

## Requirements and setup

- Windows and PowerShell
- Python 3.11+
- Codex CLI, authenticated through its supported sign-in flow for real execution
- PyYAML (the only runtime dependency)

```powershell
python -m pip install -r requirements.txt
python main.py init
python main.py doctor
```

`init` creates only missing starter files and never overwrites project YAML or Markdown. Set `projects/<name>/project.yaml` to a read-only `workspace` and, when needed, a separate non-overlapping `write_workspace` copy. Approved project context remains human-authored and Router does not update it automatically.

`doctor` checks the installed CLI's version and help before execution. Authentication remains with Codex. Router does not store credentials, rotate accounts, bypass sandbox limits, or retry usage exhaustion.

## Commands

```powershell
python main.py --help
python main.py init --project pump-test --workspace D:/work/pump-test
python main.py projects
python main.py projects show pump-test

python main.py skills
python main.py skills show "Mechanical calculations"

python main.py index --project pump-test
python main.py index --project pump-test --mode workspace-write
python main.py context --project pump-test --route design --task "Review the pump mounting options" --budget 8000
python main.py context --project pump-test --route review --task-id bracket-v1 --task "Continue bracket review"
$revision = (git -C D:/work/pump-test rev-parse HEAD).Trim()
python main.py context --add-kind constraint --title "Envelope" --content "Maximum width is 500 mm" `
  --stable-key envelope.max_width --value 500 --unit mm --revision $revision --approved --project pump-test
python main.py context --list --project pump-test

python main.py plan --project pump-test --route calculate "Estimate shaft torque from the supplied load"
python main.py run --project pump-test --route inspect --mode read-only --dry-run "Inspect the supplied assembly"
python main.py run --project pump-test --route design --mode workspace-write --task-id bracket-v1 "Complete bracket design"

python main.py checkpoint list --project pump-test
python main.py checkpoint show <checkpoint-id> --project pump-test
python main.py resume <checkpoint-id> --project pump-test --dry-run
python main.py resume <checkpoint-id> --project pump-test --strategy portable
python main.py usage --project pump-test
python main.py history --limit 10
```

Valid routes are `inspect`, `design`, `motion`, `calculate`, `research`, and `review`. `plan` and `run --dry-run` print the compiled packet without calling Codex. Packets display a task ID; pass it with `--task-id` to bind future attempts to that task and preserve its original objective.

When an execution finishes, Router prints its task ID and checkpoint ID. Resume by checkpoint ID. For a direct new attempt, use the same task ID and original objective. Automatic restoration never matches on similar wording.

Workspace-write requires a separate, existing `write_workspace`. Router rejects a path that overlaps source and uses Codex's `workspace-write` sandbox. Do not point it at the only copy of engineering files.

## Context and ignore rules

Each compile refreshes the index for the selected workspace before retrieval. Index identities include the canonical workspace path, separating source/write copies. Git HEAD is stored separately so `git diff` can reindex changed files while reusing unchanged files across revisions. Index results report deterministic created/modified/deleted file deltas for Git and non-Git workspaces, plus files scanned, hash work, and scan duration. Unchanged files reuse metadata and cached hashes, including large CAD files.

The indexer honors Git ignore rules, skips common generated directories and sensitive credential paths/content, rejects symlinks that resolve outside the workspace, and also reads an exclusion-only `.routerignore` at the workspace root. Text files receive an initial hash; binary CAD files are tracked by metadata and hashed when a change is detected, avoiding repeated unchanged-file hashing. Example:

```text
# Local generated or sensitive content
exports/
customer-dumps/
*.local.json
```

Set `routerignore_file` in `config.yaml` to use a shared ignore file, or pass `--ignore-file` to `index` for a one-off refresh. Secret-path exclusions cannot be overridden. The screen heuristically checks quoted JSON/YAML/TOML credential keys too. Context exclusion is not an operating-system access restriction: the Codex CLI still has whatever file access its sandbox grants, and ignore rules are not deny lists.

`module_aliases` in `config.yaml` maps canonical module names to bilingual retrieval terms, for example:

```yaml
module_aliases:
  bearing:
    - bạc đạn
    - ổ lăn
```

Project context is loaded from `projects/<name>/project.yaml` and top-level Markdown/YAML files. Reusable skills are discovered from `.agents/skills/**/SKILL.md`. The five starter skills cover Blender inspection, mechanical design, animation, mechanical calculations, and engineering design review.

Context priority is approved project constraints, current request, exact-task valid checkpoint, selected skills, relevant symbols/files, then matching historical memory. Unconfirmed constraints are review notes, not mandatory facts. Superseded and revision-mismatched constraints are labeled when relevant. Python context includes qualified symbol names, line ranges, imports, and selected bodies rather than an arbitrary file prefix.

## Persistent memory and checkpoints

Project state is stored locally in `projects/<name>/.router/state.sqlite3`. It includes structured memory, tasks, checkpoints, namespaced repository indexes, a stat-validated project/skill text cache, and usage reports. SQLite FTS5 is used where available; otherwise retrieval falls back to local lexical search.

Structured constraints can record a stable key, value, unit, approval state, source reference, Git revision, and a superseded record. Conflicting active values for one stable key require an explicit `--supersedes <record-id>` after review. Memory updates are manual.

Checkpoints preserve the original task ID/objective, user-recorded completed steps and decisions, pending steps, assumptions, modified-file hashes, dependency fingerprints, Git revision, validation notes, run artifact paths, status, and a native session ID when supported. Router records an initial handoff checkpoint and periodic checkpoints during long runs. It does not infer task progress from partial output; successful process completion still leaves engineering review pending.

To resume:

```powershell
python main.py checkpoint list --project pump-test
python main.py resume <checkpoint-id> --project pump-test --dry-run
python main.py resume <checkpoint-id> --project pump-test
```

Restore verifies the workspace identity, Git revision, modified files, and context dependencies. Changed inputs produce a review error rather than silently restoring stale state.

## Session strategy and usage

`codex_session_strategy` accepts `auto`, `portable`, or `native`. `auto` enables native continuation only when installed `codex exec resume --help` exposes the options needed to preserve the selected workspace and sandbox. Otherwise, Router uses a fresh ephemeral invocation with portable checkpoint context. A per-resume override is available with `--strategy`.

On the CLI used for the V0.1 baseline, `exec resume` lacked `--cd` and `--sandbox`; native continuation was reported incompatible and `auto` chose portable restoration. Use `python main.py doctor` to check your installation.

Execution is streamed through `Popen` into `runs/<timestamp>-<id>/`: task and packet JSON, context references, capabilities, JSONL events, stdout JSONL, stderr, partial/final output, usage, validation, and errors. Status distinguishes completed, failed, interrupted, and usage-exhausted runs. There are no automatic retries.

Codex-reported input, cached input, output tokens, and file reads are measured only when JSONL exposes them. Character-based token estimates are approximate and separately labeled. Router measures context preparation and file reads. Do not treat estimates as measured token savings.

## SQLite migration

Router applies additive migrations on first use and sets SQLite `user_version` to 6. Before upgrading an existing working copy, make a backup:

```powershell
Copy-Item projects/pump-test/.router/state.sqlite3 projects/pump-test/.router/state.sqlite3.pre-v0.1.bak
```

Migrations retain persistent memory, usage, project/skill text cache, task leases, and checkpoint records. The old global relative-path index is derived data and is deleted because it cannot distinguish workspaces or revisions; `plan`, `run`, `context`, or `index` rebuilds the selected index. Existing checkpoints are kept but marked legacy because they lack workspace identity and dependency fingerprints. Review/recreate them rather than restoring them automatically. Approved state on existing memory rows is preserved.

## Tests and benchmark

Run all offline tests, including mocked execution, streaming, task restoration, security/index isolation, memory conflict, migration, and symbol retrieval:

```powershell
python -m unittest discover -s tests -v
```

The live comparison remains explicitly opt-in because it uses the signed-in Codex account and consumes usage:

```powershell
$env:ROUTER_LIVE_ACCEPTANCE = "1"
$env:ROUTER_LIVE_MODEL = "<model supported by this account>"
python -m unittest tests.test_live_acceptance -v
Remove-Item Env:ROUTER_LIVE_ACCEPTANCE, Env:ROUTER_LIVE_MODEL
```

It compares a full-context fresh baseline and fresh Router checkpoint execution on the same committed fixture, with a conditional native-continuation arm when supported. It reports quality rubric results, measured token fields, estimates, file reads, and overhead without generalizing results. See [BENCHMARK_METHODOLOGY.md](BENCHMARK_METHODOLOGY.md).

## Limitations

- One local user; no GUI, vector database, queue, cloud sync, or external LLM routing API.
- Secret screening is heuristic; it does not guarantee detection of every credential format or impose a filesystem deny list on Codex.
- Git revision checks are strict. Relevant uncommitted files are also fingerprinted; any changed HEAD requires review.
- Token estimates vary by model tokenizer. File reads and internal retries may not be exposed by the installed CLI.
- Process/artifact validation is not engineering validation for calculations, CAD geometry, safety, standards, or manufacturability.
- The opt-in benchmark is a functional example, not a statistically significant savings or quality study.
