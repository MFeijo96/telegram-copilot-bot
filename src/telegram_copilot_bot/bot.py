import asyncio
import logging
import os
import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from telegram_copilot_bot.config import Project, ProjectCatalog, Settings
from telegram_copilot_bot.copilot_service import CopilotExecutionError, CopilotService
from telegram_copilot_bot.git_service import GitOperationError, GitService
from telegram_copilot_bot.publish_service import BotPublishError, BotPublishService
from telegram_copilot_bot.pull_request_service import (
    PullRequestError,
    PullRequestService,
)
from telegram_copilot_bot.state import PendingTask, ProjectState
from telegram_copilot_bot.validation_service import (
    ValidationDiscoveryError,
    ValidationResult,
    ValidationService,
)

logger = logging.getLogger(__name__)
DEFAULT_PROJECT_ALIAS = "backend"
MAX_TELEGRAM_MESSAGE_LENGTH = 3900
MAX_CLARIFICATION_ROUNDS = 7
MAX_ANSWER_LENGTH = 2000
AGENT_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
AGENT_SHORTCUT_PATTERN = re.compile(
    r"^/agent_([A-Za-z0-9][A-Za-z0-9_]{0,63})(?:@\w+)?(?:\s+(.*))?$", re.DOTALL
)
CANCELLABLE_TASK_STATUSES = {"awaiting_input", "failed", "interrupted", "completed"}
BOT_COMMANDS = [
    BotCommand("start", "Iniciar o bot"),
    BotCommand("help", "Mostrar os comandos"),
    BotCommand("status", "Ver o projeto ativo"),
    BotCommand("projeto", "Listar ou selecionar um projeto"),
    BotCommand("ask", "Perguntar sobre a branch atual"),
    BotCommand("alterar", "Solicitar uma alteração"),
    BotCommand("agent", "Consultar ou selecionar o agente Copilot"),
    BotCommand("agent_ui_ux", "Alterar com o agente ui-ux"),
    BotCommand("branch_create", "Criar branch a partir da base"),
    BotCommand("branch_switch", "Trocar de branch local"),
    BotCommand("delete_all_branches", "Excluir branches locais integradas"),
    BotCommand("commit", "Criar commit na branch atual"),
    BotCommand("cancelar", "Descartar a tarefa não concluída"),
    BotCommand("diff", "Consultar o diff"),
    BotCommand("testar", "Executar testes"),
    BotCommand("pr", "Criar um Pull Request"),
    BotCommand("publish_bot", "Atualizar e reiniciar o bot"),
    BotCommand("modelo", "Consultar ou selecionar o modelo Copilot"),
    BotCommand("modelos", "Listar modelos Copilot disponíveis"),
]


def build_application(
    settings: Settings,
    projects: ProjectCatalog,
    state: ProjectState,
    git_service: GitService,
    copilot_service: CopilotService,
    validation_service: ValidationService | None = None,
    pull_request_service: PullRequestService | None = None,
    bot_publish_service: BotPublishService | None = None,
) -> Application:
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(_post_init)
        .build()
    )
    application.bot_data["projects"] = projects
    application.bot_data["project_state"] = state
    application.bot_data["git_service"] = git_service
    application.bot_data["copilot_service"] = copilot_service
    application.bot_data["validation_service"] = validation_service or ValidationService()
    application.bot_data["pull_request_service"] = (
        pull_request_service or PullRequestService(git_service)
    )
    application.bot_data["bot_publish_service"] = (
        bot_publish_service or BotPublishService(Path.cwd())
    )
    application.bot_data["allowed_user_id"] = settings.allowed_telegram_user_id
    application.bot_data["project_locks"] = {}
    application.bot_data["branch_deletions"] = {}

    application.add_handler(TypeHandler(Update, _authorize_update), group=-1)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("projeto", project_command))
    application.add_handler(CommandHandler("ask", ask_command))
    application.add_handler(CommandHandler("alterar", alter_command))
    application.add_handler(CommandHandler("agent", agent_command))
    application.add_handler(
        MessageHandler(filters.Regex(AGENT_SHORTCUT_PATTERN), agent_shortcut_message)
    )
    application.add_handler(CommandHandler("branch_create", branch_create_command))
    application.add_handler(CommandHandler("branch_switch", branch_switch_command))
    application.add_handler(CommandHandler("delete_all_branches", delete_all_branches_command))
    application.add_handler(CommandHandler("commit", commit_command))
    application.add_handler(CommandHandler("cancelar", cancel_command))
    application.add_handler(CommandHandler("diff", diff_command))
    application.add_handler(CommandHandler("modelo", model_command))
    application.add_handler(CommandHandler("modelos", models_command))
    application.add_handler(CommandHandler("testar", test_command))
    application.add_handler(CommandHandler("pr", pull_request_command))
    application.add_handler(CommandHandler("publish_bot", publish_bot_command))
    application.add_handler(
        CallbackQueryHandler(pr_approval_callback, pattern=r"^pr:(approve|cancel):[a-f0-9]{8}$")
    )
    application.add_handler(
        CallbackQueryHandler(cancel_task_callback, pattern=r"^task:(discard|abandon|keep):[a-f0-9]{8}$")
    )
    application.add_handler(
        CallbackQueryHandler(branch_delete_callback, pattern=r"^branches:(delete|keep):[a-f0-9]{8}$")
    )
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_message))
    application.add_error_handler(error_handler)
    return application


async def _post_init(application: Application) -> None:
    await _publish_commands(application)
    await _deliver_pending_questions(application)


async def _publish_commands(application: Application) -> None:
    await application.bot.set_my_commands(BOT_COMMANDS)


async def _deliver_pending_questions(application: Application) -> None:
    """Sends questions that were saved but never delivered (e.g. bot restarted)."""
    state: ProjectState = application.bot_data["project_state"]
    try:
        tasks = state.list_undelivered_questions()
    except sqlite3.Error:
        logger.error("Could not load pending Copilot questions")
        return
    for task in tasks:
        if task.telegram_user_id is None:
            continue
        try:
            sent = await application.bot.send_message(
                chat_id=task.telegram_user_id,
                text=_question_text(task),
            )
            state.set_question_message(task.task_id, sent.message_id)
        except (TelegramError, sqlite3.Error, KeyError):
            logger.warning("Could not deliver pending question for task %s", task.task_id)


def _question_text(task: PendingTask) -> str:
    # Questions are capped at MAX_QUESTION_LENGTH, so the text fits one Telegram message.
    round_number = len(task.clarifications) + 1
    return (
        f"Pergunta do Copilot — tarefa {task.task_id} ({task.project_alias}), "
        f"{round_number}/{MAX_CLARIFICATION_ROUNDS}:\n\n"
        f"{task.pending_question}\n\n"
        "Responda a ESTA mensagem (reply) para continuar a tarefa, ou use /cancelar "
        f"com o projeto {task.project_alias} ativo para descartá-la."
    )


