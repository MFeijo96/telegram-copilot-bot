import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ApplicationHandlerStop, TypeHandler
from telegram_copilot_bot.bot import (
    _authorize_update,
    _run_copilot_task,
    alter_command,
    build_application,
    model_command,
    pr_approval_callback,
    project_command,
    publish_bot_command,
    pull_request_command,
)
from telegram_copilot_bot.bot import test_command as handle_test_command
from telegram_copilot_bot.config import Project, ProjectCatalog, Settings
from telegram_copilot_bot.copilot_service import CopilotResult, CopilotService
from telegram_copilot_bot.git_service import GitService, RepositoryStatus
from telegram_copilot_bot.state import PendingTask, ProjectState
from telegram_copilot_bot.validation_service import ValidationCheck, ValidationResult


def test_application_registers_authorization_before_commands(tmp_path):
    catalog = ProjectCatalog([Project("backend", "Carmelo", None)])
    state = ProjectState(tmp_path / "state.sqlite3")
    settings = Settings(
        telegram_bot_token="123456:placeholder",
        allowed_telegram_user_id=1234,
        projects_file=tmp_path / "projects.json",
        state_db=tmp_path / "state.sqlite3",
        workspaces_root=tmp_path / "workspaces",
        copilot_cli_command="copilot",
    )

    application = build_application(
        settings,
        catalog,
        state,
        GitService(settings.workspaces_root),
        CopilotService(settings.copilot_cli_command),
    )

    assert isinstance(application.handlers[-1][0], TypeHandler)
    assert application.handlers[-1][0].callback is _authorize_update
    command_names = {
        command
        for handlers in application.handlers.values()
        for handler in handlers
        if hasattr(handler, "commands")
        for command in handler.commands
    }
    assert {
        "projeto",
        "status",
        "alterar",
        "diff",
        "testar",
        "pr",
        "publish_bot",
    } <= command_names


def test_publish_bot_command_restarts_only_when_an_integrated_update_exists(
    monkeypatch,
):
    publisher = SimpleNamespace(
        prepare_update=Mock(return_value="a" * 40),
        launch_update=Mock(),
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    application = SimpleNamespace(
        bot_data={"bot_publish_service": publisher},
        stop_running=Mock(),
    )
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(application=application, args=[])
    monkeypatch.setattr("telegram_copilot_bot.bot.os.getpid", lambda: 2468)

    asyncio.run(publish_bot_command(update, context))

    publisher.prepare_update.assert_called_once_with()
    publisher.launch_update.assert_called_once_with("a" * 40, 2468)
    application.stop_running.assert_called_once_with()
    assert "reiniciar agora" in message.reply_text.await_args.args[0]


def test_publish_bot_command_does_not_restart_when_already_current():
    publisher = SimpleNamespace(
        prepare_update=Mock(return_value=None),
        launch_update=Mock(),
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    application = SimpleNamespace(
        bot_data={"bot_publish_service": publisher},
        stop_running=Mock(),
    )
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(application=application, args=[])

    asyncio.run(publish_bot_command(update, context))

    publisher.prepare_update.assert_called_once_with()
    publisher.launch_update.assert_not_called()
    application.stop_running.assert_not_called()
    assert "versão integrada mais recente" in message.reply_text.await_args.args[0]


def test_publish_bot_command_rejects_arguments_without_checking_a_branch():
    publisher = SimpleNamespace(prepare_update=Mock(), launch_update=Mock())
    message = SimpleNamespace(reply_text=AsyncMock())
    application = SimpleNamespace(
        bot_data={"bot_publish_service": publisher},
        stop_running=Mock(),
    )
    update = SimpleNamespace(effective_message=message)
    context = SimpleNamespace(application=application, args=["feature"])

    asyncio.run(publish_bot_command(update, context))

    publisher.prepare_update.assert_not_called()
    publisher.launch_update.assert_not_called()
    application.stop_running.assert_not_called()
    assert "sem parâmetros" in message.reply_text.await_args.args[0]


def test_unauthorized_user_is_stopped_before_command_handlers():
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"allowed_user_id": 1234})
    )
    update = SimpleNamespace(effective_user=SimpleNamespace(id=9999))

    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(_authorize_update(update, context))


def test_authorization_accepts_private_chat_and_rejects_group_chat():
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"allowed_user_id": 1234})
    )
    private_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_chat=SimpleNamespace(type="private"),
    )
    group_update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_chat=SimpleNamespace(type="group"),
    )

    asyncio.run(_authorize_update(private_update, context))
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(_authorize_update(group_update, context))


