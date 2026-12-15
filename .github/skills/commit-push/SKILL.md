---
name: commit-push
description: Review and commit current changes, push the current branch, and open a pull request for approval when it is not main.
disable-model-invocation: true
---

Commit and push the current repository changes only when the user explicitly invokes this skill or requests the operation.

1. Check the current branch, upstream, and `git status`. Review staged, unstaged, and untracked changes, including untracked file contents. Do not include ignored files, secrets, credentials, local data, or unrelated files. If any change is unclear or appears sensitive, stop and ask before staging.
2. Run the smallest relevant tests for the changes. If they fail, do not commit; report the failure.
3. Stage all reviewed, intended changes with `git add -A`, then inspect the staged file list and diff. Unstage and exclude anything sensitive or unintended; if the remaining scope is unclear, stop and ask.
4. Create a concise commit message describing the complete staged changes. Do not amend existing commits. Include the repository-required `Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>` trailer unless the user explicitly asks otherwise.
5. Push `HEAD` to the same branch on `origin` (set its upstream if needed). Never force-push or push a different branch. If the push is rejected or fails, stop and report the error without rebasing or retrying destructively.
6. If the current branch is not `main`, check for an existing open pull request from that branch to `main`. Reuse it if present; otherwise, create one with GitHub CLI using `main` as the base and the current branch as the head. Describe the changes and test results. Never approve, merge, or close the pull request. If creation fails or the branch has no changes relative to `main`, report the reason without claiming a PR was created.
7. Report the resulting commit hash and push outcome. For a non-`main` branch, include the pull request URL so the user can review and approve it. If there are no intended changes, do not create an empty commit; still check for or create a PR when the branch has existing changes to propose.