async def _send_question(message, state: ProjectState, task: PendingTask) -> None:
    try:
        sent = await message.reply_text(_question_text(task))
        state.set_question_message(task.task_id, sent.message_id)
    except (TelegramError, sqlite3.Error, KeyError):
        logger.warning(
            "Question for task %s was saved but not delivered; it will be resent",
            task.task_id,
        )


async def _acknowledge_command(message, command: str) -> None:
    await message.reply_text(
        f"Recebi sua solicitação para /{command}. Estou processando."
    )


async def _authorize_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    allowed_user_id = context.application.bot_data["allowed_user_id"]
    user = update.effective_user
    chat = getattr(update, "effective_chat", None)
    if (
        user is None
        or user.id != allowed_user_id
        or chat is None
        or chat.type != ChatType.PRIVATE
    ):
        raise ApplicationHandlerStop


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            "Bot conectado. Use /help para ver os comandos disponíveis."
        )
    logger.info("Handled /start")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            "Comandos disponíveis:\n"
            "/status — ver o projeto ativo\n"
            "/projeto — listar projetos\n"
            "/projeto <alias> — alternar projeto\n"
            "/ask <pergunta> — perguntar sobre a branch atual sem alterar arquivos\n"
            "/branch_create <nome> — criar branch a partir da base\n"
            "/branch_switch <nome> — trocar de branch local\n"
            "/delete_all_branches — excluir branches locais já integradas, com confirmação\n"
            "/alterar <tarefa> — alterar a branch atual, exceto a base\n"
            "/agent [<nome>|off] — consultar, selecionar ou remover o agente usado em /ask e /alterar\n"
            "/agent_<nome> <tarefa> — executar /alterar com esse agente; "
            "_ vira - no nome (ex.: /agent_ui_ux). Sem texto, seleciona o agente\n"
            "/commit — criar commit local das alterações\n"
            "/cancelar — desfazer a última tarefa, preservando alterações anteriores\n"
            "/diff — consultar as alterações locais\n"
            "/testar — detectar e executar testes/lint\n"
            "/pr — revisar e aprovar commit, push e Pull Request\n"
            "/publish_bot — atualizar e reiniciar o bot pela branch padrão integrada\n"
            "/modelo — consultar ou selecionar o modelo Copilot\n"
            "/modelos — instruções para listar modelos disponíveis\n\n"
            "Se o Copilot tiver uma dúvida durante /alterar, ele envia uma pergunta: "
            "responda a ela usando reply na mensagem da pergunta."
        )
    logger.info("Handled /help")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    model_id = state.get_model(user.id)
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
    except GitOperationError as exc:
        await message.reply_text(
            f"Projeto ativo: {project.alias} ({project.name})\n"
            f"Modelo Copilot: {model_id}\n"
            f"Git: {exc}"
        )
        logger.warning("Git status failed for project %s", project.alias)
        return

    changes = (
        "\n".join(f"  {item}" for item in repository_status.changes[:20])
        if repository_status.changes
        else "  árvore de trabalho limpa"
    )
    if len(repository_status.changes) > 20:
        changes += f"\n  … e mais {len(repository_status.changes) - 20} arquivo(s)"
    status_text = (
        f"Projeto ativo: {project.alias} ({project.name})\n"
        f"Branch: {repository_status.branch}\n"
        f"GitHub: {project.repository}\n"
        f"Alterações locais:\n{changes}\n"
        f"Modelo Copilot: {model_id}"
    )
    if len(status_text) > MAX_TELEGRAM_MESSAGE_LENGTH - 200:
        status_text = status_text[:MAX_TELEGRAM_MESSAGE_LENGTH - 250] + "\n… lista truncada."
    latest_task = state.get_latest_task(user.id, project.alias)
    awaiting_task = (
        latest_task
        if latest_task is not None and latest_task.status == "awaiting_input"
        else None
    )
    if awaiting_task is not None:
        status_text += (
            f"\nTarefa {awaiting_task.task_id} aguarda sua resposta: responda (reply) à "
            "pergunta do Copilot ou use /cancelar."
        )
    await message.reply_text(status_text)
    if awaiting_task is not None and awaiting_task.question_message_id is None:
        await _send_question(message, state, awaiting_task)
    logger.info("Handled /status for project %s", project.alias)


async def project_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    await _acknowledge_command(message, "projeto")

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    active_alias = state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS)

    if not context.args:
        lines = ["Projetos configurados:"]
        for project in catalog.projects:
            active_marker = " (ativo)" if project.alias == active_alias else ""
            repository_status = (
                project.repository if project.repository else "repositório a configurar"
            )
            lines.append(
                f"- {project.alias}: {project.name} — {repository_status}{active_marker}"
            )
        lines.append("Para alternar: /projeto <alias>")
        await message.reply_text("\n".join(lines))
        logger.info("Listed configured projects")
        return

    alias = context.args[0].strip().lower()
    project = catalog.get(alias)
    if project is None:
        aliases = ", ".join(item.alias for item in catalog.projects)
        await message.reply_text(f"Alias desconhecido. Projetos disponíveis: {aliases}")
        return

    state.set_active_alias(user.id, project.alias)
    reply = f"Projeto ativo: {project.alias} ({project.name})."
    if project.repository is None:
        reply += " O endereço do repositório ainda precisa ser configurado."
    await message.reply_text(reply)
    logger.info("Selected project %s", project.alias)


async def ask_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    question = " ".join(context.args).strip()
    if not question:
        await message.reply_text("Use /ask <pergunta sobre o projeto ativo>.")
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado. Tente novamente depois.")
        return

    await project_lock.acquire()
    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
        workspace = git_service.workspace_path(project)
    except GitOperationError as exc:
        project_lock.release()
        await message.reply_text(f"Não foi possível consultar a branch atual: {exc}")
        return

    model_id = state.get_model(user.id)
    try:
        context.application.create_task(
            _run_copilot_question(
                context,
                message,
                project,
                workspace,
                repository_status.branch,
                question,
                model_id,
                project_lock,
                state.get_agent(user.id),
            ),
            update=update,
        )
    except RuntimeError:
        project_lock.release()
        await message.reply_text("O bot não conseguiu iniciar a consulta ao Copilot.")
        return

    await message.reply_text(
        f"Consultando {project.alias} na branch {repository_status.branch}. "
        "A consulta é somente leitura."
    )
    logger.info("Started project question for %s on branch %s", project.alias, repository_status.branch)


