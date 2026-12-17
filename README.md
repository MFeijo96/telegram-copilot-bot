# Telegram Copilot Bot

Bot Python para receber comandos do Telegram e orquestrar operações Git, GitHub e GitHub Copilot. O bot usa long polling, não exige endpoint público e aceita comandos somente do ID autorizado em conversas privadas.

## Etapas do MVP

1. Bot Telegram: inicialização, comandos básicos, autorização por usuário e seleção persistente de projeto. **Implementada.**
2. Integração Git/GitHub: checkout isolado por alias, inspeção de status/diff e preparação de branches para tarefas. **Implementada.**
3. Execução do GitHub Copilot. **Implementada; requer autenticação local do CLI.**
4. Validações e criação de Pull Requests com aprovação explícita. **Implementada.**

`/branch_create <nome>` clona o repositório se necessário, sincroniza a branch base com o remoto por fast-forward e cria a branch com o nome informado a partir dela. `/branch_switch <nome>` seleciona uma branch local existente. Ambos exigem checkout limpo; criar uma branch não inclui commits de outra branch de trabalho.

`/alterar <tarefa>` trabalha na branch atual, sem criar outra. São permitidas várias solicitações na mesma branch, inclusive com alterações anteriores não commitadas. O bot bloqueia `/alterar`, `/commit` e publicação direta na branch base (normalmente `main`). O Copilot só pode ler e editar arquivos do checkout; não executa comandos de shell, Git, testes ou Pull Requests.

Se o Copilot encontrar uma dúvida material de implementação, ele pausa a tarefa e o bot envia a pergunta. **Responda usando reply na mensagem da pergunta**. Antes de retomar, o bot confere se a branch e os arquivos do checkout continuam iguais aos do momento da pergunta. A execução continua na mesma sessão do Copilot (`--session-id`), e o prompt também inclui a solicitação original e o histórico de perguntas e respostas. São permitidas até 7 perguntas por tarefa; se ainda houver dúvida depois disso, a tarefa falha e as alterações parciais são mantidas. Enquanto aguarda resposta, o projeto fica livre para `/ask`, `/status` e `/diff`, mas não aceita outro `/alterar`. A pergunta pendente sobrevive a reinicializações: se não puder ser entregue, é reenviada ao iniciar o bot ou ao usar `/status`.

`/cancelar` pode desfazer a última tarefa da branch atual após confirmação, restaurando as alterações anteriores e mantendo a branch. Também é possível cancelar sem desfazer nenhum arquivo. O retrato inclui alterações rastreadas e arquivos não rastreados não ignorados; arquivos ignorados pelo Git não são incluídos. Ele é armazenado localmente em `.git/telegram-copilot-snapshots` e não é enviado ao remoto. Por segurança, o desfazer é bloqueado se o checkout, commit ou staging mudar depois da tarefa, se não houver retrato seguro (por exemplo, uma tarefa antiga ou interrompida durante a execução) ou se houver arquivos sensíveis nas alterações; nesse caso, revise os arquivos ou cancele sem desfazê-los. Evite editar o checkout externamente durante uma tarefa.

`/commit` solicita ao Copilot uma mensagem baseada nos arquivos alterados e cria um commit local, sem push. O comando recusa arquivos já preparados manualmente e possíveis credenciais; revise-os antes de continuar.

`/delete_all_branches` pede confirmação e exclui apenas branches **locais** já integradas à base local e à base no remoto. A branch base e branches com commits não integrados são preservadas; nenhuma branch remota é excluída. O checkout precisa estar limpo e volta para a branch base.

`/testar` detecta comandos conhecidos pelos manifests e executa testes e lint encontrados, com limite de cinco minutos. O processo não recebe tokens do Telegram ou do Copilot; sua saída detalhada não é enviada ao chat. É obrigatório reconhecer e aprovar ao menos um comando de teste para liberar um PR. Se não houver configuração de lint, isso é informado, mas não bloqueia a aprovação.

A detecção cobre scripts `test`/`lint` de Node, pytest/Ruff em projetos Python, Go, Cargo, Gradle/Android, .NET e Dart/Flutter. Para Node, o gerenciador é escolhido pelo lockfile (`pnpm`, `yarn` ou `npm`); para outros casos, a validação só é habilitada quando o respectivo manifest, configuração ou diretório de testes é encontrado.

`/pr` mostra o projeto, branch, arquivos alterados e um trecho do diff; só após clicar em **Aprovar e criar PR** o bot prepara o commit, envia a branch e chama `gh pr create`. O bot não faz merge. A aprovação é invalidada se os arquivos ou a branch mudarem depois dos testes. Instale e autentique GitHub CLI no mesmo usuário do bot com `gh auth login`. Após reinicialização, tarefas em execução são marcadas como interrompidas e não retomadas automaticamente; tarefas aguardando resposta continuam aguardando.

