from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
import stat
import subprocess
import threading
import unicodedata
import zipfile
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

    def task_fingerprint(self, project: Project) -> str:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            return self._task_fingerprint(project, repository_path)

    def _task_fingerprint(self, project: Project, repository_path: Path) -> str:
        digest = hashlib.sha256()
        digest.update(self._workspace_fingerprint(project, repository_path).encode())
        digest.update(self._run(["rev-parse", "HEAD"], repository_path).encode())
        index = self._git_index_path(repository_path)
        try:
            if index.exists():
                digest.update(index.read_bytes())
        except OSError as exc:
            raise GitOperationError("Não foi possível verificar a área de staging.") from exc
        return digest.hexdigest()

    def save_task_snapshot(self, project: Project, task_id: str, expected_branch: str) -> str:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            status = self._status(project)
            if status.branch != expected_branch or status.branch == project.base_branch:
                raise GitOperationError("A tarefa precisa começar em uma branch de trabalho ativa.")
            if not re.fullmatch(r"[a-f0-9]{8}", task_id):
                raise GitOperationError("Identificador de tarefa inválido.")
            paths = self._changed_paths(repository_path)
            if any(_is_sensitive_path(name) for name in paths):
                raise GitOperationError(
                    "Há arquivos de credenciais entre as alterações locais. "
                    "Remova-os do workspace antes de iniciar uma tarefa."
                )
            initial_fingerprint = self._task_fingerprint(project, repository_path)
            snapshot = self._snapshot_path(repository_path, task_id)
            try:
                snapshot.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise GitOperationError("Não foi possível criar o diretório de retratos.") from exc
            metadata = {
                "branch": expected_branch,
                "head": self._run(["rev-parse", "HEAD"], repository_path).strip(),
                "index": self._index_fingerprint(repository_path),
                "paths": {},
            }
            created = False
            try:
                with zipfile.ZipFile(snapshot, "x", compression=zipfile.ZIP_DEFLATED) as archive:
                    created = True
                    for index, name in enumerate(sorted(paths)):
                        path = self._safe_task_path(repository_path, name)
                        if path.exists():
                            if not path.is_file() or path.is_symlink():
                                raise GitOperationError("Não é possível preservar links ou diretórios modificados.")
                            entry = str(index)
                            archive.write(path, entry)
                            metadata["paths"][name] = entry
                        else:
                            metadata["paths"][name] = None
                    archive.writestr("metadata.json", json.dumps(metadata))
                final_fingerprint = self._task_fingerprint(project, repository_path)
                if initial_fingerprint != final_fingerprint:
                    raise GitOperationError("O workspace mudou enquanto o retrato era criado.")
                return final_fingerprint
            except (OSError, zipfile.BadZipFile, GitOperationError) as exc:
                if created:
                    snapshot.unlink(missing_ok=True)
                if isinstance(exc, GitOperationError):
                    raise
                raise GitOperationError("Não foi possível preservar as alterações existentes.") from exc

    def restore_task_snapshot(
        self, project: Project, task_id: str, expected_branch: str, expected_fingerprint: str
    ) -> None:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            if self._status(project).branch != expected_branch or expected_branch == project.base_branch:
                raise GitOperationError("A branch ativa não corresponde à tarefa.")
            if self._task_fingerprint(project, repository_path) != expected_fingerprint:
                raise GitOperationError("Os arquivos mudaram após a tarefa; nada foi descartado.")
            snapshot = self._snapshot_path(repository_path, task_id)
            try:
                with zipfile.ZipFile(snapshot) as archive:
                    metadata = json.loads(archive.read("metadata.json"))
                    if (
                        metadata["branch"] != expected_branch
                        or metadata["head"] != self._run(["rev-parse", "HEAD"], repository_path).strip()
                        or metadata["index"] != self._index_fingerprint(repository_path)
                    ):
                        raise GitOperationError("O commit ou a área de staging mudou; nada foi descartado.")
                    initial = metadata["paths"]
                    current = self._changed_paths(repository_path)
                    if any(_is_sensitive_path(name) for name in current):
                        raise GitOperationError("Há arquivos sensíveis no workspace; nada foi descartado.")
                    if archive.testzip() is not None:
                        raise GitOperationError("O retrato da tarefa está corrompido; nada foi descartado.")
                    head_paths = set(self._run(
                        ["ls-tree", "-r", "--name-only", "-z", "HEAD"], repository_path
                    ).split("\0"))
                    all_paths = current | set(initial)
                    resolved = {name: self._safe_task_path(repository_path, name) for name in all_paths}
                    for path in resolved.values():
                        if path.is_symlink() or (path.exists() and not path.is_file()):
                            raise GitOperationError("Um arquivo foi substituído por link ou diretório; nada foi descartado.")
                    rollback = snapshot.with_suffix(".rollback.zip")
                    previous = {}
                    created = False
                    try:
                        with zipfile.ZipFile(rollback, "x", compression=zipfile.ZIP_DEFLATED) as backup:
                            created = True
                            for index, name in enumerate(sorted(all_paths)):
                                path = resolved[name]
                                if path.exists():
                                    entry = str(index)
                                    backup.write(path, entry)
                                    previous[name] = entry
                                else:
                                    previous[name] = None
                            backup.writestr("metadata.json", json.dumps({"paths": previous}))
                        if self._task_fingerprint(project, repository_path) != expected_fingerprint:
                            raise GitOperationError("Os arquivos mudaram durante o cancelamento; nada foi descartado.")
                    except (OSError, GitOperationError):
                        if created:
                            rollback.unlink(missing_ok=True)
                        raise
                    try:
                        for name in sorted(current - set(initial)):
                            path = resolved[name]
                            if name in head_paths:
                                self._run(["restore", "--source=HEAD", "--worktree", "--", name], repository_path)
                            elif path.exists():
                                path.unlink()
                        self._restore_snapshot_files(archive, initial, resolved)
                    except (OSError, KeyError, ValueError, zipfile.BadZipFile, GitOperationError) as exc:
                        try:
                            with zipfile.ZipFile(rollback) as backup:
                                self._restore_snapshot_files(backup, previous, resolved)
                        except (OSError, KeyError, ValueError, zipfile.BadZipFile) as rollback_exc:
                            raise GitOperationError(
                                f"A restauração falhou parcialmente; cópia de recuperação em {rollback}."
                            ) from rollback_exc
                        rollback.unlink(missing_ok=True)
                        raise GitOperationError("Não foi possível cancelar; os arquivos anteriores foram mantidos.") from exc
                    rollback.unlink(missing_ok=True)
            except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
                raise GitOperationError("Não foi possível restaurar o retrato da tarefa; revise o workspace.") from exc

    @staticmethod
    def _restore_snapshot_files(archive: zipfile.ZipFile, entries: dict, resolved: dict[str, Path]) -> None:
        for name, entry in entries.items():
            path = resolved[name]
            if entry is None:
                if path.exists():
                    path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(archive.read(entry))
                os.chmod(path, stat.S_IMODE(archive.getinfo(entry).external_attr >> 16))

    def _changed_paths(self, repository_path: Path) -> set[str]:
        paths = set()
        for args in (
            ["diff", "--no-renames", "--name-only", "-z"],
            ["diff", "--cached", "--no-renames", "--name-only", "-z"],
            ["ls-files", "--others", "--exclude-standard", "-z"],
        ):
            paths.update(name for name in self._run(args, repository_path).split("\0") if name)
        return paths

    def _git_index_path(self, repository_path: Path) -> Path:
        path = Path(self._run(["rev-parse", "--git-path", "index"], repository_path).strip())
        return path if path.is_absolute() else repository_path / path

    def _index_fingerprint(self, repository_path: Path) -> str:
        index = self._git_index_path(repository_path)
        try:
            return hashlib.sha256(index.read_bytes() if index.exists() else b"").hexdigest()
        except OSError as exc:
            raise GitOperationError("Não foi possível verificar a área de staging.") from exc

    def _snapshot_path(self, repository_path: Path, task_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{8}", task_id):
            raise GitOperationError("Identificador de tarefa inválido.")
        directory = Path(self._run(["rev-parse", "--git-dir"], repository_path).strip())
        if not directory.is_absolute():
            directory = repository_path / directory
        return directory / "telegram-copilot-snapshots" / f"{task_id}.zip"

    @staticmethod
    def _safe_task_path(repository_path: Path, name: str) -> Path:
        path = repository_path / name
        if not path.resolve().is_relative_to(repository_path) or path == repository_path:
            raise GitOperationError("Um arquivo da tarefa está fora do workspace.")
        if any(parent.is_symlink() for parent in path.parents if parent != repository_path):
            raise GitOperationError("Não é possível restaurar arquivos em links simbólicos.")
        return path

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
            if branch == project.base_branch:
                raise GitOperationError("Não é permitido publicar diretamente na branch base.")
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

    def commit_local(
        self, project: Project, expected_branch: str, message: str, expected_fingerprint: str
    ) -> str:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            branch = self._status(project).branch
            if branch != expected_branch or branch == project.base_branch:
                raise GitOperationError("Não é permitido fazer commit na branch base ou em outra branch.")
            if self._task_fingerprint(project, repository_path) != expected_fingerprint:
                raise GitOperationError("Os arquivos mudaram durante a preparação do commit.")
            if self._run(["diff", "--cached", "--name-only", "-z"], repository_path):
                raise GitOperationError("Há arquivos preparados manualmente no Git. Revise-os antes de continuar.")
            if not self._status(project).changes:
                raise GitOperationError("Não há alterações para incluir no commit.")
            paths = self._changed_paths(repository_path)
            sensitive = [name for name in paths if _is_sensitive_path(name)]
            if sensitive:
                raise GitOperationError("O commit foi bloqueado por possível segredo: " + ", ".join(sorted(sensitive)[:5]))
            title = " ".join(message.split())[:72]
            if not title:
                raise GitOperationError("Não foi possível gerar uma mensagem para o commit.")
            before_staging = self._workspace_fingerprint(project, repository_path)
            head = self._run(["rev-parse", "HEAD"], repository_path).strip()
            try:
                self._run(["add", "-A"], repository_path)
                staged = self._run(
                    ["diff", "--cached", "--name-only", "-z"], repository_path
                ).split("\0")
                if any(_is_sensitive_path(name) for name in staged if name):
                    raise GitOperationError("O commit foi bloqueado por conter arquivo com possível segredo.")
                if (
                    self._status(project).branch != expected_branch
                    or self._run(["rev-parse", "HEAD"], repository_path).strip() != head
                    or self._workspace_fingerprint(project, repository_path) != before_staging
                ):
                    raise GitOperationError("Os arquivos ou a branch mudaram durante o commit.")
                self._run(["commit", "-m", title], repository_path)
            except GitOperationError:
                self._run(["reset", "--mixed", "HEAD"], repository_path)
                raise
            return self._run(["rev-parse", "--short", "HEAD"], repository_path).strip()

    def commit_candidates(self, project: Project) -> tuple[str, ...]:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            status = self._status(project)
            if status.branch == project.base_branch:
                raise GitOperationError("Não é permitido fazer commit diretamente na branch base.")
            if self._run(["diff", "--cached", "--name-only", "-z"], repository_path):
                raise GitOperationError("Há arquivos preparados manualmente no Git. Revise-os antes de continuar.")
            paths = self._changed_paths(repository_path)
            if any(_is_sensitive_path(name) for name in paths):
                raise GitOperationError("O commit foi bloqueado por conter arquivo com possível segredo.")
            if not paths:
                raise GitOperationError("Não há alterações para incluir no commit.")
            return tuple(sorted(paths))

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
                digest.update(resolved.stat().st_mode.to_bytes(8, "big"))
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

    def create_branch(self, project: Project, branch_name: str) -> str:
        with self._project_lock(project.alias):
            repository_path = self._ensure_repository(project)
            self._validate_branch_name(repository_path, branch_name)
            if branch_name == project.base_branch:
                raise GitOperationError("A branch base não pode ser criada como branch de trabalho.")
            if self._run(
                ["for-each-ref", "--format=%(refname)", f"refs/heads/{branch_name}"],
                repository_path,
            ).strip():
                raise GitOperationError("Já existe uma branch local com esse nome.")
            if self._run(["status", "--porcelain=v1", "--untracked-files=normal"], repository_path).strip():
                raise GitOperationError("O repositório tem alterações locais. Faça commit antes de trocar de branch.")
            self._run(["fetch", "--prune", "origin"], repository_path)
            self._switch_to_base_branch(project, repository_path)
            self._run(["pull", "--ff-only", "origin", project.base_branch], repository_path)
            divergence = self._run(
                ["rev-list", "--left-right", "--count", f"origin/{project.base_branch}...HEAD"],
                repository_path,
            ).split()
            if divergence != ["0", "0"]:
                raise GitOperationError("A branch base não está sincronizada com o GitHub.")
            self._run(["switch", "-c", branch_name], repository_path)
            return branch_name

    def switch_branch(self, project: Project, branch_name: str) -> str:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            self._validate_branch_name(repository_path, branch_name)
            if self._run(["status", "--porcelain=v1", "--untracked-files=normal"], repository_path).strip():
                raise GitOperationError("O repositório tem alterações locais. Faça commit antes de trocar de branch.")
            branches = self._run(["for-each-ref", "--format=%(refname:strip=2)", "refs/heads/"], repository_path).splitlines()
            if branch_name not in branches:
                raise GitOperationError("A branch local informada não existe.")
            self._run(["switch", branch_name], repository_path)
            return branch_name

    def branch_inventory(self, project: Project) -> tuple[str, ...]:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            return self._branch_inventory(repository_path)

    def _branch_inventory(self, repository_path: Path) -> tuple[str, ...]:
        return tuple(self._run(
            ["for-each-ref", "--format=%(refname:strip=2) %(objectname)", "refs/heads/"],
            repository_path,
        ).splitlines())

    def delete_merged_branches(
        self, project: Project, expected_inventory: tuple[str, ...] | None = None
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        with self._project_lock(project.alias):
            repository_path = self._require_repository(project)
            if expected_inventory is not None and self._branch_inventory(repository_path) != expected_inventory:
                raise GitOperationError("As branches mudaram após a confirmação. Solicite novamente.")
            if self._run(["status", "--porcelain=v1", "--untracked-files=normal"], repository_path).strip():
                raise GitOperationError("O repositório tem alterações locais. Faça commit antes de excluir branches.")
            self._run(["fetch", "--prune", "origin"], repository_path)
            self._switch_to_base_branch(project, repository_path)
            branches = self._run(["for-each-ref", "--format=%(refname:strip=2)", "refs/heads/"], repository_path).splitlines()
            merged = set(self._run(
                ["for-each-ref", "--merged", project.base_branch, "--format=%(refname:strip=2)", "refs/heads/"],
                repository_path,
            ).splitlines())
            remote_merged = set(self._run(
                ["for-each-ref", "--merged", f"origin/{project.base_branch}", "--format=%(refname:strip=2)", "refs/heads/"],
                repository_path,
            ).splitlines())
            merged &= remote_merged
            deleted, kept = [], []
            for branch in branches:
                if branch == project.base_branch:
                    continue
                if branch not in merged:
                    kept.append(branch)
                    continue
                try:
                    self._run(["branch", "-d", "--", branch], repository_path)
                except GitOperationError:
                    kept.append(branch)
                else:
                    deleted.append(branch)
            return tuple(deleted), tuple(kept)

    @staticmethod
    def _validate_branch_name(repository_path: Path, branch_name: str) -> None:
        if not branch_name or branch_name.startswith("-") or any(c.isspace() for c in branch_name):
            raise GitOperationError("Informe um nome de branch válido, sem espaços.")
        GitService._run(["check-ref-format", "--branch", branch_name], repository_path)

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
                f"O checkout de '{project.alias}' ainda não foi criado. Use /branch_create <nome> para inicializá-lo."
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