async def _run_copilot_question(
    context: ContextTypes.DEFAULT_TYPE,
    message,
    project: Project,
    workspace: Path,
    branch_name: str,
    question: str,
    model_id: str,
    project_lock: asyncio.Lock,
    agent: str | None = None,
) -> None:
    git_service: GitService = context.application.bot_data["git_service"]
    copilot_service: CopilotService = context.application.bot_data["copilot_service"]
    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
        if repository_status.branch != branch_name:
            raise GitOperationError(
                "A branch mudou antes da consulta. Execute /ask novamente na branch desejada."
            )
        result = await copilot_service.ask_question(
            workspace,
            question,
            model_id,
            branch_name,
            agent=agent,
        )
        repository_status = await asyncio.to_thread(git_service.status, project)
        if repository_status.branch != branch_name:
            raise GitOperationError(
                "A branch mudou durante a consulta; a resposta foi descartada."
            )

        answer = result.output or "O Copilot não retornou uma resposta."
        if result.truncated:
            answer = "[Início da resposta truncado.]\n" + answer
        response = (
            f"Resposta sobre {project.alias} — branch {branch_name}:\n\n{answer}"
        )
        await message.reply_text(response[:MAX_TELEGRAM_MESSAGE_LENGTH])
        logger.info("Answered project question for %s on branch %s", project.alias, branch_name)
    except (GitOperationError, CopilotExecutionError) as exc:
        await message.reply_text(f"Não foi possível responder sobre o projeto: {exc}")
        logger.warning("Project question failed for %s", project.alias)
    finally:
        project_lock.release()


async def test_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    await _acknowledge_command(message, "testar")

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    validation_service: ValidationService = context.application.bot_data["validation_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    try:
        selected_branch = (await asyncio.to_thread(git_service.status, project)).branch
    except GitOperationError as exc:
        await message.reply_text(f"Não foi possível consultar a branch: {exc}")
        return
    task = state.get_latest_branch_task(user.id, project.alias, selected_branch)
    if task is None:
        await message.reply_text("Não há tarefa registrada neste projeto. Use /alterar primeiro.")
        return
    if task.status != "completed":
        await message.reply_text(
            f"A tarefa mais recente ({task.task_id}) está como '{task.status}'; "
            "somente tarefas concluídas podem ser validadas."
        )
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado. Tente novamente depois.")
        return

    await project_lock.acquire()
    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
        if repository_status.branch != task.branch_name:
            await message.reply_text(
                "A branch ativa não corresponde à tarefa mais recente. "
                "Nenhum teste foi executado."
            )
            return

        state.set_validation_result(task.task_id, "running", None)
        fingerprint_before = await asyncio.to_thread(
            git_service.workspace_fingerprint,
            project,
        )
        result: ValidationResult = await asyncio.to_thread(
            validation_service.run,
            git_service.workspace_path(project),
        )
        fingerprint = None
        if result.passed:
            fingerprint_after = await asyncio.to_thread(
                git_service.workspace_fingerprint,
                project,
            )
            if fingerprint_before != fingerprint_after:
                result = ValidationResult(
                    result.checks,
                    result.tests_detected,
                    False,
                    "o workspace mudou durante a execução dos testes",
                )
            else:
                fingerprint = fingerprint_after
        validation_status = (
            "passed"
            if result.passed
            else "failed"
            if result.tests_detected
            else "unavailable"
        )
        state.set_validation_result(task.task_id, validation_status, fingerprint)
        check_lines = [
            f"{'OK' if check.passed else 'FALHOU'} — {check.name}: {check.detail}"
            for check in result.checks
        ]
        reply = f"Tarefa {task.task_id}: {result.summary}"
        if check_lines:
            reply += "\n" + "\n".join(check_lines)
        await message.reply_text(reply[:MAX_TELEGRAM_MESSAGE_LENGTH])
        logger.info(
            "Validation for task %s %s",
            task.task_id,
            "passed" if result.passed else "failed",
        )
    except (GitOperationError, sqlite3.Error, ValidationDiscoveryError) as exc:
        try:
            validation_status = (
                "unavailable"
                if isinstance(exc, ValidationDiscoveryError)
                else "failed"
            )
            state.set_validation_result(task.task_id, validation_status, None)
        except sqlite3.Error:
            logger.error("Could not save validation failure for task %s", task.task_id)
        await message.reply_text(f"Não foi possível validar a tarefa: {exc}")
        logger.warning("Validation failed for task %s", task.task_id)
    finally:
        project_lock.release()


async def publish_bot_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    if message is None:
        return
    await _acknowledge_command(message, "publish_bot")
    if context.args:
        await message.reply_text(
            "Use /publish_bot sem parâmetros. O comando publica somente a branch padrão integrada."
        )
        return

    publisher: BotPublishService = context.application.bot_data["bot_publish_service"]
    try:
        target_commit = await asyncio.to_thread(publisher.prepare_update)
        if target_commit is None:
            await message.reply_text("O bot já está na versão integrada mais recente.")
            return
        await asyncio.to_thread(publisher.launch_update, target_commit, os.getpid())
    except BotPublishError as exc:
        await message.reply_text(f"Não foi possível publicar o bot: {exc}")
        logger.warning("Bot publication did not start: %s", exc)
        return

    await message.reply_text(
        "Atualização integrada encontrada. O bot vai reiniciar agora; "
        "envie /start novamente quando voltar."
    )
    context.application.stop_running()


async def pull_request_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    try:
        selected_branch = (await asyncio.to_thread(git_service.status, project)).branch
    except GitOperationError as exc:
        await message.reply_text(f"Não foi possível consultar a branch: {exc}")
        return
    if selected_branch == project.base_branch:
        await message.reply_text("Não é permitido publicar diretamente na branch base.")
        return
    task = state.get_latest_branch_task(user.id, project.alias, selected_branch)
    if task is None or task.status != "completed":
        await message.reply_text("Não há uma tarefa concluída neste projeto para publicar.")
        return
    if task.pr_status == "created":
        await message.reply_text(
            f"A tarefa {task.task_id} já concluiu o fluxo de criação do Pull Request."
        )
        return
    if task.validation_status != "passed" or not task.validation_fingerprint:
        await message.reply_text("Execute /testar e obtenha aprovação antes de solicitar o PR.")
        return

    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado. Tente novamente depois.")
        return

    await project_lock.acquire()
    try:
        try:
            repository_status = await asyncio.to_thread(git_service.status, project)
            if repository_status.branch != task.branch_name:
                await message.reply_text(
                    "A branch ativa mudou desde a tarefa. "
                    "Selecione a branch correta e execute /testar."
                )
                return
            fingerprint = await asyncio.to_thread(git_service.workspace_fingerprint, project)
            if fingerprint != task.validation_fingerprint:
                state.set_validation_result(task.task_id, "failed", None)
                await message.reply_text(
                    "O workspace mudou após os testes. "
                    "Execute /testar novamente antes de aprovar o PR."
                )
                return
            diff_text = await asyncio.to_thread(git_service.diff, project)
        except (GitOperationError, sqlite3.Error) as exc:
            await message.reply_text(f"Não foi possível preparar a revisão do PR: {exc}")
            return

        title = _pull_request_title(task.request_text)
        state.set_pr_status(task.task_id, "awaiting_approval")
        file_list = (
            "\n".join(f"  {item}" for item in repository_status.changes[:20])
            if repository_status.changes
            else "  (nenhum arquivo modificado)"
        )
        if len(repository_status.changes) > 20:
            file_list += f"\n  … e mais {len(repository_status.changes) - 20} arquivo(s)"
        approval_text = (
            f"Revisão do Pull Request — projeto {project.alias}\n"
            f"Tarefa: {task.task_id}\n"
            f"Branch: {task.branch_name} → {project.base_branch}\n"
            f"Título: {title}\n"
            "Testes: aprovados\n"
            f"Arquivos:\n{file_list}"
        )
        if diff_text:
            preview = diff_text[:1800]
            approval_text += "\n\nDiff rastreado:\n" + preview
            if len(diff_text) > len(preview):
                approval_text += "\n… diff truncado."
        approval_text += "\n\nAprovar executará commit, push e abrirá o PR. Não haverá merge."
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Aprovar e criar PR",
                        callback_data=f"pr:approve:{task.task_id}",
                    ),
                    InlineKeyboardButton(
                        "Cancelar",
                        callback_data=f"pr:cancel:{task.task_id}",
                    ),
                ]
            ]
        )
        await message.reply_text(
            approval_text[:MAX_TELEGRAM_MESSAGE_LENGTH],
            reply_markup=keyboard,
        )
    finally:
        project_lock.release()