def test_project_command_selects_mobile_and_warns_about_missing_repository(tmp_path):
    catalog = ProjectCatalog(
        [
            Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo"),
            Project("mobile", "Mobile", None),
        ]
    )
    state = ProjectState(tmp_path / "state.sqlite3")
    message = SimpleNamespace(reply_text=AsyncMock(), text="/projeto")
    user = SimpleNamespace(id=1234)
    application = SimpleNamespace(
        bot_data={"projects": catalog, "project_state": state}
    )
    update = SimpleNamespace(effective_user=user, effective_message=message)
    context = SimpleNamespace(args=["mobile"], application=application)

    asyncio.run(project_command(update, context))

    assert message.reply_text.await_args.args[0] == (
        "Projeto ativo: mobile (Mobile). O endereço do repositório ainda precisa ser configurado."
    )
    assert state.get_active_alias(user.id, "backend") == "mobile"


def test_project_command_lists_projects_and_active_project(tmp_path):
    catalog = ProjectCatalog(
        [
            Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo"),
            Project("mobile", "Mobile", None),
        ]
    )
    state = ProjectState(tmp_path / "state.sqlite3")
    message = SimpleNamespace(reply_text=AsyncMock(), text="/projeto")
    user = SimpleNamespace(id=1234)
    application = SimpleNamespace(
        bot_data={"projects": catalog, "project_state": state}
    )
    update = SimpleNamespace(effective_user=user, effective_message=message)
    context = SimpleNamespace(args=[], application=application)

    asyncio.run(project_command(update, context))

    reply = message.reply_text.await_args.args[0]
    assert "backend: Carmelo" in reply
    assert "mobile: Mobile" in reply
    assert "backend: Carmelo — https://github.com/MFeijo96/Carmelo (ativo)" in reply
    assert state.get_active_alias(user.id, "backend") == "backend"


def test_project_command_rejects_unknown_alias_without_changing_active_project(tmp_path):
    catalog = ProjectCatalog(
        [
            Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo"),
            Project("mobile", "Mobile", None),
        ]
    )
    state = ProjectState(tmp_path / "state.sqlite3")
    message = SimpleNamespace(reply_text=AsyncMock(), text="/projeto inexistente")
    user = SimpleNamespace(id=1234)
    application = SimpleNamespace(
        bot_data={"projects": catalog, "project_state": state}
    )
    update = SimpleNamespace(effective_user=user, effective_message=message)
    context = SimpleNamespace(args=["unknown"], application=application)

    asyncio.run(project_command(update, context))

    assert message.reply_text.await_args.args[0] == (
        "Alias desconhecido. Projetos disponíveis: backend, mobile"
    )
    assert state.get_active_alias(user.id, "backend") == "backend"


def test_model_command_persists_selected_model(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    message = SimpleNamespace(reply_text=AsyncMock(), text="/modelo selecionar claude-sonnet")
    user = SimpleNamespace(id=1234)
    application = SimpleNamespace(bot_data={"project_state": state})
    update = SimpleNamespace(effective_user=user, effective_message=message)
    context = SimpleNamespace(args=["selecionar", "claude-sonnet"], application=application)

    asyncio.run(model_command(update, context))

    assert state.get_model(user.id) == "claude-sonnet"
    assert "Modelo selecionado: claude-sonnet" in message.reply_text.await_args.args[0]


def test_copilot_worker_runs_task_and_releases_project_lock(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    task = PendingTask("task1234", "backend", "Corrigir um bug", "copilot/task")
    state.add_pending_task(
        task.task_id,
        1234,
        task.project_alias,
        task.request_text,
        task.branch_name,
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    git_service = SimpleNamespace(
        status=lambda project: RepositoryStatus(task.branch_name, ()),
        workspace_path=lambda project: tmp_path / "workspace",
    )
    copilot_service = SimpleNamespace(
        run_task=AsyncMock(return_value=CopilotResult("Arquivos atualizados.", False))
    )
    application = SimpleNamespace(
        bot_data={
            "project_state": state,
            "git_service": git_service,
            "copilot_service": copilot_service,
        }
    )
    context = SimpleNamespace(application=application)

    async def execute():
        lock = asyncio.Lock()
        await lock.acquire()
        await _run_copilot_task(context, message, task, project, "auto", lock)
        assert not lock.locked()

    asyncio.run(execute())

    assert state.get_task_status(task.task_id) == "completed"
    assert "Tarefa task1234 concluída" in message.reply_text.await_args.args[0]
    copilot_service.run_task.assert_awaited_once_with(
        tmp_path / "workspace",
        task.request_text,
        "auto",
    )


def test_alter_command_prepares_and_runs_task_for_active_project(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    message = SimpleNamespace(reply_text=AsyncMock(), text="/alterar Corrigir bug")
    user = SimpleNamespace(id=1234)
    update = SimpleNamespace(effective_user=user, effective_message=message)
    tasks = []

    def create_task(coroutine, update):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": SimpleNamespace(
                prepare_task_branch=Mock(return_value=("task1234", "copilot/corrigir-bug")),
                status=Mock(return_value=RepositoryStatus("copilot/corrigir-bug", ())),
                workspace_path=Mock(return_value=tmp_path / "workspace"),
            ),
            "copilot_service": SimpleNamespace(
                run_task=AsyncMock(return_value=CopilotResult("Alteração concluída.", False))
            ),
            "project_locks": {},
        },
        create_task=create_task,
    )
    context = SimpleNamespace(
        application=application,
        args=["Corrigir", "bug"],
    )

    async def execute():
        await alter_command(update, context)
        await asyncio.gather(*tasks)

    asyncio.run(execute())

    assert state.get_task_status("task1234") == "completed"
    assert message.reply_text.await_count == 2
    assert "O Copilot está trabalhando." in message.reply_text.await_args_list[0].args[0]
    assert "Tarefa task1234 concluída" in message.reply_text.await_args_list[1].args[0]


def test_test_command_saves_success_and_fingerprint(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    task = PendingTask("task1234", "backend", "Corrigir bug", "copilot/task")
    state.add_pending_task(
        task.task_id,
        1234,
        task.project_alias,
        task.request_text,
        task.branch_name,
    )
    state.set_task_status(task.task_id, "completed")
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    message = SimpleNamespace(reply_text=AsyncMock())
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus(task.branch_name, ("README.md",))),
        workspace_path=Mock(return_value=tmp_path / "workspace"),
        workspace_fingerprint=Mock(return_value="fingerprint"),
    )
    validation = ValidationResult(
        (ValidationCheck("pytest", "test", "python -m pytest", True, "aprovado"),),
        True,
        True,
    )
    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": git_service,
            "validation_service": SimpleNamespace(run=Mock(return_value=validation)),
            "project_locks": {},
        }
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_message=message,
    )
    context = SimpleNamespace(application=application)

    asyncio.run(handle_test_command(update, context))

    saved_task = state.get_latest_task(1234, "backend")
    assert saved_task.validation_status == "passed"
    assert saved_task.validation_fingerprint == "fingerprint"
    assert "Validação aprovada" in message.reply_text.await_args.args[0]
    assert not application.bot_data["project_locks"]["backend"].locked()


