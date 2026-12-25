"""Registro no stderr de cada request que chega ao endpoint MCP.

Fica por fora do app do SDK, na camada ASGI, para enxergar tambem os requests
que o transporte recusa antes de qualquer handler rodar (_meta incompleto,
header divergente) e o requestState ainda selado, como ele trafega no fio.

Cada request gera duas linhas: `<-` com metodo, id, traceparent, alvo e
capabilities declaradas, e `->` com o status HTTP e o desfecho. O requestState
aparece so como impressao digital (#xxxxxxxxxxxx), o bastante para casar o
input_required com o retry correspondente sem expor o token.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

CHAVE_VERSAO = "io.modelcontextprotocol/protocolVersion"
CHAVE_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
LIMITE_DA_RESPOSTA_OBSERVADA = 1024 * 1024

log = logging.getLogger("servidor-mcp")


class RegistroDeRequests:
    """Middleware ASGI: registra o request, repassa o corpo intacto e registra o desfecho."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self._app(scope, receive, send)
            return

        partes: list[bytes] = []
        while True:
            mensagem = await receive()
            if mensagem["type"] != "http.request":
                # O cliente desconectou antes de mandar o corpo inteiro: deixa o SDK lidar.
                await self._app(scope, _reentregar([mensagem], receive), send)
                return
            partes.append(mensagem.get("body", b""))
            if not mensagem.get("more_body", False):
                break
        corpo = b"".join(partes)

        request_id = _registrar_entrada(corpo)
        resposta = _RespostaObservada()

        async def enviar(mensagem: Message) -> None:
            resposta.observar(mensagem)
            await send(mensagem)

        try:
            await self._app(
                scope, _reentregar([{"type": "http.request", "body": corpo, "more_body": False}], receive), enviar
            )
        finally:
            resposta.registrar(request_id)


def _reentregar(mensagens: list[Message], receive: Receive) -> Receive:
    pendentes = list(mensagens)

    async def receber() -> Message:
        if pendentes:
            return pendentes.pop(0)
        return await receive()

    return receber


def _registrar_entrada(corpo: bytes) -> str:
    try:
        requisicao = json.loads(corpo)
    except ValueError:
        log.info("<- corpo que nao e JSON (%d bytes)", len(corpo))
        return "-"
    if not isinstance(requisicao, dict):
        log.info("<- corpo JSON que nao e um request JSON-RPC unico")
        return "-"

    params = requisicao.get("params") if isinstance(requisicao.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    request_id = _texto(requisicao.get("id", "-"))
    campos = [
        f"method={_texto(requisicao.get('method', '-'))}",
        f"id={request_id}",
        f"traceparent={_texto(meta.get('traceparent', '-'))}",
    ]
    alvo = params.get("name") or params.get("uri")
    if alvo is not None:
        campos.append(f"name={_texto(alvo)}")
    if CHAVE_VERSAO not in meta:
        campos.append("protocolVersion=AUSENTE")
    campos.append(
        f"clientCapabilities={json.dumps(meta[CHAVE_CAPABILITIES], separators=(',', ':'))}"
        if CHAVE_CAPABILITIES in meta
        else "clientCapabilities=AUSENTE"
    )
    if params.get("inputResponses"):
        respostas = params["inputResponses"]
        chaves = ",".join(respostas) if isinstance(respostas, dict) else "?"
        campos.append(f"inputResponses={_texto(chaves)}")
    if params.get("requestState") is not None:
        campos.append(f"requestState={_impressao(params['requestState'])}")
    log.info("<- %s", " ".join(campos))
    return request_id


class _RespostaObservada:
    def __init__(self) -> None:
        self.status: int | None = None
        self.json = False
        self.corpo = bytearray()

    def observar(self, mensagem: Message) -> None:
        if mensagem["type"] == "http.response.start":
            self.status = mensagem["status"]
            cabecalhos = dict(mensagem.get("headers") or [])
            self.json = cabecalhos.get(b"content-type", b"").startswith(b"application/json")
        elif mensagem["type"] == "http.response.body" and self.json:
            if len(self.corpo) < LIMITE_DA_RESPOSTA_OBSERVADA:
                self.corpo.extend(mensagem.get("body", b""))

    def registrar(self, request_id: str) -> None:
        campos = [f"id={request_id}", f"http={self.status if self.status is not None else '-'}"]
        try:
            resposta = json.loads(self.corpo) if self.corpo else None
        except ValueError:
            resposta = None
        if isinstance(resposta, dict) and isinstance(resposta.get("error"), dict):
            campos.append(f"error={resposta['error'].get('code')}")
            campos.append(f"message={json.dumps(resposta['error'].get('message'), ensure_ascii=False)}")
        elif isinstance(resposta, dict) and isinstance(resposta.get("result"), dict):
            resultado = resposta["result"]
            campos.append(f"resultType={resultado.get('resultType', '-')}")
            if resultado.get("isError"):
                campos.append("isError=true")
            if resultado.get("requestState") is not None:
                campos.append(f"requestState={_impressao(resultado['requestState'])}")
        log.info("-> %s", " ".join(campos))


def _impressao(request_state: Any) -> str:
    return "#" + hashlib.sha256(str(request_state).encode()).hexdigest()[:12]


def _texto(valor: Any) -> str:
    # Valores vem do cliente: sem quebra de linha nem espaco cru, para nao forjar linhas de log.
    texto = valor if isinstance(valor, str) else json.dumps(valor, ensure_ascii=False)
    return texto.encode("unicode_escape").decode("ascii").replace(" ", "\\x20")[:300]
