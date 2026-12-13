"""Módulo de consultas semânticas aos documentos oficiais no ChromaDB.

O ChromaDB é utilizado exclusivamente para recuperar trechos destilados dos
PDFs científicos e legais de referência (DUA, Decreto 12.686, WWC).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from memoria.chroma_client import obter_colecao_documentos

logger = logging.getLogger(__name__)


def montar_bloco_documentos_referencia(fontes_docs: list[dict[str, Any]]) -> str:
    """Formata os trechos do ChromaDB para entrarem de fato no contexto do modelo."""
    from guardrails import sanitizar_dados_sensiveis

    linhas: list[str] = []
    vistos: set[str] = set()
    for doc in fontes_docs or []:
        texto = str(doc.get("texto") or "").strip()
        if not texto:
            continue
        titulo = str(
            doc.get("titulo") or doc.get("source") or "Documento de Referência"
        ).strip()
        chave = texto
        if chave in vistos:
            continue
        vistos.add(chave)
        texto_seguro, _ = sanitizar_dados_sensiveis(texto)
        pagina = doc.get("pagina")
        rotulo = f"{titulo} (p. {pagina})" if pagina else titulo
        linhas.append(f"[{rotulo}]: {texto_seguro}")
    if not linhas:
        return ""
    return "DOCUMENTOS DE REFERÊNCIA (ChromaDB):\n" + "\n".join(linhas)


def ano_inicial(texto: str) -> int | None:
    ano = re.search(r"\b([1-5])\s*[º°oaª]?\s*(?:ano|série|serie)\b", texto, re.I)
    if ano:
        return int(ano[1])
    for numero, ordinal in enumerate(("primeiro", "segundo", "terceiro", "quarto", "quinto"), 1):
        if re.search(rf"\b{ordinal} ano\b", texto, re.I):
            return numero
    return None


def _filtro_documentos(query: str) -> dict[str, Any]:
    ano = ano_inicial(query)
    excluidos = ["estrategias-educacionais-ensino-medio-tdah_ifsp_2024.pdf", "curriculo-paulista-ef.pdf"]
    if ano in (4, 5):
        excluidos.append("wwc-compreensao-leitora.pdf")
    gerais = {"source": {"$nin": excluidos}}
    if not ano:
        return gerais
    return {"$or": [gerais, {"$and": [{"source": "curriculo-paulista-ef.pdf"}, {"ano": ano}]}]}


def buscar_documentos_referencia(
    query: str,
    n_results: int = 4,
    persist_dir: Optional[str] = None,
    *,
    filtro: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Busca trechos dos documentos oficiais e científicos (DUA, Decreto 12.686, WWC).

    Retorna lista de dicionários contendo o texto, título, autor, citação padrão e página.
    """
    if not query or not query.strip():
        return []

    from guardrails import sanitizar_dados_sensiveis

    query_limpa, _ = sanitizar_dados_sensiveis(query)

    colecao = None
    try:
        colecao = obter_colecao_documentos(persist_dir)
        total = colecao.count()
    except Exception as exc:
        logger.warning(
            "Falha ao abrir a coleção de documentos do ChromaDB: %s", exc, exc_info=True
        )
        return []
    if total == 0:
        return []

    limite = min(n_results, total)
    try:
        resultado = colecao.query(
            query_texts=[query_limpa],
            n_results=limite,
            where=filtro or _filtro_documentos(query_limpa),
        )
    except Exception as exc:
        logger.warning(
            "Falha ao consultar o ChromaDB (n_results=%s): %s", limite, exc, exc_info=True
        )
        return []

    documentos = resultado.get("documents", [[]])[0]
    metadados = resultado.get("metadatas", [[]])[0]

    trechos_recuperados: list[dict[str, Any]] = []
    for i in range(len(documentos)):
        meta = metadados[i] if i < len(metadados) else {}
        trechos_recuperados.append(
            {
                "texto": documentos[i],
                "source": meta.get("source", ""),
                "titulo": meta.get("titulo", "Documento de Referência"),
                "autor": meta.get("autor", "MetamorphIA"),
                "categoria": meta.get("categoria", "Pedagogia Inclusiva"),
                "citacao_padrao": meta.get("citacao_padrao", meta.get("source", "")),
                "pagina": meta.get("pagina", 1),
                "url": meta.get("url", ""),
                "similarity": float(meta.get("similarity", 0.0)),
            }
        )

    return trechos_recuperados
