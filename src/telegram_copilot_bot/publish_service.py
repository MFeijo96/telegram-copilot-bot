from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from telegram_copilot_bot.process_environment import subprocess_environment


class BotPublishError(RuntimeError):
    """Raised when a safe bot update cannot be prepared or started."""


class BotPublishService:
    def __init__(self, repository_root: Path) -> None:
        self.repository_root = repository_root.resolve()
        self.update_script = self.repository_root / "scripts" / "publish_bot.ps1"

    def prepare_update(self) -> str | None:
        root = self._git("rev-parse", "--show-toplevel")
        if Path(root).resolve() != self.repository_root:
            raise BotPublishError("O diretório de execução não é a raiz do repositório do bot.")

        if self._git("status", "--porcelain", "--untracked-files=normal"):
            raise BotPublishError(
                "Há alterações locais no repositório do bot. "
                "Integre ou descarte as alterações antes de publicar."
            )

        branch = self._git("branch", "--show-current")
        if not branch:
            raise BotPublishError("O bot precisa estar em uma branch, não em estado detached.")

        self._git("remote", "get-url", "origin")
        self._git("fetch", "origin")
        self._git("remote", "set-head", "origin", "--auto")
        default_ref = self._git(
            "symbolic-ref",
            "--quiet",
            "--short",
            "refs/remotes/origin/HEAD",
        )
        if not default_ref.startswith("origin/"):
            raise BotPublishError("Não foi possível identificar a branch padrão do GitHub.")
        default_branch = default_ref.removeprefix("origin/")
        if branch != default_branch:
            raise BotPublishError(
                f"Troque para a branch padrão '{default_branch}' antes de publicar o bot."
            )

        remote_ref = f"refs/remotes/origin/{default_branch}"
        local_commit = self._git("rev-parse", "HEAD")
        remote_commit = self._git("rev-parse", remote_ref)
        if local_commit == remote_commit:
            return None

        result = self._run_git("merge-base", "--is-ancestor", "HEAD", remote_ref)
        if result.returncode != 0:
            raise BotPublishError(
                "A branch local divergiu da versão integrada no GitHub; "
                "a publicação foi cancelada."
            )
        if not re.fullmatch(r"[a-f0-9]{40,64}", remote_commit):
            raise BotPublishError("O GitHub retornou uma referência de commit inválida.")
        return remote_commit

    def launch_update(self, target_commit: str, bot_process_id: int) -> None:
        if not re.fullmatch(r"[a-f0-9]{40,64}", target_commit):
            raise BotPublishError("A referência de commit para publicação é inválida.")
        if bot_process_id <= 0:
            raise BotPublishError("O processo do bot não pôde ser identificado.")
        if not self.update_script.is_file():
            raise BotPublishError("O script local de reinicialização não foi encontrado.")

        powershell = self._find_powershell()
        if powershell is None:
            raise BotPublishError("O PowerShell não está disponível nesta máquina.")

        arguments = [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(self.update_script),
            "-BotProcessId",
            str(bot_process_id),
            "-TargetCommit",
            target_commit,
            "-PythonExecutable",
            sys.executable,
        ]
        creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess,
            "CREATE_NEW_PROCESS_GROUP",
            0,
        )
        try:
            subprocess.Popen(
                arguments,
                cwd=self.repository_root,
                env=subprocess_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
        except OSError as exc:
            raise BotPublishError(
                "Não foi possível iniciar o processo de publicação no Windows."
            ) from exc

    @staticmethod
    def _find_powershell() -> str | None:
        found = (
            shutil.which("powershell.exe")
            or shutil.which("powershell")
            or shutil.which("pwsh.exe")
            or shutil.which("pwsh")
        )
        if found:
            return found
        system_root = os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"
        fallback = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        return str(fallback) if fallback.is_file() else None

    def _git(self, *arguments: str) -> str:
        result = self._run_git(*arguments)
        if result.returncode != 0:
            raise BotPublishError(
                "Não foi possível validar o repositório do bot ou consultar o GitHub."
            )
        return result.stdout.strip()

    def _run_git(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["git", *arguments],
                cwd=self.repository_root,
                env=subprocess_environment(),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        except FileNotFoundError as exc:
            raise BotPublishError("Git não está instalado ou não está no PATH.") from exc
        except subprocess.TimeoutExpired as exc:
            raise BotPublishError("A operação Git excedeu o tempo limite.") from exc
        except OSError as exc:
            raise BotPublishError("Não foi possível executar uma operação Git.") from exc
