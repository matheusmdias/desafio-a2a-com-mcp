"""Superficie MCP da Central de Salas: tres tools, um resource e o MRTR da reserva.

O MRTR segue o caminho de primeira classe do SDK Python: a tool devolve um
InputRequiredResult em vez de tentar perguntar ao cliente no meio da execucao
(no transporte stateless nao existe canal de volta), e o retry chega como um
tools/call novo trazendo inputResponses e requestState.

Quem protege o requestState e o RequestStateBoundary do SDK, configurado aqui
com RequestStateSecurity: ele cifra e autentica (AES-256-GCM, chave derivada
por HKDF de REQUEST_STATE_SECRET) o texto que a tool devolve, carimba expiracao
e amarra o token ao metodo, a tool e ao digest dos argumentos. Na volta, so um
token intacto, dentro da validade e apresentado para o mesmo pedido chega a
tool, ja em texto claro, em ctx.request_state. Qualquer outro recebe -32602.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from mcp.server.mcpserver import Context, MCPServer, RequestStateSecurity
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ClientCapabilities,
    ElicitationCapability,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    FormElicitationCapability,
    InputRequiredResult,
    MissingRequiredClientCapabilityErrorData,
)
from pydantic import BaseModel

from .dominio import ERRO_SEM_ALTERNATIVA, Agenda, Politica, RegraViolada

NOME_DO_SERVIDOR = "central-de-salas"
VERSAO_DO_SERVIDOR = "1.0.0"
URI_DA_POLITICA = "politica://uso"

VALIDADE_DO_REQUEST_STATE = timedelta(minutes=10)
# Mesma chave dos exemplos/wire (03, 04 e 11), para que o corpo de 04-tools-call-retry.json funcione como está.
CHAVE_DA_ESCOLHA = "__main__:escolha_de_sala"
CAMPO_DA_ESCOLHA = "sala"
MENSAGEM_DA_ESCOLHA = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
VERSAO_DO_ESTADO = 1
ELICITACAO_EM_FORM = ClientCapabilities(elicitation=ElicitationCapability(form=FormElicitationCapability()))

log = logging.getLogger("central-de-salas")


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def criar_servidor(agenda: Agenda, politica: Politica, segredo: bytes) -> MCPServer:
    """Monta o MCPServer. `segredo` vem de REQUEST_STATE_SECRET e nunca do codigo."""
    mcp = MCPServer(
        NOME_DO_SERVIDOR,
        version=VERSAO_DO_SERVIDOR,
        log_level=None,  # o processo configura o proprio log no stderr
        subscriptions=False,  # subscriptions estao fora de escopo; nao anuncia o que nao usa
        request_state_security=RequestStateSecurity(
            keys=[segredo],
            ttl=VALIDADE_DO_REQUEST_STATE.total_seconds(),
        ),
    )

    @mcp.tool(description="Lista todas as salas com capacidade e recursos.")
    async def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(
            salas=[
                SalaOut(id=sala.id, nome=sala.nome, capacidade=sala.capacidade, recursos=list(sala.recursos))
                for sala in agenda.salas()
            ]
        )

    @mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
    async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        _, intervalo = _validar(agenda, sala, inicio, fim)
        conflitos = agenda.conflitos(sala, intervalo)
        return Disponibilidade(
            sala=sala,
            livre=not conflitos,
            conflitos=[ConflitoOut(id=r.id, inicio=r.inicio, fim=r.fim, responsavel=r.responsavel) for r in conflitos],
        )

    @mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
    async def reservar_sala(
        sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
    ) -> ReservaOut | InputRequiredResult:
        if ctx.request_state is None:
            return primeira_rodada({"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}, ctx)
        # Retry do MRTR. O boundary do SDK ja verificou integridade, validade e o vinculo
        # do token com estes argumentos; o pedido e reconstruido do estado selado, e nao
        # dos argumentos reenviados, que sao entrada do cliente.
        return retomada(_abrir_estado(ctx.request_state), ctx.input_responses or {}, ctx)

    @mcp.resource(
        URI_DA_POLITICA,
        name="politica-de-uso",
        title="Politica de uso das salas",
        description="Regras de uso das salas. A primeira linha declara a versao da politica.",
        mime_type="text/markdown",
    )
    def politica_de_uso() -> str:
        return politica.texto

    def primeira_rodada(pedido: dict[str, str], ctx: Context) -> ReservaOut | InputRequiredResult:
        sala_pedida, intervalo = _validar(agenda, pedido["sala"], pedido["inicio"], pedido["fim"])
        if not pedido["responsavel"].strip():
            raise ToolError("Responsavel invalido: informe quem fica com a reserva")
        if not agenda.conflitos(sala_pedida.id, intervalo):
            return confirmar(pedido, sala_pedida.id)
        alternativas = agenda.alternativas(sala_pedida, intervalo)
        if not alternativas:
            raise ToolError(ERRO_SEM_ALTERNATIVA)
        return pedir_escolha(pedido, alternativas, ctx)

    def retomada(estado: dict[str, Any], respostas: dict[str, Any], ctx: Context) -> ReservaOut | InputRequiredResult:
        pedido, oferecidas = estado["pedido"], estado["alternativas"]
        resposta = respostas.get(CHAVE_DA_ESCOLHA)
        if resposta is None:
            # Retry sem a resposta esperada: repete a mesma pergunta selada.
            return pedir_escolha(pedido, oferecidas, ctx)
        if not isinstance(resposta, ElicitResult):
            raise ToolError(f"A resposta de {CHAVE_DA_ESCOLHA} precisa ser o resultado de uma elicitation")
        if resposta.action != "accept":
            log.info(
                "escolha recusada (%s) para %s %s/%s", resposta.action, pedido["sala"], pedido["inicio"], pedido["fim"]
            )
            return ReservaOut(reservado=False, motivo="recusado" if resposta.action == "decline" else "cancelado")
        escolhida = (resposta.content or {}).get(CAMPO_DA_ESCOLHA)
        if escolhida not in oferecidas:
            raise ToolError(f"Escolha invalida: {escolhida!r} nao esta entre as alternativas oferecidas")
        sala_pedida, intervalo = _validar(agenda, pedido["sala"], pedido["inicio"], pedido["fim"])
        if agenda.conflitos(escolhida, intervalo):
            # A alternativa foi ocupada enquanto o cliente decidia: pergunta de novo com o que restou.
            restantes = agenda.alternativas(sala_pedida, intervalo)
            if not restantes:
                raise ToolError(ERRO_SEM_ALTERNATIVA)
            return pedir_escolha(pedido, restantes, ctx)
        return confirmar(pedido, escolhida)

    def confirmar(pedido: dict[str, str], sala_id: str) -> ReservaOut:
        reserva = agenda.reservar(sala_id, pedido["inicio"], pedido["fim"], pedido["responsavel"])
        log.info("reserva %s criada em %s %s/%s", reserva.id, reserva.sala, reserva.inicio, reserva.fim)
        return ReservaOut(
            reserva=reserva.id,
            reservado=True,
            sala=reserva.sala,
            inicio=reserva.inicio,
            fim=reserva.fim,
            responsavel=reserva.responsavel,
            politica=politica.versao,
        )

    return mcp


def pedir_escolha(pedido: dict[str, str], alternativas: list[str], ctx: Context) -> InputRequiredResult:
    """Termina a resposta pedindo informacao: o MRTR, em vez de uma pergunta sincrona ao cliente.

    O estado devolvido carrega tudo que o retry precisa (o pedido original e as
    alternativas oferecidas), porque o servidor nao guarda nada entre as rodadas.
    Ele sai daqui em texto claro e o boundary do SDK sela antes de ir para o fio.
    """
    # A capability e lida do _meta deste request; nada e herdado de requests anteriores.
    if not ctx.session.check_client_capability(ELICITACAO_EM_FORM):
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="Client did not declare the form elicitation capability required by tool 'reservar_sala'",
            data=MissingRequiredClientCapabilityErrorData(required_capabilities=ELICITACAO_EM_FORM).model_dump(
                by_alias=True, mode="json", exclude_none=True
            ),
        )
    log.info(
        "%s ocupada em %s/%s: input_required com alternativas %s",
        pedido["sala"],
        pedido["inicio"],
        pedido["fim"],
        alternativas,
    )
    pergunta = ElicitRequest(
        params=ElicitRequestFormParams(message=MENSAGEM_DA_ESCOLHA, requested_schema=_schema_da_escolha(alternativas))
    )
    estado = {"v": VERSAO_DO_ESTADO, "pedido": pedido, "alternativas": alternativas}
    return InputRequiredResult(
        input_requests={CHAVE_DA_ESCOLHA: pergunta},
        request_state=json.dumps(estado, separators=(",", ":")),
    )


def _schema_da_escolha(alternativas: list[str]) -> dict[str, Any]:
    # Schema plano, como a elicitation em form mode exige: uma string restrita as alternativas.
    return {
        "type": "object",
        "properties": {
            CAMPO_DA_ESCOLHA: {
                "type": "string",
                "title": "Sala",
                "description": "Sala alternativa escolhida",
                "enum": list(alternativas),
            }
        },
        "required": [CAMPO_DA_ESCOLHA],
    }


def _abrir_estado(texto: str) -> dict[str, Any]:
    """Le o estado que esta propria tool selou. Chega aqui ja autenticado pelo boundary."""
    try:
        estado = json.loads(texto)
        pedido, alternativas = estado["pedido"], estado["alternativas"]
        formato_ok = (
            estado.get("v") == VERSAO_DO_ESTADO
            and all(isinstance(pedido.get(campo), str) for campo in ("sala", "inicio", "fim", "responsavel"))
            and isinstance(alternativas, list)
            and all(isinstance(sala, str) for sala in alternativas)
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        formato_ok = False
    if not formato_ok:
        # So acontece se um deploy mudar o formato do estado entre as rodadas.
        raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState")
    return estado


def _validar(agenda: Agenda, sala: str, inicio: str, fim: str):
    try:
        return agenda.validar(sala, inicio, fim)
    except RegraViolada as erro:
        raise ToolError(str(erro)) from None
