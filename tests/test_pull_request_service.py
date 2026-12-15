from types import SimpleNamespace
from unittest.mock import Mock

from telegram_copilot_bot.config import Project
from telegram_copilot_bot.pull_request_service import PullRequestService


def test_create_uses_gh_with_explicit_base_head_title_and_body(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "github-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret")
    git_service = SimpleNamespace(workspace_path=Mock(return_value=tmp_path))
    run = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout="https://github.com/example/project/pull/42\n",
            stderr="",
        )
    )
    monkeypatch.setattr("telegram_copilot_bot.pull_request_service.shutil.which", lambda _: "gh")
    monkeypatch.setattr("telegram_copilot_bot.pull_request_service.subprocess.run", run)
    service = PullRequestService(git_service)
    project = Project("backend", "Backend", "https://github.com/example/project", "develop")

    url = service.create(project, "copilot/task", "Add feature", "Summary")

    assert url == "https://github.com/example/project/pull/42"
    arguments = run.call_args.args[0]
    assert arguments[:4] == ["gh", "pr", "create", "--base"]
    assert arguments[4:8] == ["develop", "--head", "copilot/task", "--title"]
    assert arguments[-4:] == ["--title", "Add feature", "--body", "Summary"]
    assert run.call_args.kwargs["shell"] is False
    assert run.call_args.kwargs["env"]["GH_TOKEN"] == "github-secret"
    assert "TELEGRAM_BOT_TOKEN" not in run.call_args.kwargs["env"]
