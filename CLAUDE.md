@AGENTS.md

# Claude Code notes

Everything above (from `AGENTS.md`) applies. This section only adds what is specific to Claude Code.

## Rules

- `.claude/rules/*.md` are **generated** from `.cursor/rules/*.mdc`. Never edit them by hand: change the `.mdc`, then run `make sync-claude-rules`. CI fails when they drift (`make check` too).
- Rules with `alwaysApply: true` load every session. Scoped rules (backend, frontend, tests, DevOps) load when you work on matching files; read the matching `.cursor/rules/*.mdc` yourself if you plan a change before opening any file.
- Cursor hooks (`.cursor/hooks/`) do **not** run in Claude Code. Their checks (ruff format, secret and unsafe-subprocess scan) are your job: run the commands below before you report a change as done.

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
