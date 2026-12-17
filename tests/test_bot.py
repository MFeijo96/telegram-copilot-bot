import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import ApplicationHandlerStop, TypeHandler
from telegram_copilot_bot.bot import (
    _authorize_update,
    _run_copilot_task,
    alter_command,
    ask_command,
    build_application,
    branch_create_command,
    branch_delete_callback,
    branch_switch_command,
    cancel_command,
    cancel_task_callback,
    commit_command,
    delete_all_branches_command,
    model_command,
    pr_approval_callback,
    project_command,
    publish_bot_command,
    pull_request_command,
    unknown_message,
)
from telegram_copilot_bot.bot import test_command as handle_test_command
from telegram_copilot_bot.config import Project, ProjectCatalog, Settings
from telegram_copilot_bot.copilot_service import CopilotResult, CopilotService
from telegram_copilot_bot.git_service import GitService, RepositoryStatus
from telegram_copilot_bot.state import Clarification, PendingTask, ProjectState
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
        "ask",
        "status",
        "alterar",
        "agent",
        "branch_create",
        "branch_switch",
        "delete_all_branches",
        "commit",
        "cancelar",
        "diff",
        "testar",
        "pr",
        "publish_bot",
    } <= command_names


def test_ask_command_uses_the_active_branch_without_modifying_it(tmp_path):
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    state = ProjectState(tmp_path / "state.sqlite3")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/current", ())),
        workspace_path=Mock(return_value=workspace),
    )
    copilot_service = SimpleNamespace(
        ask_question=AsyncMock(
            return_value=CopilotResult("A resposta cita src/main.py.", False)
        )
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    scheduled = []
    project_locks = {}

    def create_task(coroutine, update=None):
        scheduled.append(coroutine)

    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": git_service,
            "copilot_service": copilot_service,
            "project_locks": project_locks,
        },
        create_task=create_task,
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_message=message,
    )
    context = SimpleNamespace(application=application, args=["Por", "que?", "em", "src/main.py?"])

    async def execute():
        await ask_command(update, context)
        assert len(scheduled) == 1
        assert project_locks["backend"].locked()
        await scheduled[0]

    asyncio.run(execute())

    copilot_service.ask_question.assert_awaited_once_with(
        workspace,
        "Por que? em src/main.py?",
        "auto",
        "copilot/current",
        agent=None,
    )
    assert git_service.status.call_count == 3
    assert "branch copilot/current" in message.reply_text.await_args_list[0].args[0]
    assert "A resposta cita src/main.py." in message.reply_text.await_args_list[1].args[0]
    assert not project_locks["backend"].locked()


def test_ask_command_requires_a_question_without_accessing_the_project():
    git_service = SimpleNamespace(status=Mock())
    message = SimpleNamespace(reply_text=AsyncMock())
    application = SimpleNamespace(
        bot_data={"git_service": git_service},
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_message=message,
    )
    context = SimpleNamespace(application=application, args=[])

    asyncio.run(ask_command(update, context))

    git_service.status.assert_not_called()
    assert "Use /ask" in message.reply_text.await_args.args[0]


def test_ask_command_discards_the_answer_if_the_branch_changes_during_execution(tmp_path):
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    state = ProjectState(tmp_path / "state.sqlite3")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    git_service = SimpleNamespace(
        status=Mock(
            side_effect=[
                RepositoryStatus("copilot/current", ()),
                RepositoryStatus("copilot/current", ()),
                RepositoryStatus("main", ()),
            ]
        ),
        workspace_path=Mock(return_value=workspace),
    )
    copilot_service = SimpleNamespace(
        ask_question=AsyncMock(return_value=CopilotResult("Stale answer.", False))
    )
    message = SimpleNamespace(reply_text=AsyncMock())
    scheduled = []
    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": git_service,
            "copilot_service": copilot_service,
            "project_locks": {},
        },
        create_task=lambda coroutine, update=None: scheduled.append(coroutine),
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=1234),
        effective_message=message,
    )
    context = SimpleNamespace(application=application, args=["Pergunta"])

    async def execute():
        await ask_command(update, context)
        await scheduled[0]

    asyncio.run(execute())

    assert "branch mudou durante a consulta" in message.reply_text.await_args_list[1].args[0]
    assert "Stale answer." not in message.reply_text.await_args_list[1].args[0]
    copilot_service.ask_question.assert_awaited_once()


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
    assert "Recebi sua solicitação para /publish_bot" in (
        message.reply_text.await_args_list[0].args[0]
    )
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
    assert "Recebi sua solicitação para /publish_bot" in (
        message.reply_text.await_args_list[0].args[0]
    )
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

    assert "Recebi sua solicitação para /projeto" in (
        message.reply_text.await_args_list[0].args[0]
    )
    assert message.reply_text.await_args.args[0] == (
        "Projeto ativo: mobile (Mobile). O endereço do repositório ainda precisa ser configurado."
    )
    assert state.get_active_alias(user.id, "backend") == "mobile"


