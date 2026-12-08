# Router V0 Implementation Plan

## Environment findings

- Workspace: clean starter repository at `D:\___workspace\router`.
- Python: 3.11.5.
- Codex CLI: `codex-cli 0.172.0`; `codex exec` supports stdin prompts, JSONL events, `--output-last-message`, `--cd`, and `--sandbox` with `read-only` and `workspace-write`.
- Python environment already has PyYAML and pytest. PyYAML will be the only declared runtime dependency; tests use pytest.
- The CLI emitted Windows access-denied warnings while attempting temporary PATH alias cleanup, but version and help commands completed successfully.
- A live check found this account's configured `gpt-6.2-sol` and `gpt-6.1-sol` selections unavailable to Codex CLI. The supported `--model` override was verified; `gpt-5.6-terra` completed both live acceptance calls, so it is the starter configuration model.

## Implementation sequence

1. Add a small configuration and project-context format, with an `init` command that creates missing starter files without overwriting existing ones.
2. Implement explicit route validation, project context loading, skill discovery, and task packet compilation.
3. Add a project-local SQLite store for constraints, decisions, assumptions, module relationships, references, checkpoints, index records, and usage data.
4. Implement incremental indexing with Git status/stat checks, SHA-256 for changed files, Python AST symbol extraction, and optional FTS5.
5. Implement a budget-aware lexical context compiler and checkpoint creation/restoration with file-hash validation.
6. Implement CLI capability checks and a Codex adapter with the supported sandbox options.
7. Implement unique run storage, JSONL event logging, output/error capture, usage metrics, and a validation summary.
8. Add the requested five initial skills, CLI documentation, and commands for projects, skills, planning, execution, history, diagnostics, index, context, checkpoint, resume, and usage.
9. Add unit tests plus a mock subprocess execution test. Run the suite and exercise CLI flows offline. Provide an opt-in live acceptance check for fresh-session resume and baseline comparison; label measurements accurately.

## Acceptance checks

- All seven requested command families are discoverable from `python main.py --help`.
- `plan` and `run --dry-run` show the full serialized packet and do not start Codex.
- Routes are limited to the six requested values and must be supplied explicitly.
- Project YAML and Markdown and route-matched `SKILL.md` files are included in the compiled packet with references.
- Read-only execution maps to Codex `read-only`; workspace-write requires a separate write workspace and maps to Codex `workspace-write`.
- A run gets a new directory containing task input, packet, context references, execution events, output, and any error details.
- Tests cover core behavior and mock Codex execution without network or model access.
- Documentation describes commands, setup, safety boundaries, and V0 limitations.
- A checkpoint created in one invocation is restored into a different Codex invocation from SQLite state and verifies recorded file hashes.
- Indexing a second time with no file changes reads and parses no files; changed files update their hash/symbol entries.
- Context compilation reports an estimated token count and respects the configured soft budget while always retaining mandatory constraints and the current request.
- A mock execution captures Codex JSON token usage when supplied and marks missing metrics unavailable.
- Project/skill text is read once, cached in SQLite by file metadata, and served from cache on the next compilation when unchanged.
- Workspace-write compiles to the separately designated copy; overlapping source/write directories are rejected.
- An opt-in live acceptance test runs separate baseline and resumed Codex invocations, scores a small explicit completion rubric, and reports input/context sizes without claiming general savings or quality improvement.
- In this environment, the live acceptance run measured 20,172 input tokens for the naive baseline and 16,206 for checkpoint resume, with rubric scores 0/1 and 1/1 respectively. These are measurements of one synthetic task only.

## Verification results

- `python -m unittest discover -s tests -v`: 11 offline tests passed; the opt-in live test is skipped by default.
- `python main.py doctor --json`: Python 3.11.5, PyYAML 6.0, SQLite 3.41.2 with FTS5, and Codex CLI 0.172.0 passed the required-option check.
- `python main.py run --project default --route calculate --mode read-only ...`: completed through the installed CLI; run artifacts and validation were saved under `runs/20261208T030009Z-e234e3feab/`.
- The live comparison was separately run with `gpt-5.6-terra` and two fresh ephemeral sessions. The router estimate was 332 versus 4,473 prompt tokens, while Codex-reported measured input was 16,206 versus 20,172. The exact-output rubric scored checkpoint resume 1/1 and baseline 0/1. These numbers apply only to this synthetic test.