async def pr_approval_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None or not query.data:
        return

    match = re.fullmatch(r"pr:(approve|cancel):([a-f0-9]{8})", query.data)
    if match is None:
        await query.answer("Solicitação inválida.", show_alert=True)
        return
    action, task_id = match.groups()

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    task = None
    for candidate in catalog.projects:
        task = state.get_task(task_id, user.id, candidate.alias)
        if task is not None:
            break
    if task is None:
        await query.answer("Tarefa não encontrada para este usuário.", show_alert=True)
        return
    project = catalog.get(task.project_alias)
    if project is None:
        await query.answer("Projeto não configurado.", show_alert=True)
        return
    if task.pr_status != "awaiting_approval":
        await query.answer("Esta aprovação já foi usada ou expirou.", show_alert=True)
        return
    if action == "cancel":
        state.set_pr_status(task_id, "cancelled")
        await query.answer("Solicitação cancelada.")
        await query.edit_message_text(f"Criação do PR para a tarefa {task_id} cancelada.")
        return
    if task.status != "completed" or task.validation_status != "passed":
        await query.answer("A tarefa ou a validação não está mais pronta.", show_alert=True)
        return
    latest = state.get_latest_branch_task(user.id, project.alias, task.branch_name)
    if task.branch_name == project.base_branch or latest is None or latest.task_id != task.task_id:
        await query.answer("Esta aprovação não é válida para a tarefa atual da branch.", show_alert=True)
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await query.answer("O projeto está ocupado; tente aprovar novamente depois.", show_alert=True)
        return
    await project_lock.acquire()
    try:
        await query.answer("Verificando e publicando…")
        repository_status = await asyncio.to_thread(git_service.status, project)
        fingerprint = await asyncio.to_thread(git_service.workspace_fingerprint, project)
        if (
            repository_status.branch != task.branch_name
            or fingerprint != task.validation_fingerprint
        ):
            state.set_validation_result(task_id, "failed", None)
            state.set_pr_status(task_id, "cancelled")
            await query.edit_message_text(
                "A branch ou os arquivos mudaram após os testes. Execute /testar novamente "
                "e solicite uma nova aprovação."
            )
            return

        state.set_pr_status(task_id, "approved")
        await query.edit_message_text("Aprovado. Publicando a branch e criando o Pull Request…")
        title = _pull_request_title(task.request_text)
        try:
            await asyncio.to_thread(
                git_service.commit_and_push,
                project,
                task.branch_name,
                title,
                task.validation_fingerprint,
            )
        except GitOperationError as exc:
            state.set_pr_status(task_id, "failed")
            await query.edit_message_text(
                f"Não foi possível concluir o commit/push: {exc}"
            )
            return

        body = (
            f"## Solicitação\n{task.request_text}\n\n"
            f"## Validação\nTestes detectados e aprovados pelo bot em `{task.branch_name}`.\n\n"
            f"Task ID: `{task.task_id}`"
        )
        pull_request_service: PullRequestService = context.application.bot_data[
            "pull_request_service"
        ]
        try:
            url = await asyncio.to_thread(
                pull_request_service.create,
                project,
                task.branch_name,
                title,
                body,
            )
        except PullRequestError as exc:
            state.set_pr_status(task_id, "failed")
            await query.edit_message_text(
                "A branch já foi commitada e enviada, mas o PR não foi criado. "
                f"Corrija o GitHub CLI e tente novamente com /pr.\n{exc}"
            )
            return
        state.set_pr_status(task_id, "created")
        await query.edit_message_text(f"Pull Request criado: {url}")
        logger.info("Created pull request for task %s in project %s", task_id, project.alias)
    except (GitOperationError, sqlite3.Error) as exc:
        try:
            state.set_pr_status(task_id, "failed")
        except sqlite3.Error:
            logger.error("Could not save PR failure for task %s", task_id)
        await query.edit_message_text(f"A aprovação do PR falhou: {exc}")
        logger.warning("PR approval failed for task %s", task_id)
    finally:
        project_lock.release()


def _pull_request_title(request_text: str) -> str:
    title = " ".join(request_text.splitlines()[0].split())[:200]
    return title or "Alteração solicitada pelo Copilot"


async def model_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    state: ProjectState = context.application.bot_data["project_state"]
    if not context.args:
        await message.reply_text(f"Modelo Copilot atual: {state.get_model(user.id)}")
        return

    if len(context.args) != 2 or context.args[0].lower() != "selecionar":
        await message.reply_text("Uso: /modelo selecionar <id-do-modelo>")
        return

    model_id = context.args[1].strip()
    if (
        not model_id
        or len(model_id) > 128
        or model_id.startswith("-")
        or any(character.isspace() or ord(character) < 32 for character in model_id)
    ):
        await message.reply_text("O ID do modelo está vazio ou inválido.")
        return

    state.set_model(user.id, model_id)
    await message.reply_text(
        f"Modelo selecionado: {model_id}. Ele será usado na próxima tarefa."
    )
    logger.info("Selected Copilot model %s", model_id)


async def models_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_message is not None:
        await update.effective_message.reply_text(
            "Para ver os modelos disponíveis na sua conta, abra o Copilot CLI "
            "interativamente no servidor e use /models. Depois selecione no bot com "
            "/modelo selecionar <id>. A integração não consegue consultar esse catálogo "
            "pelo modo não interativo."
        )
    logger.info("Received /modelos")


