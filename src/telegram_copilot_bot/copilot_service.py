from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import shutil


class CopilotExecutionError(RuntimeError):
    """Raised when the Copilot CLI cannot complete a coding task."""


@dataclass(frozen=True)
class CopilotResult:
    output: str
    truncated: bool


class CopilotService:
    MAX_CAPTURE_BYTES = 48_000

    def __init__(self, command: str = "copilot", timeout_seconds: int = 1200) -> None:
        self.command = command
        self.timeout_seconds = timeout_seconds

    async def run_task(
        self,
        workspace: Path,
        request_text: str,
        model_id: str,
    ) -> CopilotResult:
        if not workspace.is_dir():
            raise CopilotExecutionError("O checkout do projeto não está disponível.")

        executable = shutil.which(self.command)
        if executable is None:
            raise CopilotExecutionError(
                f"Copilot CLI não encontrado ({self.command}). Instale-o no usuário que executa o bot."
            )

        resolved_workspace = workspace.resolve()
        prompt = (
            "Implemente a solicitação abaixo neste repositório, seguindo as instruções e os padrões "
            "existentes no projeto.\n\n"
            "Limites desta execução:\n"
            "- Trabalhe somente nos arquivos do checkout atual.\n"
            "- Não leia nem altere arquivos .env, arquivos de credenciais ou a pasta .git.\n"
            "- Não execute comandos, Git, testes, Pull Requests ou operações externas.\n"
            "- Não faça commit nem push.\n"
            "- Ao terminar, informe resumidamente as alterações e qualquer limitação.\n\n"
            f"Solicitação:\n{request_text}"
        )
        arguments = [
            executable,
            "--prompt",
            prompt,
            "--model",
            model_id,
            "--allow-tool",
            f"read({resolved_workspace}/**)",
            "--allow-tool",
            f"write({resolved_workspace}/**)",
            "--deny-tool",
            "shell",
            "--deny-tool",
            f"read({resolved_workspace}/.git)",
            "--deny-tool",
            f"read({resolved_workspace}/.git/**)",
            "--deny-tool",
            f"write({resolved_workspace}/.git)",
            "--deny-tool",
            f"write({resolved_workspace}/.git/**)",
            "--deny-tool",
            f"read({resolved_workspace}/.env*)",
            "--deny-tool",
            f"read({resolved_workspace}/**/.env*)",
            "--deny-tool",
            f"write({resolved_workspace}/.env*)",
            "--deny-tool",
            f"write({resolved_workspace}/**/.env*)",
            "--secret-env-vars=GH_TOKEN,GITHUB_TOKEN,COPILOT_GITHUB_TOKEN",
        ]
        environment = os.environ.copy()
        for name in tuple(environment):
            if name.startswith(("TELEGRAM_", "BOT_")):
                environment.pop(name, None)
        environment["NO_COLOR"] = "1"

        try:
            process = await asyncio.create_subprocess_exec(
                *arguments,
                cwd=resolved_workspace,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as exc:
            raise CopilotExecutionError(
                f"Copilot CLI não encontrado ({self.command})."
            ) from exc
        except PermissionError as exc:
            raise CopilotExecutionError("Sem permissão para iniciar o Copilot CLI.") from exc
        except OSError as exc:
            raise CopilotExecutionError("Não foi possível iniciar o Copilot CLI.") from exc

        if process.stdout is None:
            self._kill_process(process)
            await process.wait()
            raise CopilotExecutionError("Não foi possível capturar a saída do Copilot CLI.")

        try:
            async with asyncio.timeout(self.timeout_seconds):
                output, truncated = await self._read_output(process.stdout)
                return_code = await process.wait()
        except TimeoutError as exc:
            self._kill_process(process)
            await process.wait()
            raise CopilotExecutionError(
                f"O Copilot CLI excedeu o limite de {self.timeout_seconds} segundos."
            ) from exc
        except asyncio.CancelledError:
            self._kill_process(process)
            await process.wait()
            raise

        if return_code != 0:
            raise CopilotExecutionError(
                f"O Copilot CLI terminou com erro (código {return_code}). "
                "Confira a autenticação (`copilot login`) e o ID do modelo selecionado."
            )

        return CopilotResult(
            output=output.decode("utf-8", errors="replace").strip(),
            truncated=truncated,
        )

    @staticmethod
    def _kill_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            process.kill()
        except ProcessLookupError:
            pass

    async def _read_output(self, stream: asyncio.StreamReader) -> tuple[bytes, bool]:
        output = bytearray()
        truncated = False
        while chunk := await stream.read(8192):
            remaining = self.MAX_CAPTURE_BYTES - len(output)
            if remaining > 0:
                output.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        return bytes(output), truncated
