"""Handlers HTTP compartilhados.

Mantidos fora de ``main`` para poderem ser testados sem importar a aplicação
inteira (e sem fixar configurações globais antes das fixtures de integração).
"""

from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from llm_client import LLMIndisponivelError

logger = logging.getLogger(__name__)


async def handler_llm_indisponivel(
    _request: Request | None, exc: LLMIndisponivelError
) -> JSONResponse:
    """Devolve 503 claro quando a IA falha, em vez de entregar o mock genérico."""
    logger.error("LLM indisponível: %s", exc)
    return JSONResponse(status_code=503, content={"detail": str(exc)})
