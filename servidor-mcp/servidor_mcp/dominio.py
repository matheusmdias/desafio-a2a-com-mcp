"""Regras de sala: o dominio deliberadamente pequeno do desafio.

Nada aqui conhece MCP. As salas e as reservas iniciais vem de dados/, as
reservas novas vivem so na memoria do processo, e as mensagens de erro sao as
do enunciado, porque o validador compara o texto exato.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

FUSO_DA_POLITICA = timezone(timedelta(hours=-3))  # horario de Sao Paulo
ABERTURA = (8, 0)
FECHAMENTO = (20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_DE_ALTERNATIVAS = 3

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


class RegraViolada(Exception):
    """Pedido recusado por regra de negocio. A mensagem vai literalmente ao cliente."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: tuple[str, ...]


@dataclass(frozen=True)
class Intervalo:
    inicio: datetime
    fim: datetime

    def sobrepoe(self, outro: Intervalo) -> bool:
        # Intervalos semiabertos: 14h-15h e 15h-16h nao conflitam.
        return self.inicio < outro.fim and outro.inicio < self.fim


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str

    @property
    def intervalo(self) -> Intervalo:
        return Intervalo(ler_data(self.inicio), ler_data(self.fim))


@dataclass(frozen=True)
class Politica:
    versao: str
    texto: str


def ler_data(valor: str) -> datetime:
    """Le um ISO 8601. Sem fuso explicito, vale o fuso da politica (-03:00)."""
    try:
        data = datetime.fromisoformat(valor)
    except (TypeError, ValueError):
        raise RegraViolada(f"Data invalida: {valor!r} nao esta no formato ISO 8601") from None
    return data if data.tzinfo is not None else data.replace(tzinfo=FUSO_DA_POLITICA)


def carregar_politica(arquivo: Path) -> Politica:
    texto = arquivo.read_text(encoding="utf-8")
    primeira_linha = texto.splitlines()[0] if texto else ""
    chave, _, versao = primeira_linha.partition(":")
    if chave.strip() != "versao" or not versao.strip():
        raise ValueError(f"{arquivo} deveria comecar com 'versao: <valor>', comecou com {primeira_linha!r}")
    return Politica(versao=versao.strip(), texto=texto)


class Agenda:
    """Salas fixas e reservas em memoria. Reservas criadas nao sobrevivem a restart."""

    def __init__(self, salas: list[Sala], reservas: list[Reserva]) -> None:
        self._salas = {sala.id: sala for sala in salas}
        self._reservas = list(reservas)
        numeros = [int(r.id.rsplit("-", 1)[1]) for r in reservas if r.id.rsplit("-", 1)[-1].isdigit()]
        self._proximo_numero = max(numeros, default=0) + 1

    @classmethod
    def carregar(cls, pasta_de_dados: Path) -> Agenda:
        salas = json.loads((pasta_de_dados / "salas.json").read_text(encoding="utf-8"))
        reservas = json.loads((pasta_de_dados / "reservas.json").read_text(encoding="utf-8"))
        return cls(
            salas=[Sala(s["id"], s["nome"], int(s["capacidade"]), tuple(s["recursos"])) for s in salas],
            reservas=[Reserva(r["id"], r["sala"], r["inicio"], r["fim"], r["responsavel"]) for r in reservas],
        )

    def salas(self) -> list[Sala]:
        return list(self._salas.values())

    def sala(self, sala_id: str) -> Sala:
        sala = self._salas.get(sala_id)
        if sala is None:
            raise RegraViolada(f"Sala inexistente: {sala_id}")
        return sala

    def validar(self, sala_id: str, inicio: str, fim: str) -> tuple[Sala, Intervalo]:
        """Aplica as regras da politica na ordem: sala, intervalo, janela, duracao."""
        sala = self.sala(sala_id)
        intervalo = Intervalo(ler_data(inicio), ler_data(fim))
        if intervalo.fim <= intervalo.inicio:
            raise RegraViolada(ERRO_INTERVALO)
        if not _dentro_da_janela(intervalo):
            raise RegraViolada(ERRO_JANELA)
        if intervalo.fim - intervalo.inicio > DURACAO_MAXIMA:
            raise RegraViolada(ERRO_DURACAO)
        return sala, intervalo

    def conflitos(self, sala_id: str, intervalo: Intervalo) -> list[Reserva]:
        return [r for r in self._reservas if r.sala == sala_id and r.intervalo.sobrepoe(intervalo)]

    def alternativas(self, pedida: Sala, intervalo: Intervalo) -> list[str]:
        """Salas livres no intervalo com capacidade >= a pedida: capacidade crescente, depois id."""
        livres = [
            sala
            for sala in self._salas.values()
            if sala.id != pedida.id and sala.capacidade >= pedida.capacidade and not self.conflitos(sala.id, intervalo)
        ]
        livres.sort(key=lambda sala: (sala.capacidade, sala.id))
        return [sala.id for sala in livres[:MAXIMO_DE_ALTERNATIVAS]]

    def reservar(self, sala_id: str, inicio: str, fim: str, responsavel: str) -> Reserva:
        """Grava a reserva. Quem chama ja validou a politica e conferiu que a sala esta livre."""
        reserva = Reserva(f"res-{self._proximo_numero:04d}", sala_id, inicio, fim, responsavel)
        self._proximo_numero += 1
        self._reservas.append(reserva)
        return reserva


def _dentro_da_janela(intervalo: Intervalo) -> bool:
    inicio = intervalo.inicio.astimezone(FUSO_DA_POLITICA)
    fim = intervalo.fim.astimezone(FUSO_DA_POLITICA)
    abertura = inicio.replace(hour=ABERTURA[0], minute=ABERTURA[1], second=0, microsecond=0)
    fechamento = inicio.replace(hour=FECHAMENTO[0], minute=FECHAMENTO[1], second=0, microsecond=0)
    # Comparar o fim com o fechamento do dia do inicio tambem recusa reservas que viram a noite.
    return abertura <= inicio and fim <= fechamento
