# MeuCafofo: paridade com o Carmelo e atualização pelo Telegram

## Referência e limites deste levantamento

Este documento compara o **MeuCafofo mobile** com o **Carmelo web** e registra o caminho para atualizar o aplicativo pelo Telegram. É um retrato do código e da documentação consultados, não uma homologação em dispositivos.

- Carmelo: checkout local `workspaces\backend`, commit `f0b6c30`, na branch de trabalho então ativa; não foi confirmado se ele coincide com a `main` remota.
- MeuCafofo: [branch `main`](https://github.com/MFeijo96/MeuCafofo/tree/d0f516b7498cfb8e27bcfb27b4215a32c73136b7), commit `d0f516b7498cfb8e27bcfb27b4215a32c73136b7`, consultado no GitHub. Não havia checkout `workspaces\mobile` nesta máquina.
- Fontes: [README mobile](https://github.com/MFeijo96/MeuCafofo/blob/d0f516b7498cfb8e27bcfb27b4215a32c73136b7/README.md), [plano mobile](https://github.com/MFeijo96/MeuCafofo/blob/d0f516b7498cfb8e27bcfb27b4215a32c73136b7/PLANO.md), `workspaces\backend\frontend\README.md` e `workspaces\backend\backend\README.md`.

O mobile é uma implementação Expo/React Native própria, **offline-first**, com SQLite no aparelho. Não compartilha automaticamente os dados da API do Carmelo web, que usa armazenamento em memória por padrão e oferece Firestore Emulator opcional. Portanto, sem integração ou sincronização adicional, os dados lançados em uma versão não aparecem na outra. O plano mobile recomenda apenas dados fictícios; não tratar o produto atual como pronto para dados financeiros reais.

## O que já foi feito

| Área | Situação observada |
| --- | --- |
| Aplicativo | Expo, React Native, TypeScript, Expo Router e código comum para Android e iOS. O README mobile considera concluídas as fases 1–4, 6, 7 e 8 do MVP. |
| Despesas | Entrada manual, lista mensal, classificação determinística, fila de revisão, correção de categoria e aprendizado com correções. |
| Organização | Categorias locais: criar, renomear e mesclar; armazenamento e migrações em SQLite. |
| Resumo | Agregações mensais e insights locais determinísticos; o plano também prevê avaliação com dataset dourado. |
| Dados | Exportação de CSV/JSON pelo compartilhamento do aparelho e exclusão de dados com confirmação. |
| Desenvolvimento | O bot já possui `/projeto mobile`, `/branch_create`, `/alterar`, `/commit`, `/testar` e `/pr`. `scripts\dev_mobile.ps1` inicia o Expo com túnel, a partir do checkout mobile do bot. |
| Atualização de teste | O projeto mobile já contém configuração EAS para canal `preview` e o workflow manual [update-preview.yml](https://github.com/MFeijo96/MeuCafofo/blob/d0f516b7498cfb8e27bcfb27b4215a32c73136b7/.github/workflows/update-preview.yml), que instala dependências, executa typecheck, lint e testes e publica uma atualização EAS. A existência dos arquivos não comprova que credenciais, build ou publicação estejam configurados e funcionando. |

O README mobile informa que o MVP está concluído, mas isso não significa paridade integral com a web nem comprova que todos os fluxos já foram testados em Android e iOS reais.

## O que falta para ficar similar à web

1. **Importação CSV — pendente explícita.** A web permite importar despesas e apresenta erros por linha; o plano mobile adiou essa fase. Implementar seleção de arquivo, validação por linha, categoria automática ou correspondente, recorrência e resultado de linhas aceitas/rejeitadas. Preservar linhas válidas mesmo quando outras falharem.
2. **Conferência funcional detalhada.** Comparar entradas, limites monetários, categorias, classificação, correção, recorrência, filtros, totais, variação mensal, exportação e mensagens de erro com a versão desejada do Carmelo. Executar os mesmos exemplos nas duas versões e registrar divergências; o nome de uma funcionalidade no plano não garante comportamento idêntico.
3. **Insights e revisão.** A web pode usar integração opcional com Copilot/CrewAI e bloqueia a geração mensal quando há despesas pendentes de revisão. O mobile usa textos determinísticos locais. Verificar os critérios de revisão, fontes e apresentação; decidir se o comportamento local é suficiente ou se a integração opcional será necessária. Não enviar descrições ou dados financeiros sem uma decisão explícita de privacidade.
4. **Avaliação da classificação.** A web exibe relatório de avaliação e matriz de confusão; o plano mobile menciona dataset dourado e meta de acurácia. Confirmar no mobile a execução, o dataset, os resultados e a necessidade de uma tela equivalente.
5. **Dados entre plataformas.** Decidir se a semelhança desejada é apenas funcional/visual ou se inclui usar os mesmos dados no celular e na web. Sincronização, autenticação, backup, resolução de conflitos e proteção de dados exigem projeto próprio; não estão resolvidos pelo recarregamento do app ou pelo EAS Update.
6. **Experiência e qualidade.** Comparar telas e navegação, acessibilidade, estados de carregamento/erro/vazio, recuperação de falhas e fluxo completo. Validar em Android e iOS reais, dados persistentes após reinício, migrações SQLite, exportação, exclusão, compatibilidade e segurança antes de uso além de demonstração.

Itens pós-MVP listados no plano mobile, como login, casa compartilhada, nuvem, notificações e widget, não devem ser considerados concluídos nem automaticamente necessários para a paridade com a web atual.

## Como atualizar o mobile hoje

### Durante o desenvolvimento: Expo Go

1. Com o bot rodando e o usuário autorizado, envie `/projeto mobile` e `/branch_create <nome>`. O primeiro uso clona o projeto; a branch nasce da base sincronizada.
2. Na máquina que contém esse workspace, execute em outro terminal, a partir da raiz do bot:

   ```powershell
   .\scripts\dev_mobile.ps1
   ```

3. Instale e abra o Expo Go no celular e escaneie o QR code exibido. Deixe a máquina, o servidor Expo, o bot e a conexão necessários ativos.
4. Envie `/alterar <pedido>` no Telegram. O Copilot altera os arquivos da branch atual; o Expo pode recarregar o app ao detectar as mudanças. Confira o resultado no celular.

Esse é um fluxo de **desenvolvimento**, não uma publicação automática do APK. O script instala dependências se `node_modules` não existir; requer Node/npm, conectividade e dependências compatíveis. Se o servidor Expo ou a máquina estiver desligado, não há recarga. Alterações nativas incompatíveis podem exigir um novo build.

### APK de teste: EAS Update pela internet

1. Na configuração do GitHub do repositório mobile, cadastre `EXPO_TOKEN` como secret do Actions, usando uma conta Expo autorizada. Nunca envie o token pelo Telegram nem o coloque no código.
2. Gere e instale um **novo APK de preview** compatível com EAS Update, conforme o README mobile: `npx eas-cli build --platform android --profile preview`. Essa etapa requer autenticação/configuração do Expo. Expo Go e APKs antigos não recebem esse update.
3. Faça commit e envie a branch do mobile ao GitHub. `/commit` do bot cria apenas o commit local; o fluxo `/testar` e `/pr`, seguido de aprovação, pode enviar a branch e abrir um PR, mas o bot não faz merge.
4. No GitHub, em **Actions → Publicar atualização de teste → Run workflow**, selecione a branch enviada. O workflow usa o código dessa ref, executa validações e publica no canal `preview`; alterações somente locais não são incluídas.
5. Com internet no celular, feche e reabra o aplicativo conforme as instruções do README mobile; a atualização pode exigir duas aberturas para baixar e aplicar. Confirme no Actions e no aparelho antes de considerá-la concluída.

O workflow usa a política de compatibilidade `fingerprint`. Se a atualização não for compatível com o runtime nativo do APK instalado, gere e instale outro build. EAS Update não substitui builds nativos nem publicação em lojas; o fluxo iOS exige os pré-requisitos próprios da plataforma.

## Publicar pelo Telegram: o que falta implementar

**Ainda não existe comando Telegram que publique o mobile ou dispare o workflow EAS.** `/publish_bot` atualiza e reinicia apenas o próprio bot Windows a partir da branch padrão do repositório dele; não atualiza o MeuCafofo. Também não é possível enviar um comando arbitrário de shell pelo Telegram.

Uma implementação proposta, por exemplo `/publicar_mobile`, deve:

1. Exigir o usuário autorizado em chat privado, selecionar explicitamente o projeto mobile, obter o lock do projeto e pedir confirmação mostrando repositório, branch/ref, commit e canal `preview`. Definir uma política clara para permitir apenas uma branch aprovada ou exigir confirmação adicional para branches de teste.
2. Exigir alterações salvas em commit e **enviadas ao GitHub**; conferir que o commit selecionado é o que será publicado. Não executar `push`, merge ou descarte de alterações implicitamente.
3. Usar GitHub CLI autenticado na máquina do bot para disparar o workflow `update-preview.yml` na ref aprovada, passando argumentos de forma estruturada, sem shell genérico. O `EXPO_TOKEN` permanece como secret no GitHub Actions; o bot não precisa recebê-lo.
4. Informar separadamente **disparo aceito**, resultado dos testes/publicação e falhas. Acompanhar a execução correta e fornecer link para o Actions; aceitação do disparo não é confirmação de publicação nem de instalação no celular. Evitar disparos duplicados e tratar timeout, reinício e indisponibilidade.
5. Registrar somente informações operacionais sem segredos nem conteúdo financeiro. Testar autorização, seleção de ref, confirmação, concorrência, falha do Actions e compatibilidade da atualização.

Para acionar pelo Telegram, uma máquina ou VPS precisa ficar ligada, com o bot em execução, acesso ao Telegram e GitHub e GitHub CLI autenticado. O job do Actions e a entrega EAS são serviços remotos: a máquina do bot não precisa hospedar o Expo para que o celular receba uma atualização EAS já publicada. Se o bot ou a máquina estiverem desligados, o Telegram não consegue processar o comando; configure inicialização automática e monitoração se operação contínua for necessária.

## Próximos passos sugeridos

1. Confirmar a branch/commit do Carmelo que será a referência oficial e revisar as divergências com o código mobile atual.
2. Priorizar a importação CSV e definir se paridade inclui sincronização de dados e insights com IA.
3. Preparar e testar o APK de preview, o secret e o workflow manual; verificar o resultado no aparelho.
4. Implementar e testar o acionamento autorizado do workflow pelo bot, sem confundir confirmação de disparo com publicação concluída.
