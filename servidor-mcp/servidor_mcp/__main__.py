"""Sobe o servidor MCP em Streamable HTTP: `python -m servidor_mcp`.

Variaveis de ambiente:
    REQUEST_STATE_SECRET  obrigatoria, no minimo 32 bytes (hex de secrets.token_hex(32))
    MCP_HOST              padrao 127.0.0.1
    MCP_PORT              padrao 7301
    DADOS_DIR             padrao <raiz do repositorio>/dados
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import uvicorn

from .dominio import Agenda, carregar_politica
from .registro import RegistroDeRequests
from .servidor import NOME_DO_SERVIDOR, VALIDADE_DO_REQUEST_STATE, criar_servidor

RAIZ_DO_REPOSITORIO = Path(__file__).resolve().parents[2]
CAMINHO_MCP = "/mcp"
GERAR_SEGREDO = 'python3 -c "import secrets; print(secrets.token_hex(32))"'


def main() -> None:
    configurar_log()
    segredo = ler_segredo()
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    porta = int(os.environ.get("MCP_PORT", "7301"))
    dados = Path(os.environ.get("DADOS_DIR", RAIZ_DO_REPOSITORIO / "dados"))

    servidor = criar_servidor(Agenda.carregar(dados), carregar_politica(dados / "politica-de-uso.md"), segredo)
    app = RegistroDeRequests(
        servidor.streamable_http_app(
            streamable_http_path=CAMINHO_MCP,
            json_response=True,
            stateless_http=True,
            host=host,
        )
    )
    logging.getLogger("servidor-mcp").info(
        "%s ouvindo em http://%s:%d%s (requestState valido por %d min)",
        NOME_DO_SERVIDOR,
        host,
        porta,
        CAMINHO_MCP,
        VALIDADE_DO_REQUEST_STATE.total_seconds() // 60,
    )
    uvicorn.run(app, host=host, port=porta, log_config=None, access_log=False)


def configurar_log() -> None:
    # stderr no lugar do logging do protocolo (depreciado na revisao 2026-07-28).
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("uvicorn").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)


def ler_segredo() -> bytes:
    """Chave de integridade do requestState. Vem do ambiente, nunca do codigo."""
    bruto = os.environ.get("REQUEST_STATE_SECRET", "").strip()
    if not bruto:
        sys.exit(f"REQUEST_STATE_SECRET nao definida. Gere com {GERAR_SEGREDO} e exporte antes de subir.")
    try:
        segredo = bytes.fromhex(bruto)
    except ValueError:
        segredo = bruto.encode("utf-8")
    if len(segredo) < 32:
        sys.exit(
            f"REQUEST_STATE_SECRET tem {len(segredo)} bytes; o minimo sao 32 bytes de aleatoriedade. "
            f"Gere com {GERAR_SEGREDO}."
        )
    return segredo


if __name__ == "__main__":
    main()
