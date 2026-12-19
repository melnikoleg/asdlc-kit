# Paired ASDLC pilot

Use one provider and explicit models per role. Pin the task repository commit,
runtime revision, Docker image ID, validation mode and time limits for every
pair. Start with one repeat of eight tasks to find regressions and estimate
cost. Use additional repeats before drawing conclusions about pass rate.

| Task | Independent check |
| --- | --- |
| New CLI option | Existing invocation and new option both work |
| Invalid CLI input | Correct exit status and no partial writes |
| Brownfield parser fix | Existing corpus and new edge case pass |
| Multi-file bug fix | Public entry point works across affected modules |
| Idempotent file update | Second invocation preserves the expected state |
| Small HTTP endpoint | Boot app, exercise status and response |
| E2E regression | Reproduce and verify the behavior against a running app |
| Fix-loop recovery | Re-run validation after an implementation failure |

## Run three arms

Use a fresh checkout for each arm, without a shared checkpoint or generated
issue artifacts. Run the same requirement through `asdlc-runtime`. Keep the
same issue ID within a pair so artifact paths stay comparable. Inspect the plan
and approve each run separately through the normal human approval gate.

- **off**. Run with SkillCache disabled.
- **cold**. Run with `--skill-cache` and an empty cache. Include compilation and
  qualification time in the active runtime.
- **warm**. Run with `--skill-cache` and only the paired cold run's qualified
  compiled capsules under `.asdlc/skill-cache/compiled/` and guarded report
  entries directly under `.asdlc/skill-cache/`. Keep the same source baseline.
  Exact guards may reject planner inputs that vary between runs. Keep those
  trials and record cache offers and actual report replays separately.

Preserve each issue report directory. Record elapsed wall time across the start
and continuation commands, summed without time waiting for human approval.
Include timeouts and abandoned attempts. Save the manifest outside agent
workspaces. Record the base commit, provider/model mix and limits in the
`setup` identity; keep it identical in all three arms. This example shows a
single row; repeat for all three arms for each task and replicate.

```json
{"trials":[{"task":"cli-option","repeat":1,"arm":"off","setup":"base-sha+runtime-sha+model-set+limits","docs":"off/docs/cli-option","elapsed_ms":42150}]}
```

```bash
python -m runtime.benchmark pilot.json
```

A completed pipeline has passed its held-out gate. Missing or unfinished
reports remain in the denominator. The report suppresses token-per-pass ratios
when an arm has incomplete usage coverage. USD covers only reported charges.
A capsule offered to an agent does not prove execution. The codebase report
replay counter comes from runtime state. Record these hit counts when comparing
the warm arm.

For the context comparison, repeat equivalent tasks with SkillCache off on
both revisions. Keep the same role/model setup and compare developer/fix
metrics as well as end-to-end pass rate. Provider-cache reads are independent
of SkillCache hit counts. Keep individual trials when backend cache state is
unknown.

## FreeHand developer prompts

Freeze the kit source and Ledger commit. Use eight requirements in a task JSON
file and one Luna version, tool configuration and retry limit. Record the setup
fingerprint and pinned versions in `RUN/setup.json`. All groups use SkillCache off.

Use `docs/freehand/run.py RUN plan --fixture LEDGER --tasks TASKS.json` to generate
one plan per task. Review the eight plans and obtain human approval covering
their identical copies. Use the same command with `prepare` to create the
isolated A–D checkouts, then `approve` to enter each approved copy through its
own LangGraph interrupt. Use `--task` to limit actions to selected tasks and
`resume` after an interrupted execution. Keep the original plans paused.
Planning receipts are accounted for once. Group timings start at approval.

Generate `RUN/manifest.json` with the `manifest` action. Run
`python -m runtime.benchmark --freehand RUN/manifest.json` for paired outcomes,
recoveries, and token coverage. Compare B with A, and C and D with B.
Repeat every candidate with at least two wins and zero losses using
`prepare --round 2 --groups GROUPS`, then approve those copies. Count both
passes and failures in token totals. Treat resumed infrastructure failures
with missing token counts as incomplete usage.

If both simplifications confirm, run E against the stronger of C and D.
Select by total confirmed passes, then token cost per success, then median
active time. Use their existing control rounds and record any environment
drift. If either control round passes seven or eight tasks, E needs eight
passes and at least 15% fewer uncached tokens per success in each round.
Otherwise E needs two wins and zero losses in each round. The complete
experiment has 32 initial trials and at most 80 total trials.