def test_project_command_lists_projects_and_active_project(tmp_path):
    catalog = ProjectCatalog(
        [
            Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo"),
            Project("mobile", "Mobile", None),
            Project(
                "bot",
                "Telegram Copilot Bot",
                "https://github.com/MFeijo96/telegram-copilot-bot",
            ),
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

    assert "Recebi sua solicitação para /projeto" in (
        message.reply_text.await_args_list[0].args[0]
    )
    reply = message.reply_text.await_args_list[1].args[0]
    assert "backend: Carmelo" in reply
    assert "mobile: Mobile" in reply
    assert "bot: Telegram Copilot Bot" in reply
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

    assert "Recebi sua solicitação para /projeto" in (
        message.reply_text.await_args_list[0].args[0]
    )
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
    task = PendingTask(
        "task1234", "backend", "Corrigir um bug", "copilot/task",
        cancellation_fingerprint="fp",
    )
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
        task_fingerprint=lambda project: "fp",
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
        session_id=None,
        clarifications=(),
        remaining_questions=7,
        agent=None,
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
                save_task_snapshot=Mock(return_value="fp"),
                task_fingerprint=Mock(return_value="fp"),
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

    task = state.get_latest_task(1234, "backend")
    assert task.status == "completed"
    assert message.reply_text.await_count == 3
    assert "Recebi sua solicitação para /alterar" in (
        message.reply_text.await_args_list[0].args[0]
    )
    assert "O Copilot está trabalhando." in message.reply_text.await_args_list[1].args[0]
    assert f"Tarefa {task.task_id} concluída" in message.reply_text.await_args_list[2].args[0]


def test_agent_shortcut_runs_task_with_agent_and_bare_shortcut_selects_it(tmp_path):
    from telegram_copilot_bot.bot import agent_shortcut_message

    state = ProjectState(tmp_path / "state.sqlite3")
    project = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")
    tasks = []

    def create_task(coroutine, update):
        task = asyncio.create_task(coroutine)
        tasks.append(task)
        return task

    run_task = AsyncMock(return_value=CopilotResult("Alteração concluída.", False))
    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([project]),
            "project_state": state,
            "git_service": SimpleNamespace(
                save_task_snapshot=Mock(return_value="fp"),
                task_fingerprint=Mock(return_value="fp"),
                status=Mock(return_value=RepositoryStatus("copilot/ui", ())),
                workspace_path=Mock(return_value=tmp_path / "workspace"),
            ),
            "copilot_service": SimpleNamespace(run_task=run_task),
            "project_locks": {},
        },
        create_task=create_task,
    )
    context = SimpleNamespace(application=application, args=[])
    user = SimpleNamespace(id=1234)

    def send(text):
        message = SimpleNamespace(reply_text=AsyncMock(), text=text)
        update = SimpleNamespace(effective_user=user, effective_message=message)

        async def execute():
            await agent_shortcut_message(update, context)
            await asyncio.gather(*tasks)

        asyncio.run(execute())
        return message

    send("/agent_ui_ux Ajustar o card")
    assert run_task.await_args.kwargs["agent"] == "ui-ux"
    assert state.get_latest_task(1234, "backend").agent == "ui-ux"
    assert state.get_agent(1234) is None

    message = send("/agent_ui_ux")
    assert state.get_agent(1234) == "ui-ux"
    assert "ui-ux" in message.reply_text.await_args.args[0]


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
    assert "Recebi sua solicitação para /testar" in (
        message.reply_text.await_args_list[0].args[0]
    )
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


PROJECT = Project("backend", "Carmelo", "https://github.com/MFeijo96/Carmelo")


