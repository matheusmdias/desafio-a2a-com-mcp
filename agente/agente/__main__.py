"""Sobe o agente A2A: `python -m agente`.

Variaveis de ambiente:
    AGENTE_HOST         padrao 127.0.0.1
    AGENTE_PORT         padrao 7300
    AGENTE_URL_PUBLICA  URL anunciada no Agent Card, padrao http://127.0.0.1:<porta>
    MCP_URL             endpoint do servidor MCP, padrao http://127.0.0.1:7301/mcp
"""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from .a2a import CAMINHO_DO_CARD, CAMINHO_JSONRPC, criar_app


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s.%(msecs)03d %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    for barulhento in ("uvicorn", "uvicorn.error", "httpx2", "httpcore2", "mcp"):
        logging.getLogger(barulhento).setLevel(logging.WARNING)

    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    porta = int(os.environ.get("AGENTE_PORT", "7300"))
    url_publica = os.environ.get("AGENTE_URL_PUBLICA", f"http://127.0.0.1:{porta}")
    url_mcp = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

    logging.getLogger("agente").info(
        "agente A2A ouvindo em http://%s:%d (card em %s, JSON-RPC em %s); servidor MCP em %s",
        host,
        porta,
        CAMINHO_DO_CARD,
        CAMINHO_JSONRPC,
        url_mcp,
    )
    uvicorn.run(
        criar_app(url_mcp=url_mcp, url_publica=url_publica), host=host, port=porta, log_config=None, access_log=False
    )


if __name__ == "__main__":
    main()
