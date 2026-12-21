# Refund context scaling benchmark

After [local setup](../../CONTRIBUTING.md#local-setup), run from the repository root.

```bash
python benchmarks/context-scaling/benchmark.py --sizes 3 20 40 100 --repeats 3
python benchmarks/context-scaling/benchmark.py --schema context.v2 --sizes 3 20 40 100 --repeats 3
```

Use `--sizes 20` for a shorter run. This benchmark is opt-in and runs offline
with temporary Git checkouts. It needs no model, API key, or index refresh.
It cleans up the checkouts on exit.

Each project contains the same synthetic web → API → worker trace and enough
unrelated catalog services to reach the requested size. Each query uses the
`submitRefund` anchor and the same three fixture file hints. The benchmark
calls the engine behind `rb-context`, comparing all repositories with
`--repo web --repo api --repo worker`. At 32,000 characters it requires the
HTTP and event links, with no unrelated evidence or omissions.

The table gives median initial query time in milliseconds, compact JSON size
in characters, and omitted evidence, links, and impact counts. The default
`context.v1` run reports a metadata-only budget error at 6,000 characters
with its median latency when it cannot fit repository status. Response size
and omission counts are unavailable in that case.

`context.v2` requires a complete trace at **both** budgets. The first response
must include every cited repository and accurate selected and inspected
counts. The last value in each cell counts additional repository detail
pages. The benchmark follows the cursors once per cell, verifies each page's
budget, and checks that every selected member is accounted for exactly once
in the detailed inventory. After timing the largest project, an additional
check introduces an uncommitted change and a missing checkout. Both must be
visible immediately, with explicit partial coverage and the trace intact.

Fixture setup, validation, pagination, report formatting and CLI startup
are outside the timed interval. Timing has no pass threshold. This benchmark
measures retrieval given the right hints. It does not measure automatic task
routing, AI-generated knowledge or success at editing code. See the separate
[agent context tasks](../agent-context/README.md) for that comparison.

## Local validation

One macOS arm64 run on Python 3.14.3 used the commands above, with three
repetitions per cell. These are observations from the development checkout
based on `95afd9a`, not release thresholds. Both v2 budgets preserved the
HTTP and event links and returned all matched evidence. The extra check
selected 101 members, inspected 100 and reported both exceptional members.

| Members | v1 at 6,000 | v2 at 6,000 (ms / chars) | v2 detail pages | v2 at 32,000 (ms / chars) |
| ---: | --- | ---: | ---: | ---: |
| 3 | complete | 46.5 / 2,472 | 0 | 47.9 / 2,472 |
| 20 | complete | 272.1 / 5,518 | 0 | 271.3 / 5,518 |
| 40 | status needs 6,513 chars | 540.3 / 2,520 | 2 | 570.3 / 9,098 |
| 100 | status needs 16,053 chars | 1,378.6 / 2,523 | 4 | 1,367.1 / 19,841 |

The smaller initial v2 payload at 40 members reflects deferred member
details. Every selected repository is still inspected. Fetching all
details adds the indicated pages and their own retrieval costs.
