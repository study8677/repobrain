# Refund context scaling benchmark

After [local setup](../../CONTRIBUTING.md#local-setup), run from the repository root.

```bash
python benchmarks/context-scaling/benchmark.py --sizes 3 20 40 100 --repeats 3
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

The table gives median query time in milliseconds, compact JSON size in
characters, and omitted evidence, links, and impact counts. Checkout setup,
result validation, serialization for reporting, and CLI startup are outside
the timing. At 6,000 characters, a metadata-only budget error includes its
median query time. Response size and omission counts are unavailable in that
case. Timing has no pass threshold.