async def _branch_operation(update: Update, context: ContextTypes.DEFAULT_TYPE, create: bool) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    command = "branch_create" if create else "branch_switch"
    if len(context.args) != 1:
        await message.reply_text(f"Uso: /{command} <nome-da-branch>")
        return
    data = context.application.bot_data
    state: ProjectState = data["project_state"]
    project = data["projects"].get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return
    latest = state.get_latest_task(user.id, project.alias)
    if latest is not None and latest.status == "awaiting_input":
        await message.reply_text("A tarefa atual aguarda resposta. Responda ou use /cancelar antes de trocar de branch.")
        return
    lock = data["project_locks"].setdefault(project.alias, asyncio.Lock())
    if lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado.")
        return
    async with lock:
        try:
            service: GitService = data["git_service"]
            operation = service.create_branch if create else service.switch_branch
            branch = await asyncio.to_thread(operation, project, context.args[0])
        except GitOperationError as exc:
            await message.reply_text(f"Não foi possível alterar a branch: {exc}")
            return
    await message.reply_text(f"Branch ativa em {project.alias}: {branch}.")


async def branch_create_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _branch_operation(update, context, True)


async def branch_switch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _branch_operation(update, context, False)


async def delete_all_branches_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    if context.args:
        await message.reply_text("Uso: /delete_all_branches")
        return
    data = context.application.bot_data
    state: ProjectState = data["project_state"]
    project = data["projects"].get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return
    latest = state.get_latest_task(user.id, project.alias)
    if latest is not None and latest.status == "awaiting_input":
        await message.reply_text("A tarefa atual aguarda resposta. Responda ou use /cancelar antes.")
        return
    lock = data["project_locks"].setdefault(project.alias, asyncio.Lock())
    if lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado.")
        return
    async with lock:
        try:
            inventory = await asyncio.to_thread(data["git_service"].branch_inventory, project)
        except GitOperationError as exc:
            await message.reply_text(f"Não foi possível listar as branches: {exc}")
            return
        token = uuid4().hex[:8]
        data.setdefault("branch_deletions", {})[token] = (user.id, project.alias, inventory)
    names = [entry.rsplit(" ", 1)[0] for entry in inventory]
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Excluir branches integradas", callback_data=f"branches:delete:{token}"),
        InlineKeyboardButton("Manter", callback_data=f"branches:keep:{token}"),
    ]])
    preview = (
        f"Excluir branches locais de {project.alias}?\n"
        f"A branch {project.base_branch} e branches que não estejam integradas tanto à base "
        "local quanto à remota serão preservadas. "
        "Nenhuma branch remota será excluída. O checkout precisa estar limpo e retornará à base.\n"
        + "\n".join(names)
    )
    if len(preview) > MAX_TELEGRAM_MESSAGE_LENGTH:
        data["branch_deletions"].pop(token, None)
        await message.reply_text(
            "Há branches demais para exibir uma confirmação completa. Nenhuma branch foi excluída."
        )
        return
    await message.reply_text(
        preview,
        reply_markup=keyboard,
    )


async def branch_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query, user = update.callback_query, update.effective_user
    if query is None or user is None or not query.data:
        return
    match = re.fullmatch(r"branches:(delete|keep):([a-f0-9]{8})", query.data)
    if match is None:
        return
    action, token = match.groups()
    data = context.application.bot_data
    entry = data.setdefault("branch_deletions", {}).get(token)
    if entry is None or entry[0] != user.id:
        await query.answer("Confirmação expirada.", show_alert=True)
        return
    _, alias, inventory = entry
    project = data["projects"].get(alias)
    if project is None:
        await query.answer("Projeto não configurado.", show_alert=True)
        return
    if action == "keep":
        data["branch_deletions"].pop(token, None)
        await query.answer("Operação cancelada.")
        await query.edit_message_text("Nenhuma branch foi excluída.")
        return
    lock = data["project_locks"].setdefault(alias, asyncio.Lock())
    if lock.locked():
        await query.answer("O projeto está ocupado.", show_alert=True)
        return
    async with lock:
        latest = data["project_state"].get_latest_task(user.id, alias)
        if latest is not None and latest.status == "awaiting_input":
            await query.answer("Há uma tarefa aguardando resposta.", show_alert=True)
            return
        data["branch_deletions"].pop(token, None)
        await query.answer("Excluindo branches integradas…")
        try:
            deleted, kept = await asyncio.to_thread(
                data["git_service"].delete_merged_branches, project, inventory
            )
        except GitOperationError as exc:
            await query.edit_message_text(f"Não foi possível excluir branches: {exc}")
            return
    await query.edit_message_text(
        (f"Excluídas: {', '.join(deleted) or 'nenhuma'}.\n"
         f"Preservadas: {project.base_branch}"
         + (f", {', '.join(kept)}" if kept else "")
         + ".")[:MAX_TELEGRAM_MESSAGE_LENGTH]
    )


async def commit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    if context.args:
        await message.reply_text("Uso: /commit")
        return
    data = context.application.bot_data
    state: ProjectState = data["project_state"]
    project = data["projects"].get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return
    latest = state.get_latest_task(user.id, project.alias)
    if latest is not None and latest.status == "awaiting_input":
        await message.reply_text("A tarefa atual aguarda resposta. Responda ou use /cancelar antes do commit.")
        return
    lock = data["project_locks"].setdefault(project.alias, asyncio.Lock())
    if lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado.")
        return
    await lock.acquire()
    try:
        service: GitService = data["git_service"]
        status = await asyncio.to_thread(service.status, project)
        fingerprint_before = await asyncio.to_thread(service.task_fingerprint, project)
        paths = await asyncio.to_thread(service.commit_candidates, project)
        fingerprint = await asyncio.to_thread(service.task_fingerprint, project)
        if fingerprint != fingerprint_before:
            raise GitOperationError("Os arquivos mudaram durante a preparação do commit.")
        model_id = state.get_model(user.id)
        context.application.create_task(
            _run_commit(context, message, project, status.branch, paths, fingerprint, model_id, lock),
            update=update,
        )
    except (GitOperationError, RuntimeError) as exc:
        lock.release()
        await message.reply_text(f"Não foi possível iniciar o commit: {exc}")
        return
    await message.reply_text(f"Preparando commit em {status.branch}.")


async def _run_commit(context, message, project, branch, paths, fingerprint, model_id, lock) -> None:
    data = context.application.bot_data
    service: GitService = data["git_service"]
    try:
        title = await data["copilot_service"].generate_commit_message(
            service.workspace_path(project), model_id, paths
        )
        commit = await asyncio.to_thread(service.commit_local, project, branch, title, fingerprint)
        await message.reply_text(f"Commit {commit} criado em {branch}: {title}")
    except (GitOperationError, CopilotExecutionError) as exc:
        await message.reply_text(f"Não foi possível criar o commit: {exc}")
    finally:
        lock.release()


