import asyncio

import pytest

import telegram_copilot_bot.copilot_service as copilot_module
from telegram_copilot_bot.copilot_service import (
    QUESTION_START,
    CopilotExecutionError,
    CopilotService,
    parse_question,
)
from telegram_copilot_bot.state import Clarification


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


def test_copilot_answers_questions_with_read_only_permissions(tmp_path, monkeypatch):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    captured = {}
    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "C:\\copilot.exe")

    async def create_process(*arguments, **options):
        captured["arguments"] = arguments
        process = FakeProcess(output=b"Answer from the current branch.")
        return process

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)
    result = asyncio.run(
        CopilotService().ask_question(
            workspace,
            "Por que a função retorna None?",
            "auto",
            "copilot/current",
        )
    )

    arguments = list(captured["arguments"])
    prompt = arguments[arguments.index("--prompt") + 1]
    assert result.output == "Answer from the current branch."
    assert "Branch ativa: copilot/current" in prompt
    assert "Por que a função retorna None?" in prompt
    assert "--allow-all-tools" not in arguments
    assert "shell" in arguments
    assert "write" in arguments
    allowed_tools = [
        arguments[index + 1]
        for index, value in enumerate(arguments[:-1])
        if value == "--allow-tool"
    ]
    assert not any(value.startswith("write(") for value in allowed_tools)
    assert any(value.startswith("read(") for value in arguments)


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


def test_task_question_is_parsed_and_resume_reuses_session_with_history(tmp_path, monkeypatch):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    prompts = []
    arguments_seen = []
    outputs = [
        "Criei o modelo.\n[[PERGUNTA_AO_USUARIO]]\nUsar JSON ou XML?\n[[/PERGUNTA_AO_USUARIO]]\n",
        "Implementado com JSON.",
    ]
    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "copilot")

    async def create_process(*arguments, **options):
        arguments_seen.append(arguments)
        prompts.append(arguments[arguments.index("--prompt") + 1])
        return FakeProcess(output=outputs[len(prompts) - 1].encode())

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)
    service = CopilotService()

    first = asyncio.run(
        service.run_task(
            workspace, "Exportar dados", "auto", session_id="sid-1", remaining_questions=7
        )
    )
    resumed = asyncio.run(
        service.run_task(
            workspace,
            "Exportar dados",
            "auto",
            session_id="sid-1",
            clarifications=(Clarification("Usar JSON ou XML?", "JSON"),),
            remaining_questions=6,
        )
    )

    assert first.question == "Usar JSON ou XML?"
    assert first.output == "Criei o modelo."
    assert resumed.question is None
    assert resumed.output == "Implementado com JSON."
    assert all("--session-id=sid-1" in arguments for arguments in arguments_seen)
    assert all("--silent" in arguments for arguments in arguments_seen)
    assert QUESTION_START in prompts[0] and "no máximo 7" in prompts[0]
    assert "Resposta do usuário:\nJSON" in prompts[1]
    assert "Solicitação original:\nExportar dados" in prompts[1]


def test_incomplete_question_block_is_an_error_not_a_completed_task():
    assert parse_question("Mencionei [[PERGUNTA_AO_USUARIO]] no texto.") == (
        "Mencionei [[PERGUNTA_AO_USUARIO]] no texto.",
        None,
    )
    with pytest.raises(CopilotExecutionError, match="incompleta"):
        parse_question("Resumo\n[[PERGUNTA_AO_USUARIO]]\nPergunta cortada")
    with pytest.raises(CopilotExecutionError, match="vazia"):
        parse_question("[[PERGUNTA_AO_USUARIO]]\n\n[[/PERGUNTA_AO_USUARIO]]")


def test_truncated_output_keeps_the_final_part(tmp_path, monkeypatch):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    monkeypatch.setattr(copilot_module.shutil, "which", lambda command: "copilot")

    async def create_process(*arguments, **options):
        return FakeProcess(output=b"x" * 100 + b"FINAL")

    monkeypatch.setattr(copilot_module.asyncio, "create_subprocess_exec", create_process)
    service = CopilotService()
    service.MAX_CAPTURE_BYTES = 20

    result = asyncio.run(service.run_task(workspace, "Alterar", "auto"))

    assert result.truncated
    assert result.output.endswith("FINAL")
    assert len(result.output) == 20
