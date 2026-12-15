from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import subprocess
import threading
import unicodedata
from urllib.parse import urlsplit
from uuid import uuid4

from telegram_copilot_bot.config import Project


class GitOperationError(RuntimeError):
    """Raised when a Git operation cannot safely be completed."""


@dataclass(frozen=True)
class RepositoryStatus:
    branch: str
    changes: tuple[str, ...]


class GitService:
    def __init__(self, workspaces_root: Path) -> None:
        self.workspaces_root = workspaces_root
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def workspace_path(self, project: Project) -> Path:
        return self._repository_path(project)

    def status(self, project: Project) -> RepositoryStatus:
        with self._project_lock(project.alias):
            return self._status(project)

    def _status(self, project: Project) -> RepositoryStatus:
        repository_path = self._require_repository(project)
        branch = self._run(["branch", "--show-current"], repository_path).strip()
        if not branch:
            raise GitOperationError("O checkout está em detached HEAD; selecione uma branch.")
        raw_status = self._run(
            ["status", "--porcelain=v1", "--untracked-files=normal"],
            repository_path,
        )
        changes = tuple(line[3:] for line in raw_status.splitlines() if line)
        return RepositoryStatus(branch=branch, changes=changes)

    def diff(self, project: Project) -> str:
        with self._project_lock(project.alias):
            return self._diff(project)

    def workspace_fingerprint(self, project: Project) -> str:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            return self._workspace_fingerprint(project, repository_path)

    def _diff(self, project: Project) -> str:
        repository_path = self._require_repository(project)
        return self._run(
            [
                "diff",
                "--no-ext-diff",
                "--no-color",
                "--no-renames",
                project.base_branch,
            ],
            repository_path,
        )

    def commit_and_push(
        self,
        project: Project,
        expected_branch: str,
        commit_message: str,
        expected_fingerprint: str | None = None,
    ) -> None:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            branch = self._run(["branch", "--show-current"], repository_path).strip()
            if branch != expected_branch:
                raise GitOperationError(
                    "A branch ativa mudou após a aprovação. Nenhum commit foi publicado."
                )
            if (
                expected_fingerprint is not None
                and self._workspace_fingerprint(project, repository_path)
                != expected_fingerprint
            ):
                raise GitOperationError(
                    "Os arquivos mudaram após a aprovação. Execute os testes e solicite "
                    "uma nova aprovação."
                )

            already_staged = self._run(
                ["diff", "--cached", "--name-only", "-z"],
                repository_path,
            )
            if already_staged:
                raise GitOperationError(
                    "Há arquivos preparados manualmente no Git. Revise-os e tente novamente."
                )

            changes = self._run(
                ["status", "--porcelain=v1", "--untracked-files=all"],
                repository_path,
            )
            if changes.strip():
                try:
                    self._run(["add", "-A"], repository_path)
                except GitOperationError:
                    self._run(["reset", "--mixed", "HEAD"], repository_path)
                    raise
                staged_paths = self._run(
                    ["diff", "--cached", "--name-only", "-z"],
                    repository_path,
                )
                names = [name for name in staged_paths.split("\0") if name]
                if not names:
                    raise GitOperationError("Não há alterações para incluir no commit.")
                sensitive_names = [
                    name for name in names if _is_sensitive_path(name)
                ]
                if sensitive_names:
                    self._run(["reset", "--mixed", "HEAD"], repository_path)
                    raise GitOperationError(
                        "O commit foi bloqueado porque inclui arquivo com possível segredo: "
                        + ", ".join(sensitive_names[:5])
                    )
                if (
                    expected_fingerprint is not None
                    and self._workspace_fingerprint(project, repository_path)
                    != expected_fingerprint
                ):
                    self._run(["reset", "--mixed", "HEAD"], repository_path)
                    raise GitOperationError(
                        "Os arquivos mudaram durante a preparação do commit. "
                        "Execute os testes novamente."
                    )

                message = " ".join(commit_message.split())[:72]
                if not message:
                    message = "Apply requested project changes"
                try:
                    self._run(["commit", "-m", message], repository_path)
                except GitOperationError:
                    self._run(["reset", "--mixed", "HEAD"], repository_path)
                    raise
            else:
                ahead = self._run(
                    ["rev-list", "--count", f"{project.base_branch}..HEAD"],
                    repository_path,
                ).strip()
                if not ahead.isdigit() or int(ahead) == 0:
                    raise GitOperationError("Não há alterações para publicar.")

            self._run(
                ["push", "--set-upstream", "origin", expected_branch],
                repository_path,
            )

    def _workspace_fingerprint(
        self,
        project: Project,
        repository_path: Path,
    ) -> str:
        digest = hashlib.sha256()
        tracked_paths = self._run(
            [
                "diff",
                "--no-ext-diff",
                "--name-only",
                "--no-renames",
                "-z",
                project.base_branch,
            ],
            repository_path,
        )
        untracked_paths = self._run(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            repository_path,
        )
        names = {
            path
            for path in (*tracked_paths.split("\0"), *untracked_paths.split("\0"))
            if path
        }
        for name in sorted(names):
            candidate = repository_path / Path(name)
            try:
                if candidate.is_symlink():
                    digest.update(name.encode("utf-8", errors="replace"))
                    digest.update(b"\0symlink\0")
                    digest.update(os.readlink(candidate).encode("utf-8", errors="replace"))
                    continue
                if not candidate.exists():
                    digest.update(name.encode("utf-8", errors="replace"))
                    digest.update(b"\0deleted\0")
                    continue
                resolved = candidate.resolve(strict=True)
                if not resolved.is_relative_to(repository_path) or not resolved.is_file():
                    raise GitOperationError(
                        "O workspace contém um arquivo modificado fora do diretório permitido."
                    )
                digest.update(name.encode("utf-8", errors="replace"))
                digest.update(b"\0")
                digest.update(resolved.stat().st_size.to_bytes(8, "big"))
                with resolved.open("rb") as file:
                    while chunk := file.read(1024 * 1024):
                        digest.update(chunk)
            except OSError as exc:
                raise GitOperationError(
                    "Não foi possível verificar os arquivos modificados."
                ) from exc
        return digest.hexdigest()

    def prepare_task_branch(self, project: Project, request_text: str) -> tuple[str, str]:
        with self._project_lock(project.alias):
            return self._prepare_task_branch(project, request_text)

    def discard_task_changes(self, project: Project, expected_branch: str) -> None:
        """Discards uncommitted task changes and returns to the base branch.

        Ignored files (dependencies, build outputs) are kept; the task branch is not deleted.
        """
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            branch = self._run(["branch", "--show-current"], repository_path).strip()
            if branch != expected_branch:
                raise GitOperationError(
                    "A branch ativa não corresponde à tarefa. Nenhuma alteração foi descartada."
                )
            self._run(["reset", "--hard", "HEAD"], repository_path)
            self._run(["clean", "-fd"], repository_path)
            self._switch_to_base_branch(project, repository_path)

    def _prepare_task_branch(self, project: Project, request_text: str) -> tuple[str, str]:
        repository_path = self._ensure_repository(project)
        if self._run(
            ["status", "--porcelain=v1", "--untracked-files=normal"],
            repository_path,
        ).strip():
            raise GitOperationError(
                "O repositório tem alterações locais. Revise ou salve-as antes de iniciar uma tarefa."
            )

        self._run(["fetch", "--prune", "origin"], repository_path)
        self._switch_to_base_branch(project, repository_path)
        self._run(["pull", "--ff-only", "origin", project.base_branch], repository_path)
        divergence = self._run(
            [
                "rev-list",
                "--left-right",
                "--count",
                f"origin/{project.base_branch}...HEAD",
            ],
            repository_path,
        ).split()
        if len(divergence) != 2 or int(divergence[1]) > 0:
            raise GitOperationError(
                "A branch base contém commits locais ainda não enviados ao GitHub; "
                "sincronize-a antes de iniciar uma tarefa."
            )
        if int(divergence[0]) > 0:
            raise GitOperationError(
                "A branch base não está sincronizada com o GitHub. Tente novamente."
            )

        task_id = uuid4().hex[:8]
        branch_name = self._make_branch_name(request_text, task_id)
        self._run(["switch", "-c", branch_name], repository_path)
        return task_id, branch_name

    def _project_lock(self, alias: str) -> threading.Lock:
        with self._locks_guard:
            if alias not in self._locks:
                self._locks[alias] = threading.Lock()
            return self._locks[alias]

    def _ensure_repository(self, project: Project) -> Path:
        if project.repository is None:
            raise GitOperationError(
                f"O projeto '{project.alias}' ainda não tem um repositório GitHub configurado."
            )

        repository_path = self._repository_path(project)
        try:
            repository_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GitOperationError("Não foi possível criar o diretório de workspace.") from exc

        try:
            if not repository_path.exists():
                self._run(
                    ["clone", "--", project.repository, str(repository_path)],
                    repository_path.parent,
                )
            elif not repository_path.is_dir():
                raise GitOperationError(
                    f"O caminho de workspace do projeto '{project.alias}' não é um diretório."
                )
            elif not (repository_path / ".git").exists():
                if any(repository_path.iterdir()):
                    raise GitOperationError(
                        f"O workspace de '{project.alias}' contém arquivos e não é um checkout Git."
                    )
                self._run(
                    ["clone", "--", project.repository, str(repository_path)],
                    repository_path.parent,
                )
        except OSError as exc:
            raise GitOperationError("Não foi possível acessar o diretório de workspace.") from exc

        self._verify_origin(project, repository_path)
        return repository_path

    def _require_repository(self, project: Project) -> Path:
        if project.repository is None:
            raise GitOperationError(
                f"O projeto '{project.alias}' ainda não tem um repositório GitHub configurado."
            )
        repository_path = self._repository_path(project)
        if not repository_path.is_dir() or not (repository_path / ".git").exists():
            raise GitOperationError(
                f"O checkout de '{project.alias}' ainda não foi criado. Envie /alterar <tarefa> para inicializá-lo."
            )
        self._verify_origin(project, repository_path)
        return repository_path

    def _repository_path(self, project: Project) -> Path:
        try:
            root = self.workspaces_root.resolve()
            candidate = root / project.alias
            if candidate.is_symlink():
                raise GitOperationError("O workspace do projeto não pode ser um link simbólico.")
            repository_path = candidate.resolve()
        except OSError as exc:
            raise GitOperationError("Não foi possível resolver o caminho de workspace.") from exc
        if not repository_path.is_relative_to(root) or repository_path == root:
            raise GitOperationError("O caminho do workspace está fora do diretório permitido.")
        return repository_path

    def _verify_origin(self, project: Project, repository_path: Path) -> None:
        actual_origin = self._run(["remote", "get-url", "origin"], repository_path).strip()
        if _normalize_repository_url(actual_origin) != _normalize_repository_url(
            project.repository or ""
        ):
            raise GitOperationError(
                f"O 'origin' do workspace de '{project.alias}' não corresponde ao repositório configurado."
            )

    def _switch_to_base_branch(self, project: Project, repository_path: Path) -> None:
        local_branches = self._run(["branch", "--list", project.base_branch], repository_path)
        if local_branches.strip():
            self._run(["switch", project.base_branch], repository_path)
        else:
            self._run(
                [
                    "switch",
                    "--track",
                    "-c",
                    project.base_branch,
                    f"origin/{project.base_branch}",
                ],
                repository_path,
            )

    @staticmethod
    def _make_branch_name(request_text: str, task_id: str) -> str:
        normalized = unicodedata.normalize("NFKD", request_text)
        ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
        slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:36].strip("-")
        return f"copilot/{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{slug or 'tarefa'}-{task_id}"

    @staticmethod
    def _run(arguments: list[str], cwd: Path) -> str:
        environment = os.environ.copy()
        environment["GIT_TERMINAL_PROMPT"] = "0"
        environment["GCM_INTERACTIVE"] = "never"
        try:
            result = subprocess.run(
                ["git", *arguments],
                cwd=cwd,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                check=False,
            )
        except FileNotFoundError as exc:
            raise GitOperationError("Git não está instalado ou não está disponível no PATH.") from exc
        except PermissionError as exc:
            raise GitOperationError("Sem permissão para executar Git neste workspace.") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitOperationError("A operação Git excedeu o tempo limite de 90 segundos.") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            if len(detail) > 500:
                detail = detail[:500] + "…"
            action = " ".join(arguments[:2])
            raise GitOperationError(f"Falha em `git {action}`: {detail or 'erro desconhecido'}.")
        return result.stdout


def _normalize_repository_url(value: str) -> str:
    if value.startswith("git@github.com:"):
        path = value.removeprefix("git@github.com:")
    else:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError:
            return value.rstrip("/").removesuffix(".git").casefold()
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.username is not None
            or parsed.password is not None
            or port is not None
            or parsed.query
            or parsed.fragment
        ):
            return value.rstrip("/").removesuffix(".git").casefold()
        path = parsed.path.strip("/")
    return path.removesuffix(".git").rstrip("/").casefold()


def _is_sensitive_path(value: str) -> bool:
    filename = PurePosixPath(value.replace("\\", "/")).name.casefold()
    return (
        filename.startswith(".env")
        or filename.endswith((".pem", ".key", ".p12", ".pfx", ".p7b", ".p7c"))
        or filename in {
            "credentials.json",
            "secrets.json",
            "id_rsa",
            "id_ed25519",
        }
    )