async def alter_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _start_alter(update, context, " ".join(context.args).strip(), None)


async def agent_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    state: ProjectState = context.application.bot_data["project_state"]
    if not context.args:
        current = state.get_agent(user.id)
        await message.reply_text(
            f"Agente atual: {current}" if current else "Nenhum agente selecionado (padrão do Copilot)."
        )
        return
    if len(context.args) != 1:
        await message.reply_text("Uso: /agent [<nome>|off]")
        return
    await _select_agent(message, state, user.id, context.args[0])


async def agent_shortcut_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None or not message.text:
        return

    match = AGENT_SHORTCUT_PATTERN.match(message.text)
    if match is None:
        return
    agent = match.group(1).replace("_", "-")
    request_text = (match.group(2) or "").strip()
    if not request_text:
        state: ProjectState = context.application.bot_data["project_state"]
        await _select_agent(message, state, user.id, agent)
        return
    await _start_alter(update, context, request_text, agent)


async def _select_agent(message, state: ProjectState, user_id: int, name: str) -> None:
    if name.lower() in {"off", "nenhum", "padrao", "padrão"}:
        state.set_agent(user_id, None)
        await message.reply_text("Agente removido. O Copilot usará o agente padrão.")
        return
    if not AGENT_NAME_PATTERN.fullmatch(name):
        await message.reply_text("O nome do agente está vazio ou inválido.")
        return
    state.set_agent(user_id, name)
    await message.reply_text(
        f"Agente selecionado: {name}. Ele será usado em /ask e /alterar. "
        "Use /agent off para remover."
    )
    logger.info("Selected Copilot agent %s", name)


async def _start_alter(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    request_text: str,
    agent_override: str | None,
) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    await _acknowledge_command(message, "alterar")

    if not request_text:
        await message.reply_text("Uso: /alterar <descreva a alteração desejada>")
        return
    if len(request_text) > 3500:
        await message.reply_text("A descrição deve ter no máximo 3500 caracteres.")
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    latest_task = state.get_latest_task(user.id, project.alias)
    if latest_task is not None and latest_task.status == "awaiting_input":
        await message.reply_text(
            f"A tarefa {latest_task.task_id} em {project.alias} aguarda sua resposta. "
            "Responda (reply) à pergunta do Copilot ou use /cancelar antes de iniciar outra."
        )
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(
            f"Já existe uma tarefa em execução no projeto {project.alias}. Aguarde sua conclusão."
        )
        return

    await project_lock.acquire()
    lock_transferred = False
    try:
        try:
            status = await asyncio.to_thread(git_service.status, project)
            if status.branch == project.base_branch:
                raise GitOperationError(
                    "Não é permitido desenvolver na branch base. Use /branch_create primeiro."
                )
            task_id, branch_name = uuid4().hex[:8], status.branch
            fingerprint = await asyncio.to_thread(
                git_service.save_task_snapshot, project, task_id, branch_name
            )
        except GitOperationError as exc:
            await message.reply_text(f"Não foi possível preparar a tarefa: {exc}")
            logger.warning("Task branch preparation failed for project %s", project.alias)
            return

        session_id = str(uuid4())
        agent = agent_override or state.get_agent(user.id)
        try:
            state.add_pending_task(
                task_id,
                user.id,
                project.alias,
                request_text,
                branch_name,
                session_id,
                agent,
            )
            state.set_cancellation_fingerprint(task_id, fingerprint)
        except sqlite3.Error:
            logger.error("Task %s could not be saved", task_id)
            await message.reply_text(
                "A tarefa não pôde ser salva. Nenhuma alteração foi solicitada ao Copilot."
            )
            return

        task = PendingTask(
            task_id,
            project.alias,
            request_text,
            branch_name,
            copilot_session_id=session_id,
            telegram_user_id=user.id,
            cancellation_fingerprint=fingerprint,
            agent=agent,
        )
        model_id = state.get_model(user.id)
        try:
            context.application.create_task(
                _run_copilot_task(
                    context,
                    message,
                    task,
                    project,
                    model_id,
                    project_lock,
                ),
                update=update,
            )
        except RuntimeError:
            state.set_task_status(task_id, "failed")
            await message.reply_text("O bot não conseguiu iniciar a tarefa do Copilot.")
            return
        lock_transferred = True
        await message.reply_text(
            f"Tarefa {task_id} iniciada em {project.alias}, na branch {branch_name}. "
            "O Copilot está trabalhando."
        )
        logger.info("Started Copilot task %s for project %s", task_id, project.alias)
    finally:
        if not lock_transferred:
            project_lock.release()