def test_test_command_rejects_files_changed_while_validation_runs(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    task = PendingTask("task1234", "backend", "Corrigir bug", "copilot/task")
    state.add_pending_task(
        task.task_id,
        1234,
        task.project_alias,
        task.request_text,
        task.branch_name,
    )
    state.set_task_status(task.task_id, "completed")
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    message = SimpleNamespace(reply_text=AsyncMock())
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus(task.branch_name, ("README.md",))),
        workspace_path=Mock(return_value=tmp_path / "workspace"),
        workspace_fingerprint=Mock(side_effect=("before", "after")),
    )
    validation = ValidationResult(
        (ValidationCheck("pytest", "test", "python -m pytest", True, "aprovado"),),
        True,
        True,
    )
    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": git_service,
            "validation_service": SimpleNamespace(run=Mock(return_value=validation)),
            "project_locks": {},
        }
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_message=message,
    )

    asyncio.run(handle_test_command(update, SimpleNamespace(application=application)))

    saved_task = state.get_latest_task(1234, "backend")
    assert saved_task.validation_status == "failed"
    assert saved_task.validation_fingerprint is None
    assert "workspace mudou durante" in message.reply_text.await_args.args[0]


def test_pr_requires_inline_approval_then_commits_pushes_and_creates_pr(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    task = PendingTask("a1b2c3d4", "backend", "Adicionar recurso", "copilot/task")
    state.add_pending_task(
        task.task_id,
        1234,
        task.project_alias,
        task.request_text,
        task.branch_name,
    )
    state.set_task_status(task.task_id, "completed")
    state.set_validation_result(task.task_id, "passed", "fingerprint")
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus(task.branch_name, ("README.md",))),
        workspace_fingerprint=Mock(return_value="fingerprint"),
        diff=Mock(return_value="diff --git a/README.md b/README.md"),
        commit_and_push=Mock(),
    )
    pull_request_service = SimpleNamespace(
        create=Mock(return_value="https://github.com/example/project/pull/42")
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": git_service,
            "pull_request_service": pull_request_service,
            "project_locks": {},
        }
    )
    context = SimpleNamespace(application=application)
    user = SimpleNamespace(id=1234)
    command_update = SimpleNamespace(effective_user=user, effective_message=message)

    async def execute():
        await pull_request_command(command_update, context)
        assert state.get_latest_task(1234, "backend").pr_status == "awaiting_approval"
        callback_query = SimpleNamespace(
            data="pr:approve:a1b2c3d4",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        callback_update = SimpleNamespace(
            effective_user=user,
            callback_query=callback_query,
        )
        await pr_approval_callback(callback_update, context)
        return callback_query

    callback_query = asyncio.run(execute())

    assert state.get_latest_task(1234, "backend").pr_status == "created"
    git_service.commit_and_push.assert_called_once_with(
        project,
        task.branch_name,
        "Adicionar recurso",
        "fingerprint",
    )
    pull_request_service.create.assert_called_once()
    assert "pull/42" in callback_query.edit_message_text.await_args.args[0]
