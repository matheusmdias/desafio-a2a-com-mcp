"""O agente como host MCP: um Client do SDK oficial, vivo durante todo o processo.

Escolhas que importam para a ponte:

- O MRTR e dirigido a mao, com `session.call_tool(..., allow_input_required=True)`.
  Assim o agente enxerga o InputRequiredResult cru, em vez de deixar o driver
  automatico do SDK responder a elicitation sozinho.
- Nenhum elicitation_callback e registrado. O SDK so anuncia a capability de
  elicitation quando ganha um callback, e esse callback responderia no lugar do
  cliente A2A. A capability `{"elicitation": {"form": {}}}` e declarada por um
  middleware de envio, em todo request.
- Um unico Client para o processo: o dispatcher do SDK numera os requests em
  sequencia, entao o retry de uma Task sempre sai com um id JSON-RPC novo.
- Cada request leva no _meta um traceparent com o trace-id da Task e um span-id novo.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any

from mcp import Client, MCPError
from mcp.client import MCPMessage, SendNext
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CallToolResult,
    Implementation,
    InputRequiredResult,
    InputResponses,
    PaginatedRequestParams,
    Tool,
)

from .rastro import Rastro

PROTOCOLO_MCP = "2026-07-28"
IDENTIDADE = Implementation(name="agente-central-de-salas", version="1.0.0")
CAPABILITIES_DO_AGENTE = {"elicitation": {"form": {}}}
URI_DA_POLITICA = "politica://uso"
LIMITE_DE_PAGINAS = 50

log = logging.getLogger("agente.mcp")


class FalhaNoMCP(Exception):
    """O servidor MCP nao respondeu como o agente precisa. A mensagem vai para o historico da Task."""


async def _declarar_elicitacao_em_form(mensagem: MCPMessage[Any], proximo: SendNext) -> dict[str, Any]:
    return await proximo(mensagem.with_meta({CLIENT_CAPABILITIES_META_KEY: CAPABILITIES_DO_AGENTE}))


class HostMCP:
    def __init__(self, url: str) -> None:
        self.url = url
        self._cliente = Client(
            url,
            mode=PROTOCOLO_MCP,  # adota a revisao direto, cada request carrega a propria versao no _meta
            client_info=IDENTIDADE,
            middleware=[_declarar_elicitacao_em_form],
            keep_open_on_network_error=True,  # servidor MCP reiniciando nao derruba o agente
            read_timeout_seconds=30,
        )
        self._ferramentas: dict[str, Tool] = {}
        self._listagem_vale_ate = 0.0
        self._descoberta = asyncio.Lock()

    async def __aenter__(self) -> HostMCP:
        await self._cliente.__aenter__()
        return self

    async def __aexit__(self, *excecao: Any) -> None:
        await self._cliente.__aexit__(*excecao)

    async def ferramenta(self, nome: str, rastro: Rastro) -> Tool:
        """Descobre as tools por tools/list antes de chamar uma delas; nada de lista fixa no codigo.

        A listagem so e reaproveitada pelo tempo que o servidor declara em ttlMs. O
        servidor desta entrega declara 0, entao cada Task nova faz o seu tools/list.
        """
        async with self._descoberta:
            if nome not in self._ferramentas or time.monotonic() >= self._listagem_vale_ate:
                self._ferramentas, validade = await self._listar_ferramentas(rastro)
                self._listagem_vale_ate = time.monotonic() + validade
        ferramenta = self._ferramentas.get(nome)
        if ferramenta is None:
            raise FalhaNoMCP(
                f"O servidor MCP nao oferece a tool {nome}; tools descobertas: {sorted(self._ferramentas)}"
            )
        return ferramenta

    async def versao_da_politica(self, rastro: Rastro) -> str:
        """Le o resource politica://uso e devolve a versao declarada na primeira linha."""
        try:
            resultado = await self._cliente.session.read_resource(URI_DA_POLITICA, meta=_meta(rastro))
        except MCPError as erro:
            raise FalhaNoMCP(f"Falha ao ler {URI_DA_POLITICA}: {_descrever(erro)}") from erro
        texto = next((getattr(c, "text", None) for c in resultado.contents if getattr(c, "text", None)), "")
        chave, _, versao = (texto.splitlines() or [""])[0].partition(":")
        if chave.strip() != "versao" or not versao.strip():
            raise FalhaNoMCP(f"{URI_DA_POLITICA} nao declara a versao na primeira linha")
        return versao.strip()

    async def chamar(
        self,
        ferramenta: str,
        argumentos: dict[str, Any],
        rastro: Rastro,
        *,
        respostas: InputResponses | None = None,
        request_state: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """Um tools/call. Com `request_state`, e o retry do MRTR: request novo, id novo, estado ecoado intacto."""
        if request_state is None:
            log.info("tools/call %s", ferramenta)
        else:
            log.info(
                "tools/call %s (retry com inputResponses %s e requestState %s)",
                ferramenta,
                sorted(respostas or {}),
                _impressao(request_state),
            )
        try:
            return await self._cliente.session.call_tool(
                ferramenta,
                argumentos,
                input_responses=respostas,
                request_state=request_state,
                meta=_meta(rastro),
                allow_input_required=True,
            )
        except MCPError as erro:
            raise FalhaNoMCP(f"O servidor MCP recusou tools/call {ferramenta}: {_descrever(erro)}") from erro

    async def _listar_ferramentas(self, rastro: Rastro) -> tuple[dict[str, Tool], float]:
        ferramentas: dict[str, Tool] = {}
        validade_ms: int | None = None
        cursor: str | None = None
        for _ in range(LIMITE_DE_PAGINAS):
            try:
                pagina = await self._cliente.session.list_tools(
                    params=PaginatedRequestParams(cursor=cursor, _meta=_meta(rastro))
                )
            except MCPError as erro:
                raise FalhaNoMCP(f"Falha no tools/list: {_descrever(erro)}") from erro
            ferramentas.update({ferramenta.name: ferramenta for ferramenta in pagina.tools})
            validade_ms = pagina.ttl_ms if validade_ms is None else min(validade_ms, pagina.ttl_ms)
            cursor = pagina.next_cursor
            if cursor is None:
                break
        log.info("tools/list descobriu %s (ttlMs %s)", sorted(ferramentas), validade_ms)
        return ferramentas, max(validade_ms or 0, 0) / 1000


def _meta(rastro: Rastro) -> dict[str, Any]:
    # protocolVersion, clientInfo e clientCapabilities sao carimbados pelo SDK e pelo middleware.
    return {"traceparent": rastro.filho()}


def _descrever(erro: MCPError) -> str:
    return f"{erro.message} (codigo {erro.code})"


def _impressao(request_state: str) -> str:
    # So a impressao digital vai para o log; o requestState em si nunca e aberto nem exibido.
    return "#" + hashlib.sha256(request_state.encode()).hexdigest()[:12]