async def _run_copilot_task(
    context: ContextTypes.DEFAULT_TYPE,
    message,
    task: PendingTask,
    project: Project,
    model_id: str,
    project_lock: asyncio.Lock,
) -> None:
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    copilot_service: CopilotService = context.application.bot_data["copilot_service"]
    try:
        state.set_task_status(task.task_id, "running")
        state.set_cancellation_fingerprint(task.task_id, None)
    except sqlite3.Error:
        logger.error("Could not mark Copilot task %s as running", task.task_id)
        project_lock.release()
        await _reply_task_error(message, "Não foi possível atualizar o estado local da tarefa.")
        return

    executed = False
    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
        if repository_status.branch != task.branch_name or repository_status.branch == project.base_branch:
            raise GitOperationError(
                "A branch ativa mudou antes da execução. Nenhuma alteração foi solicitada ao Copilot."
            )
        if not task.clarifications and task.cancellation_fingerprint != await asyncio.to_thread(
            git_service.task_fingerprint, project
        ):
            raise GitOperationError(
                "O checkout mudou antes da execução. Revise-o e tente novamente."
            )

        executed = True
        result = await copilot_service.run_task(
            git_service.workspace_path(project),
            task.request_text,
            model_id,
            session_id=task.copilot_session_id,
            clarifications=task.clarifications,
            remaining_questions=MAX_CLARIFICATION_ROUNDS - len(task.clarifications),
            agent=task.agent,
        )
        repository_status = await asyncio.to_thread(git_service.status, project)
        if repository_status.branch != task.branch_name:
            raise GitOperationError("A branch ativa mudou durante a execução.")
        cancellation_fingerprint = await asyncio.to_thread(git_service.task_fingerprint, project)
        state.set_cancellation_fingerprint(task.task_id, cancellation_fingerprint)
        if result.question is not None:
            if len(task.clarifications) >= MAX_CLARIFICATION_ROUNDS:
                raise CopilotExecutionError(
                    f"o Copilot ainda tinha dúvidas após {MAX_CLARIFICATION_ROUNDS} perguntas. "
                    "As alterações parciais foram mantidas; use /cancelar para descartá-las e "
                    "refaça a solicitação com mais detalhes.\n\n"
                    f"Última dúvida: {result.question}"
                )
            repository_status = await asyncio.to_thread(git_service.status, project)
            if repository_status.branch != task.branch_name:
                raise GitOperationError(
                    "A branch ativa mudou durante a execução; a pergunta do Copilot foi descartada."
                )
            fingerprint = await asyncio.to_thread(git_service.workspace_fingerprint, project)
    except (GitOperationError, CopilotExecutionError) as exc:
        try:
            current = await asyncio.to_thread(git_service.status, project)
            if executed and current.branch == task.branch_name:
                cancellation_fingerprint = await asyncio.to_thread(git_service.task_fingerprint, project)
                state.set_cancellation_fingerprint(task.task_id, cancellation_fingerprint)
        except (sqlite3.Error, GitOperationError):
            logger.warning("Could not save cancellation fingerprint for task %s", task.task_id)
        try:
            state.set_task_status(task.task_id, "failed")
        except sqlite3.Error:
            logger.error("Could not mark Copilot task %s as failed", task.task_id)
        await _reply_task_error(
            message,
            f"A tarefa falhou: {exc}\nRevise com /status e /diff; /cancelar descarta as "
            "alterações da tarefa.",
        )
        logger.warning("Copilot task %s failed", task.task_id)
        return
    except sqlite3.Error:
        logger.error("Could not save Copilot task state for %s", task.task_id)
        await _reply_task_error(message, "Não foi possível salvar o estado da tarefa; revise o workspace.")
        return
    except asyncio.CancelledError:
        try:
            state.set_task_status(task.task_id, "failed")
        except sqlite3.Error:
            logger.error("Could not mark cancelled Copilot task %s as failed", task.task_id)
        raise
    else:
        if result.question is not None:
            try:
                state.set_awaiting_input(task.task_id, result.question, fingerprint)
            except (sqlite3.Error, KeyError):
                logger.error("Could not save question for Copilot task %s", task.task_id)
                try:
                    state.set_task_status(task.task_id, "failed")
                except sqlite3.Error:
                    pass
                await _reply_task_error(
                    message,
                    "O Copilot fez uma pergunta, mas não foi possível salvá-la. A tarefa foi "
                    "encerrada; use /cancelar para descartar as alterações parciais.",
                )
                return
            waiting_task = replace(
                task,
                status="awaiting_input",
                pending_question=result.question,
                awaiting_fingerprint=fingerprint,
                question_message_id=None,
            )
            await _send_question(message, state, waiting_task)
            logger.info("Copilot task %s is awaiting user input", task.task_id)
            return

        try:
            state.set_task_status(task.task_id, "completed")
        except sqlite3.Error:
            logger.error("Copilot task %s completed but status could not be saved", task.task_id)
            await _reply_task_error(
                message,
                "O Copilot terminou, mas não foi possível salvar o estado. Consulte /diff "
                "antes de iniciar outra tarefa.",
            )
            return

        summary = result.output or "O Copilot concluiu sem apresentar um resumo."
        if result.truncated:
            summary = "[Início da saída do Copilot truncado.]\n" + summary
        response = f"Tarefa {task.task_id} concluída.\n{summary}\nUse /diff para revisar."
        await message.reply_text(response[:MAX_TELEGRAM_MESSAGE_LENGTH])
        logger.info("Completed Copilot task %s for project %s", task.task_id, project.alias)
    finally:
        if project_lock.locked():
            project_lock.release()


async def _reply_task_error(message, error: str) -> None:
    if message is not None:
        await message.reply_text(error[:MAX_TELEGRAM_MESSAGE_LENGTH])


async def diff_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    try:
        diff_text = await asyncio.to_thread(git_service.diff, project)
    except GitOperationError as exc:
        await message.reply_text(f"Não foi possível consultar o diff: {exc}")
        logger.warning("Git diff failed for project %s", project.alias)
        return

    if not diff_text:
        await message.reply_text("Nenhuma alteração rastreada em relação à branch base.")
        return
    if len(diff_text) > MAX_TELEGRAM_MESSAGE_LENGTH:
        diff_text = (
            diff_text[:MAX_TELEGRAM_MESSAGE_LENGTH]
            + "\n\n… diff truncado para caber em uma mensagem do Telegram."
        )
    await message.reply_text(f"Diff de {project.alias}:\n{diff_text}")
    logger.info("Handled /diff for project %s", project.alias)


async def unknown_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    reply_to = getattr(message, "reply_to_message", None)
    user = update.effective_user
    if reply_to is not None and user is not None:
        state: ProjectState = context.application.bot_data["project_state"]
        task = state.get_task_by_question_message(user.id, reply_to.message_id)
        if task is None:
            await message.reply_text(
                "Esta mensagem não é uma pergunta pendente do Copilot. Para continuar uma "
                "tarefa, responda (reply) à pergunta mais recente. Use /help para os comandos."
            )
            return
        await _answer_copilot_question(update, context, message, user.id, task, reply_to.message_id)
        return
    await message.reply_text("Use /help para consultar os comandos.")


