# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio "A Ponte", com dois processos independentes que conversam por HTTP:

- **`servidor-mcp/`**: o servidor MCP da Central de Salas. Usa Streamable HTTP na porta 7301, endpoint `/mcp`, com o SDK oficial Python (`mcp` 2.4.1, revisão 2026-07-28 da spec). Expõe três tools, o resource `politica://uso`, os dois tipos de erro e o ciclo completo de MRTR na reserva.
- **`agente/`**: o agente A2A v1.0, na porta 7300, com o card em `/.well-known/agent-card.json` e o JSON-RPC em `/a2a`. Por dentro ele é host MCP: descobre e chama as tools do servidor por HTTP e transforma o `input_required` do MCP em `TASK_STATE_INPUT_REQUIRED`. Não usa LLM: o pedido tem formato fixo e as decisões são por regra.

`dados/`, `validador/` e `exemplos/` não foram alterados.

## Como rodar

Pré-requisitos:

- `git` e `python3` 3.10+. O Python do sistema só é necessário para o validador, que usa apenas a biblioteca padrão.
- [uv](https://docs.astral.sh/uv/) para os dois processos: `curl -LsSf https://astral.sh/uv/install.sh | sh` (ou `pipx install uv`). O SDK `mcp` 2.4.x exige Python 3.11+. Se o `python3` da máquina for mais antigo, o uv baixa um interpretador compatível sozinho.

Todos os comandos partem da raiz do clone:

```bash
git clone <url-deste-repositorio> desafio-a2a-com-mcp
cd desafio-a2a-com-mcp
```

**Terminal 1: servidor MCP.** A chave que protege o `requestState` vem da variável `REQUEST_STATE_SECRET`, com no mínimo 32 bytes de aleatoriedade. Não existe valor padrão no código: sem a variável, o servidor não sobe. Gere e exporte no mesmo comando, sem imprimir o valor:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uv run --directory servidor-mcp --locked python -m servidor_mcp
```

Para reiniciar o servidor, use o mesmo terminal (ou o mesmo valor). Como a chave não muda, um `requestState` emitido antes do restart continua válido. Para usar o mesmo valor em outro terminal, grave a chave num `.env`, que o `.gitignore` já ignora, e carregue com `set -a; . ./.env; set +a`:

```bash
python3 -c "import secrets; print('REQUEST_STATE_SECRET=' + secrets.token_hex(32))" > .env
```

**Terminal 2: agente A2A.**

```bash
uv run --directory agente --locked python -m agente
```

**Terminal 3: validador**, com os dois processos recém-iniciados.

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Antes de rodar o validador de novo, reinicie os dois processos: as reservas criadas numa execução mudam o resultado da seguinte.

**Sem uv.** Com Python 3.11+ e pip, cada processo tem um `requirements.txt` exportado do `uv.lock`, com versões e hashes travados:

```bash
python3 -m venv servidor-mcp/.venv && servidor-mcp/.venv/bin/pip install -r servidor-mcp/requirements.txt
python3 -m venv agente/.venv && agente/.venv/bin/pip install -r agente/requirements.txt
(cd servidor-mcp && .venv/bin/python -m servidor_mcp)   # terminal 1, com REQUEST_STATE_SECRET exportada
(cd agente && .venv/bin/python -m agente)               # terminal 2
```

Variáveis opcionais (os padrões são os do enunciado):

| Variável | Processo | Padrão |
|---|---|---|
| `MCP_HOST`, `MCP_PORT` | servidor MCP | `127.0.0.1`, `7301` |
| `DADOS_DIR` | servidor MCP | `dados/` na raiz do repositório |
| `AGENTE_HOST`, `AGENTE_PORT` | agente | `127.0.0.1`, `7300` |
| `MCP_URL` | agente | `http://127.0.0.1:7301/mcp` |
| `AGENTE_URL_PUBLICA` | agente | `http://127.0.0.1:7300` (base da URL anunciada no Agent Card) |

### O que aparece no stderr

O servidor MCP registra cada request em duas linhas. A primeira chega antes de qualquer handler, então também aparecem os requests recusados pelo transporte:

```
14:57:48.545 servidor-mcp <- method=tools/list id=1 traceparent=00-8a91dd2059954255415a0138889f7302-0e86728ad684cba1-01 clientCapabilities={"elicitation":{"form":{}}}
14:57:48.597 servidor-mcp <- method=tools/call id=6 traceparent=00-8a91dd2059954255415a0138889f7302-a15af91889b005b6-01 name=reservar_sala clientCapabilities={"elicitation":{"form":{}}}
14:57:48.598 servidor-mcp -> id=6 http=200 resultType=input_required requestState=#7e8f95bcb84a
14:57:48.603 servidor-mcp <- method=tools/call id=7 traceparent=00-8a91dd2059954255415a0138889f7302-4185ba014bfb55e4-01 name=reservar_sala clientCapabilities={"elicitation":{"form":{}}} inputResponses=__main__:escolha_de_sala requestState=#7e8f95bcb84a
```

- `<-` traz o método, o id, o `traceparent` do `_meta` (ou `-`), o alvo, as capabilities declaradas e, no retry, a chave de `inputResponses`.
- `->` traz o status HTTP e o desfecho: `resultType`, `isError=true` ou `error=<código>`.
- O `requestState` aparece só como impressão digital: `#` seguido dos 12 primeiros hex do SHA-256 do token. Quando a mesma impressão aparece no `->` de um `input_required` e no `<-` de um retry, as duas linhas são o par de uma reserva que passou pela pausa, e os ids delas são diferentes (6 e 7 acima).
- Quando um `requestState` é recusado, o SDK registra o motivo real numa linha própria (`requestState rejected on tools/call: seal`).

O agente registra no stderr dele as transições de cada Task e as chamadas MCP que faz.

### Conferências manuais (fluxo do avaliador)

Reinicie os dois processos antes destes passos. O validador deixa a sala-fusca e a sala-mirante reservadas das 14h às 15h, e o passo 7 espera as duas livres. Os comandos são para bash e usam só `curl` e `python3`:

```bash
corpo() { python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["request"]["body"]))' "$1"; }
id_da_task() { python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["task"]["id"])'; }
A2A=(-H 'Content-Type: application/json' -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01')
MCP=(-H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/call' -H 'Mcp-Name: reservar_sala')
escolha() { curl -s http://localhost:7300/a2a "${A2A[@]}" -d '{"jsonrpc":"2.0","id":"2","method":"SendMessage","params":{"message":{"messageId":"msg-'$RANDOM'","role":"ROLE_USER","parts":[{"text":"escolha='"$2"'"}],"taskId":"'"$1"'"}}}' | python3 -m json.tool; }

# passo 3: Agent Card
curl -s http://localhost:7300/.well-known/agent-card.json | python3 -m json.tool

# passo 7: sala ocupada -> TASK_STATE_INPUT_REQUIRED com "alternativas: sala-fusca, sala-mirante"
R=$(corpo exemplos/wire/08-a2a-send-message.json | curl -s http://localhost:7300/a2a "${A2A[@]}" -d @-); echo "$R" | python3 -m json.tool
TASK=$(echo "$R" | id_da_task)

# passo 8: escolha=sala-mirante -> TASK_STATE_COMPLETED; o GetTask mostra o artifact reserva com politica
escolha "$TASK" sala-mirante
curl -s http://localhost:7300/a2a "${A2A[@]}" -d '{"jsonrpc":"2.0","id":"3","method":"GetTask","params":{"id":"'"$TASK"'"}}' | python3 -m json.tool

# passo 9: o mesmo pedido, agora recusado -> TASK_STATE_CANCELED
escolha "$(corpo exemplos/wire/08-a2a-send-message.json | curl -s http://localhost:7300/a2a "${A2A[@]}" -d @- | id_da_task)" recusar

# passo 10: sala inexistente -> TASK_STATE_FAILED com "Sala inexistente: sala-inexistente" no historico
curl -s http://localhost:7300/a2a "${A2A[@]}" -d '{"jsonrpc":"2.0","id":"4","method":"SendMessage","params":{"message":{"messageId":"msg-x","role":"ROLE_USER","parts":[{"text":"reservar sala=sala-inexistente inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"}]}}}' | python3 -m json.tool

# passo 11: requestState com um caractere trocado -> -32602
R=$(corpo exemplos/wire/03-tools-call-conflito-input-required.json | curl -s http://localhost:7301/mcp "${MCP[@]}" -d @-); echo "$R" | python3 -m json.tool
CHAVE=$(echo "$R" | python3 -c 'import json,sys; print(next(iter(json.load(sys.stdin)["result"]["inputRequests"])))')
ESTADO=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["requestState"])')
retry() { python3 -c 'import json,sys; c=json.load(open("exemplos/wire/04-tools-call-retry.json"))["request"]["body"]; c["params"]["inputResponses"]={sys.argv[1]: {"action": "accept", "content": {"sala": "sala-fusca"}}}; c["params"]["requestState"]=sys.argv[2]; print(json.dumps(c))' "$CHAVE" "$1"; }
retry "${ESTADO:0:50}$([ "${ESTADO:50:1}" = A ] && echo B || echo A)${ESTADO:51}" | curl -s http://localhost:7301/mcp "${MCP[@]}" -d @-; echo

# passo 12: reinicie o servidor MCP (Ctrl+C e o mesmo comando, no mesmo terminal) e envie o estado intacto -> complete
retry "$ESTADO" | curl -s http://localhost:7301/mcp "${MCP[@]}" -d @- | python3 -m json.tool

# passo 13: o mesmo conflito sem elicitation nas capabilities -> -32021 e HTTP 400
corpo exemplos/wire/06-erro-32021-sem-elicitation.json | curl -s -w '\nHTTP %{http_code}\n' http://localhost:7301/mcp "${MCP[@]}" -d @-
```

A chave de `inputRequests` é atribuída pelo servidor e vale `__main__:escolha_de_sala`, a mesma dos `exemplos/wire/` (03, 04 e 11): o corpo do `04-tools-call-retry.json` funciona como está, trocando só o `requestState`. O agente não depende do texto da chave: ele devolve a que veio na resposta.

## Onde a ponte acontece

A costura fica em `agente/agente/ponte.py`, em dois pontos.

**Ida: `Ponte._aplicar_resultado`.** O agente faz o `tools/call` em `HostMCP.chamar` (`agente/agente/host_mcp.py`) com `session.call_tool(..., allow_input_required=True)`. Assim ele recebe o `InputRequiredResult` cru, sem o driver automático do SDK. Quando o resultado é `input_required`, `pausa_do_input_required` extrai a chave do `inputRequests`, o campo e o `enum` da elicitation em form mode. Isso vai para uma `Pausa`, junto com o `requestState` e os argumentos originais, e a Task passa para `TASK_STATE_INPUT_REQUIRED` com a mensagem `alternativas: ...` na ordem do enum. A `Pausa` é um campo da própria `Tarefa` (`agente/agente/tarefas.py`) que `Tarefa.para_a2a()` nunca serializa, por isso o `requestState` não aparece no card, no artifact nem nas mensagens.

**Volta: `Ponte.continuar`.** O `SendMessage` com `taskId` e `escolha=<id>` vira um `ElicitResult` `accept` com `{"sala": <id>}`, e `escolha=recusar` vira `decline`. `HostMCP.chamar` repete o `tools/call` original com os mesmos argumentos, `inputResponses` na mesma chave e o `requestState` ecoado sem modificação. O dispatcher do SDK numera os requests em sequência, então o retry sai com um id JSON-RPC novo.

**Do lado do servidor**, o `input_required` nasce em `pedir_escolha` (`servidor-mcp/servidor_mcp/servidor.py`). O retry é lido em `reservar_sala` → `retomada` a partir de `ctx.request_state`, que o SDK entrega já verificado, e de `ctx.input_responses`.

## Decisões técnicas

### SDK e versões

- Os dois processos são Python com `mcp==2.4.1`, o SDK oficial v2 alinhado à revisão 2026-07-28. O agente usa `starlette` e `uvicorn`, que já vêm com o SDK. As versões exatas estão no `pyproject.toml` de cada processo, e a árvore inteira está travada no `uv.lock` e no `requirements.txt` exportado dele.
- Escolhi o SDK Python porque ele tem MRTR de primeira classe (`InputRequiredResult`, `ctx.input_responses`, `ctx.request_state`) e o utilitário de proteção do `requestState` (`RequestStateSecurity`). O transporte stateless dele já recusa `_meta` incompleto com -32602 e HTTP 400, recusa header divergente do corpo com -32020 e responde -32021 com HTTP 400. Os exemplos de `exemplos/wire/` também foram capturados com ele: a chave `__main__:escolha_de_sala` e o token `v1.` são desse SDK.
- Testado com uv 0.10.11 e CPython 3.12.3 no Linux, pelo caminho do uv e pelo do pip.

### O servidor MCP

- As tools devolvem modelos pydantic, e o SDK gera a partir deles o `inputSchema`, o `outputSchema`, o `structuredContent` e o mesmo JSON num bloco de texto.
- As regras de sala e as mensagens exatas ficam em `servidor_mcp/dominio.py`, verificadas na ordem sala, intervalo, janela e duração. Uma violação sai como erro de execução (`isError: true`) via `ToolError`.
- O `server/discover` anuncia as capabilities `tools` e `resources`. As subscriptions do SDK ficam desligadas, porque estão fora de escopo.
- As reservas ficam em memória e são recarregadas de `dados/` a cada start.
- O log de requests é uma camada ASGI por fora do SDK (`servidor_mcp/registro.py`), para registrar também o que o transporte recusa antes de qualquer handler.

### Como o requestState é protegido e por quanto tempo vale

- O `MCPServer` recebe `RequestStateSecurity(keys=[segredo], ttl=600)`. O `RequestStateBoundary` do SDK sela todo `requestState` que sai com AES-256-GCM, usando uma chave derivada do segredo por HKDF-SHA256: o token é cifrado e autenticado, então nem é legível. O envelope carrega `iat`, `exp` (**10 minutos**), o método, o nome da tool, o digest dos argumentos e a audiência (`central-de-salas`).
- Na volta, o boundary verifica tudo isso antes de a tool rodar. Um token adulterado, expirado, apresentado a outra tool ou com argumentos diferentes recebe -32602 `Invalid or expired requestState`. O motivo real vai só para o log do servidor.
- A chave vem só do ambiente. O servidor recusa menos de 32 bytes e decodifica o hex de `token_hex(32)` para os 32 bytes aleatórios. Como a chave não é gerada pelo processo, um estado emitido antes de um restart continua válido depois dele.
- O estado carrega o pedido original (sala, início, fim e responsável) e as alternativas oferecidas. O servidor não guarda nada entre as rodadas. No retry, ele reconstrói o pedido a partir do estado selado e não usa os argumentos reenviados. Além disso, o boundary confere esses argumentos contra o digest selado e recusa os adulterados.

### Por que o MRTR é escrito à mão e não com `Resolve`/`Elicit`

O SDK também oferece um caminho declarativo, com `Annotated[..., Resolve(fn)]` e `Elicit`. Nele o resolver roda de novo no retry, e a resposta só é aceita se a pergunta renderizada de novo for idêntica à que foi feita. A docstring de `mcp/server/mcpserver/resolve.py` diz: *"an answer to an unrecorded or differently-worded question re-asks instead of being consumed"*.

As reservas ficam em memória, então depois de um restart do servidor as alternativas podem mudar, porque as reservas feitas durante a execução somem. Nesse caso o retry seria perguntado de novo em vez de concluir, que é justamente o cenário do passo 12 do avaliador. Por isso a tool devolve `InputRequiredResult` diretamente e sela no estado as alternativas que ofereceu, e no retry valem as alternativas seladas. Se a sala escolhida tiver sido ocupada nesse meio-tempo, o servidor pergunta de novo com as alternativas que restaram, sem reservar em cima de outra reserva.

### Onde fica o estado das Tasks

- O estado fica em memória, no processo do agente: `Tarefas` é um dicionário indexado pelo id da Task. Cada `Tarefa` guarda estado, mensagem de status, histórico, artifacts e o trace da Task. Quando pausada, ela guarda também a `Pausa` com o lado MCP: tool, argumentos, chave, campo, alternativas e `requestState`.
- Um `asyncio.Lock` por Task serializa mensagens concorrentes da mesma Task. Tasks diferentes andam em paralelo, e cada uma usa só o próprio `requestState`.
- Os estados seguem `SUBMITTED → WORKING → COMPLETED | INPUT_REQUIRED | CANCELED | FAILED`, e a continuação leva `INPUT_REQUIRED → WORKING`. Estado terminal é definitivo: um `SendMessage` para Task terminal recebe `UnsupportedOperationError` (-32004).
- Tasks e reservas não sobrevivem a restart (está fora de escopo). O `requestState` sobrevive.

### O agente como host MCP

- O processo inteiro usa um único `Client` do SDK em `mode="2026-07-28"`. O SDK carimba em cada request `protocolVersion`, `clientInfo` e `clientCapabilities` no `_meta`, além dos headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name`.
- O agente não registra `elicitation_callback`. O SDK só anuncia a capability quando recebe um callback (a docstring de `Client.elicitation_capabilities` diz *"Elicitation modes declared alongside `elicitation_callback`; no effect without it"*), e esse callback responderia a pergunta sozinho. Por isso a capability `{"elicitation": {"form": {}}}` é declarada por um middleware de envio, e o loop de MRTR é dirigido à mão.
- O agente faz `tools/list` antes de chamar a tool e valida o pedido contra o `inputSchema` descoberto. A listagem só é reaproveitada pelo `ttlMs` que o servidor declara, que é 0, então cada Task nova lista de novo. O resource `politica://uso` é lido em cada Task, e a versão da primeira linha vai para o artifact.
- O trace-id do header `traceparent` do A2A vai em todos os requests MCP da Task, cada um com span-id novo. Na continuação vale o `traceparent` dela, se vier; senão, o da Task. Uma Task sem `traceparent` ganha um trace novo.
- Um erro de execução da tool (`isError`) leva a Task a `FAILED` com o texto da tool no histórico. Um erro de protocolo ou um servidor MCP fora do ar também levam a `FAILED`, com a explicação no histórico.

### O agente como servidor A2A

- O JSON-RPC 2.0 foi escrito sobre Starlette, sem SDK de A2A: são só dois métodos, e o formato segue `exemplos/wire/`, inclusive o `GetTask` devolvendo `{"task": ...}` como no exemplo 09. O card é idêntico ao do exemplo 07.
- Os erros seguem a seção 5.4 da spec v1.0:
  - `TaskNotFoundError` (-32001) para Task desconhecida.
  - `UnsupportedOperationError` (-32004) para Task terminal, streaming e `CancelTask`.
  - `PushNotificationNotSupportedError` (-32003) para os métodos de push.
  - `ContentTypeNotSupportedError` (-32005) para parte que não é texto.
  - `VersionNotSupportedError` (-32009) para `A2A-Version` explícita diferente de 1.x. A ausência do header é aceita, porque nem o validador nem o curl do enunciado o enviam.
- O agente decide só por regra sobre texto de formato fixo (`reservar sala=... inicio=... fim=... responsavel=...` e `escolha=<id>|recusar`), e a pausa é exatamente `alternativas: a, b`. Não há dependência de LLM.

### Limitações e diferenças do SDK

- `mcp` 2.4.x exige Python 3.11+: o METADATA declara `Requires-Python: >=3.11`, e as notas da 2.4.0 falam em *"dropping Python 3.10"*. O enunciado cita 3.10+. O uv resolve isso, e o validador continua rodando no Python 3.10+ do sistema.
- O SDK prefixa os erros de tool com `Error executing tool <nome>:`, o que o enunciado aceita. O agente repassa o texto como veio.
- Há diferenças cosméticas em relação a `exemplos/wire/` que vêm da versão do SDK. O 2.4.1 não emite os `title` que o pydantic gera nos schemas e serializa o bloco de texto compacto, sem indentação. A chave do `inputRequests` é a mesma dos exemplos (`__main__:escolha_de_sala`), e a mensagem do -32021 cita a tool. O enunciado não fixa nenhum desses textos.
- O -32602 de `requestState` inválido sai com HTTP 200. A tabela de status do transporte (`ERROR_CODE_HTTP_STATUS`) avisa: *"a handler's error with one of those codes is sent with 200"*. O enunciado só exige HTTP 400 para `_meta` incompleto e para o -32021, e esses dois saem com 400.

## Saída do validador

Última execução, com os dois processos recém-iniciados:

```
trace-id desta execucao: 8df6339bdabdd8c6ce4abf978c83e15e
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
