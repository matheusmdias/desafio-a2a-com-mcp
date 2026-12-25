"""Propagacao do W3C trace context: do header traceparent do A2A ao _meta do MCP."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(-.*)?$")


@dataclass(frozen=True)
class Rastro:
    trace_id: str
    flags: str = "01"

    def filho(self) -> str:
        """traceparent de um request de saida: o mesmo trace-id, com um span-id novo."""
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-{self.flags}"


def rastro_do_cabecalho(valor: str | None) -> Rastro | None:
    """Le o header traceparent recebido. Valor ausente ou malformado vale como ausente."""
    if not valor:
        return None
    casado = _TRACEPARENT.match(valor.strip().lower())
    if casado is None:
        return None
    versao, trace_id, span_id, flags, resto = casado.groups()
    if versao == "ff" or (versao == "00" and resto) or trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return Rastro(trace_id=trace_id, flags=flags)


def novo_rastro() -> Rastro:
    """Trace novo, para Tasks que chegam sem traceparent: o agente vira a raiz do trace."""
    return Rastro(trace_id=secrets.token_hex(16))
