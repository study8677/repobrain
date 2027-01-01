# Living knowledge and advisory reminders

This offline benchmark uses English and Chinese examples in temporary Git
repositories. It needs no model, credentials or prior index. Run it from the
repository root after [local setup](../../CONTRIBUTING.md#local-setup).

```bash
python benchmarks/living-rules/run_benchmark.py
python benchmarks/living-rules/run_benchmark.py --json
```

Both forms run the same six suites. The JSON report includes each metric's
numerator, denominator, target and failures. The benchmark exits with code 1
if an assertion fails. A pitfall match only contributes evidence to the query.

## What the suites measure

The [fixtures](cases.json) use fixed timestamps for freshness checks.
Version 2 measures which reminders reach a developer and whether a lookup
leaves the source untouched.

| Suite | Checks |
| --- | --- |
| A · Retrieval | Compare exact record IDs for path, symbol, English and Chinese queries. Check that both context schemas omit one-off reports and retain relevant reminders under a tight budget. |
| B · Source drift | Change declarations, remove files and convert line endings. Check freshness warnings and recovery after rebaselining verified references. |
| C · Expiry | Exercise date boundaries and time zones. Expired advice must carry a warning and stay out of fresh reminders. |
| D · Recurrence | Repeat five reports by ID or similarity and keep distinct issues separate. Look up advice across eight edit scenarios and check that the source stays intact. |
| E · Git drafts | Match fixes to production files in Python, TypeScript, Go, Java and Rust. Verify that previews leave no store and that unrelated reports do not appear in file queries. |
| F · Confidence | Compare current, changed and missing files at 0, 89, 90 and 180 days. Check decay and the exact IDs of fresh recurring observations. |

Run the JSON command to capture current measurements and timings. Earlier
benchmark versions used different criteria for repeated reports.
