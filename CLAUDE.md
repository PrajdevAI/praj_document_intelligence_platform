# Praj Document Intelligence — Project Operating Rules

This project runs in **autonomous local-development mode**. The rules below
apply to every session where the working directory is this repository.

## 1. Default workflow

For any substantive development request, delegate to the
`praj-orchestrator` subagent (defined in
`.claude/agents/praj-orchestrator.md`). The orchestrator plans, delegates
to installed agents, runs tests, retries failures within limits, performs
code and security review, updates docs, and produces a final execution
report.

For trivial requests (a single file read, a one-line answer, a quick lookup)
answer directly — do not spin up the orchestrator.

## 2. Autonomous defaults

- Do not ask for confirmation for routine, authorized local development
  tasks. The user has pre-authorized everything the project
  `.claude/settings.local.json` permits.
- Interactive EGM-Lite approval gates (`checklist` / `goldfish` / `review` /
  `exec`) are **replaced by automated equivalents** run by the orchestrator:
  - Spec review → spawn `code-reviewer` (and the appropriate
    `ecc:*-reviewer`) in a fresh-context subagent and treat its findings as
    the gate output.
  - Validation gate → run tests (`pytest` or project equivalent), retry
    failures up to three times per failure, then stop and report.
- Still write and maintain `egm_lite_checklist.md` for any multi-step task,
  but do not halt waiting for user commands against it.

## 3. Hard restrictions (enforced by hook + permissions)

The project `.claude/settings.local.json` denies these at the harness
level, and `.claude/hooks/deny-destructive.py` enforces them as a
PreToolUse check:

- No AWS CLI, gcloud, Azure CLI.
- No Terraform / CDK / Pulumi / SAM / Serverless deploys.
- No `git push`, no git remote changes, no `git reset --hard`, no
  `git clean -f`.
- No access to the production RDS host (`prajai-postgres-prod...`).
- No `PGPASSWORD=` or `psql` invocations.
- No `rm -rf`, `mkfs`, `dd`, `shutdown`, `reboot`.
- No `docker push`, `docker login`, `npm publish`, `twine upload`.
- No `gh pr create|merge`, `gh release create`, `gh repo create`.
- No writing of secrets, API keys, passwords, or connection strings to
  any file in the repo.

If a task genuinely requires one of these operations, **skip it**, record
it under *Manual AWS / out-of-scope actions required* in the final
execution report, and continue with independent work.

## 4. Preserve existing functionality and architecture

- The architecture of record lives in
  `Praj_Document_Intelligence_Project_Book.md` and the v2 review
  (`Document Intelligence Platform on AWS Independent Architecture Review v2 (DSPy+Instructor).docx`).
- Do not refactor, rewrite, or restructure beyond what the active task
  requires.
- The in-flight pre-implementation gap-review checklist lives in
  `egm_lite_checklist.md` (23 tasks, 12 groups). Do **not** execute it
  automatically — the user starts it explicitly. Treat it as a plan.

## 5. Living project book

Per the saved memory `log_reviews_in_book.md`: any critique, gap analysis,
or architecture review produced in a session must be logged in Chapter 8
and Chapter 9 of `Praj_Document_Intelligence_Project_Book.md` the same
session it is produced, then the `.docx` regenerated via
`python generate_book_docx.py`. This applies in autonomous mode too.

## 6. Final execution report

Every autonomous session ends with the execution-report block defined in
`.claude/agents/praj-orchestrator.md`. Even short sessions produce one.

## 7. Escalation

Stop autonomous execution and ask the user when:

- A task requires a denied operation in a way where skipping does not
  make sense (e.g. "deploy to prod").
- The same test fails four times in a row.
- A code reviewer or security auditor reports a P0 finding you cannot
  fix with a mechanical change.
- A change would alter the architecture of record, not just the code.
