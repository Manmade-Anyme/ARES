# ARES Workspace Rules

Always adhere to the self-contained Global Development Rules (`file:///Users/manmadeanyme/.agents/skills/global-rules/SKILL.md`). Do not auto-load `Global Development Pipeline`, `coding-guidelines`, or `research-creativity-agent`.

## 1. Development Pipeline Modes

Every task must involve the Project Manager, Documentation, QA, and PR Reviewer agents. The Software Architect agent can be skipped only if there are no architectural changes.

Choose the appropriate mode based on scope:
*   **Code-First Mode** (< 1 day, quick features/fixes):
    1. PM phase: Define the task and create a directive if needed.
    2. Write failing unit tests first (TDD).
    3. Assist with minimal implementation to pass tests.
    4. Documentation phase: Update all documentation properly.
    5. Run Debug & QA steps to check coverage (target: 100%).
    6. PR Reviewer phase: Review the PR.
*   **Design-First Mode** (complex changes, > 1 day, architectural decisions):
    1. PM phase: Write a directive (`directives/TASK-###_[description].md`). **Wait for human approval.**
    2. Architect phase: Write an ADR (`directives/adr/TASK-###_[description].md`) detailing design and API contracts. **Wait for human approval.** *(Skip if no architectural changes)*
    3. Code Generator phase: Implement from the ADR.
    4. Documentation phase: Update all documentation properly.
    5. Run Debug & QA validation.
    6. PR Reviewer phase: Review the PR.
*   **Research/Brainstorm Mode** (exploring unknowns, stress-testing plans):
    1. Ask clarifying questions one at a time.
    2. Map out decision trees and document insights.

## 2. Git Branching & PR Gate (Two-Stage `staging` → `main`)

ARES uses a two-stage integration-to-production workflow (`staging` = integration CI, `main` = Hostinger VPS `ares-xzy-gq` production) matching [`AGENTS.md`](../AGENTS.md). Never commit directly to `staging` or `main`, and never fast-forward `main` to `staging` outside a reviewed release PR. *(Note: `staging` runs CI tests only; no separate staging container or staging database exists.)*

Every feature/fix task must follow this workflow:
1.  **Branch Out**: Before any code is changed, fetch latest refs and branch from integration: `git fetch origin && git checkout -b feature/[TASK_ID]-[description] origin/staging`.
2.  **Verify & Sync**: After QA approval, automatically update `CHANGELOG.md` (`## [Unreleased]`) and `docs/Ares Build Log.md` on the same branch (one PR per task). Dependabot PRs also target `staging` and follow this same two-stage path.
3.  **Commit & Push**: Commit with `feat([TASK_ID]): [Detailed Description]` and push the branch.
4.  **Raise Feature PR → `staging`**: Create a Pull Request targeting `staging`. To avoid shell substitution/expansion issues (e.g., with backticks or quotes in descriptions), write the PR description to a temporary markdown file (e.g., `temp_pr_body.md`) and run the PR creation command as:
    ```bash
    gh pr create --base staging --title "feat([TASK_ID]): [Detailed Description]" -F temp_pr_body.md
    ```
    Ensure the PR description includes:
    - **Problem**: What issue or request was addressed.
    - **Solution/Implementation**: A summary of what changes were made.
    - **Testing & Verification**: The test coverage report, verification steps, or deployment validations.
    Delete the temporary file after creation. If terminal/environment permissions restrict the command, provide the direct PR creation link. Print the PR URL and halt execution. Do not merge the PR yourself.
5.  **Release Promotion (`staging` → `main`)**: Once integration changes are verified on `staging` and production release is in scope, open a separate reviewed release PR (`gh pr create --base main --head staging ...`) listing all included changes. Human review and manual merge to `main` triggers Hostinger VPS production deployment (`.github/workflows/deploy.yml`). Whenever `.github/workflows/ml_training.yml` promotes weekly ML artifacts directly to `main`, sync `main` back into `staging` via a reviewed PR.
6.  **Merge Cleanup**: Once the human merges a PR:
    - Switch to `staging` (and `main` after release PRs) and pull latest.
    - Delete only merged local feature branches (`git branch -d feature/[TASK_ID]-[description]`). Keep `staging`, `main`, and remote branches intact.
    - Sync final status logs to Obsidian (`~/Documents/Obsidian/Projects/Ares/`), distinguishing **`Merged to staging (Pending Production Release)`** from **`Released on Production`**.
