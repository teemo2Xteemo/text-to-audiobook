# AI coding governance

This directory is the human-readable companion to Cursor rules (`.cursor/rules/`) and hooks (`.cursor/hooks.json`).

Claude Code reads [`CLAUDE.md`](../../CLAUDE.md) (which imports `AGENTS.md`) and `.claude/rules/`. Those rules are generated from `.cursor/rules/` by `make sync-claude-rules`; CI fails if they drift. Edit the `.mdc` source only.

The product is a **multilingual story → audiobook** pipeline. Requirements: [`text-story-to-audiobook-requirements.md`](../../text-story-to-audiobook-requirements.md). Chinese → Vietnamese is an **example acceptance path**, not the system design.

## Read order for agents

1. [`AGENTS.md`](../../AGENTS.md) — short non-negotiables
2. `.cursor/rules/00-core.mdc` and `01-architecture.mdc`
3. This folder, then the ADR that matches the change
4. [implementation-plan.md](implementation-plan.md) when starting or extending application work
5. Scoped rules for the files you will edit

| Doc | Purpose |
| --- | --- |
| [architecture-rules.md](architecture-rules.md) | Why the architecture exists and requirements conflicts |
| [target-structure.md](target-structure.md) | Required repo layout (fill missing folders in plan order) |
| [implementation-plan.md](implementation-plan.md) | Accepted MVP milestone sequence (M1–M13) |
| [coding-workflow.md](coding-workflow.md) | Step-by-step agent workflow |
| [provider-development.md](provider-development.md) | How to add translation/TTS adapters |
| [testing-strategy.md](testing-strategy.md) | What to test and how to isolate providers |
| [hooks.md](hooks.md) | What hooks do, when they fire, future hooks |
| [../adr/README.md](../adr/README.md) | Architecture Decision Records |

## Plans

Milestone plans that extend [`implementation-plan.md`](implementation-plan.md) live in `plans/`. Feature specs and their execution plans live in [`../superpowers/`](../superpowers/) and stay there.

- [M14 Ollama TranslateGemma translation adapter](plans/m14-ollama-translation-adapter.md) — optional post-M13 provider (ADR 0011 / issue #12)

## What this repo is today

Governance plus an accepted implementation plan. **M1**–**M13** are implemented (API + Redis Compose, domain ports, job HTTP, pipeline orchestrator, RQ worker + DI + capabilities + Compose worker, Vite job UI, conservative narration, NLLB CPU adapter + language detector, Edge TTS + FFmpeg normalize, chunk retry, checkpoint resume, translation/TTS cache, Compose completeness / MVP acceptance). Missing cache is not a license to invent an unrelated stack. Reuse `backend/app/domain` — do not duplicate ports. Follow `target-structure.md`, ADR 0010, and `implementation-plan.md`.
