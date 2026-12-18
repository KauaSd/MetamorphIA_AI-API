"""Módulo de persistência e gerenciamento do banco vetorial ChromaDB.

Restrito exclusivamente aos documentos científicos e legais de referência
(DUA, Decreto 12.686, Guias WWC). Dados e memória de estudantes ficam
exclusivamente no banco relacional (API-DB) e no Supabase Storage.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from threading import Lock
from pathlib import Path
from typing import Optional

import chromadb
from config import get_settings

logger = logging.getLogger(__name__)


def verificar_acervo_documentos(persist_directory: Optional[str] = None) -> int:
    """Confere se o ChromaDB tem documentos e grita no log quando o RAG está vazio."""
    try:
        total = obter_colecao_documentos(persist_directory).count()
        if total == 0:
            logger.warning(
                "ChromaDB vazio em %s: nenhum documento de referência será usado pelo RAG.",
                persist_directory or get_settings().CHROMA_PATH,
            )
        else:
            logger.info("ChromaDB com %s documentos de referência disponíveis.", total)
        return total
    except Exception as exc:
        logger.warning("Não foi possível verificar o acervo do ChromaDB: %s", exc)
        return -1


_abertura = Lock()


@lru_cache(maxsize=4)
def _abrir_cliente(caminho: Path):
    caminho.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(caminho))


def obter_cliente_chroma(persist_directory: Optional[str] = None) -> chromadb.PersistentClient:
    """Evita inicializações concorrentes do mesmo acervo dentro do processo."""
    caminho = Path(persist_directory or get_settings().CHROMA_PATH).resolve()
    with _abertura:
        return _abrir_cliente(caminho)


def obter_colecao_documentos(persist_directory: Optional[str] = None):
    """Retorna a coleção contendo os chunks dos PDFs de referência (DUA, Leis, WWC)."""
    settings = get_settings()
    cliente = obter_cliente_chroma(persist_directory)
    return cliente.get_or_create_collection(
        name=settings.CHROMA_COLLECTION_DOCS,
        metadata={"hnsw:space": "cosine", "tipo": "documentos_referencia"},
    )


def descartar_colecao_memoria_legada(persist_directory: Optional[str] = None) -> None:
    """Remove eventual coleção legada de memória de alunos caso exista em disco."""
    settings = get_settings()
    nome_legado = getattr(settings, "CHROMA_COLLECTION_MEMORIA", "metamorphia_memoria")
    if not nome_legado or nome_legado == settings.CHROMA_COLLECTION_DOCS:
        return
    try:
        cliente = obter_cliente_chroma(persist_directory)
        nomes = [
            c if isinstance(c, str) else getattr(c, "name", "")
            for c in cliente.list_collections()
        ]
        if nome_legado in nomes:
            cliente.delete_collection(name=nome_legado)
    except Exception:
        pass


def get_chroma_client(persist_directory: Optional[str] = None) -> chromadb.PersistentClient:
    return obter_cliente_chroma(persist_directory)
