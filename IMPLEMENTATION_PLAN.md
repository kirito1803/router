# Router V0.1 Implementation Plan

The work stays inside the existing modular Python/SQLite CLI. P0 is completed and regression-tested before the optional P1/P2 work.

## P0 — Reliability and security

1. Add sensitive path/text screening, Git ignore and `.routerignore` discovery, symlink containment, and per-workspace index isolation.
2. Refresh the selected workspace before context compilation. Track Git revisions separately so changed files are updated incrementally and unchanged files are reused.
3. Replace buffered execution with `Popen` stream readers, durable stdout/stderr/event artifacts, partial output recovery, process-group cleanup, and distinct completion/failure/interruption/usage-exhaustion statuses.
4. Persist stable task IDs and immutable objectives. Restore only by exact task ID; record periodic checkpoints, known progress, dependency fingerprints, and artifact paths.
5. Add focused regressions for ignored credentials, prompt screening, workspace isolation, revision freshness, exact task IDs, stream interruption, and no retry behavior.

## P1 — Context efficiency

1. Use Unicode tokenization and configurable bilingual aliases.
2. Extend project memory with stable constraint keys, values/units, approval state, source references, revision anchors, conflicts, and supersession.
3. Extend the Python AST index with qualified names, start/end lines, signatures, and dependencies; include selected symbol bodies and short text excerpts instead of arbitrary file prefixes.
4. Probe installed `codex exec resume --help`; use native continuation only if the CLI explicitly exposes compatible workspace/sandbox controls, otherwise use portable checkpoints.

## P2 — Evaluation and delivery

1. Replace the artificial marker task with a bounded engineering calculation and identical rubric across variants.
2. Hold model, workspace, repository revision, task, and sandbox fixed. Randomize fresh baseline/Router order; count every turn in native continuation workflows.
3. Report measured Codex tokens separately from estimates and local preparation overhead. Keep live evaluation opt-in.
4. Publish review findings, architecture, changelog, benchmark method, SQLite migration guidance, CLI usage, and limitations.

## Verification

Offline verification command:

```powershell
python -m unittest discover -s tests -v
```

The live benchmark is skipped unless `ROUTER_LIVE_ACCEPTANCE=1`. On the installed Codex CLI checked for this version, resume help lacks `--cd` and `--sandbox`; the verified configuration therefore uses portable checkpoint restoration.
