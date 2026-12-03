# ARES Workspace Rules

Always adhere to the Global Development Pipeline workflows when performing any work in this workspace. Make sure to use ai-grep and caveman skill for you internal communication. Refer from here `file:///Users/manmadeanyme/.agents/skills/Global Development Pipeline/SKILL.md`

## 1. Development Pipeline Modes

Choose the appropriate mode based on scope:
*   **Code-First Mode** (< 1 day, quick features/fixes):
    1. Write failing unit tests first (TDD).
    2. Assist with minimal implementation to pass tests.
    3. Run Debug & QA steps to check coverage (target: 100%).
*   **Design-First Mode** (complex changes, > 1 day, architectural decisions):
    1. PM phase: Write a directive (`directives/TASK-###_[description].md`). **Wait for human approval.**
    2. Architect phase: Write an ADR (`directives/adr/TASK-###_[description].md`) detailing design and API contracts. **Wait for human approval.**
    3. Code Generator phase: Implement from the ADR.
    4. Run Debug & QA validation.
*   **Research/Brainstorm Mode** (exploring unknowns, stress-testing plans):
    1. Ask clarifying questions one at a time.
    2. Map out decision trees and document insights.

## 2. Git Branching & PR Gate (Two-Stage `staging` → `main`)

ARES uses a two-stage workflow (`staging` = integration CI, `main` = Fly.io `ares-xzy-gq` production) matching [`AGENTS.md`](../AGENTS.md). Never commit directly to `staging` or `main`, and never fast-forward `main` to `staging` outside a reviewed release PR.

Every feature/fix task must follow this workflow:
1.  **Branch Out**: Before any code is changed, fetch and branch from integration: `git fetch origin && git checkout -b feature/[TASK_ID]-[description] origin/staging`.
2.  **Verify & Sync**: After QA approval, automatically update `CHANGELOG.md` (`## [Unreleased]`) and `docs/Ares Build Log.md` on the same branch (one PR per task). Dependabot PRs also target `staging`.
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
5.  **Release Promotion (`staging` → `main`)**: Once verified on `staging`, raise a separate release PR (`gh pr create --base main --head staging ...`) for human review/manual merge to trigger Fly production deployment. Whenever `.github/workflows/ml_training.yml` pushes promoted ML artifacts directly to `main`, sync `main` back into `staging` via a reviewed PR.
6.  **Merge Cleanup**: Once the human merges the PR:
    - Pull `staging` (and `main` after release PRs), delete only the local feature branch (`git branch -d feature/[TASK_ID]-[description]`), and keep remote branches + persistent `staging`/`main` branches intact.
    - Sync final status logs to Obsidian (`~/Documents/Obsidian/Projects/Ares/`), marking **`Merged to staging (Pending Production Release)`** vs **`Released on Production`**.
