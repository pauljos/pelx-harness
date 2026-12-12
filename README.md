# Submission template: Pi on Claude Opus 5.5

A working entry for the Physical-Engineering’s Last Exam harness competition: the [Pi](https://github.com/badlogic/pi-mono) coding agent calling `google-cloud/claude-opus-5-5`.

## Use it

1. Click **Use this template**. Public works. Make it private if you add a `.env` with API keys or want to keep your code to yourself, and install the [PLE-submission](https://github.com/apps/ple-submission) app on it.
2. Clone it next to the competition repository and set `name` in `submission.yaml`.
3. From the competition repository, check the entry and run the dev set (a `google-cloud` model needs a local proxy, see `docs/models.md`):
   ```bash
   uv run python -m kit check ../your-repo
   uv run python eval/run.py ../your-repo     # writes artifacts/
   ```
4. Commit everything, `artifacts/` included, push, and submit the commit on the competition site.

`artifacts/` already holds a dev-set run of Pi on Claude Opus 5.5 over all 29 dev tasks, so the template can be submitted unchanged. Once you change anything, `name` included, step 3 replaces it with your harness's run.

## Files

| File | Purpose |
|---|---|
| `submission.yaml` | The model, and the install and start commands |
| `serve.py` | The WebSocket endpoint: hands each task to `harness.solve` |
| `harness.py` | Runs Pi on each task. Edit `NOTE` (prompt), `THINKING`, or `UNKNOWN_MODEL` (limits for a model Pi doesn't know) |
| `verify.py` | Deterministic deliverable-verification gate: parses the instruction for the required deliverable, checks it exists on the task filesystem, and feeds concrete failures back for a bounded fix round |
| `task-tools.ts` | Points Pi's `read`, `write`, `edit` and `bash` tools at the task container |
| `taskbridge.py` | The competition protocol |
| `package.json`, `package-lock.json` | Pi 1.1.0 and every package it uses, pinned. To upgrade, edit `package.json`, run `npm install --package-lock-only`, commit both |
| `artifacts/` | The dev-set artifacts the portal grades, one folder per dev task |
| `AGENTS.md` | The full rules, for a coding agent working on your entry |

## Verification gate

`verify.py` targets the two dominant `G=0` failure modes on the dev set — a run
that ends without saving its deliverable (empty `files`), and a deliverable
written to the wrong place or format. After Pi returns, the gate:

1. extracts the required deliverable(s) from the task instruction (by phrase,
   not by hard-coded task id);
2. checks each one on disk — exact path for `submission.zip` / `solution.py` /
   `model.ifc` tasks, basename search across the graded directories for rubric
   `.docx` tasks, and non-empty-directory for `output/` tasks — plus a
   structural check (zip/Office archive, Python parse, IFC STEP header, PDF
   magic);
3. on failure, feeds the concrete, file-specific problems back to Pi for a
   bounded fix round (`MAX_FIX_ROUNDS`, `MIN_FIX_STEP_SEC` in `harness.py`),
   respecting the remaining task deadline.

The gate is conservative: it only flags a missing, empty, or structurally
invalid file, never a content judgment, and it declines to hold a task whose
instruction has no recognised deliverable phrasing.

