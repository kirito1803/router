# Engineering Router V0

Engineering Router is a local Python CLI for routing engineering tasks to the installed Codex CLI. It keeps task context, project memory, checkpoints, index data, execution logs, and usage reports on disk. Routing is manual and does not need a separate LLM.

## Requirements

- Windows with PowerShell
- Python 3.11+
- Codex CLI for execution (`codex exec`); use `doctor` to check the installed options
- PyYAML for configuration and project files

Install and initialize:

```powershell
python -m pip install -r requirements.txt
python main.py init
python main.py doctor
```

Sign in through the supported CLI flow with `codex login` if needed. Router leaves authentication with Codex; `doctor` checks installed command capabilities but does not inspect credentials or account access.

`init` creates missing starter files and a `default` project. It never overwrites existing project YAML or Markdown. Add project context to `projects/<name>/project.yaml` and Markdown files there. Project context and run directories are ignored by Git by default.

The starter config selects `gpt-5.6-terra`, which passed the live acceptance check in this environment. Change or remove `codex_model` if your account/workspace supports a different model or if availability changes. Available models depend on the signed-in account and workspace; see [Codex with a ChatGPT plan](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan).

## Commands

```powershell
python main.py --help
python main.py projects
python main.py projects add pump-test --workspace D:/work/pump-test
python main.py projects show pump-test

python main.py skills
python main.py skills show "Mechanical calculations"

python main.py index --project pump-test
python main.py context --project pump-test --route design --task "Review the pump mounting options" --budget 8000
python main.py context --add-kind constraint --title "Envelope" --content "Maximum width is 500 mm" --approved --project pump-test
python main.py context --list --project pump-test

python main.py plan --project pump-test --route calculate "Estimate shaft torque from the supplied load"
python main.py run --project pump-test --route inspect --mode read-only --dry-run "Inspect the supplied assembly"
python main.py run --project pump-test --route design --mode read-only "Propose a new mounting bracket"

python main.py checkpoint create --project pump-test --task-id bracket-v1 --route design --mode read-only `
  --objective "Complete bracket design" --completed "Measured interface" --pending "Check clearance" `
  --decision "Use two fasteners" --assumption "Static load only" --modified-file bracket.py `
  --validation "Syntax check passed" --next-action "Run interference review"
python main.py checkpoint list --project pump-test
python main.py resume 20261208T010203Z-ab12cd34 --project pump-test --dry-run
python main.py usage --project pump-test
python main.py history --limit 10
python main.py doctor
```

Routes are `inspect`, `design`, `motion`, `calculate`, `research`, and `review`. Planning and running require an explicit route. `plan` and `--dry-run` show the whole compiled packet without calling Codex.

## Projects and safe write mode

`projects add NAME` creates `project.yaml` and `context.md` only when missing. The project YAML's `workspace` points to the source project and defaults to the Router repository. Read-only execution uses Codex's `read-only` sandbox.

Workspace-write requires `write_workspace` in `project.yaml`. Set it to an existing directory that is separate from and does not contain the source `workspace`. Use a dedicated working copy or scratch directory. Router rejects overlapping paths and never writes approved project context for you. Codex is launched with its supported `workspace-write` sandbox; Router never uses sandbox bypass flags.

After setting that field, pass `--mode workspace-write` to `run` and `checkpoint create` to work in the designated copy.

## Durable context and checkpoints

The account-independent store is `projects/<name>/.router/state.sqlite3`. It contains project constraints, approved decisions, assumptions, module relationships, repository index records, checkpoints, usage, and a stat-validated cache of project/skill text. Human-readable project context remains in YAML/Markdown. SQLite FTS5 is used when available; otherwise context lookup falls back to simple lexical matching.

`checkpoint create` records the task ID/objective, completed and pending steps, decisions, assumptions, modified-file hashes, Git commit when available, validation results, and next action. `resume ID` validates file hashes, compiles the saved state into a new Codex invocation, and uses an ephemeral CLI session. A changed or missing modified file makes the checkpoint stale. Restore manually by reviewing or creating a new checkpoint if it is stale.

Run `index` after relevant repository changes. The indexer checks Git changes and file metadata first, rereads changed files only, parses changed Python files with `ast`, and stores file hashes/symbols. Router project context, run logs, and skills are excluded from the repository index because they have their own context path. Context selection is lexical and budgeted. `context` shows the selected context and the estimate. Constraints, the current request, selected skills, and the relevant checkpoint are retained even if they exceed the configured soft budget; the packet reports this.

## Run artifacts and usage

Each execution gets a new `runs/<timestamp>-<id>/` containing `task.json`, `packet.json`, `context_references.json`, `capabilities.json`, `events.jsonl`, `stdout.jsonl`, `stderr.txt`, `output.txt`, `usage.json`, and `validation.json`. `error.txt` is written on failure. Runs are not retried automatically; save a checkpoint and resume after an interrupted or exhausted run.

Codex token counts are marked measured only when JSONL usage events expose them. Otherwise the CLI records unavailable values and gives a separate rough estimate based on prompt characters divided by four. Router reports its own file reads and timing. Codex file-read and internal retry counts remain unavailable if the installed CLI does not expose them. Failed/interrupted executions save an automatic pending checkpoint and stop without retrying. The estimate is not a tokenizer measurement and Router makes no general claim of token savings or quality improvement.

## Tests

Run the offline test suite, including the mock execution test:

```powershell
python -m unittest discover -s tests -v
```

An optional live acceptance check can compare a baseline Codex call with a resumed call in fresh sessions. It uses the configured Codex account and may consume account usage. In PowerShell, enable it explicitly and choose an account-supported model if needed:

```powershell
$env:ROUTER_LIVE_ACCEPTANCE = "1"
$env:ROUTER_LIVE_MODEL = "gpt-5.6-terra"
python -m unittest tests.test_live_acceptance -v
Remove-Item Env:ROUTER_LIVE_ACCEPTANCE, Env:ROUTER_LIVE_MODEL
```

See `tests/test_live_acceptance.py`. The check reports its concrete size and rubric measurements and does not generalize them to other tasks.

## Limitations

- One local user; no GUI, vector database, job queue, or external LLM API.
- Context relevance uses lexical matches and repository metadata, not semantic search.
- Token estimates are approximate. Model completion quality requires an explicit task rubric.
- Codex authentication and availability are owned by the installed CLI. Router does not store credentials or rotate accounts.
- A successful process or validator report does not establish engineering correctness, safety, or standards compliance.
- Context and logs can contain sensitive project information; they remain local and are excluded from Git by default.
