# Copilot instructions — telegram-copilot-bot

Bot Telegram (Python ≥ 3.11, `python-telegram-bot` 21–22, long polling) que orquestra Git, GitHub CLI e o Copilot CLI sobre vários projetos configurados por alias. Textos para o usuário, mensagens de erro e README são em português; identificadores de código são em inglês.

## Comandos

```powershell
python -m pip install -e ".[test]"
python -m pytest -q                                   # suíte completa
python -m pytest tests/test_bot.py -q                 # um arquivo
python -m pytest "tests/test_bot.py::test_ask_command_uses_the_active_branch_without_modifying_it" -q
python -m telegram_copilot_bot.main                   # executa o bot (requer .env)
```

O pytest já usa `pythonpath = ["src"]`. Não há linter declarado no `pyproject.toml`; se usar Ruff, rode-o apenas nos arquivos alterados.

## Arquitetura

- `main.py` carrega `Settings` (`.env`) e `ProjectCatalog` (`projects.json`, exige alias `backend`), chama `ProjectState.recover_interrupted_tasks()` e monta a aplicação via `bot.build_application`.
- `bot.py` contém todos os handlers. Os serviços são injetados em `application.bot_data` (`projects`, `project_state`, `git_service`, `copilot_service`, `validation_service`, `pull_request_service`, `bot_publish_service`, `allowed_user_id`, `project_locks`). Handlers os leem de `context.application.bot_data`; testes substituem-nos por fakes.
- `_authorize_update` é um `TypeHandler` no grupo `-1` que lança `ApplicationHandlerStop` para qualquer update que não seja do único usuário autorizado em chat privado. Todo novo handler depende dessa barreira.
- `/branch_create <nome>` clona se necessário, sincroniza a base e cria a branch a partir dela; `/branch_switch <nome>` troca de branch local. `/delete_all_branches` requer confirmação, preserva a base e branches não integradas e exige checkout limpo.
- Fluxo de tarefa: `/alterar` usa a branch atual (nunca a base), salva retrato das alterações existentes com `GitService.save_task_snapshot`, registra a tarefa e executa `CopilotService.run_task` em background. Várias tarefas podem compartilhar a branch. `/commit` gera mensagem via Copilot e cria um commit local; `/testar` e `/pr` usam a tarefa não cancelada mais recente da branch, validam fingerprint e exigem aprovação antes de publicar.
- `CopilotService._run_prompt` executa o Copilot CLI como subprocesso não interativo (`--prompt --silent --no-ask-user`). Permissões: `read`/`write` apenas em `<workspace>/**`, `shell` negado, `.git` e `.env*` negados; `/ask` usa `allow_write=False`. Variáveis `TELEGRAM_*`/`BOT_*` são removidas do ambiente; a saída guarda os últimos `MAX_CAPTURE_BYTES` (flag `truncated`).
- Perguntas durante `/alterar`: o prompt instrui o agente a terminar a resposta com um bloco `[[PERGUNTA_AO_USUARIO]] … [[/PERGUNTA_AO_USUARIO]]` (`parse_question`; bloco incompleto é erro). A tarefa vai para `awaiting_input` com `pending_question`, `awaiting_fingerprint` e `question_message_id`; o lock é liberado. A resposta chega por reply em `unknown_message` → `_answer_copilot_question`, que valida branch e fingerprint, chama `ProjectState.claim_answer` (transação atômica contra respostas duplicadas) e retoma `_run_copilot_task` com o mesmo `copilot_session_id` (`--session-id`) e o histórico em `clarifications`. Limite: `MAX_CLARIFICATION_ROUNDS`. Perguntas não entregues são reenviadas em `_post_init` e em `/status`.
- `/cancelar` (`cancel_command` + callback `task:(discard|abandon|keep):<id>`) pode restaurar o retrato anterior à última tarefa com `GitService.restore_task_snapshot` ou cancelar sem desfazer. O retrato fica no Git dir, inclui arquivos rastreados e não rastreados não ignorados e exige HEAD, index e fingerprint inalterados; tarefas sem retrato seguro não são desfeitas.
- `ValidationService` descobre comandos de teste/lint por manifests (Node via lockfile, Python, Go, Cargo, Gradle, .NET, Dart) e os executa com timeout. `PullRequestService` faz commit/push via `GitService.commit_and_push` e chama `gh pr create`; nunca faz merge.
- `/publish_bot` (`BotPublishService`) só faz fast-forward da branch padrão do próprio bot e lança `scripts/publish_bot.ps1` destacado, que encerra o PID atual e reinicia o bot (log em `.data/publish_bot.log`).
- `ProjectState` é SQLite (`.data/bot-state.sqlite3`): projeto ativo e modelo por usuário, e tabela `pending_tasks` (status em `TASK_STATUSES`; colunas lidas via `_TASK_COLUMNS`/`_task_from_row`). Novas colunas entram no dicionário `migrations` do `__init__` (`ALTER TABLE ... ADD COLUMN`), não recriando a tabela. `recover_interrupted_tasks` marca apenas `pending`/`running` como `interrupted`; `awaiting_input` sobrevive ao reinício.

## Convenções

- Concorrência por projeto: um `asyncio.Lock` em `bot_data["project_locks"][alias]`. Handlers recusam a operação se o lock estiver ocupado; ao delegar para uma tarefa em background, o lock é transferido (`lock_transferred`) e liberado no `finally` da tarefa. Preserve a liberação em todos os caminhos, inclusive `sqlite3.Error` e `asyncio.CancelledError`.
- `GitService` é síncrono e usa `threading.Lock` por alias; no bot, chame-o sempre via `asyncio.to_thread(...)`. Métodos públicos adquirem o lock e delegam para variantes `_privadas`.
- Antes e depois de executar o Copilot ou validações, revalide branch (`git_service.status`) e/ou fingerprint; se mudarem, descarte o resultado ou falhe, sem descartar alterações do usuário.
- Erros de domínio usam exceções próprias (`GitOperationError`, `CopilotExecutionError`, `PullRequestError`, `ValidationDiscoveryError`, `BotPublishError`, `ConfigurationError`) com mensagens em português prontas para o chat; handlers as capturam e respondem via `reply_text`, truncando em `MAX_TELEGRAM_MESSAGE_LENGTH`.
- Subprocessos (validação, `gh`, publicação) recebem ambiente filtrado por `process_environment.subprocess_environment()`; só `include_github_auth=True` repassa tokens GitHub. Nunca repasse tokens do Telegram nem registre segredos/prompts em logs. `_is_sensitive_path` bloqueia commit de `.env*`, chaves e credenciais.
- Novos comandos: registrar o `CommandHandler` em `build_application`, adicionar `BotCommand` em `BOT_COMMANDS`, atualizar `/help` e a lista de comandos do README, e incluir o nome no teste `test_application_registers_authorization_before_commands`.
- Testes não usam pytest-asyncio: coroutines rodam com `asyncio.run(...)`, serviços são fakes com `SimpleNamespace` + `Mock`/`AsyncMock`, e `create_task` é substituído por uma função que coleta as coroutines agendadas. `ProjectState` real é usado com `tmp_path`.
- `.env`, `.data/` e `workspaces/` são locais e ignorados pelo Git. `projects.json` define aliases (`backend` → Carmelo; `mobile` ainda sem repositório) e só aceita URLs GitHub.
