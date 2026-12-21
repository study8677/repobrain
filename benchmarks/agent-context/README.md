# Agent context change tasks

This opt-in pilot measures whether an agent makes all and only the necessary
edits. One task has policy exceptions in a single checkout. The other crosses
four checkouts with competing versions and namespaces. Both use synthetic
Python source, independently of the refund scaling benchmark.

## Observed results

Two local development runs used the frozen edits below and the same
`gemini-4-neon-high` model in independent, text-only `agy` sessions.
The [pilot](results/pilot.json) preceded separate rule review. The
[second run](results/reviewed.json) included rule review and ranked connected
endpoints ahead of unlinked vocabulary matches. Both runs scored 10/10,
including 2/2 for the native baseline in each run. The tiny source snapshot
already contained all necessary information. This shows no measurable
improvement in edit correctness on these tasks.

Each stage cell for the second run gives seconds and tokens from the CLI's
reported `total_tokens`. Numbers include host overhead and cannot be used as a
billing statement. Builds ran with two checkout workers and a target of 1,800
module characters on macOS arm64, Python 3.12.11. Timings include process
startup. Concurrent trials and service latency limit speed comparisons.

| Task | Arm | Build | Local query plus optional ask | Coding response |
| --- | --- | ---: | ---: | ---: |
| single | native | 0.00 / 0 | 0.00 / 0 | 17.27 / 3,896 |
| single | static | 0.30 / 0 | 0.14 / 0 | 17.30 / 3,873 |
| single | ai | 109.63 / 21,554 | 0.15 / 0 | 18.45 / 5,768 |
| single | static-deep | 0.30 / 0 | 0.34 / 0 | 18.15 / 3,904 |
| single | ai-deep | 109.63 / 21,554 | 35.89 / 7,684 | 15.84 / 5,998 |
| multi | native | 0.00 / 0 | 0.00 / 0 | 17.35 / 3,846 |
| multi | static | 0.53 / 0 | 0.23 / 0 | 16.62 / 4,171 |
| multi | ai | 183.50 / 65,841 | 0.24 / 0 | 16.76 / 5,899 |
| multi | static-deep | 0.53 / 0 | 0.44 / 0 | 16.15 / 3,717 |
| multi | ai-deep | 183.50 / 65,841 | 43.34 / 11,413 | 16.29 / 7,122 |

Both unhinted Chinese tasks returned zero static matches. The AI index
returned six single-repository source matches and eleven multi-repository
matches, with two live-namespace links in the latter. The multi-repository
first page omitted six snippets. Both deep arms ran the same explicit
`rb-ask --project … --json` procedure using the [evidence prompt](../../engine/repobrain_engine/hub/ask_evidence.py).
With zero static evidence the answer engine returned a gap without calling a
model. These arms measure actual product behavior and cannot isolate a pure
extra-inference effect. This trial does not test navigation of an unfamiliar
large project.

Recompute scores from saved JSON submissions keyed by case and arm.

```bash
python benchmarks/agent-context/benchmark.py report benchmarks/agent-context/results/pilot.json
python benchmarks/agent-context/benchmark.py report benchmarks/agent-context/results/reviewed.json
```

## Run

