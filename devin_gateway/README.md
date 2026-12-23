# Devin ACP Chat Completions Gateway

Gateway HTTP compatível com OpenAI Chat Completions que conversa com o Devin CLI
por ACP local. O processo é iniciado com `devin acp --model swe-2-1-medium` e
**não** usa `--cloud` nem cria sessões pela API REST V3.

## Requisitos

- Python 3.10+
- Devin CLI instalado e autenticado no Codespace (`devin --version`)
- `agent-client-protocol==1.1.0`
- `starlette`, `uvicorn` e `websockets` para o transporte ACP WebSocket
- `GATEWAY_API_KEY` com pelo menos 32 caracteres

O uso do modelo continua sujeito às permissões, limites e condições da conta
Devin. Esta arquitetura evita a criação de sessões REST V3; não promete uso
ilimitado nem ausência de cobrança.

## Instalação

Na raiz do repositório:

```bash
python3 -m pip install -r devin_gateway/requirements.txt
```

Configure o segredo `GATEWAY_API_KEY` nos Codespaces Secrets. Não coloque a chave
em arquivos versionados.

Inicie o gateway:

```bash
# Remova a linha DEVIN_ACP_PERMISSION_MODE abaixo para usar o modo restrito.
GATEWAY_HOST=0.0.0.0 \
DEVIN_MODEL=swe-2-1-medium \
DEVIN_PROJECT_ROOT=/workspaces/clipsplay \
DEVIN_ACP_PERMISSION_MODE=trusted \
python3 -m devin_gateway
```

A porta é definida por `PORT` (padrão 8000). O gateway usa o login já realizado
pelo Devin CLI. Não precisa de `DEVIN_API_KEY` nem `DEVIN_ORG_ID`.
Cada solicitação ACP tem um limite de 30 minutos por padrão, configurável com
`DEVIN_ACP_REQUEST_TIMEOUT` (1 a 86400 segundos). O timeout encerra a espera da
solicitação e retorna erro; não é reportado como conclusão bem-sucedida.

## Pad Code AI

- Protocolo: OpenAI-compatible / Chat Completions
- Base URL: `https://SEU-CODESPACE-8000.app.github.dev/v1`
- API key: valor de `GATEWAY_API_KEY`
- Model: `devin`

A porta do Codespaces deve permanecer Private sempre que o cliente conseguir
acessá-la. Se precisar de Public, mantenha a chave bearer forte e nunca a
compartilhe.

## Gateway ACP WebSocket experimental

Além do gateway OpenAI-compatible, o projeto inclui um transporte ACP WebSocket
independente em `devin_gateway/acp_websocket.py`. Ele permite que um cliente ACP
remoto — por exemplo o provider **Custom ACP (WebSocket)** do Code Workspace —
converse diretamente com um processo `devin acp` local por stdio:

```text
Code Workspace (iPad)
  ↔ ACP WebSocket / JSON-RPC
devin_gateway.acp_websocket
  ↔ ACP stdio
devin acp --process-model in-process
```

O gateway OpenAI existente não é substituído. Os dois servidores podem rodar ao
mesmo tempo: HTTP/OpenAI em `PORT` (8000 por padrão) e ACP WebSocket em
`ACP_WS_PORT` (8001 por padrão).

### Inicialização

```bash
GATEWAY_API_KEY='segredo-com-pelo-menos-32-caracteres' \
ACP_WS_HOST=0.0.0.0 \
ACP_WS_PORT=8001 \
DEVIN_MODEL=swe-2-1-medium \
.venv/bin/python -m devin_gateway.acp_websocket
```

Também é possível usar `ACP_WS_API_KEY`; se ela não existir, o servidor usa
`GATEWAY_API_KEY`. O endpoint local é:

```text
ws://127.0.0.1:8001/acp
```

Através do encaminhamento de portas do Codespaces, o formato esperado é:

```text
wss://SEU-CODESPACE-8001.app.github.dev/acp
```

O transporte continua aceitando `Authorization: Bearer <chave>` ou
`X-API-Key: <chave>` no handshake WebSocket. Esses mecanismos são preferenciais
para clientes que suportam headers customizados.

A investigação com o Code Workspace mostrou que o campo API Key do provider
Custom ACP não é transmitido no handshake, em `initialize`, em `authenticate`,
em `session/new` nem em `session/prompt`. Para esse aplicativo, o único canal de
credencial disponível é a própria URL configurada pelo usuário. Por isso o
gateway também aceita um segmento secreto de caminho, independente da chave de
header:

