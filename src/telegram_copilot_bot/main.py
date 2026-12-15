import logging

from telegram_copilot_bot.bot import build_application
from telegram_copilot_bot.config import ProjectCatalog, load_settings
from telegram_copilot_bot.copilot_service import CopilotService
from telegram_copilot_bot.git_service import GitService
from telegram_copilot_bot.state import ProjectState


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    projects = ProjectCatalog.load(settings.projects_file)
    if projects.get("backend") is None:
        raise ValueError("O arquivo de projetos precisa configurar o alias 'backend'.")

    state = ProjectState(settings.state_db)
    interrupted_count = state.recover_interrupted_tasks()
    if interrupted_count:
        logging.warning(
            "Marked %s interrupted task(s) as stopped; no Copilot work was resumed",
            interrupted_count,
        )
    git_service = GitService(settings.workspaces_root)
    copilot_service = CopilotService(settings.copilot_cli_command)
    application = build_application(settings, projects, state, git_service, copilot_service)
    application.run_polling()


if __name__ == "__main__":
    main()
