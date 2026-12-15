from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv


class ConfigurationError(ValueError):
    """Raised when required bot or project configuration is invalid."""


@dataclass(frozen=True)
class Project:
    alias: str
    name: str
    repository: str | None
    base_branch: str = "main"


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_telegram_user_id: int
    projects_file: Path
    state_db: Path
    workspaces_root: Path
    copilot_cli_command: str


class ProjectCatalog:
    def __init__(self, projects: list[Project]) -> None:
        if not projects:
            raise ConfigurationError("A lista de projetos não pode ficar vazia.")

        aliases = [project.alias for project in projects]
        if len(aliases) != len(set(aliases)):
            raise ConfigurationError("Os aliases dos projetos devem ser únicos.")

        self._projects = tuple(projects)
        self._by_alias = {project.alias: project for project in projects}

    @classmethod
    def load(cls, path: Path) -> ProjectCatalog:
        try:
            with path.open(encoding="utf-8") as file:
                document: Any = json.load(file)
        except FileNotFoundError as exc:
            raise ConfigurationError(f"Arquivo de projetos não encontrado: {path}") from exc
        except json.JSONDecodeError as exc:
            raise ConfigurationError(f"JSON inválido no arquivo de projetos: {path}") from exc

        if not isinstance(document, dict) or not isinstance(document.get("projects"), list):
            raise ConfigurationError("O arquivo deve conter uma lista 'projects'.")

        projects = [cls._parse_project(item) for item in document["projects"]]
        return cls(projects)

    @staticmethod
    def _parse_project(item: Any) -> Project:
        if not isinstance(item, dict):
            raise ConfigurationError("Cada projeto deve ser um objeto JSON.")

        alias = item.get("alias")
        name = item.get("name")
        repository = item.get("repository")
        base_branch = item.get("base_branch", "main")
        if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", alias):
            raise ConfigurationError("Cada projeto precisa de um alias válido em letras minúsculas.")
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError(f"O projeto '{alias}' precisa de um nome.")
        if repository is not None and not _is_github_repository_url(repository):
            raise ConfigurationError(
                f"O repositório do projeto '{alias}' deve ser uma URL HTTPS do GitHub ou null."
            )
        if (
            not isinstance(base_branch, str)
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", base_branch)
            or base_branch.startswith(("-", "/"))
            or base_branch.endswith(("/", "."))
            or ".." in base_branch
            or "//" in base_branch
        ):
            raise ConfigurationError(f"A branch base do projeto '{alias}' é inválida.")

        return Project(
            alias=alias,
            name=name.strip(),
            repository=repository,
            base_branch=base_branch,
        )

    @property
    def projects(self) -> tuple[Project, ...]:
        return self._projects

    def get(self, alias: str) -> Project | None:
        return self._by_alias.get(alias)


def load_settings() -> Settings:
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ConfigurationError("Configure TELEGRAM_BOT_TOKEN antes de iniciar o bot.")

    raw_user_id = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    try:
        allowed_user_id = int(raw_user_id)
    except ValueError as exc:
        raise ConfigurationError(
            "TELEGRAM_ALLOWED_USER_ID deve conter o ID numérico autorizado do Telegram."
        ) from exc
    if allowed_user_id <= 0:
        raise ConfigurationError("TELEGRAM_ALLOWED_USER_ID deve ser um número positivo.")

    return Settings(
        telegram_bot_token=token,
        allowed_telegram_user_id=allowed_user_id,
        projects_file=Path(os.environ.get("BOT_PROJECTS_FILE", "projects.json")).expanduser(),
        state_db=Path(os.environ.get("BOT_STATE_DB", ".data/bot-state.sqlite3")).expanduser(),
        workspaces_root=Path(os.environ.get("BOT_WORKSPACES_DIR", "workspaces")).expanduser(),
        copilot_cli_command=os.environ.get("COPILOT_CLI_COMMAND", "copilot").strip() or "copilot",
    )


def _is_github_repository_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    path_parts = parsed.path.strip("/").split("/")
    return (
        parsed.scheme == "https"
        and parsed.hostname == "github.com"
        and port is None
        and parsed.username is None
        and parsed.password is None
        and not parsed.query
        and not parsed.fragment
        and len(path_parts) == 2
        and all(path_parts)
    )