```text
wss://SEU-CODESPACE-8001.app.github.dev/acp/<ACP_WS_PATH_AUTH_TOKEN>
```

Configure `ACP_WS_PATH_AUTH_TOKEN` com pelo menos 32 caracteres aleatórios usando
somente caracteres URL-safe (`A-Z`, `a-z`, `0-9`, `.`, `_`, `~`, `-`). Ele deve
ser diferente de `ACP_WS_API_KEY`/`GATEWAY_API_KEY`. Query strings são rejeitadas
sempre. Como qualquer credencial bearer em URL, o segmento de caminho exige
cuidado operacional: o gateway desabilita access logs, mas proxies e históricos
de configuração fora do gateway podem reter URLs. O gateway redige caminhos WebSocket
em seus próprios logs, mas isso não controla infraestrutura externa. Use token
longo e aleatório e roteie-o se for copiado ou exposto.

### Dialeto observado do Code Workspace

O aplicativo não usa exatamente o ACP v1 estável nas requisições do cliente. A
investigação capturou `protocolVersion` booleano, capacidades planas
`fsRead`/`fsWrite`, `session/new` sem `mcpServers`, `metadata` customizado e
`session/prompt` com `prompt` string mais `context` do editor. O gateway possui
uma camada explícita em `acp_dialect.py` que normaliza esse dialeto para ACP
estável antes da validação do SDK:

- booleano de versão vira inteiro;
- `fsRead`/`fsWrite` viram `fs.readTextFile`/`fs.writeTextFile`;
- `mcpServers: []` é adicionado;
- `metadata` customizado não é encaminhado como se fosse `_meta`;
- `context` do editor vira um bloco textual de contexto e `prompt` vira blocos
  de conteúdo ACP.

As respostas de `initialize` e `session/new` permanecem em ACP estável, porque
o aplicativo demonstrou aceitar essas formas durante as sondas. Atualizações de
texto do tipo `agent_message_chunk` são traduzidas para o formato observado que
o aplicativo realmente renderiza:

```json
{"sessionId": "...", "type": "text", "text": "..."}
```

Somente `agent_message_chunk` recebe essa tradução. `agent_thought_chunk` não é
exposto como resposta visível. Os demais eventos ACP permanecem estáveis. A
sondagem comportamental confirmou renderização de texto, mas não encontrou um
formato de conclusão de turno que libere a interface do Code Workspace; essa
parte do protocolo proprietário continua sem documentação pública e não deve ser
considerada totalmente compatível.

### Semântica da ponte

Cada conexão WebSocket cria um processo Devin ACP isolado. O gateway não é uma
ponte de texto: ele atua como agente ACP para o cliente remoto e como cliente
ACP para o Devin, encaminhando métodos tipados `initialize`, `session/*`,
`session/prompt`, `session/cancel`, notificações, erros JSON-RPC, solicitações
de permissão, elicitações, `fs/read_text_file`, `fs/write_text_file` e métodos
de terminal quando habilitados.

O handshake registra um resumo seguro das capacidades realmente anunciadas pelo
cliente (`fs.readTextFile`, `fs.writeTextFile`, `terminal`, `auth`, `plan`,
`elicitation`, entre outras), sem conteúdo de arquivos, comandos, mensagens ou
tokens. O `User-Agent` também é resumido apenas por produto/versão. Isso permite
verificar o que o Code Workspace realmente suporta na primeira conexão real.

### Filesystem remoto e limites

A integração de edição exige que o cliente anuncie:

```json
"fs": {"readTextFile": true, "writeTextFile": true}
```

Por padrão (`ACP_WS_REQUIRE_CLIENT_FS=true`), `session/new` falha com erro
explícito se essas capacidades estiverem ausentes. Isso evita simular uma
integração que, na prática, editaria o filesystem errado. Não há espelhamento
dos arquivos do iPad no Codespace.

As raízes autorizadas são `cwd` + `additionalDirectories` informados pelo
cliente ACP. O gateway valida lexicalmente que os caminhos pedidos pelo agente
permaneçam dentro dessas raízes antes de encaminhar `fs/read_text_file` ou
`fs/write_text_file`. A validação é lexical porque symlinks, segurança de
arquivos e o significado real dos caminhos pertencem ao filesystem do cliente;
o Code Workspace ainda precisa impor seu próprio sandbox.

