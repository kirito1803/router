# Router Context Benchmark Methodology

## Purpose

Compare task completion quality and total workflow usage for three approaches:

1. **Native Codex continuation**: a Codex session reads the supplied project inputs, then continues the task in the same session. Count both turns.
2. **Fresh baseline**: a fresh Codex invocation receives the same user objective and repository. The prompt includes the full project YAML/Markdown context and does not receive a Router-selected repository excerpt or checkpoint.
3. **Fresh Router restoration**: a fresh Codex invocation receives the same user objective, the valid exact-task checkpoint, and the task-specific Router context packet.

The opt-in executable example is `tests/test_live_acceptance.py`. It runs baseline and Router variants in randomized order and only runs the native arm if the installed CLI's resume help confirms compatible workspace and sandbox options.

## Controls

- Use the same committed fixture repository revision, worktree contents, route, sandbox mode, task objective, Codex executable, model, and acceptance rubric for all variants.
- Hash relevant fixture files before and after the comparison. Record the Git revision and file hashes in the report.
- Keep all variants on the same source workspace. Use separate run directories so artifacts do not affect the fixture.
- Do not let one variant write files that become input to another. The example uses read-only execution.
- Randomize fresh baseline/Router order to reduce fixed-order cache bias. Report cached input separately from total input.
- For native continuation, include the setup/extraction turn, continuation turn, and any AI-generated summary/checkpoint turn in total workflow usage. Local deterministic SQLite checkpoint preparation is reported as elapsed time, not token usage.

## Quality rubric

The opt-in fixture is a bounded load comparison with known inputs. It scores independently whether output includes:

- factored load of 490.5 N;
- combined rated capacity of 1200 N;
- approximately 40.9 percent utilization;
- a PASS result.

The rubric checks output evidence only. It is not a domain certification or a safety validation.

## Measurements

Record these values per run and sum them across all workflow turns for an approach:

- Codex-reported input tokens, cached input tokens, and output tokens when present;
- Router-estimated prompt and selected-context tokens, clearly labeled approximate;
- Codex-reported file reads when exposed, otherwise unavailable;
- Router context preparation seconds and actual Router text-file reads;
- execution duration, retry count, checkpoint preparation time, and run artifact IDs;
- each rubric result and overall completion quality.

Do not substitute character-based estimates for measured provider/CLI usage. Missing metrics stay `unavailable`; estimates stay `estimated`. A token-savings percentage may be calculated only when measured totals exist for comparable variants, and must be described as specific to those runs.

## Interpretation limits

The live test is a functional acceptance example, not a statistically meaningful benchmark. Use several paired engineering tasks, repeat each pair with randomized order, preserve the same model and repository revisions, and report the full distribution before making a general efficiency or quality claim. Native continuation is omitted when the installed CLI cannot explicitly preserve the same workspace and sandbox on resume. On the currently inspected installation, `codex exec resume --help` lacks `--cd` and `--sandbox`, so the Router selects portable checkpoint restoration.
