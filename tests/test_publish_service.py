import subprocess
import runpy
import socket
from pathlib import Path
from unittest.mock import Mock

import pytest
from telegram_copilot_bot.publish_service import BotPublishError, BotPublishService


def test_restart_resolves_telegram_over_ipv4_for_string_and_bytes(monkeypatch):
    script = (Path(__file__).resolve().parents[1] / "scripts" / "publish_bot.ps1").read_text(
        encoding="utf-8"
    )
    line = next(line.strip() for line in script.splitlines() if line.strip().startswith("$code = '"))
    code = line[len("$code = '"):-1]
    original = Mock()
    monkeypatch.setattr(socket, "getaddrinfo", original)
    monkeypatch.setattr(runpy, "run_module", Mock())

    exec(code, {})
    for host in ("API.Telegram.org", b"api.telegram.org", "example.com", None):
        socket.getaddrinfo(host, 443, socket.AF_INET6)

    assert [call.args[2] for call in original.call_args_list] == [
        socket.AF_INET,
        socket.AF_INET,
        socket.AF_INET6,
        socket.AF_INET6,
    ]


def _git(arguments, cwd):
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_bot_checkout(tmp_path):
    remote = tmp_path / "origin.git"
    source = tmp_path / "source"
    checkout = tmp_path / "bot"
    remote.mkdir()
    source.mkdir()

    _git(["init", "--bare", "--initial-branch=main"], remote)
    _git(["init", "--initial-branch=main"], source)
    _git(["config", "user.name", "Test User"], source)
    _git(["config", "user.email", "test@example.com"], source)
    (source / "README.md").write_text("initial\n", encoding="utf-8")
    (source / "scripts").mkdir()
    (source / "scripts" / "publish_bot.ps1").write_text("", encoding="utf-8")
    _git(["add", "README.md", "scripts/publish_bot.ps1"], source)
    _git(["commit", "-m", "Initial commit"], source)
    _git(["remote", "add", "origin", remote.as_uri()], source)
    _git(["push", "-u", "origin", "main"], source)
    _git(["clone", remote.as_uri(), checkout], tmp_path)
    return source, checkout, BotPublishService(checkout)


def test_prepare_update_returns_only_a_new_default_branch_commit(tmp_path):
    source, checkout, publisher = _create_bot_checkout(tmp_path)
    (source / "README.md").write_text("integrated update\n", encoding="utf-8")
    _git(["add", "README.md"], source)
    _git(["commit", "-m", "Integrated update"], source)
    _git(["push", "origin", "main"], source)
    target_commit = _git(["rev-parse", "HEAD"], source)
    checkout_head = _git(["rev-parse", "HEAD"], checkout)

    assert publisher.prepare_update() == target_commit
    assert _git(["rev-parse", "HEAD"], checkout) == checkout_head


def test_prepare_update_returns_none_when_already_current(tmp_path):
    _, _, publisher = _create_bot_checkout(tmp_path)

    assert publisher.prepare_update() is None


def test_prepare_update_requires_a_git_checkout(tmp_path):
    with pytest.raises(BotPublishError, match="repositório"):
        BotPublishService(tmp_path).prepare_update()


def test_prepare_update_refuses_dirty_or_non_default_checkouts(tmp_path):
    _, checkout, publisher = _create_bot_checkout(tmp_path)
    (checkout / "local-change.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(BotPublishError, match="alterações locais"):
        publisher.prepare_update()

    (checkout / "local-change.txt").unlink()
    _git(["switch", "-c", "copilot/local"], checkout)
    with pytest.raises(BotPublishError, match="branch padrão"):
        publisher.prepare_update()


def test_launch_update_starts_the_fixed_powershell_script(monkeypatch, tmp_path):
    _, checkout, publisher = _create_bot_checkout(tmp_path)
    popen = Mock()
    monkeypatch.setattr("telegram_copilot_bot.publish_service.shutil.which", lambda _: "powershell.exe")
    monkeypatch.setattr("telegram_copilot_bot.publish_service.subprocess.Popen", popen)

    publisher.launch_update("a" * 40, 2468)

    arguments = popen.call_args.args[0]
    assert arguments[0] == "powershell.exe"
    assert arguments[arguments.index("-File") + 1] == str(
        checkout / "scripts" / "publish_bot.ps1"
    )
    assert arguments[arguments.index("-BotProcessId") + 1] == "2468"
    assert arguments[arguments.index("-TargetCommit") + 1] == "a" * 40
    assert popen.call_args.kwargs["cwd"] == checkout.resolve()


def test_launch_update_rejects_an_invalid_commit_or_missing_script(tmp_path):
    repository = tmp_path / "bot"
    repository.mkdir()
    publisher = BotPublishService(repository)

    with pytest.raises(BotPublishError, match="commit"):
        publisher.launch_update("not-a-commit", 2468)
    with pytest.raises(BotPublishError, match="script"):
        publisher.launch_update("a" * 40, 2468)
