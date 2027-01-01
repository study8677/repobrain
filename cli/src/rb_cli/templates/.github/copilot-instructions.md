# GitHub Copilot bootstrap instructions

Follow the project instructions in `AGENTS.md`.

<!-- repobrain:living-knowledge:start -->
## Vibe Coding in three steps

1. **Find the code.** Use `rb context` with a short task, for example
   `rb context "trace refund retries"`. This runs `rb-context` locally without
   a model. Check relevant pitfalls and source references against the current files.
2. **Make and test the change.** Follow the project's conventions and run
   focused tests. Use `rb ask` for a model answer when requested. Pitfalls
   are advisory. They never block edits or commits.
3. **Share the lesson.** Review `rb pitfall list` for prior observations and
   `rb pitfall extract` for suggestions from recent fixes. Use `rb pitfall add`
   for a verified production issue. Leave out test-only failures and fixtures.

```sh
rb pitfall add "Refund retries pay twice" --rule "Reuse the request key" --anchor src/refunds.py
```

Use the actual problem, prevention and production file from your task.
<!-- repobrain:living-knowledge:end -->
