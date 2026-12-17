@AGENTS.md

# Claude Code notes

Everything above (from `AGENTS.md`) applies. This section only adds what is specific to Claude Code.

## Rules

- `.claude/rules/*.md` are **generated** from `.cursor/rules/*.mdc`. Never edit them by hand: change the `.mdc`, then run `make sync-claude-rules`. CI fails when they drift (`make check` too).
- Rules with `alwaysApply: true` load every session. Scoped rules (backend, frontend, tests, DevOps) load when you work on matching files; read the matching `.cursor/rules/*.mdc` yourself if you plan a change before opening any file.

## Hooks

`.claude/settings.json` runs thin adapters in `.claude/hooks/` that reuse the Cursor hook logic in `.cursor/hooks/` (one policy, two agents):

- **PreToolUse(Bash)**: denies force-push and `rm -rf /`; asks on `ffmpeg` through `sh -c` / shell expansion and on echoing credential env vars.
- **PostToolUse(Write/Edit)**: formats the file (ruff / prettier when installed), then scans it for secrets, `shell=True` / `os.system`, vendor imports in domain/application/API, and hard-coded voice IDs. Fix every finding it reports before moving on.

Change a policy in `.cursor/hooks/` (`before_shell.classify`, `lib.scan_text`), not in the adapters. Hooks do not replace tests: still run the commands below.

## Commands (repo root)

| Task | Command |
| --- | --- |
| Setup venv + node_modules | `make setup` |
| Backend unit tests | `make test-backend` (`pytest -m "not integration"`) |
| One backend test file | `backend/.venv/bin/pytest backend/tests/<path> -q` |
| Backend lint / format | `make lint-backend` / `make format-backend` |
| Frontend tests / typecheck | `make test-frontend` / `make typecheck-frontend` |
| Everything CI runs | `make check` |
| Policy scan only | `python3 .github/scripts/scan_repo.py` |

Run the narrowest test first, then `make check` before committing. Never run integration tests (live Edge/NLLB/FFmpeg) unless asked.

## Where things live

- Backend: `backend/app/{api,application,domain,infrastructure,providers,workers,config}`. Ports and job FSM: `backend/app/domain/ports.py`, `backend/app/domain/jobs.py`. Pipeline stages: `backend/app/application/pipeline/`.
- Frontend: `frontend/src/{api,hooks,components,lib}`. Tests sit next to the file (`*.test.tsx`).
- Decisions: `docs/adr/`. Milestones: `docs/ai/implementation-plan.md`, `docs/ai/plans/`. Feature specs and plans: `docs/superpowers/`.

## Git

- Commit style: `feat: …`, `fix: …`, `test: …`, `docs: …`, with the issue number when there is one: `(#28)`.
- PRs follow `.github/pull_request_template.md`.
- Never commit `.env`, model files, or generated audio.
