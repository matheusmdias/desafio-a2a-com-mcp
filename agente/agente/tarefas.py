"""Tasks A2A: identidade, estado e produto, guardados na memoria do processo.

O que o cliente A2A ve sai de `Tarefa.para_a2a()`. O lado MCP de uma Task
pausada (a `Pausa`, com o requestState) fica num campo que essa serializacao
nunca le.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Any

from .rastro import Rastro

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
CANCELED = "TASK_STATE_CANCELED"
FAILED = "TASK_STATE_FAILED"
REJECTED = "TASK_STATE_REJECTED"
TERMINAIS = frozenset({COMPLETED, CANCELED, FAILED, REJECTED})

log = logging.getLogger("agente.tarefas")


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


@dataclass
class Pausa:
    """Tudo que o retry MCP precisa, ligado a uma unica Task. O request_state e opaco: guardar e ecoar."""

    ferramenta: str
    argumentos: dict[str, Any]
    chave: str
    campo: str
    alternativas: list[str]
    request_state: str = field(repr=False)


@dataclass
class Tarefa:
    id: str
    context_id: str
    rastro: Rastro
    estado: str = SUBMITTED
    mensagem_de_status: dict[str, Any] | None = None
    historico: list[dict[str, Any]] = field(default_factory=list)
    artefatos: list[dict[str, Any]] = field(default_factory=list)
    politica: str | None = None
    pausa: Pausa | None = field(default=None, repr=False)
    trava: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def terminal(self) -> bool:
        return self.estado in TERMINAIS

    def mudar_para(self, estado: str, texto: str | None = None) -> None:
        """Transita de estado. Estado terminal e definitivo: dele a Task nao sai mais."""
        if self.terminal:
            raise RuntimeError(f"{self.id} ja esta em {self.estado} e nao pode ir para {estado}")
        log.info("%s %s -> %s%s", self.id, _curto(self.estado), _curto(estado), f": {texto}" if texto else "")
        self.estado = estado
        self.mensagem_de_status = self._mensagem_do_agente(texto) if texto is not None else None

    def responder_sem_mudar(self, texto: str) -> None:
        """Nova mensagem do agente mantendo o estado (ex.: repetir as alternativas)."""
        log.info("%s continua em %s: %s", self.id, _curto(self.estado), texto)
        self.mensagem_de_status = self._mensagem_do_agente(texto)

    def para_a2a(self, tamanho_do_historico: int | None = None) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_de_status is not None:
            status["message"] = self.mensagem_de_status
        tarefa: dict[str, Any] = {"id": self.id, "contextId": self.context_id, "status": status}
        # historyLength: ausente devolve tudo, 0 omite o campo, n devolve as n mensagens mais recentes.
        if tamanho_do_historico is None:
            tarefa["history"] = list(self.historico)
        elif tamanho_do_historico > 0:
            tarefa["history"] = self.historico[-tamanho_do_historico:]
        tarefa["artifacts"] = list(self.artefatos)
        return tarefa

    def _mensagem_do_agente(self, texto: str) -> dict[str, Any]:
        mensagem = {
            "messageId": novo_id("msg"),
            "role": "ROLE_AGENT",
            "parts": [{"text": texto}],
            "taskId": self.id,
            "contextId": self.context_id,
        }
        self.historico.append(mensagem)
        return mensagem


class Tarefas:
    """Armazem em memoria. Tasks nao sobrevivem a restart do agente."""

    def __init__(self) -> None:
        self._por_id: dict[str, Tarefa] = {}

    def criar(self, rastro: Rastro, context_id: str | None = None) -> Tarefa:
        tarefa = Tarefa(id=novo_id("task"), context_id=context_id or novo_id("ctx"), rastro=rastro)
        self._por_id[tarefa.id] = tarefa
        log.info("%s criada em %s (trace-id %s)", tarefa.id, _curto(tarefa.estado), rastro.trace_id)
        return tarefa

    def obter(self, tarefa_id: str) -> Tarefa | None:
        return self._por_id.get(tarefa_id)


def _curto(estado: str) -> str:
    return estado.removeprefix("TASK_STATE_")