Uma sonda local do Devin CLI 3000.15.14 confirmou que, quando essas capacidades
são anunciadas, o Devin usa os métodos `fs/*` do cliente para ler e escrever
arquivos em vez de criar cópias locais. Isso valida o comportamento do agente,
mas **não** prova que o Code Workspace implementa essas capacidades; somente o
handshake real do aplicativo pode provar isso.

Limites do próprio ACP v1: o filesystem padrão possui somente leitura e escrita
de arquivos texto. Não existe método estável `fs/list`, `fs/glob` ou busca de
conteúdo. Portanto, exploração ampla de diretórios e pesquisa no projeto exigem
terminal remoto (`terminal: true`, desabilitado por padrão), alguma extensão do
cliente ou contexto/índice fornecido pelo próprio aplicativo. Também não existe
operação separada de “aplicar diff”; o tipo `diff` em atualizações de ferramenta
é representação para a UI, enquanto a escrita protocolar usa o conteúdo completo
em `fs/write_text_file`.

### Permissões, terminal e execução local

Pedidos ACP `session/request_permission` são encaminhados ao cliente para
aprovação. Como salvaguarda, ferramentas internas do Devin classificadas como
`edit`, `delete`, `move` ou `execute` são negadas por padrão nesse transporte
(`ACP_WS_ALLOW_LOCAL_AGENT_TOOLS=false`), porque elas atuariam no Codespace e
não no workspace remoto. Operações `fs/*` mediadas pelo cliente não são
execuções locais e não dependem dessa exceção.

Terminal remoto só é repassado se o cliente anunciar `terminal: true` **e** o
servidor for iniciado com `ACP_WS_ALLOW_CLIENT_TERMINAL=true`. O padrão é
`false` porque `terminal/*` pode executar comandos arbitrários no dispositivo
cliente. Se o terminal estiver desabilitado, a capacidade é removida antes do
`initialize` upstream para que o Devin não tente usá-la.

Variáveis de ambiente do transporte:

- `ACP_WS_HOST` — padrão `0.0.0.0`.
- `ACP_WS_PORT` — padrão `8001`.
- `ACP_WS_PATH` — padrão `/acp`.
- `ACP_WS_API_KEY` — chave independente; fallback para `GATEWAY_API_KEY`.
- `ACP_WS_PATH_AUTH_TOKEN` — credencial independente e opcional para clientes,
  como o Code Workspace, que não transmitem headers nem credenciais ACP. Quando
  definido, `/acp/<token>` também é aceito. Deve ter 32–128 caracteres URL-safe
  e ser diferente da chave de header.
- `ACP_WS_ALLOWED_ORIGINS` — lista separada por vírgula; conexões sem `Origin`
  são aceitas porque clientes nativos normalmente não enviam esse header.
- `ACP_WS_REQUIRE_CLIENT_FS` — padrão `true`.
- `ACP_WS_ALLOW_CLIENT_TERMINAL` — padrão `false`.
- `ACP_WS_ALLOW_LOCAL_AGENT_TOOLS` — padrão `false`; não alterar sem entender
  que comandos/edições internos aconteceriam no Codespace.
- `ACP_WS_CONTROL_ROOT` — diretório de controle vazio e transitório; padrão
  `~/.cache/devin_gateway/acp_ws_control`. Não é um espelho do workspace.
- `ACP_WS_MAX_CONNECTIONS` — máximo de conexões/processos simultâneos; padrão
  `4`, limite aceito de 1 a 64.

### Desconexões e reconexões

O transporte segue as garantias do ACP v1: mensagens em trânsito não são
reproduzidas automaticamente após uma queda. Ao desconectar, o gateway encerra
o processo upstream isolado de forma controlada para não continuar trabalho sem
um destinatário. Uma nova conexão cria um novo processo. `session/load` pode ser
tentado pelo cliente quando o Devin tiver persistido a sessão, mas continuidade
de trabalho em andamento não é garantida; essa limitação é explícita e não deve
ser interpretada como perda silenciosa.

### Roteiro manual no Code Workspace

1. Inicie `.venv/bin/python -m devin_gateway.acp_websocket` com `ACP_WS_HOST=0.0.0.0` e
   encaminhe a porta 8001 no Codespaces, com a mesma cautela de visibilidade da
   porta 8000.
