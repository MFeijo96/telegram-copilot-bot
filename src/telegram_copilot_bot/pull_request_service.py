from __future__ import annotations

import shutil
import subprocess

from telegram_copilot_bot.config import Project
from telegram_copilot_bot.git_service import GitService
from telegram_copilot_bot.process_environment import subprocess_environment


class PullRequestError(RuntimeError):
    """Raised when the GitHub CLI cannot create the requested pull request."""


class PullRequestService:
    def __init__(self, git_service: GitService, timeout_seconds: int = 120) -> None:
        self.git_service = git_service
        self.timeout_seconds = timeout_seconds

    def create(
        self,
        project: Project,
        branch_name: str,
        title: str,
        body: str,
    ) -> str:
        if shutil.which("gh") is None:
            raise PullRequestError(
                "GitHub CLI (gh) não está instalado ou não está disponível no PATH."
            )
        repository_path = self.git_service.workspace_path(project)
        arguments = [
            "gh",
            "pr",
            "create",
            "--base",
            project.base_branch,
            "--head",
            branch_name,
            "--title",
            title,
            "--body",
            body,
        ]
        environment = subprocess_environment(include_github_auth=True)
        try:
            result = subprocess.run(
                arguments,
                cwd=repository_path,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        except FileNotFoundError as exc:
            raise PullRequestError(
                "GitHub CLI (gh) deixou de estar disponível no PATH."
            ) from exc
        except PermissionError as exc:
            raise PullRequestError("Sem permissão para executar GitHub CLI.") from exc
        except subprocess.TimeoutExpired as exc:
            raise PullRequestError(
                f"A criação do Pull Request excedeu {self.timeout_seconds} segundos."
            ) from exc

        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip()
            if len(detail) > 400:
                detail = detail[:400] + "…"
            raise PullRequestError(
                "gh pr create falhou: " + (detail or "erro desconhecido.")
            )
        url = next(
            (line.strip() for line in result.stdout.splitlines() if line.strip()),
            "",
        )
        if not url.startswith("https://github.com/") or "/pull/" not in url:
            raise PullRequestError(
                "O GitHub CLI informou sucesso, mas não retornou uma URL de Pull Request."
            )
        return url