`/publish_bot` verifica se há uma atualização integrada na branch padrão do remoto `origin` e, se houver, faz fast-forward e reinicia o bot nesta máquina Windows. O comando não faz merge, commit ou push. Requer checkout limpo, branch padrão ativa, Git autenticado e PowerShell; o script de reinicialização registra diagnósticos em `.data/publish_bot.log`.

## Configuração

Requer Python 3.11 ou superior. Copie `.env.example` para `.env` e preencha as variáveis. O `.env` é carregado pelo bot e está ignorado pelo Git; mantenha os valores de segredo fora do `.env.example`.

- `TELEGRAM_BOT_TOKEN`: token criado pelo BotFather.
- `TELEGRAM_ALLOWED_USER_ID`: ID numérico do único usuário autorizado.
- `BOT_PROJECTS_FILE`: arquivo JSON de projetos (padrão: `projects.json`).
- `BOT_STATE_DB`: arquivo SQLite para persistir o projeto ativo (padrão: `.data/bot-state.sqlite3`).
- `BOT_WORKSPACES_DIR`: pasta onde cada repositório é clonado em um subdiretório pelo alias (padrão: `workspaces`).
- `COPILOT_CLI_COMMAND`: nome ou caminho do executável Copilot CLI (padrão: `copilot`).

O token e o ID autorizado são obrigatórios. Não registre o token em código, logs ou commits. O projeto `backend` está associado ao repositório Carmelo; `mobile` está cadastrado, mas precisa receber a URL GitHub correta antes de ser usado em operações Git; `bot` aponta para este repositório. Os diretórios de checkout e o banco local são ignorados pelo Git. As solicitações enviadas a `/alterar` ficam no SQLite local.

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
- `/ask <pergunta>` consulta o Copilot sobre os arquivos da branch atual do projeto ativo, sem permitir alterações.
- `/branch_create <nome>` cria uma branch a partir da base sincronizada.
- `/branch_switch <nome>` troca para uma branch local existente.
- `/delete_all_branches` pede confirmação para excluir branches locais integradas.
- `/alterar <tarefa>` inicia o Copilot na branch atual, preservando alterações anteriores. Perguntas são respondidas com reply.
- `/agent [<nome>|off]` consulta, seleciona ou remove o agente do Copilot CLI (`--agent`, ex.: `ui-ux`, definido no repositório do projeto) usado por `/ask` e `/alterar`. `/agent_<nome> <tarefa>` executa um `/alterar` com aquele agente (ex.: `/agent_ui_ux ajuste o espaçamento do card`); sem texto, `/agent_<nome>` apenas seleciona o agente. Como o Telegram não aceita hífen em comandos, `_` no comando vira `-` no nome do agente (`ui_ux` → `ui-ux`). `/agent_ui_ux` está no menu (`BOT_COMMANDS`); para outros agentes, adicione um `BotCommand` correspondente.
- `/commit` gera uma mensagem e cria um commit local.
- `/cancelar` desfaz a última tarefa, preservando alterações anteriores, ou cancela sem desfazer.
- `/testar` executa validações reconhecidas para a tarefa concluída mais recente.
- `/pr` solicita aprovação explícita para commit, push e abertura do Pull Request.
- `/publish_bot` atualiza a branch padrão integrada e reinicia o bot nesta máquina Windows.
- `/modelo` consulta o modelo atual; `/modelo selecionar <id>` escolhe o modelo usado na próxima tarefa. O padrão é `auto`.
- `/modelos` explica como consultar os modelos disponíveis no próprio Copilot CLI (`/models`).
- `/diff` mostra o diff rastreado do projeto ativo.

## Desenvolvimento mobile ao vivo (alias `mobile`)

O alias `mobile` aponta para o MeuCafofo (Expo). Fluxo:

1. No Telegram: `/projeto mobile` e `/branch_create <nome>` (clona em `workspaces/mobile`).
2. No PC, em outro terminal: `.\scripts\dev_mobile.ps1` (instala dependências na primeira vez e roda `expo start --tunnel`).
3. No Android, abra o Expo Go e escaneie o QR code (uma vez).
4. Use `/alterar <pedido>` no Telegram: ao salvar os arquivos, o app recarrega sozinho no celular.

O PC e o servidor precisam ficar ligados; bibliotecas nativas novas exigem um novo build.

Para o levantamento de paridade com o Carmelo, as pendências e as alternativas de atualização do mobile, consulte [PLANO_MOBILE.md](PLANO_MOBILE.md).

## Testes

```powershell
python -m pytest -q
```