2. No Code Workspace, selecione o provider **Custom ACP (WebSocket)** e informe
   `wss://SEU-CODESPACE-8001.app.github.dev/acp/<ACP_WS_PATH_AUTH_TOKEN>`. Não
   use query string. O campo API Key do aplicativo não foi observado transmitindo
   credencial alguma; ele não substitui o segmento secreto de caminho.
3. Abra um projeto no iPad e inicie uma nova sessão/conversa ACP.
4. Antes de testar edição, inspecione o log `ACP WS client capabilities`.
   Confirme se `fs.read_text_file` e `fs.write_text_file` são `true` e se
   `terminal` é `true` ou `false`. Esses valores são as capacidades reais do
   aplicativo; não devem ser presumidos.
5. Se as capacidades de filesystem estiverem ausentes, `session/new` deve falhar
   com `missing_capabilities`. Nesse caso a integração de arquivos não existe;
   não use `ACP_WS_REQUIRE_CLIENT_FS=false` como solução, pois isso reintroduz o
   risco de alterações no filesystem errado.
6. Se ambas forem `true`, envie:

   ```text
   Leia o README.md deste workspace e crie um arquivo chamado teste_acp_ipad.txt contendo a frase: Arquivo criado pelo Devin através do ACP no iPad.
   ```

7. Verifique no iPad que o arquivo aparece no explorador e abre no editor. Se o
   aplicativo solicitar aprovação, revise a operação antes de aprovar.
8. Verifique no Codespace que `/workspaces/clipsplay/teste_acp_ipad.txt` e
   `/ipad-workspace/teste_acp_ipad.txt` **não** existem. Também não deve haver
   conteúdo de projeto no diretório transitório `ACP_WS_CONTROL_ROOT`.
9. Somente se essas duas verificações passarem a integração de filesystem pode
   ser considerada funcional no Code Workspace.

## Diagnóstico de ferramentas OpenAI

Cada `POST /v1/chat/completions` com JSON válido produz dois logs estruturados:
`OpenAI chat completion capabilities` e `OpenAI to ACP transformation`. Eles
registram presença/valor de `stream`, presença e quantidade de `tools`,
`tool_choice`, o contrato legado `functions`/`function_call`, a preferência
`parallel_tool_calls`, contagem de mensagens por papel, mensagens `tool`,
chamadas `tool_calls` já presentes no histórico e quais capacidades foram
descartadas na conversão para o prompt ACP. O log também resume produtos do
`User-Agent` (sem comentários/dispositivo) para correlacionar requisições ao
cliente que as enviou.

Para ferramentas declaradas pelo cliente, o log contém somente nomes, presença
de descrição, sinalizadores estruturais e um resumo do JSON Schema (tipos,
nomes de propriedades, campos obrigatórios e contagens). O gateway não registra
conteúdo de mensagens, argumentos de chamadas, descrições, valores `default`,
valores `enum`, conteúdo de arquivos, cabeçalhos de autorização nem resultados
de ferramentas. Nomes de campos com aparência de credencial são redigidos e
identificadores com formato de segredo são omitidos.

No lado ACP, `Devin ACP capabilities` resume as capacidades anunciadas na
inicialização; `ACP tool update shape` e `ACP permission request` registram
tipo, `kind`, nome programático quando disponível, campos e tipos de valores,
sem argumentos; `ACP session events` resume as contagens de tipos de eventos
recebidos durante cada prompt.

Estado atual da compatibilidade: `tools`, `tool_choice`, `functions`,
`function_call` e `parallel_tool_calls` são aceitos no JSON, mas não são
encaminhados ao ACP; mensagens com papel `tool` são rejeitadas antes do ACP;
`tool_calls` anteriores em mensagens `assistant` são removidos do prompt quando
o conteúdo é textual, mas a forma comum `content: null` é rejeitada; e as
respostas do gateway contêm somente `content`, nunca `tool_calls`.
Esses logs existem para descobrir o contrato real enviado pelo Pad antes de
qualquer implementação de tool calling.

## Sessões e permissões

O gateway mantém um processo ACP e sessões em memória enquanto o Codespace está
ativo. Para continuar uma conversa, o cliente deve reenviar `session_id` ou
preservar o marcador `ACP session ID: acp-...` no histórico assistant.

As sessões são perdidas quando o processo/gateway reinicia. Uma conversa com
um identificador expirado deve começar novamente.