Use the [local development environment](../../CONTRIBUTING.md#local-setup).
The harness itself runs offline. Only the operator's chosen refresh, deep
analysis and answering commands may contact models.

```bash
bench=benchmarks/agent-context/benchmark.py
work=$(mktemp -d)
python "$bench" prepare "$work/static"
python "$bench" prepare "$work/ai"
python "$bench" prepare "$work/native"
```

Each fresh directory contains `single/` and `multi/`. Each case has a
`.repobrain/project.json` and one Git checkout per member, with identical
source and commit IDs across these copies. No questions or grading keys
are written into them. Build each index **before** revealing the task.

```bash
case_id=multi
member_list=.repobrain/project.json
rb-refresh --project "$work/static/$case_id/$member_list" --scan-only
rb-refresh --project "$work/ai/$case_id/$member_list" --facts
question=$(python "$bench" task "$case_id")
for variant in static ai; do
    rb-context --project "$work/$variant/$case_id/$member_list" \
        --task "$question" --schema context.v2 --impact > "$work/$case_id-$variant.json"
done
python "$bench" prompt "$case_id"
python "$bench" prompt "$case_id" --context "$work/$case_id-ai.json"
```

Repeat for `single`. Check each exit status. A build or query failure stays
in that arm's record. Never supply the successful output from another arm.
Retain `partial` results and coverage warnings when assessing a partial query.

## Fixed comparison

Every prompt includes exactly the same numbered source files and question
for that case. No anchor, filename hint, expected edit count or answer is added.
The native baseline gives the agent the whole small source snapshot to read.
All arms use a fresh text-only model session with identical model, effort,
output budget and time limit. Send **only the prompt text**. Run the model in
an empty isolated workspace without tools or access to this repository. The
answers are checked in for reproducibility, so blindly running an agent from
the benchmark folder would invalidate the comparison.

| Arm | Supplemental input to `prompt CASE` |
| --- | --- |
| `native` | None |
| `static` | `--context` with static query output |
| `ai` | `--context` with the query over precomputed model facts |
| `static-deep` | Static context plus `--deep` with one separate analysis of that evidence |
| `ai-deep` | AI context plus `--deep` with the same analysis procedure |

For both deep arms, give a separate model only the question and the
corresponding evidence. Ask for relevant rules, affected locations, source
citations and gaps. Do not give it the grading keys or the other arm's
output. Record the model and analysis prompt alongside the trial. This
measures extra inference as a separate treatment. An external analysis
step does not validate a product's native cross-repository answer API.

## Replay

The agent emits a JSON object with `edits` and `evidence` arrays. Each edit
specifies `path`, a one-based `line` and a JSON literal `value`. Evidence rows
specify the original `path` and `line` of each edit. The scorer only considers
fixed, unambiguous literal slots. It applies substitutions in memory,
parses the changed lines in their source files, and never writes or executes
submitted code. Paths are keys in the frozen inventory, never filesystem
arguments. Passing requires all intended changes, no unrelated changes and
exact supporting references. This is a constrained edit test, not a measure
of unrestricted coding or factual correctness of free-form prose.

```bash
python "$bench" grade multi "$work/answer.json"
python "$bench" report "$work/results"
pytest -q benchmarks/agent-context/test_benchmark.py
```

`grade` takes a raw answer and exits 0 for success or 1 for a failed grade.
For `report`, store one JSON record per planned cell under
`results/CASE/ARM.json`. A record contains either `response` with the original
answer object, or `error` with one of `build_failed`, `query_failed`,
`agent_failed`, `invalid_output` or `timeout`. Supply an optional `metrics`
object with the following nonnegative integer measurements.

- `build_ms`, `query_ms`, `agent_ms` measure preparation after checkout,
  retrieval including optional deep analysis, and the final coding call.
- `build_tokens`, `query_tokens`, `agent_tokens` count model usage for the
  corresponding stages. Record a confirmed no-model stage as 0 and
  unavailable usage as null. A host without token accounting has unknown
  usage even if it emits zeros. A total is null if any component is unknown.
- `tool_calls` counts explicit tool invocations, including context lookup and
  any separate deep lookup. Use the same counting convention in all arms.

Each row includes task, repository count and status. Valid patches also
report missed edits, extra edits, wrong values, missed and extra repositories,
uncited edits and unsupported citations. Invalid, missing and timed-out
responses stay in the denominator. A shared cold build can be reported in
each applicable arm as its independent startup cost. Do not add these arm
totals to infer an actual bill. Show each case separately. Two tasks cannot
establish a general improvement in speed, correctness or cost.