def _awaiting_state(tmp_path, clarifications=0):
    state = ProjectState(tmp_path / "state.sqlite3")
    state.add_pending_task("a1b2c3d4", 1234, "backend", "Exportar dados", "copilot/task", "sid")
    state.set_task_status("a1b2c3d4", "running")
    for index in range(clarifications):
        state.set_awaiting_input("a1b2c3d4", f"Pergunta {index}?", "fp")
        state.set_question_message("a1b2c3d4", 100 + index)
        state.claim_answer("a1b2c3d4", 1234, 100 + index, f"Resposta {index}")
    state.set_awaiting_input("a1b2c3d4", "Usar JSON ou XML?", "fp")
    state.set_question_message("a1b2c3d4", 77)
    state.set_cancellation_fingerprint("a1b2c3d4", "snapshot-fp")
    return state


def _flow_context(state, git_service, copilot_service=None, scheduled=None):
    def create_task(coroutine, update=None):
        task = asyncio.ensure_future(coroutine)
        if scheduled is not None:
            scheduled.append(task)
        return task

    application = SimpleNamespace(
        bot_data={
            "projects": ProjectCatalog([PROJECT]),
            "project_state": state,
            "git_service": git_service,
            "copilot_service": copilot_service,
            "project_locks": {},
        },
        create_task=create_task,
    )
    return SimpleNamespace(application=application, args=[])


def _reply_update(text, reply_to_id):
    message = SimpleNamespace(
        text=text,
        reply_to_message=SimpleNamespace(message_id=reply_to_id),
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=500)),
    )
    return SimpleNamespace(effective_user=SimpleNamespace(id=1234), effective_message=message)


def test_copilot_question_pauses_task_and_releases_the_project(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    state.add_pending_task("a1b2c3d4", 1234, "backend", "Exportar dados", "copilot/task", "sid")
    state.set_cancellation_fingerprint("a1b2c3d4", "snapshot-fp")
    task = state.get_task("a1b2c3d4", 1234, "backend")
    message = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=77)))
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/task", ())),
        workspace_path=Mock(return_value=tmp_path),
        workspace_fingerprint=Mock(return_value="fp"),
        task_fingerprint=Mock(return_value="snapshot-fp"),
    )
    copilot_service = SimpleNamespace(
        run_task=AsyncMock(return_value=CopilotResult("", False, "Usar JSON ou XML?"))
    )
    context = _flow_context(state, git_service, copilot_service)

    async def execute():
        lock = asyncio.Lock()
        await lock.acquire()
        await _run_copilot_task(context, message, task, PROJECT, "auto", lock)
        assert not lock.locked()

    asyncio.run(execute())

    saved = state.get_task("a1b2c3d4", 1234, "backend")
    assert saved.status == "awaiting_input"
    assert saved.pending_question == "Usar JSON ou XML?"
    assert saved.awaiting_fingerprint == "fp"
    assert saved.question_message_id == 77
    assert copilot_service.run_task.await_args.kwargs["session_id"] == "sid"
    sent = message.reply_text.await_args.args[0]
    assert "Usar JSON ou XML?" in sent and "1/7" in sent and "reply" in sent


def test_reply_to_question_resumes_task_once_with_the_answer(tmp_path):
    state = _awaiting_state(tmp_path)
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/task", ("model.py",))),
        workspace_path=Mock(return_value=tmp_path),
        workspace_fingerprint=Mock(return_value="fp"),
        task_fingerprint=Mock(return_value="snapshot-fp"),
    )
    copilot_service = SimpleNamespace(
        run_task=AsyncMock(return_value=CopilotResult("Implementado com JSON.", False))
    )
    scheduled = []
    context = _flow_context(state, git_service, copilot_service, scheduled)
    first = _reply_update("JSON", 77)
    duplicate = _reply_update("XML", 77)

    async def execute():
        await unknown_message(first, context)
        await asyncio.gather(*scheduled)
        await unknown_message(duplicate, context)

    asyncio.run(execute())

    assert state.get_task_status("a1b2c3d4") == "completed"
    kwargs = copilot_service.run_task.await_args.kwargs
    assert kwargs["clarifications"] == (Clarification("Usar JSON ou XML?", "JSON"),)
    assert kwargs["remaining_questions"] == 6
    copilot_service.run_task.assert_awaited_once()
    replies = [call.args[0] for call in first.effective_message.reply_text.await_args_list]
    assert "Retomando a tarefa a1b2c3d4" in replies[0]
    assert "Tarefa a1b2c3d4 concluída" in replies[1]
    assert "já foi respondida" in duplicate.effective_message.reply_text.await_args.args[0]


