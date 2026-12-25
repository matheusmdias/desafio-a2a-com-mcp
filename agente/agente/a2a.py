"""O agente como servidor A2A v1.0: Agent Card no well-known e o binding JSON-RPC.

Metodos atendidos: SendMessage e GetTask. O formato das respostas segue
exemplos/wire/ (07 a 10), que e o contrato cobrado pelo validador.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .host_mcp import HostMCP
from .ponte import Ponte, TarefaEncerrada
from .rastro import Rastro, rastro_do_cabecalho
from .tarefas import Tarefas

CAMINHO_DO_CARD = "/.well-known/agent-card.json"
CAMINHO_JSONRPC = "/a2a"
EXEMPLO_DE_PEDIDO = (
    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
)

# JSON-RPC 2.0 e os codigos A2A da secao 5.4 da especificacao v1.0.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
PUSH_NOTIFICATION_NOT_SUPPORTED = -32003
UNSUPPORTED_OPERATION = -32004
CONTENT_TYPE_NOT_SUPPORTED = -32005
VERSION_NOT_SUPPORTED = -32009

METODOS_SEM_SUPORTE = {"SendStreamingMessage", "SubscribeToTask", "ListTasks", "CancelTask", "GetExtendedAgentCard"}
METODOS_DE_PUSH = {
    "CreateTaskPushNotificationConfig",
    "GetTaskPushNotificationConfig",
    "ListTaskPushNotificationConfigs",
    "DeleteTaskPushNotificationConfig",
}

log = logging.getLogger("agente.a2a")


class ErroJsonRpc(Exception):
    def __init__(self, codigo: int, mensagem: str, motivo: str | None = None, detalhes: dict[str, str] | None = None):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        # Detalhes no formato do binding JSON-RPC v1.0: lista de objetos com @type.
        self.dados = (
            [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": motivo,
                    "domain": "a2a-protocol.org",
                    "metadata": detalhes or {},
                }
            ]
            if motivo
            else None
        )


def agent_card(url_publica: str) -> dict[str, Any]:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": f"{url_publica.rstrip('/')}{CAMINHO_JSONRPC}",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [EXEMPLO_DE_PEDIDO],
            }
        ],
    }


def criar_app(url_mcp: str, url_publica: str) -> Starlette:
    tarefas = Tarefas()
    cartao = agent_card(url_publica)
    ponte: Ponte | None = None

    @asynccontextmanager
    async def ciclo_de_vida(_: Starlette) -> AsyncIterator[None]:
        nonlocal ponte
        async with HostMCP(url_mcp) as host:
            ponte = Ponte(host, tarefas)
            log.info("host MCP pronto para %s", url_mcp)
            yield

    async def card(_: Request) -> JSONResponse:
        return JSONResponse(cartao)

    async def jsonrpc(request: Request) -> JSONResponse:
        try:
            corpo = json.loads(await request.body())
        except ValueError:
            return _erro(None, PARSE_ERROR, "Invalid JSON payload")
        if not isinstance(corpo, dict):
            return _erro(None, INVALID_REQUEST, "Request payload validation error: envie um unico objeto JSON-RPC")
        request_id = corpo.get("id")
        if not isinstance(request_id, str | int) or isinstance(request_id, bool):
            return _erro(None, INVALID_REQUEST, "Request payload validation error: id ausente ou invalido")
        metodo = corpo.get("method")
        if corpo.get("jsonrpc") != "2.0" or not isinstance(metodo, str):
            return _erro(request_id, INVALID_REQUEST, "Request payload validation error")

        cabecalho_trace = request.headers.get("traceparent")
        log.info("<- %s id=%s traceparent=%s", metodo, request_id, cabecalho_trace or "-")
        try:
            _conferir_versao(request.headers.get("A2A-Version"))
            params = corpo.get("params", {})
            if not isinstance(params, dict):
                raise ErroJsonRpc(INVALID_PARAMS, "params deve ser um objeto")
            resultado = await despachar(metodo, params, rastro_do_cabecalho(cabecalho_trace))
        except ErroJsonRpc as erro:
            log.info("-> id=%s erro %s: %s", request_id, erro.codigo, erro.mensagem)
            return _erro(request_id, erro.codigo, erro.mensagem, erro.dados)
        except Exception:
            log.exception("falha inesperada em %s", metodo)
            return _erro(request_id, INTERNAL_ERROR, "Internal error")
        return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": resultado})

    async def despachar(metodo: str, params: dict[str, Any], rastro: Rastro | None) -> dict[str, Any]:
        if metodo == "SendMessage":
            return await send_message(params, rastro)
        if metodo == "GetTask":
            return get_task(params)
        if metodo in METODOS_DE_PUSH:
            raise ErroJsonRpc(
                PUSH_NOTIFICATION_NOT_SUPPORTED,
                "Push notifications are not supported",
                "PUSH_NOTIFICATION_NOT_SUPPORTED",
            )
        if metodo in METODOS_SEM_SUPORTE:
            raise ErroJsonRpc(
                UNSUPPORTED_OPERATION, f"{metodo} is not supported by this agent", "UNSUPPORTED_OPERATION"
            )
        raise ErroJsonRpc(METHOD_NOT_FOUND, "Method not found")

    async def send_message(params: dict[str, Any], rastro: Rastro | None) -> dict[str, Any]:
        assert ponte is not None, "o lifespan da aplicacao nao rodou"
        mensagem = params.get("message")
        texto = _texto_da_mensagem(mensagem)
        tamanho = _tamanho_do_historico((params.get("configuration") or {}).get("historyLength"))
        task_id = mensagem.get("taskId")
        if task_id is None:
            tarefa = await ponte.abrir(mensagem, texto, rastro, mensagem.get("contextId"))
        else:
            tarefa = _tarefa_existente(task_id)
            if mensagem.get("contextId") not in (None, tarefa.context_id):
                raise ErroJsonRpc(INVALID_PARAMS, "message.contextId diverge do contextId da Task referenciada")
            try:
                tarefa = await ponte.continuar(tarefa, mensagem, texto, rastro)
            except TarefaEncerrada as erro:
                raise ErroJsonRpc(
                    UNSUPPORTED_OPERATION,
                    str(erro),
                    "TASK_IN_TERMINAL_STATE",
                    {"taskId": tarefa.id, "state": tarefa.estado},
                ) from None
        return {"task": tarefa.para_a2a(tamanho)}

    def get_task(params: dict[str, Any]) -> dict[str, Any]:
        tarefa = _tarefa_existente(params.get("id"))
        return {"task": tarefa.para_a2a(_tamanho_do_historico(params.get("historyLength")))}

    def _tarefa_existente(task_id: Any) -> Any:
        if not isinstance(task_id, str) or not task_id:
            raise ErroJsonRpc(INVALID_PARAMS, "o id da Task deve ser uma string nao vazia")
        tarefa = tarefas.obter(task_id)
        if tarefa is None:
            raise ErroJsonRpc(TASK_NOT_FOUND, "Task not found", "TASK_NOT_FOUND", {"taskId": task_id})
        return tarefa

    return Starlette(
        routes=[Route(CAMINHO_DO_CARD, card, methods=["GET"]), Route(CAMINHO_JSONRPC, jsonrpc, methods=["POST"])],
        lifespan=ciclo_de_vida,
    )


def _texto_da_mensagem(mensagem: Any) -> str:
    if not isinstance(mensagem, dict):
        raise ErroJsonRpc(INVALID_PARAMS, "params.message e obrigatorio")
    if not isinstance(mensagem.get("messageId"), str) or not mensagem["messageId"]:
        raise ErroJsonRpc(INVALID_PARAMS, "message.messageId e obrigatorio")
    if mensagem.get("role") != "ROLE_USER":
        raise ErroJsonRpc(INVALID_PARAMS, "message.role deve ser ROLE_USER")
    partes = mensagem.get("parts")
    if not isinstance(partes, list) or not partes:
        raise ErroJsonRpc(INVALID_PARAMS, "message.parts precisa de ao menos uma parte")
    if not all(isinstance(parte, dict) and isinstance(parte.get("text"), str) for parte in partes):
        raise ErroJsonRpc(
            CONTENT_TYPE_NOT_SUPPORTED,
            "Este agente aceita apenas partes de texto (text/plain)",
            "CONTENT_TYPE_NOT_SUPPORTED",
        )
    return "\n".join(parte["text"] for parte in partes)


def _tamanho_do_historico(valor: Any) -> int | None:
    if valor is None:
        return None
    if not isinstance(valor, int) or isinstance(valor, bool) or valor < 0:
        raise ErroJsonRpc(INVALID_PARAMS, "historyLength deve ser um inteiro >= 0")
    return valor


def _conferir_versao(versao: str | None) -> None:
    # A spec manda ler header vazio como 0.3. O validador e o curl do enunciado nao mandam o header,
    # entao a ausencia e aceita; uma versao explicita que nao seja 1.x e recusada.
    if versao and not versao.strip().startswith("1."):
        raise ErroJsonRpc(
            VERSION_NOT_SUPPORTED,
            f"A2A-Version {versao} nao suportada; este agente fala 1.0",
            "VERSION_NOT_SUPPORTED",
            {"supported": "1.0"},
        )


def _erro(request_id: Any, codigo: int, mensagem: str, dados: Any = None) -> JSONResponse:
    erro: dict[str, Any] = {"code": codigo, "message": mensagem}
    if dados is not None:
        erro["data"] = dados
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": erro})
