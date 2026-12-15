import asyncio

import pytest

import telegram_copilot_bot.copilot_service as copilot_module
from telegram_copilot_bot.copilot_service import CopilotExecutionError, CopilotService


class FakeProcess:
    def __init__(self, output=b"Files updated.", returncode=0, stalled=False):
        self.stdout = asyncio.StreamReader()
        if not stalled:
            self.stdout.feed_data(output)
            self.stdout.feed_eof()
        self.returncode = returncode if not stalled else None
        self.stalled = stalled

    async def wait(self):
        if self.returncode is None:
            await asyncio.sleep(10)
        return self.returncode

    def kill(self):
        self.returncode = -9
        if self.stalled:
            self.stdout.feed_eof()


def test_copilot_runs_with_scoped_file_permissions_and_no_telegram_secrets(
    tmp_path,
    monkeypatch,
):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    captured = {}

    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "C:\\copilot.exe")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "123")

    async def create_process(*arguments, **options):
        captured["arguments"] = arguments
        captured["options"] = options
        process = FakeProcess()
        return process

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)
    result = asyncio.run(
        CopilotService().run_task(workspace, "Corrigir um bug", "auto")
    )

    arguments = list(captured["arguments"])
    options = captured["options"]
    assert result.output == "Files updated."
    assert arguments[1:5] == ["--prompt", arguments[2], "--model", "auto"]
    assert "--allow-all-tools" not in arguments
    assert "--deny-tool" in arguments
    assert "shell" in arguments
    assert any(value.startswith("read(") for value in arguments)
    assert any(value.startswith("write(") for value in arguments)
    assert any(".env*" in value for value in arguments)
    assert "TELEGRAM_BOT_TOKEN" not in options["env"]
    assert "TELEGRAM_ALLOWED_USER_ID" not in options["env"]
    assert options["cwd"] == workspace.resolve()


def test_copilot_reports_cli_failure_without_echoing_process_output(tmp_path, monkeypatch):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    processes = []
    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "copilot")

    async def create_process(*arguments, **options):
        process = FakeProcess(output=b"private command output", returncode=7)
        processes.append(process)
        return process

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)

    with pytest.raises(CopilotExecutionError, match="código 7") as error:
        asyncio.run(CopilotService().run_task(workspace, "Alterar código", "auto"))

    assert "private command output" not in str(error.value)
    assert len(processes) == 1


def test_copilot_timeout_terminates_cli_process(tmp_path, monkeypatch):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    processes = []
    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "copilot")

    async def create_process(*arguments, **options):
        process = FakeProcess(stalled=True)
        processes.append(process)
        return process

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)

    with pytest.raises(CopilotExecutionError, match="limite"):
        asyncio.run(
            CopilotService(timeout_seconds=0.01).run_task(workspace, "Alterar código", "auto")
        )

    assert processes[0].returncode == -9