def test_reply_is_rejected_when_the_workspace_changed_while_waiting(tmp_path):
    state = _awaiting_state(tmp_path)
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/task", ("model.py",))),
        workspace_fingerprint=Mock(return_value="changed"),
        task_fingerprint=Mock(return_value="snapshot-fp"),
    )
    copilot_service = SimpleNamespace(run_task=AsyncMock())
    context = _flow_context(state, git_service, copilot_service)
    update = _reply_update("JSON", 77)

    asyncio.run(unknown_message(update, context))

    assert state.get_task_status("a1b2c3d4") == "awaiting_input"
    copilot_service.run_task.assert_not_awaited()
    assert not context.application.bot_data["project_locks"]["backend"].locked()
    assert "Revise as alterações" in update.effective_message.reply_text.await_args.args[0]


def test_question_after_the_round_limit_fails_the_task(tmp_path):
    state = _awaiting_state(tmp_path, clarifications=6)
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/task", ())),
        workspace_path=Mock(return_value=tmp_path),
        workspace_fingerprint=Mock(return_value="fp"),
        task_fingerprint=Mock(return_value="snapshot-fp"),
    )
    copilot_service = SimpleNamespace(
        run_task=AsyncMock(return_value=CopilotResult("", False, "Mais uma dúvida?"))
    )
    scheduled = []
    context = _flow_context(state, git_service, copilot_service, scheduled)
    update = _reply_update("JSON", 77)

    async def execute():
        await unknown_message(update, context)
        await asyncio.gather(*scheduled)

    asyncio.run(execute())

    assert copilot_service.run_task.await_args.kwargs["remaining_questions"] == 0
    assert state.get_task_status("a1b2c3d4") == "failed"
    assert "após 7 perguntas" in update.effective_message.reply_text.await_args.args[0]


def test_alter_is_blocked_while_a_question_is_pending(tmp_path):
    state = _awaiting_state(tmp_path)
    git_service = SimpleNamespace(prepare_task_branch=Mock())
    context = _flow_context(state, git_service)
    context.args = ["Outra", "tarefa"]
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1234), effective_message=message)

    asyncio.run(alter_command(update, context))

    git_service.prepare_task_branch.assert_not_called()
    assert "aguarda sua resposta" in message.reply_text.await_args.args[0]


def test_cancel_requires_confirmation_then_discards_the_task(tmp_path):
    state = _awaiting_state(tmp_path)
    git_service = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("copilot/task", ("model.py",))),
        restore_task_snapshot=Mock(),
    )
    context = _flow_context(state, git_service)
    message = SimpleNamespace(reply_text=AsyncMock())
    user = SimpleNamespace(id=1234)
    command_update = SimpleNamespace(effective_user=user, effective_message=message)

    def callback(data):
        query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
        return query, SimpleNamespace(effective_user=user, callback_query=query)

    async def execute():
        await cancel_command(command_update, context)
        _, keep_update = callback("task:keep:a1b2c3d4")
        await cancel_task_callback(keep_update, context)
        assert state.get_task_status("a1b2c3d4") == "awaiting_input"
        git_service.restore_task_snapshot.assert_not_called()
        discard_query, discard_update = callback("task:discard:a1b2c3d4")
        await cancel_task_callback(discard_update, context)
        return discard_query

    discard_query = asyncio.run(execute())

    prompt = message.reply_text.await_args
    assert "model.py" in prompt.args[0]
    assert prompt.kwargs["reply_markup"] is not None
    git_service.restore_task_snapshot.assert_called_once_with(
        PROJECT, "a1b2c3d4", "copilot/task", "snapshot-fp"
    )
    assert state.get_task_status("a1b2c3d4") == "cancelled"
    assert "cancelada" in discard_query.edit_message_text.await_args.args[0]
    late_reply = _reply_update("JSON", 77)
    asyncio.run(unknown_message(late_reply, context))
    assert "não está mais" in late_reply.effective_message.reply_text.await_args.args[0]


