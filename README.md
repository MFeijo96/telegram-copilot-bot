# Telegram Copilot Bot

Bot Python para receber comandos do Telegram e orquestrar operações Git, GitHub e GitHub Copilot. O bot usa long polling, não exige endpoint público e aceita comandos somente do ID autorizado em conversas privadas.

## Etapas do MVP

1. Bot Telegram: inicialização, comandos básicos, autorização por usuário e seleção persistente de projeto. **Implementada.**
2. Integração Git/GitHub: checkout isolado por alias, inspeção de status/diff e preparação de branches para tarefas. **Implementada.**
3. Execução do GitHub Copilot. **Implementada; requer autenticação local do CLI.**
4. Validações e criação de Pull Requests com aprovação explícita. **Implementada.**

`/alterar <tarefa>` clona o repositório, atualiza a branch base apenas com fast-forward, cria uma branch `copilot/...`, salva a solicitação localmente e inicia o Copilot CLI. O CLI só pode ler e editar arquivos do checkout; não executa comandos de shell, Git, testes ou Pull Requests.

`/testar` detecta comandos conhecidos pelos manifests e executa testes e lint encontrados, com limite de cinco minutos. O processo não recebe tokens do Telegram ou do Copilot; sua saída detalhada não é enviada ao chat. É obrigatório reconhecer e aprovar ao menos um comando de teste para liberar um PR. Se não houver configuração de lint, isso é informado, mas não bloqueia a aprovação.

A detecção cobre scripts `test`/`lint` de Node, pytest/Ruff em projetos Python, Go, Cargo, Gradle/Android, .NET e Dart/Flutter. Para Node, o gerenciador é escolhido pelo lockfile (`pnpm`, `yarn` ou `npm`); para outros casos, a validação só é habilitada quando o respectivo manifest, configuração ou diretório de testes é encontrado.

`/pr` mostra o projeto, branch, arquivos alterados e um trecho do diff; só após clicar em **Aprovar e criar PR** o bot prepara o commit, envia a branch e chama `gh pr create`. O bot não faz merge. A aprovação é invalidada se os arquivos ou a branch mudarem depois dos testes. Instale e autentique GitHub CLI no mesmo usuário do bot com `gh auth login`. Após reinicialização, tarefas em execução são marcadas como interrompidas e não retomadas automaticamente.

`/publish_bot` verifica se há uma atualização integrada na branch padrão do remoto `origin` e, se houver, faz fast-forward e reinicia o bot nesta máquina Windows. O comando não faz merge, commit ou push. Requer checkout limpo, branch padrão ativa, Git autenticado e PowerShell; o script de reinicialização registra diagnósticos em `.data/publish_bot.log`.

## Configuração

Requer Python 3.11 ou superior. Copie `.env.example` para `.env` e preencha as variáveis. O `.env` é carregado pelo bot e está ignorado pelo Git; mantenha os valores de segredo fora do `.env.example`.

- `TELEGRAM_BOT_TOKEN`: token criado pelo BotFather.
- `TELEGRAM_ALLOWED_USER_ID`: ID numérico do único usuário autorizado.
- `BOT_PROJECTS_FILE`: arquivo JSON de projetos (padrão: `projects.json`).
- `BOT_STATE_DB`: arquivo SQLite para persistir o projeto ativo (padrão: `.data/bot-state.sqlite3`).
- `BOT_WORKSPACES_DIR`: pasta onde cada repositório é clonado em um subdiretório pelo alias (padrão: `workspaces`).
- `COPILOT_CLI_COMMAND`: nome ou caminho do executável Copilot CLI (padrão: `copilot`).

O token e o ID autorizado são obrigatórios. Não registre o token em código, logs ou commits. O projeto `backend` está associado ao repositório Carmelo; `mobile` está cadastrado, mas precisa receber a URL GitHub correta antes de ser usado em operações Git. Os diretórios de checkout e o banco local são ignorados pelo Git. As solicitações enviadas a `/alterar` ficam no SQLite local.

Instale e autentique o Copilot CLI no mesmo usuário que executa o bot (`copilot login`). A autenticação do Telegram não autentica o Copilot. No modo não interativo, a execução autoriza somente leitura e escrita no checkout e nega ferramentas de shell; por isso, o agente não executa testes nem comandos Git. `/modelos` orienta a consultar os IDs pelo comando `/models` no Copilot CLI; a documentação deste CLI não descreve uma consulta não interativa ao catálogo.

Instalação e execução no PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# Edite .env e preencha o token e o ID do usuário.
copilot login
gh auth login
python -m telegram_copilot_bot.main
```

## Comandos

- `/start`, `/help`, `/status`
- `/projeto` lista projetos e indica o ativo; `/projeto <alias>` troca o projeto ativo.
- `/alterar <tarefa>` prepara uma branch isolada e inicia a execução pelo Copilot CLI.
- `/testar` executa validações reconhecidas para a tarefa concluída mais recente.
- `/pr` solicita aprovação explícita para commit, push e abertura do Pull Request.
- `/publish_bot` atualiza a branch padrão integrada e reinicia o bot nesta máquina Windows.
- `/modelo` consulta o modelo atual; `/modelo selecionar <id>` escolhe o modelo usado na próxima tarefa. O padrão é `auto`.
- `/modelos` explica como consultar os modelos disponíveis no próprio Copilot CLI (`/models`).
- `/diff` mostra o diff rastreado do projeto ativo.

## Testes

```powershell
python -m pytest -q
```
