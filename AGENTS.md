# AGENTS.md — ARES Agent Operating Guide

Repo-level instructions for any AI coding agent (Antigravity, OpenCode, Claude Code, Codex, Copilot, Cursor) working in this repository. Read this file before branching, coding, reviewing, or opening a PR. Workspace agent pipeline roles live in [`.agents/AGENTS.md`](.agents/AGENTS.md) and [`.agents/CLAUDE.md`](.agents/CLAUDE.md).

---

## 1. Project Snapshot

| Item | Value |
| :--- | :--- |
| Stack | Python 3.10+, Asyncio, DhanHQ v2, Supabase PostgreSQL, XGBoost 3.0.5, TypeSafe Jev |
| Tests | `python -m pytest tests/ -q` + 100% `system_one` coverage + PostgreSQL / `pglite` ready-watch SQL checks |
| Config & Strategy | Spot detector gates and profiles in `config_profiles.py`; runtime settings in `config.py` / `.env` |
| Integration (`staging`) | GitHub Actions CI only (no separate staging container or staging Supabase database) |
| Production (`main`) | Hostinger Mumbai VPS (`189.31.98.244`, `/opt/apps`, container `ares-xzy-gq`, Docker `python:3.10-slim` + Jev supervisor) |
| Default branch | `main` |

Full unit tests must pass locally before any commit is pushed.

---

## 2. Release Workflow (Two-Stage — Non-Negotiable)

This repository uses a **two-stage** release flow matching `SpanQuant` (`staging` = integration CI, `main` = Hostinger VPS production). It is not the single-branch `feature -> main` flow.

```text
feature/TASK-###-slug  ->  staging  ->  main
        (PR #A)             (PR #B release promotion)
```

| Stage | Action | Notes |
| :--- | :--- | :--- |
| **Feature branch** | `git fetch origin && git checkout -b feature/TASK-###-slug origin/staging` | Branch from `staging`, never from `main` |
| **Feature PR** | `gh pr create --base staging` | Humans merge; agents never merge |
| **Post-merge (integration)** | Verify PR merged and `staging` CI green; delete local feature branch | Record state in Obsidian as **Merged to `staging` (Pending Production Release)** — never claim Production |
| **Release PR** | When production release is in scope: diff `staging...main`, raise release PR `gh pr create --base main --head staging` | Lists all included changes; separate human review and manual merge |
| **Post-release** | Verify `main` CI + `deploy` job + Hostinger VPS `ares-xzy-gq` rollout, then mark **Released on Production** in Obsidian | Deployment verification is part of the gate |

Rules:
- Never push directly to `staging` or `main`.
- Never fast-forward `main` to `staging` outside a reviewed release PR.
- Never create a branch, CI workflow, or hosting change just to satisfy a workflow doc.
- Dependabot PRs target `staging` and follow the same two-stage path.
- `.github/workflows/ml_training.yml` pushes promoted weekly ML model artifacts directly to `main` and deploys; when `main` advances ahead of `staging`, sync `main` back into `staging` via a reviewed PR.
- Keep **one PR per task/issue** containing code, tests, and repo docs (`CHANGELOG.md` under `## [Unreleased]` and `docs/Ares Build Log.md` on the same feature branch).

---

## 3. Documentation & Vault Sync

- Repo docs ship **in the same PR as the code**: update `CHANGELOG.md` under `## [Unreleased]` and `docs/Ares Build Log.md`.
- Obsidian project vault: `~/Documents/Obsidian/Projects/Ares/` (`ARES.md` + `Ares Build Log.md`).
- Record `staging` merges in Obsidian as **Merged to `staging` (Pending Production Release)**, and mark **Released on Production** only after the release PR merges to `main` and Fly deployment succeeds.
- See [`.agents/AGENTS.md`](.agents/AGENTS.md) for Development Pipeline Modes (Code-First, Design-First, Research/Brainstorm), subagent phases, and PR body formatting (`-F temp_pr_body.md`).