def test_alter_refuses_base_and_allows_multiple_tasks_with_existing_changes(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    git = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("main", ())),
        save_task_snapshot=Mock(return_value="fp"),
        task_fingerprint=Mock(return_value="fp"),
        workspace_path=Mock(return_value=tmp_path),
    )
    copilot = SimpleNamespace(run_task=AsyncMock(return_value=CopilotResult("Feito.", False)))
    scheduled = []
    context = _flow_context(state, git, copilot, scheduled)
    context.args = ["Primeira"]
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1234), effective_message=message)

    async def execute():
        await alter_command(update, context)
        git.save_task_snapshot.assert_not_called()
        git.status.return_value = RepositoryStatus("feature/x", ("arquivo.py",))
        await alter_command(update, context)
        await asyncio.gather(*scheduled)
        context.args = ["Segunda"]
        await alter_command(update, context)
        await asyncio.gather(*scheduled)

    asyncio.run(execute())
    assert copilot.run_task.await_count == 2
    assert git.save_task_snapshot.call_count == 2
    assert all(call.args[2] == "feature/x" for call in git.save_task_snapshot.call_args_list)
    assert state.get_latest_task(1234, "backend").branch_name == "feature/x"


def test_branch_commands_use_exact_name_and_delete_needs_confirmation(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    inventory = ("feature/x 123456", "main 123456")
    git = SimpleNamespace(
        create_branch=Mock(return_value="feature/x"),
        switch_branch=Mock(return_value="feature/x"),
        branch_inventory=Mock(return_value=inventory),
        delete_merged_branches=Mock(return_value=(("feature/x",), ())),
    )
    context = _flow_context(state, git)
    context.args = ["feature/x"]
    message = SimpleNamespace(reply_text=AsyncMock())
    user = SimpleNamespace(id=1234)
    update = SimpleNamespace(effective_user=user, effective_message=message)

    async def execute():
        await branch_create_command(update, context)
        await branch_switch_command(update, context)
        context.args = []
        await delete_all_branches_command(update, context)
        git.delete_merged_branches.assert_not_called()
        keyboard = message.reply_text.await_args.kwargs["reply_markup"]
        data = keyboard.inline_keyboard[0][0].callback_data
        query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
        await branch_delete_callback(SimpleNamespace(callback_query=query, effective_user=user), context)
        return query

    query = asyncio.run(execute())
    git.create_branch.assert_called_once_with(PROJECT, "feature/x")
    git.switch_branch.assert_called_once_with(PROJECT, "feature/x")
    git.delete_merged_branches.assert_called_once_with(PROJECT, inventory)
    assert "feature/x" in query.edit_message_text.await_args.args[0]


def test_commit_generates_message_and_commits_locally(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    git = SimpleNamespace(
        status=Mock(return_value=RepositoryStatus("feature/x", ("a.py",))),
        commit_candidates=Mock(return_value=("a.py",)),
        task_fingerprint=Mock(return_value="fp"),
        workspace_path=Mock(return_value=tmp_path),
        commit_local=Mock(return_value="abc123"),
    )
    copilot = SimpleNamespace(generate_commit_message=AsyncMock(return_value="Corrigir cálculo"))
    scheduled = []
    context = _flow_context(state, git, copilot, scheduled)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1234), effective_message=message)

    async def execute():
        await commit_command(update, context)
        await asyncio.gather(*scheduled)

    asyncio.run(execute())
    git.commit_local.assert_called_once_with(PROJECT, "feature/x", "Corrigir cálculo", "fp")
    assert "abc123" in message.reply_text.await_args.args[0]


def test_old_pending_task_can_be_cancelled_without_deleting_files(tmp_path):
    state = _awaiting_state(tmp_path)
    state.set_cancellation_fingerprint("a1b2c3d4", None)
    git = SimpleNamespace(status=Mock(return_value=RepositoryStatus("copilot/task", ("a.py",))))
    context = _flow_context(state, git)
    user = SimpleNamespace(id=1234)
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=user, effective_message=message)
    query = SimpleNamespace(
        data="task:abandon:a1b2c3d4", answer=AsyncMock(), edit_message_text=AsyncMock()
    )

    async def execute():
        await cancel_command(update, context)
        assert "Não há retrato seguro" in message.reply_text.await_args.args[0]
        await cancel_task_callback(SimpleNamespace(effective_user=user, callback_query=query), context)

    asyncio.run(execute())
    assert state.get_task_status("a1b2c3d4") == "cancelled"
    assert "todas as alterações foram mantidas" in query.edit_message_text.await_args.args[0]