### Política de permissões ACP

Configure `DEVIN_ACP_PERMISSION_MODE=trusted` para habilitar autonomia; o padrão
é `restricted`. O gateway correlaciona atualizações ACP por ID da chamada quando
`kind` ou `name` não vêm no pedido de permissão, incluindo os metadados iniciais
de `ToolCallStart` e as atualizações `ToolCallProgress`. Somente seleciona
`allow_once`; `allow_always` nunca é usado.

Os logs de diagnóstico ACP registram tipos de modelo, nomes de campos e tipos de
valores, sem registrar paths, comandos ou conteúdo enviado nesses campos. A
saída do processo ACP registra o código de saída e um trecho limitado de stderr
com credenciais conhecidas e formatos comuns de tokens redigidos. Desconexões
HTTP durante SSE são registradas e interrompem novas escritas na conexão.

- `restricted`: mantém a política conservadora anterior: leitura/busca/análise,
  escrita opcional com `DEVIN_ACP_ALLOW_FILE_WRITES=true` e execução somente
  pela allowlist exata `DEVIN_ACP_ALLOWED_COMMANDS`; exclusão e movimentação
  negadas.
- `trusted`: autoriza automaticamente, uma vez por chamada, leitura, busca,
  criação/sobrescrita/edição, exclusão, movimentação e comandos de
  desenvolvimento. Neste modo, `DEVIN_PROJECT_ROOT` deve ser exatamente
  `/workspaces/clipsplay`. Cada caminho explicitamente informado é validado
  contra essa raiz; caminhos absolutos externos, qualquer componente `..`,
  escapes por symlink e caminhos de segredos/credenciais são negados. Comandos
  são invocados diretamente, sem composição/expansão de shell nem
  interpretadores de shell; referências explícitas a caminhos externos ou
  protegidos também são negadas. O ACP pode enviar comandos como `argv` ou como
  `command`/`args`; ambos os formatos são validados. Comandos sem caminho
  explícito de leitura/edição e opções `allow_always` não são autorizados. A
  execução `trusted` aceita somente executáveis de desenvolvimento explicitamente
  listados pelo gateway; shells, composição de comandos e executáveis fora da
  allowlist são negados.
- `fetch`: no modo `trusted`, permite somente URLs HTTPS sem credenciais
  embutidas, em hosts que resolvam para endereços públicos. HTTP, hosts locais
  ou internos, endereços privados e parâmetros de URL com aparência de
  credenciais são negados. A validação DNS tem limite de cinco segundos e falha
  fechada. No modo `restricted`, fetch remoto continua negado.
- Em ambos os modos, `.env`, segredos, tokens, chaves privadas, `.git`, diretórios
  de credenciais, alterações em `devin_gateway/` e operações ACP desconhecidas
  são bloqueados. Como o transporte ACP mescla o ambiente padrão ao ambiente
  fornecido pelo gateway, variáveis de credenciais são sobrescritas com valores
  vazios antes de iniciar o subprocesso, inclusive `GATEWAY_API_KEY`,
  `DEVIN_API_KEY`, tokens, chaves de acesso e referências comuns a arquivos de
  credenciais.

**Limite de segurança:** a validação é feita na fronteira das solicitações ACP,
não por um sandbox do kernel. Um script confiável do projeto pode executar
código arbitrário e, se ele próprio tentar acessar arquivos externos sem
declarar esses caminhos ao ACP, a política do gateway não consegue interceptar
as chamadas de sistema. Para executar código não confiável com isolamento forte,
use também um container/namespace dedicado sem credenciais do Codespace.
O DNS do host de um fetch é validado antes da autorização; como o agente faz a
requisição depois, a política do gateway não elimina completamente uma eventual
mudança de DNS entre a validação e o fetch.

O streaming SSE transmite os blocos de texto recebidos do agente e encerra a
transmissão HTTP de forma controlada quando o cliente desconecta. O subprocesso
ACP permanece separado do cliente HTTP até completar ou atingir o timeout.

## Rotas

- `GET /health`
- `GET /v1/models`
- `GET /v1/sessions/{acp-session-id}`
- `POST /v1/chat/completions`

Todas as rotas exigem `Authorization: Bearer GATEWAY_API_KEY`.

## Testes

```bash
python3 -m unittest discover -s devin_gateway/tests -v
```

Os testes unitários não iniciam o Devin CLI nem consomem uso do modelo.
