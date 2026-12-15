import subprocess

import pytest

from telegram_copilot_bot.config import Project
from telegram_copilot_bot.git_service import GitOperationError, GitService
from telegram_copilot_bot.state import ProjectState


def _git(arguments, cwd):
    subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _create_local_remote(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    remote = tmp_path / "origin.git"
    source = tmp_path / "source"
    remote.mkdir()
    source.mkdir()

    _git(["init", "--bare", "--initial-branch=main"], remote)
    _git(["init", "--initial-branch=main"], source)
    _git(["config", "user.name", "Test User"], source)
    _git(["config", "user.email", "test@example.com"], source)
    (source / "README.md").write_text("initial\n", encoding="utf-8")
    _git(["add", "README.md"], source)
    _git(["commit", "-m", "Initial commit"], source)
    _git(["remote", "add", "origin", remote.as_uri()], source)
    _git(["push", "-u", "origin", "main"], source)
    return remote.as_uri()


def test_prepare_task_clones_syncs_and_creates_isolated_branch(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")

    task_id, branch = service.prepare_task_branch(project, "Corrigir funções em português")

    assert task_id
    assert branch.startswith("copilot/")
    assert "corrigir-funcoes-em-portugues" in branch
    status = service.status(project)
    assert status.branch == branch
    assert not status.changes


def test_projects_use_separate_checkout_directories(tmp_path):
    backend_url = _create_local_remote(tmp_path / "backend")
    mobile_url = _create_local_remote(tmp_path / "mobile")
    service = GitService(tmp_path / "workspaces")

    service.prepare_task_branch(Project("backend", "Carmelo", backend_url), "Tarefa backend")
    service.prepare_task_branch(Project("mobile", "Mobile", mobile_url), "Tarefa mobile")

    backend_checkout = tmp_path / "workspaces" / "backend"
    mobile_checkout = tmp_path / "workspaces" / "mobile"
    assert backend_checkout.is_dir()
    assert mobile_checkout.is_dir()
    assert backend_checkout.resolve() != mobile_checkout.resolve()
    assert (backend_checkout / "README.md").read_text(encoding="utf-8") == "initial\n"
    assert (mobile_checkout / "README.md").read_text(encoding="utf-8") == "initial\n"


def test_diff_and_status_show_local_modifications(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Alterar apresentação")
    checkout = tmp_path / "workspaces" / "backend"
    (checkout / "README.md").write_text("updated\n", encoding="utf-8")

    diff_text = service.diff(project)
    status = service.status(project)

    assert "+updated" in diff_text
    assert status.changes == ("README.md",)


def test_dirty_workspace_is_not_switched_or_updated(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Primeira tarefa")
    checkout = tmp_path / "workspaces" / "backend"
    current_branch = service.status(project).branch
    (checkout / "README.md").write_text("local change\n", encoding="utf-8")

    with pytest.raises(GitOperationError, match="alterações locais"):
        service.prepare_task_branch(project, "Segunda tarefa")

    assert service.status(project).branch == current_branch


def test_unpushed_base_branch_commits_are_not_included_in_task_branch(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Primeira tarefa")
    checkout = tmp_path / "workspaces" / "backend"
    _git(["switch", "main"], checkout)
    (checkout / "local-only.txt").write_text("not pushed\n", encoding="utf-8")
    _git(["add", "local-only.txt"], checkout)
    _git(["commit", "-m", "Unpushed local commit"], checkout)

    with pytest.raises(GitOperationError, match="commits locais"):
        service.prepare_task_branch(project, "Nova tarefa")


def test_workspace_origin_must_match_configured_repository(tmp_path):
    first_url = _create_local_remote(tmp_path / "first")
    second_url = _create_local_remote(tmp_path / "second")
    project = Project("backend", "Carmelo", first_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Criar checkout")

    wrong_project = Project("backend", "Outro", second_url)
    with pytest.raises(GitOperationError, match="origin"):
        service.status(wrong_project)


def test_workspace_fingerprint_changes_for_tracked_and_untracked_files(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Alterar apresentação")
    checkout = tmp_path / "workspaces" / "backend"
    initial = service.workspace_fingerprint(project)

    (checkout / "README.md").write_text("updated\n", encoding="utf-8")
    tracked_change = service.workspace_fingerprint(project)
    (checkout / "new-file.txt").write_text("new content\n", encoding="utf-8")
    untracked_change = service.workspace_fingerprint(project)

    assert initial != tracked_change
    assert tracked_change != untracked_change


def test_commit_and_push_requires_approval_ready_changes_and_blocks_env_files(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Alterar configuração")
    checkout = tmp_path / "workspaces" / "backend"
    _git(["config", "user.name", "Test User"], checkout)
    _git(["config", "user.email", "test@example.com"], checkout)
    (checkout / "README.md").write_text("updated\n", encoding="utf-8")
    (checkout / ".env").write_text("SECRET=value\n", encoding="utf-8")

    with pytest.raises(GitOperationError, match="possível segredo"):
        service.commit_and_push(project, service.status(project).branch, "Alterar configuração")

    _git(["diff", "--cached", "--quiet"], checkout)
    assert (checkout / ".env").is_file()
    assert service.status(project).changes


def test_commit_and_push_publishes_task_branch_to_local_remote(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Alterar apresentação")
    checkout = tmp_path / "workspaces" / "backend"
    _git(["config", "user.name", "Test User"], checkout)
    _git(["config", "user.email", "test@example.com"], checkout)
    (checkout / "README.md").write_text("updated\n", encoding="utf-8")
    branch = service.status(project).branch
    before_publication = service.workspace_fingerprint(project)

    service.commit_and_push(project, branch, "Atualizar apresentação")
    after_publication = service.workspace_fingerprint(project)

    remote_branch = subprocess.run(
        ["git", "ls-remote", "--heads", repository_url, branch],
        capture_output=True,
        text=True,
        check=True,
    )
    assert branch in remote_branch.stdout
    assert before_publication == after_publication


def test_commit_and_push_refuses_workspace_changed_after_approval(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    service.prepare_task_branch(project, "Alterar apresentação")
    checkout = tmp_path / "workspaces" / "backend"
    (checkout / "README.md").write_text("updated\n", encoding="utf-8")

    with pytest.raises(GitOperationError, match="mudaram após a aprovação"):
        service.commit_and_push(
            project,
            service.status(project).branch,
            "Atualizar apresentação",
            "stale-fingerprint",
        )

    _git(["diff", "--cached", "--quiet"], checkout)
    assert service.status(project).changes == ("README.md",)


def test_unconfigured_project_cannot_prepare_git_workspace(tmp_path):
    service = GitService(tmp_path / "workspaces")

    with pytest.raises(GitOperationError, match="não tem um repositório"):
        service.prepare_task_branch(Project("mobile", "Mobile", None), "Criar tela")


def test_pending_task_is_persisted_for_next_stage(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    state = ProjectState(database_path)
    state.add_pending_task("task1234", 123, "backend", "Corrigir bug", "copilot/task")

    restarted_state = ProjectState(database_path)
    task = restarted_state.get_next_pending_task(123, "backend")

    assert task is not None
    assert task.task_id == "task1234"
    assert task.request_text == "Corrigir bug"
    assert task.branch_name == "copilot/task"


def test_branch_controls_keep_base_and_unmerged_commits(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/first")
    _git(["config", "user.name", "Test User"], checkout)
    _git(["config", "user.email", "test@example.com"], checkout)
    (checkout / "README.md").write_text("first\n", encoding="utf-8")
    _git(["add", "README.md"], checkout)
    _git(["commit", "-m", "First change"], checkout)
    service.create_branch(project, "feature/second")
    assert (checkout / "README.md").read_text(encoding="utf-8") == "initial\n"
    deleted, kept = service.delete_merged_branches(project)
    assert deleted == ("feature/second",)
    assert kept == ("feature/first",)
    assert service.status(project).branch == "main"


def test_task_snapshot_restores_previous_uncommitted_changes(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/test")
    (checkout / "README.md").write_text("previous change\n", encoding="utf-8")
    (checkout / "previous.txt").write_text("previous new file\n", encoding="utf-8")
    service.save_task_snapshot(project, "abcdef12", "feature/test")
    (checkout / "README.md").write_text("task change\n", encoding="utf-8")
    (checkout / "previous.txt").unlink()
    (checkout / "new.txt").write_text("task file\n", encoding="utf-8")
    fingerprint = service.task_fingerprint(project)
    service.restore_task_snapshot(project, "abcdef12", "feature/test", fingerprint)
    assert (checkout / "README.md").read_text(encoding="utf-8") == "previous change\n"
    assert (checkout / "previous.txt").read_text(encoding="utf-8") == "previous new file\n"
    assert not (checkout / "new.txt").exists()
    assert service.status(project).branch == "feature/test"


def test_snapshot_rejects_changes_after_task_finished(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/test")
    service.save_task_snapshot(project, "abcdef12", "feature/test")
    (checkout / "README.md").write_text("task\n", encoding="utf-8")
    fingerprint = service.task_fingerprint(project)
    (checkout / "README.md").write_text("later edit\n", encoding="utf-8")
    with pytest.raises(GitOperationError, match="mudaram"):
        service.restore_task_snapshot(project, "abcdef12", "feature/test", fingerprint)
    assert (checkout / "README.md").read_text(encoding="utf-8") == "later edit\n"


def test_local_commit_is_blocked_on_base_and_created_only_on_work_branch(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/test")
    _git(["config", "user.name", "Test User"], checkout)
    _git(["config", "user.email", "test@example.com"], checkout)
    service.switch_branch(project, "main")
    (checkout / "README.md").write_text("changed\n", encoding="utf-8")
    with pytest.raises(GitOperationError, match="branch base"):
        service.commit_candidates(project)
    with pytest.raises(GitOperationError, match="branch base"):
        service.commit_and_push(project, "main", "No")
    _git(["restore", "README.md"], checkout)
    service.switch_branch(project, "feature/test")
    (checkout / "README.md").write_text("changed\n", encoding="utf-8")
    fingerprint = service.task_fingerprint(project)
    commit = service.commit_local(project, "feature/test", "Atualizar apresentação", fingerprint)
    assert commit
    assert not service.status(project).changes
    remote = subprocess.run(
        ["git", "ls-remote", "--heads", repository_url, "feature/test"],
        capture_output=True, text=True, check=True,
    )
    assert not remote.stdout.strip()


def test_branch_deletion_rejects_stale_confirmation_and_dirty_checkout(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/one")
    inventory = service.branch_inventory(project)
    service.create_branch(project, "feature/two")
    with pytest.raises(GitOperationError, match="mudaram"):
        service.delete_merged_branches(project, inventory)
    (checkout / "README.md").write_text("keep this\n", encoding="utf-8")
    with pytest.raises(GitOperationError, match="alterações locais"):
        service.delete_merged_branches(project)
    assert (checkout / "README.md").read_text(encoding="utf-8") == "keep this\n"
    assert service.status(project).branch == "feature/two"


def test_branch_deletion_preserves_changes_only_merged_into_local_base(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/local-only")
    _git(["config", "user.name", "Test User"], checkout)
    _git(["config", "user.email", "test@example.com"], checkout)
    (checkout / "README.md").write_text("local merge\n", encoding="utf-8")
    _git(["add", "README.md"], checkout)
    _git(["commit", "-m", "Local change"], checkout)
    _git(["switch", "main"], checkout)
    _git(["merge", "--ff-only", "feature/local-only"], checkout)
    deleted, kept = service.delete_merged_branches(project)
    assert not deleted
    assert kept == ("feature/local-only",)


def test_snapshot_preserves_staged_and_unstaged_changes(tmp_path):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/test")
    (checkout / "README.md").write_text("staged\n", encoding="utf-8")
    _git(["add", "README.md"], checkout)
    (checkout / "README.md").write_text("staged plus unstaged\n", encoding="utf-8")
    service.save_task_snapshot(project, "abcdef12", "feature/test")
    (checkout / "README.md").write_text("task edit\n", encoding="utf-8")
    fingerprint = service.task_fingerprint(project)
    service.restore_task_snapshot(project, "abcdef12", "feature/test", fingerprint)
    assert (checkout / "README.md").read_text(encoding="utf-8") == "staged plus unstaged\n"
    staged = subprocess.run(
        ["git", "show", ":README.md"], cwd=checkout, capture_output=True, text=True, check=True,
    )
    assert staged.stdout == "staged\n"


def test_snapshot_restores_current_files_if_cancellation_fails(tmp_path, monkeypatch):
    repository_url = _create_local_remote(tmp_path)
    project = Project("backend", "Carmelo", repository_url)
    service = GitService(tmp_path / "workspaces")
    checkout = tmp_path / "workspaces" / "backend"
    service.create_branch(project, "feature/test")
    service.save_task_snapshot(project, "abcdef12", "feature/test")
    (checkout / "README.md").write_text("task edit\n", encoding="utf-8")
    (checkout / "00-new.txt").write_text("task file\n", encoding="utf-8")
    fingerprint = service.task_fingerprint(project)
    original_run = service._run

    def failing_restore(arguments, cwd):
        if arguments[0] == "restore":
            raise GitOperationError("simulated failure")
        return original_run(arguments, cwd)

    monkeypatch.setattr(service, "_run", failing_restore)
    with pytest.raises(GitOperationError, match="arquivos anteriores foram mantidos"):
        service.restore_task_snapshot(project, "abcdef12", "feature/test", fingerprint)
    assert (checkout / "README.md").read_text(encoding="utf-8") == "task edit\n"
    assert (checkout / "00-new.txt").read_text(encoding="utf-8") == "task file\n"