async def _answer_copilot_question(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    message,
    user_id: int,
    task: PendingTask,
    question_message_id: int,
) -> None:
    if task.status != "awaiting_input":
        await message.reply_text(
            f"Esta pergunta da tarefa {task.task_id} já foi respondida ou não está mais "
            "pendente."
        )
        return
    answer = (getattr(message, "text", None) or "").strip()
    if not answer:
        await message.reply_text("Envie a resposta em texto, respondendo à pergunta.")
        return
    if len(answer) > MAX_ANSWER_LENGTH:
        await message.reply_text(
            f"A resposta deve ter no máximo {MAX_ANSWER_LENGTH} caracteres. "
            "A pergunta continua pendente."
        )
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project = catalog.get(task.project_alias)
    if project is None:
        await message.reply_text("O projeto desta tarefa não existe mais na configuração.")
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(
            f"O projeto {project.alias} está ocupado. A pergunta continua pendente; "
            "responda novamente quando ele estiver livre."
        )
        return

    await project_lock.acquire()
    lock_transferred = False
    try:
        try:
            repository_status = await asyncio.to_thread(git_service.status, project)
            fingerprint = await asyncio.to_thread(git_service.workspace_fingerprint, project)
            cancellation_fingerprint = (
                await asyncio.to_thread(git_service.task_fingerprint, project)
                if task.cancellation_fingerprint is not None
                else None
            )
        except GitOperationError as exc:
            await message.reply_text(
                f"Não foi possível verificar o checkout: {exc}\nA pergunta continua pendente."
            )
            return
        if (
            repository_status.branch != task.branch_name
            or fingerprint != task.awaiting_fingerprint
            or cancellation_fingerprint != task.cancellation_fingerprint
        ):
            await message.reply_text(
                f"O checkout de {project.alias} mudou desde a pergunta (branch ou arquivos). "
                "A tarefa não foi retomada para não sobrescrever essas alterações. "
                "Revise as alterações antes de continuar."
            )
            logger.warning("Workspace changed while task %s awaited input", task.task_id)
            return

        try:
            claimed = state.claim_answer(task.task_id, user_id, question_message_id, answer)
        except sqlite3.Error:
            await message.reply_text(
                "Não foi possível registrar a resposta. A pergunta continua pendente."
            )
            return
        if claimed is None:
            await message.reply_text(
                "Esta pergunta já foi respondida ou não está mais pendente."
            )
            return

        model_id = state.get_model(user_id)
        try:
            context.application.create_task(
                _run_copilot_task(context, message, claimed, project, model_id, project_lock),
                update=update,
            )
        except RuntimeError:
            try:
                state.set_task_status(task.task_id, "failed")
            except sqlite3.Error:
                logger.error("Could not mark task %s as failed", task.task_id)
            await message.reply_text("O bot não conseguiu retomar a tarefa do Copilot.")
            return
        lock_transferred = True
        await message.reply_text(
            f"Resposta registrada ({len(claimed.clarifications)}/{MAX_CLARIFICATION_ROUNDS}). "
            f"Retomando a tarefa {task.task_id} em {project.alias}."
        )
        logger.info("Resumed Copilot task %s after user input", task.task_id)
    finally:
        if not lock_transferred:
            project_lock.release()


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    project = catalog.get(state.get_active_alias(user.id, DEFAULT_PROJECT_ALIAS))
    if project is None:
        await message.reply_text("O projeto ativo não existe na configuração.")
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await message.reply_text(f"O projeto {project.alias} está ocupado. Tente novamente depois.")
        return

    try:
        repository_status = await asyncio.to_thread(git_service.status, project)
    except GitOperationError as exc:
        await message.reply_text(f"Não foi possível consultar o checkout: {exc}")
        return
    task = state.get_latest_branch_task(user.id, project.alias, repository_status.branch)
    if task is None or task.status not in CANCELLABLE_TASK_STATUSES:
        await message.reply_text(
            "Não há tarefa disponível para cancelamento nesta branch."
        )
        return
    if task.cancellation_fingerprint is None:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("Cancelar sem desfazer", callback_data=f"task:abandon:{task.task_id}"),
            InlineKeyboardButton("Manter tarefa", callback_data=f"task:keep:{task.task_id}"),
        ]])
        await message.reply_text(
            "Não há retrato seguro para desfazer esta tarefa. Você pode cancelá-la mantendo "
            "todas as alterações, ou manter a tarefa.",
            reply_markup=keyboard,
        )
        return

    changes = "\n".join(f"  {item}" for item in repository_status.changes[:15])
    if len(repository_status.changes) > 15:
        changes += f"\n  … e mais {len(repository_status.changes) - 15} arquivo(s)"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Descartar alterações",
                    callback_data=f"task:discard:{task.task_id}",
                ),
                InlineKeyboardButton(
                    "Cancelar sem desfazer",
                    callback_data=f"task:abandon:{task.task_id}",
                ),
                InlineKeyboardButton("Manter", callback_data=f"task:keep:{task.task_id}"),
            ]
        ]
    )
    text = (
        f"Cancelar a tarefa {task.task_id} ({task.status}) em {project.alias}?\n"
        f"As alterações da última tarefa serão desfeitas; as alterações anteriores serão "
        f"restauradas e a branch {task.branch_name} será mantida. A opção 'Cancelar sem "
        "desfazer' mantém todas as alterações.\n"
        f"Arquivos:\n{changes or '  nenhuma alteração local'}"
    )
    await message.reply_text(text[:MAX_TELEGRAM_MESSAGE_LENGTH], reply_markup=keyboard)


async def cancel_task_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None or not query.data:
        return

    match = re.fullmatch(r"task:(discard|abandon|keep):([a-f0-9]{8})", query.data)
    if match is None:
        await query.answer("Solicitação inválida.", show_alert=True)
        return
    action, task_id = match.groups()
    if action == "keep":
        await query.answer("Tarefa mantida.")
        await query.edit_message_text(f"Tarefa {task_id} mantida; nada foi descartado.")
        return

    catalog: ProjectCatalog = context.application.bot_data["projects"]
    state: ProjectState = context.application.bot_data["project_state"]
    git_service: GitService = context.application.bot_data["git_service"]
    project_locks: dict[str, asyncio.Lock] = context.application.bot_data["project_locks"]
    task = None
    for candidate in catalog.projects:
        task = state.get_task(task_id, user.id, candidate.alias)
        if task is not None:
            break
    project = catalog.get(task.project_alias) if task is not None else None
    if task is None or project is None:
        await query.answer("Tarefa não encontrada para este usuário.", show_alert=True)
        return

    project_lock = project_locks.setdefault(project.alias, asyncio.Lock())
    if project_lock.locked():
        await query.answer("O projeto está ocupado; tente novamente depois.", show_alert=True)
        return
    await project_lock.acquire()
    try:
        task = state.get_task(task_id, user.id, project.alias)
        latest = state.get_latest_branch_task(user.id, project.alias, task.branch_name) if task else None
        if (
            task is None or task.status not in CANCELLABLE_TASK_STATUSES
            or latest is None or latest.task_id != task_id
        ):
            await query.answer("Esta tarefa não pode mais ser cancelada.", show_alert=True)
            return
        if action == "abandon":
            state.set_task_status(task_id, "cancelled")
            await query.answer("Tarefa cancelada.")
            await query.edit_message_text("Tarefa cancelada; todas as alterações foram mantidas.")
            return
        if task.cancellation_fingerprint is None:
            await query.answer("Não há retrato seguro para desfazer esta tarefa.", show_alert=True)
            return
        await query.answer("Descartando alterações…")
        try:
            await asyncio.to_thread(
                git_service.restore_task_snapshot,
                project,
                task.task_id,
                task.branch_name,
                task.cancellation_fingerprint,
            )
        except GitOperationError as exc:
            await query.edit_message_text(f"Não foi possível cancelar a tarefa: {exc}")
            return
        try:
            state.set_task_status(task_id, "cancelled")
        except sqlite3.Error:
            logger.error("Task %s changes were discarded but status was not saved", task_id)
            await query.edit_message_text(
                "As alterações foram descartadas, mas o estado da tarefa não pôde ser salvo."
            )
            return
        await query.edit_message_text(
            f"Tarefa {task_id} cancelada. Alterações anteriores restauradas; "
            f"{project.alias} permanece na branch {task.branch_name}."
        )
        logger.info("Cancelled task %s in project %s", task_id, project.alias)
    finally:
        project_lock.release()


async def error_handler(
    update: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    error = context.error
    logger.error("Telegram update failed (%s)", type(error).__name__)
