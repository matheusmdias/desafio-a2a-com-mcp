"""A ponte: o input_required do MCP vira TASK_STATE_INPUT_REQUIRED, e a resposta volta como retry.

A costura entre os dois protocolos mora em dois pontos deste modulo:

- `Ponte._aplicar_resultado`: quando o tools/call devolve um InputRequiredResult,
  a Task vai para TASK_STATE_INPUT_REQUIRED com a linha "alternativas: ...", e o
  requestState fica guardado na Pausa daquela Task (nunca no que vai ao cliente A2A).
- `Ponte.continuar`: o SendMessage de continuacao vira o retry MCP, um tools/call
  novo (id JSON-RPC novo), com inputResponses na mesma chave que veio em
  inputRequests e o requestState ecoado sem modificacao.

O agente nao decide nada de sala: conflito, politica e alternativas sao do
servidor MCP. Aqui so se traduz protocolo, por regra fixa e sem LLM.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from mcp_types import CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult, Tool

from .host_mcp import FalhaNoMCP, HostMCP
from .rastro import Rastro, novo_rastro
from .tarefas import CANCELED, COMPLETED, FAILED, INPUT_REQUIRED, WORKING, Pausa, Tarefa, Tarefas, novo_id

FERRAMENTA_DE_RESERVA = "reservar_sala"
FORMATO_DO_PEDIDO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
RECUSAR = "recusar"
CAMPOS_DO_ARTEFATO = ("reserva", "sala", "inicio", "fim", "responsavel")

_PEDIDO = re.compile(r"\s*reservar\s+(?P<campos>.*\S)\s*", re.DOTALL)
_CAMPO = re.compile(r"(?P<nome>\w+)=(?P<valor>.*?)(?=\s+\w+=|$)", re.DOTALL)
_ESCOLHA = re.compile(r"\s*escolha=(?P<valor>\S+)\s*")

log = logging.getLogger("agente.ponte")


class PedidoInvalido(Exception):
    """Texto fora do formato fixo. A mensagem vai para o historico da Task."""


class TarefaEncerrada(Exception):
    """SendMessage para uma Task em estado terminal."""

    def __init__(self, tarefa: Tarefa) -> None:
        super().__init__(f"A Task {tarefa.id} esta em {tarefa.estado} e nao aceita novas mensagens")
        self.tarefa = tarefa


class Ponte:
    def __init__(self, host: HostMCP, tarefas: Tarefas) -> None:
        self._host = host
        self._tarefas = tarefas

    async def abrir(
        self, mensagem: dict[str, Any], texto: str, rastro: Rastro | None, context_id: str | None
    ) -> Tarefa:
        """SendMessage sem taskId: abre a Task e faz a primeira chamada MCP."""
        tarefa = self._tarefas.criar(rastro or novo_rastro(), context_id)
        tarefa.historico.append(mensagem)
        async with tarefa.trava:
            tarefa.mudar_para(WORKING)
            try:
                campos = interpretar_pedido(texto)
                ferramenta = await self._host.ferramenta(FERRAMENTA_DE_RESERVA, tarefa.rastro)
                argumentos = argumentos_pelo_schema(ferramenta, campos)
                tarefa.politica = await self._host.versao_da_politica(tarefa.rastro)
                resultado = await self._host.chamar(ferramenta.name, argumentos, tarefa.rastro)
                self._aplicar_resultado(tarefa, ferramenta.name, argumentos, resultado)
            except (PedidoInvalido, FalhaNoMCP) as erro:
                tarefa.mudar_para(FAILED, str(erro))
            except Exception:
                _falha_interna(tarefa)
        return tarefa

    async def continuar(self, tarefa: Tarefa, mensagem: dict[str, Any], texto: str, rastro: Rastro | None) -> Tarefa:
        """SendMessage com taskId: a resposta a pausa vira o retry MCP."""
        async with tarefa.trava:
            if tarefa.terminal or tarefa.pausa is None:
                raise TarefaEncerrada(tarefa)
            tarefa.historico.append(mensagem)
            pausa = tarefa.pausa
            escolha = interpretar_escolha(texto)
            if escolha != RECUSAR and escolha not in pausa.alternativas:
                # Escolha fora do enum: a Task continua pausada e a pergunta se repete igual.
                tarefa.responder_sem_mudar(texto_da_pausa(pausa.alternativas))
                return tarefa

            resposta = (
                ElicitResult(action="decline")
                if escolha == RECUSAR
                else ElicitResult(action="accept", content={pausa.campo: escolha})
            )
            tarefa.pausa = None
            tarefa.mudar_para(WORKING)
            try:
                resultado = await self._host.chamar(
                    pausa.ferramenta,
                    pausa.argumentos,
                    # O traceparent desta continuacao, se veio; senao o da Task.
                    rastro or tarefa.rastro,
                    respostas={pausa.chave: resposta},
                    request_state=pausa.request_state,
                )
                self._aplicar_resultado(tarefa, pausa.ferramenta, pausa.argumentos, resultado)
            except FalhaNoMCP as erro:
                tarefa.mudar_para(FAILED, str(erro))
            except Exception:
                _falha_interna(tarefa)
        return tarefa

    def _aplicar_resultado(
        self,
        tarefa: Tarefa,
        ferramenta: str,
        argumentos: dict[str, Any],
        resultado: CallToolResult | InputRequiredResult,
    ) -> None:
        if isinstance(resultado, InputRequiredResult):
            # A ponte: o input_required do MCP vira pausa da Task, e o requestState fica com ela.
            pausa = pausa_do_input_required(ferramenta, argumentos, resultado)
            tarefa.pausa = pausa
            tarefa.mudar_para(INPUT_REQUIRED, texto_da_pausa(pausa.alternativas))
            return
        if resultado.is_error:
            # Erro de execucao da tool: a mensagem exata dela fica visivel no historico.
            tarefa.mudar_para(FAILED, texto_do_resultado(resultado) or f"A tool {ferramenta} falhou sem mensagem")
            return
        dados = resultado.structured_content if isinstance(resultado.structured_content, dict) else {}
        if dados.get("reservado") is True and dados.get("reserva"):
            reserva = {campo: dados.get(campo) for campo in CAMPOS_DO_ARTEFATO}
            reserva["politica"] = tarefa.politica
            tarefa.artefatos.append(
                {
                    "artifactId": novo_id("art"),
                    "name": "reserva",
                    "parts": [{"text": json.dumps(reserva, ensure_ascii=False)}],
                }
            )
            tarefa.mudar_para(COMPLETED, f"Reserva {dados['reserva']} confirmada na {dados['sala']}.")
            return
        tarefa.mudar_para(CANCELED, f"Reserva nao realizada: {dados.get('motivo') or 'pedido recusado'}.")


def _falha_interna(tarefa: Tarefa) -> None:
    # Um bug do agente nao pode deixar a Task presa em WORKING.
    log.exception("erro inesperado processando %s", tarefa.id)
    if not tarefa.terminal:
        tarefa.mudar_para(FAILED, "Erro interno do agente ao processar o pedido")


def interpretar_pedido(texto: str) -> dict[str, str]:
    """`reservar chave=valor ...` -> {chave: valor}. O ultimo valor pode ter espacos (ex.: o nome)."""
    casado = _PEDIDO.fullmatch(texto)
    if casado is None:
        raise PedidoInvalido(f"Pedido invalido: use o formato {FORMATO_DO_PEDIDO}")
    trecho, campos, posicao = casado.group("campos"), {}, 0
    for campo in _CAMPO.finditer(trecho):
        if trecho[posicao : campo.start()].strip() or campo.group("nome") in campos:
            raise PedidoInvalido(f"Pedido invalido: use o formato {FORMATO_DO_PEDIDO}")
        campos[campo.group("nome")] = campo.group("valor").strip()
        posicao = campo.end()
    if not campos or trecho[posicao:].strip():
        raise PedidoInvalido(f"Pedido invalido: use o formato {FORMATO_DO_PEDIDO}")
    return campos


def argumentos_pelo_schema(ferramenta: Tool, campos: dict[str, str]) -> dict[str, str]:
    """Monta os argumentos contra o inputSchema descoberto no tools/list, nao contra uma lista fixa."""
    schema = ferramenta.input_schema or {}
    propriedades = schema.get("properties") or {}
    faltando = [nome for nome in schema.get("required") or [] if not campos.get(nome)]
    desconhecidos = [nome for nome in campos if nome not in propriedades]
    if faltando or desconhecidos:
        problemas = ([f"faltou {', '.join(faltando)}"] if faltando else []) + (
            [f"campo desconhecido {', '.join(desconhecidos)}"] if desconhecidos else []
        )
        raise PedidoInvalido(f"Pedido invalido ({'; '.join(problemas)}): use o formato {FORMATO_DO_PEDIDO}")
    return {nome: campos[nome] for nome in propriedades if nome in campos}


def interpretar_escolha(texto: str) -> str | None:
    casado = _ESCOLHA.fullmatch(texto)
    return casado.group("valor") if casado else None


def pausa_do_input_required(ferramenta: str, argumentos: dict[str, Any], resultado: InputRequiredResult) -> Pausa:
    """Extrai a pergunta (uma elicitation em form mode, de escolha unica) sem tocar no requestState."""
    pedidos = resultado.input_requests or {}
    if len(pedidos) != 1 or not resultado.request_state:
        raise FalhaNoMCP("O servidor MCP pediu input num formato que este agente nao sabe repassar")
    chave, pedido = next(iter(pedidos.items()))
    if not isinstance(pedido, ElicitRequest) or not isinstance(pedido.params, ElicitRequestFormParams):
        raise FalhaNoMCP("O servidor MCP pediu um input que nao e elicitation em form mode")
    campo, alternativas = _escolha_unica(pedido.params.requested_schema)
    return Pausa(ferramenta, dict(argumentos), chave, campo, alternativas, request_state=resultado.request_state)


def _escolha_unica(schema: dict[str, Any]) -> tuple[str, list[str]]:
    propriedades = schema.get("properties") or {}
    if len(propriedades) == 1:
        campo, definicao = next(iter(propriedades.items()))
        if "enum" in definicao:
            opcoes = definicao["enum"]
        elif "const" in definicao:
            opcoes = [definicao["const"]]
        else:
            opcoes = [item.get("const") for item in definicao.get("oneOf") or definicao.get("anyOf") or []]
        if opcoes and all(isinstance(opcao, str) for opcao in opcoes):
            return campo, list(opcoes)
    raise FalhaNoMCP("A elicitation do servidor MCP nao e uma escolha unica entre opcoes de texto")


def texto_da_pausa(alternativas: list[str]) -> str:
    return "alternativas: " + ", ".join(alternativas)


def texto_do_resultado(resultado: CallToolResult) -> str:
    return " ".join(bloco.text for bloco in resultado.content if getattr(bloco, "type", None) == "text")
