from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from telegram_copilot_bot.state import Clarification


class CopilotExecutionError(RuntimeError):
    """Raised when the Copilot CLI cannot complete a coding task."""


QUESTION_START = "[[PERGUNTA_AO_USUARIO]]"
QUESTION_END = "[[/PERGUNTA_AO_USUARIO]]"
MAX_QUESTION_LENGTH = 3000
_HISTORY_ITEM_LIMIT = 600


@dataclass(frozen=True)
class CopilotResult:
    output: str
    truncated: bool
    question: str | None = None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def parse_question(output: str) -> tuple[str, str | None]:
    """Splits the agent output into (summary, question).

    A question is only recognized when the output ends with a complete marker block.
    """
    lines = output.rstrip().splitlines()
    stripped = [line.strip() for line in lines]
    if stripped and stripped[-1] == QUESTION_END:
        body = stripped[:-1]
        if QUESTION_START not in body:
            raise CopilotExecutionError("O Copilot retornou uma pergunta em formato inválido.")
        start = len(body) - 1 - body[::-1].index(QUESTION_START)
        question = "\n".join(lines[start + 1 : -1]).strip()
        if not question:
            raise CopilotExecutionError("O Copilot sinalizou uma pergunta, mas ela veio vazia.")
        if len(question) > MAX_QUESTION_LENGTH:
            question = question[:MAX_QUESTION_LENGTH] + "…"
        return "\n".join(lines[:start]).strip(), question
    last_start = max((i for i, line in enumerate(stripped) if line == QUESTION_START), default=-1)
    last_end = max((i for i, line in enumerate(stripped) if line == QUESTION_END), default=-1)
    if last_start > last_end:
        raise CopilotExecutionError(
            "O Copilot iniciou uma pergunta, mas a resposta ficou incompleta."
        )
    return output, None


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
        *,
        session_id: str | None = None,
        clarifications: Sequence[Clarification] = (),
        remaining_questions: int = 0,
        agent: str | None = None,
    ) -> CopilotResult:
        limits = (
            "Limites desta execução:\n"
            "- Trabalhe somente nos arquivos do checkout atual.\n"
            "- Não leia nem altere arquivos .env, arquivos de credenciais ou a pasta .git.\n"
            "- Não execute comandos, Git, testes, Pull Requests ou operações externas.\n"
            "- Não faça commit nem push.\n\n"
        )
        if remaining_questions > 0:
            budget = f"- Você ainda pode fazer no máximo {remaining_questions} pergunta(s).\n"
        else:
            budget = (
                "- O limite de perguntas foi atingido. Se ainda restar dúvida material, "
                "descreva-a no bloco de pergunta: a tarefa será encerrada para que o usuário "
                "a refaça com mais detalhes.\n"
            )
        questions = (
            "Dúvidas de implementação:\n"
            "- Se surgir ambiguidade ou decisão material (comportamento esperado, design, "
            "escopo, compatibilidade ou risco) que o código e as instruções do projeto não "
            "resolvam com segurança, não presuma: pare e pergunte ao usuário.\n"
            "- Não pergunte sobre detalhes triviais nem peça confirmação do que já está claro.\n"
            "- Para perguntar, termine a resposta exatamente com as linhas:\n"
            f"{QUESTION_START}\n"
            "<pergunta clara e autossuficiente, com as opções e sua recomendação>\n"
            f"{QUESTION_END}\n"
            "- Faça uma pergunta por vez (itens relacionados podem ser agrupados). As "
            "alterações já feitas permanecem no checkout e a tarefa continua após a resposta.\n"
            f"{budget}"
            "- Se não houver dúvidas, conclua a tarefa sem usar esses marcadores.\n\n"
        )
        closing = "Ao terminar, informe resumidamente as alterações e qualquer limitação.\n\n"
        if not clarifications:
            prompt = (
                "Implemente a solicitação abaixo neste repositório, seguindo as instruções e os "
                "padrões existentes no projeto.\n\n"
                f"{limits}{questions}{closing}"
                f"Solicitação:\n{request_text}"
            )
        else:
            history = "\n".join(
                f"{index}. Pergunta: {_clip(item.question, _HISTORY_ITEM_LIMIT)}\n"
                f"   Resposta: {_clip(item.answer, _HISTORY_ITEM_LIMIT)}"
                for index, item in enumerate(clarifications[:-1], start=1)
            )
            prompt = (
                "Continue a implementação da solicitação abaixo, que foi pausada para consultar "
                "o usuário. O checkout já contém as alterações feitas nas execuções anteriores "
                "desta tarefa; continue a partir delas e não as desfaça sem necessidade.\n\n"
                f"{limits}{questions}{closing}"
                f"Solicitação original:\n{request_text}\n\n"
                + (f"Perguntas anteriores já respondidas:\n{history}\n\n" if history else "")
                + f"Sua última pergunta:\n{_clip(clarifications[-1].question, _HISTORY_ITEM_LIMIT)}\n\n"
                f"Resposta do usuário:\n{clarifications[-1].answer}"
            )
        result = await self._run_prompt(
            workspace,
            prompt,
            model_id,
            allow_write=True,
            session_id=session_id,
            agent=agent,
        )
        summary, question = parse_question(result.output)
        return CopilotResult(summary, result.truncated, question)

    async def ask_question(
        self,
        workspace: Path,
        question: str,
        model_id: str,
        branch_name: str,
        agent: str | None = None,
    ) -> CopilotResult:
        prompt = (
            "Responda à pergunta abaixo sobre este repositório, usando somente o conteúdo do "
            "checkout atual. A branch ativa é informada como contexto; considere também as "
            "alterações locais visíveis nos arquivos.\n\n"
            "Limites desta execução:\n"
            "- Apenas leia arquivos do projeto para responder; não crie, altere ou apague arquivos.\n"
            "- Não leia arquivos .env, credenciais ou a pasta .git.\n"
            "- Não execute comandos, Git, testes, Pull Requests ou operações externas.\n"
            "- Cite os caminhos dos arquivos que fundamentam a resposta e sinalize incertezas.\n\n"
            f"Branch ativa: {branch_name}\n"
            f"Pergunta:\n{question}"
        )
        return await self._run_prompt(
            workspace, prompt, model_id, allow_write=False, agent=agent
        )

    async def generate_commit_message(
        self, workspace: Path, model_id: str, changed_paths: Sequence[str]
    ) -> str:
        paths = "\n".join(f"- {path}" for path in changed_paths[:100])
        prompt = (
            "Crie uma mensagem de commit curta em português para as alterações locais listadas. "
            "Consulte somente os arquivos listados que existirem, sem ler credenciais ou .env. "
            "Não edite arquivos nem execute comandos. Responda somente com uma linha, "
            "sem aspas, markdown ou explicação, com no máximo 72 caracteres.\n\n"
            f"Arquivos alterados:\n{paths}"
        )
        result = await self._run_prompt(workspace, prompt, model_id, allow_write=False)
        if result.truncated or not result.output.strip():
            raise CopilotExecutionError("Não foi possível gerar uma mensagem de commit.")
        return " ".join(result.output.strip().splitlines()[0].split())[:72]

    async def _run_prompt(
        self,
        workspace: Path,
        prompt: str,
        model_id: str,
        *,
        allow_write: bool,
        session_id: str | None = None,
        agent: str | None = None,
    ) -> CopilotResult:
        if not workspace.is_dir():
            raise CopilotExecutionError("O checkout do projeto não está disponível.")

        executable = shutil.which(self.command)
        if executable is None:
            raise CopilotExecutionError(
                f"Copilot CLI não encontrado ({self.command}). Instale-o no usuário que executa o bot."
            )

        resolved_workspace = workspace.resolve()
        arguments = [
            executable,
            "--prompt",
            prompt,
            "--model",
            model_id,
            "--allow-tool",
            f"read({resolved_workspace}/**)",
            "--silent",
            "--no-ask-user",
        ]
        if session_id is not None:
            arguments.append(f"--session-id={session_id}")
        if agent is not None:
            arguments.append(f"--agent={agent}")
        if allow_write:
            arguments.extend(
                [
                    "--allow-tool",
                    f"write({resolved_workspace}/**)",
                ]
            )
        else:
            arguments.extend(["--deny-tool", "write"])
        arguments.extend(
            [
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
        )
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
        # Keeps the tail: the final summary and any question marker are at the end.
        output = bytearray()
        truncated = False
        while chunk := await stream.read(8192):
            output.extend(chunk)
            excess = len(output) - self.MAX_CAPTURE_BYTES
            if excess > 0:
                del output[:excess]
                truncated = True
        return bytes(output), truncated
