# Project context

Follow the project instructions in `AGENTS.md`.

1. Use `rb context "task description"` for local source evidence and advisory
   pitfalls. It runs `rb-context` without calling a model. Add `--anchor SYMBOL`
   for an exact lookup or `--impact` to trace callers.
2. Check the cited files, edit and test. Use `rb ask "question"` when a model
   answer is requested. Pitfalls never block edits or commits.
3. Use `rb pitfall list` to review prior lessons and `rb pitfall extract` to
   preview Git fixes. Save a verified lesson with `rb pitfall add`.

Use `rb refresh --scan-only` to update the local index without a model.
Check `rb refresh --status` for the active version of the repository knowledge.
