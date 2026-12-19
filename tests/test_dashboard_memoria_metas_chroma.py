from __future__ import annotations

import asyncio
import json
import os
import types

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("SECRET_KEY", "chave_teste_suficientemente_longa_para_hs256_2026")
os.environ.setdefault("LLM_PROVIDER", "mock")

import api.routes.dashboard_aluno as dash
from api.routes.dashboard_aluno import (
    _normalizar_metas,
    aplicar_feedback_meta_concluida,
    deve_atualizar_memoria_conversa,
)
from schemas import AlunoDB

DOC_SENTINELA = {
    "titulo": "SENTINELA_CHROMA",
    "texto": "CONTEUDO_SENTINELA_123",
    "autor": "x",
    "categoria": "y",
    "citacao_padrao": "z",
    "pagina": 1,
    "similarity": 0.9,
}

ALUNO_EXEMPLO = AlunoDB(
    id_aluno=1,
    nome_aluno="João",
    neurodiv_aluno="TDAH",
    desc_aluno="Atenção fragmentada.",
    idade_aluno=9,
)

METAS_EXEMPLO = [
    {
        "id": "m1",
        "titulo": "Manter foco em atividades divididas em blocos curtos",
        "status": "em_progresso",
    },
    {
        "id": "m2",
        "titulo": "Realizar tarefas com apoio visual e pistas graduais",
        "status": "em_progresso",
    },
    {
        "id": "m3",
        "titulo": "Engajar nas propostas adaptadas com regulação emocional",
        "status": "a_iniciar",
    },
]


def test_reconhece_meta_concluida_mesmo_em_mensagem_curta():
    resposta = "Boa notícia! Vou registrar esse avanço na memória do aluno."
    for msg in (
        "já está fazendo isso",
        "meta concluída",
        "está completo",
        "meta atingida",
        "a meta 2 está completa",
    ):
        assert deve_atualizar_memoria_conversa(msg, resposta) is True, msg


def test_negacao_de_meta_concluida_nao_dispara():
    resposta = "Entendi, ainda há barreiras."
    for msg in ("ainda não está completo", "não está fazendo isso ainda"):
        assert deve_atualizar_memoria_conversa(msg, resposta) is False, msg


def test_marca_meta_explicita_como_atingida_sem_alterar_as_demais():
    novas, marcada = aplicar_feedback_meta_concluida(
        METAS_EXEMPLO, "A meta 2 está completa, ele já faz sozinho."
    )
    assert marcada == "m2"
    assert [m["status"] for m in novas] == ["em_progresso", "atingida", "a_iniciar"]
    assert METAS_EXEMPLO[1]["status"] == "em_progresso"


def test_usa_contexto_da_conversa_para_identificar_a_meta():
    novas, marcada = aplicar_feedback_meta_concluida(
        METAS_EXEMPLO,
        "já está fazendo isso",
        "Professor: hoje ele manteve o foco nos blocos curtos durante a atividade.",
    )
    assert marcada == "m1"
    assert novas[0]["status"] == "atingida"


def test_feedback_sem_meta_identificavel_nao_altera_status():
    novas, marcada = aplicar_feedback_meta_concluida(METAS_EXEMPLO, "já está fazendo isso")
    assert marcada is None
    assert [m["status"] for m in novas] == ["em_progresso", "em_progresso", "a_iniciar"]


def test_negacao_nao_marca_meta_como_atingida():
    novas, marcada = aplicar_feedback_meta_concluida(
        METAS_EXEMPLO, "A meta 2 ainda não está completa."
    )
    assert marcada is None
    assert novas[1]["status"] == "em_progresso"


def test_feedback_geral_nao_marca_unica_meta_em_progresso():
    metas = [
        dict(METAS_EXEMPLO[0]),
        {**METAS_EXEMPLO[1], "status": "atingida"},
        dict(METAS_EXEMPLO[2]),
    ]
    novas, marcada = aplicar_feedback_meta_concluida(
        metas, "Na aula hoje ele adorou a atividade visual e participou bem."
    )
    assert marcada is None
    assert [m["status"] for m in novas] == ["em_progresso", "atingida", "a_iniciar"]


def _preparar_llm_fake(monkeypatch, metas_json=None):
    chamadas: list[dict] = []

    async def fake_gerar(**kwargs):
        chamadas.append(kwargs)
        prompt = kwargs.get("prompt") or ""
        if "indicadores_desenvolvimento" in prompt:
            return json.dumps(
                {
                    "indicadores_desenvolvimento": [
                        {"id": "autonomia", "nivel": 4},
                        {"id": "foco", "nivel": 3},
                        {"id": "regulacao", "nivel": 3},
                        {"id": "engajamento", "nivel": 4},
                    ],
                    "metas_bimestre": metas_json
                    or [
                        {"id": "m1", "titulo": "Meta A", "status": "em_progresso"},
                        {"id": "m2", "titulo": "Meta B", "status": "em_progresso"},
                        {"id": "m3", "titulo": "Meta C", "status": "a_iniciar"},
                    ],
                }
            )
        return "PERFIL CONSOLIDADO"

    monkeypatch.setattr(
        dash, "buscar_documentos_referencia", lambda *a, **k: [dict(DOC_SENTINELA)]
    )
    monkeypatch.setattr(dash, "gerar_resposta_async", fake_gerar)
    monkeypatch.setattr(
        dash, "get_settings", lambda: types.SimpleNamespace(LLM_PROVIDER="groq")
    )
    return chamadas


def test_perfil_recebe_documentos_do_chroma_como_contexto_rag(monkeypatch):
    chamadas = _preparar_llm_fake(monkeypatch)

    asyncio.run(
        dash.gerar_contexto_sintetizado_aluno(
            ALUNO_EXEMPLO,
            historico_conversas="Professor: ele está fazendo isso.",
            contexto_pei="PEI_SENTINELA_456",
            sincronizar_db=False,
        )
    )

    assert chamadas, "nenhuma chamada ao LLM foi registrada"
    perfil = chamadas[0]
    assert "CONTEUDO_SENTINELA_123" in (perfil.get("contexto_rag") or "")


def test_pei_nao_gera_niveis_nem_metas_atingidas(monkeypatch):
    chamadas = _preparar_llm_fake(monkeypatch)
    _, _, indicadores, metas = asyncio.run(dash.gerar_contexto_sintetizado_aluno(
        ALUNO_EXEMPLO, contexto_pei="Objetivo: desenvolver autonomia", sincronizar_db=False,
    ))
    assert len(chamadas) == 1
    assert indicadores == []
    assert metas == []


def test_titulo_longo_e_truncado_em_fim_de_palavra():
    titulo = (
        "Realizar tarefas com apoio visual e pistas graduais para manter a atenção "
        "sustentada durante as atividades de matemática e português ao longo do "
        "bimestre letivo com registros semanais"
    )
    metas = _normalizar_metas(
        [{"id": "m1", "titulo": titulo, "status": "em_progresso"}]
    )
    resultado = metas[0].titulo

    assert len(resultado) <= 143
    assert resultado.endswith("...")
    base = resultado[:-3]
    assert base == titulo[: len(base)]
    assert titulo[len(base)] == " ", "o título foi cortado no meio de uma palavra"


def test_regeracao_preserva_status_atingida_da_mesma_meta(monkeypatch):
    metas_llm = [
        {
            "id": "m1",
            "titulo": "Manter foco em atividades divididas em blocos curtos",
            "status": "em_progresso",
        },
        {
            "id": "m2",
            "titulo": "Realizar tarefas com apoio visual e pistas graduais",
            "status": "em_progresso",
        },
        {
            "id": "m3",
            "titulo": "Engajar nas propostas adaptadas com regulação emocional",
            "status": "a_iniciar",
        },
    ]
    _preparar_llm_fake(monkeypatch, metas_json=metas_llm)
    aluno = ALUNO_EXEMPLO.model_copy(
        update={
            "metas_bimestre": [
                {
                    "id": "m1",
                    "titulo": "Manter foco em atividades divididas em blocos curtos",
                    "status": "atingida",
                }
            ]
        }
    )

    _, _, _, metas = asyncio.run(
        dash.gerar_contexto_sintetizado_aluno(aluno, sincronizar_db=False)
    )

    assert any(
        "foco" in m["titulo"].lower() and m["status"] == "atingida" for m in metas
    )


def test_regeracao_nao_perde_meta_atingida_ausente_da_nova_lista(monkeypatch):
    _preparar_llm_fake(monkeypatch)
    aluno = ALUNO_EXEMPLO.model_copy(
        update={
            "metas_bimestre": [
                {
                    "id": "m9",
                    "titulo": "Pedir ajuda ao professor quando travar",
                    "status": "atingida",
                }
            ]
        }
    )

    _, _, _, metas = asyncio.run(
        dash.gerar_contexto_sintetizado_aluno(aluno, sincronizar_db=False)
    )

    assert any(
        m["titulo"] == "Pedir ajuda ao professor quando travar"
        and m["status"] == "atingida"
        for m in metas
    )


def test_chat_bg_marca_meta_atingida_e_repassa_para_a_sintese(monkeypatch):
    import db_client
    from api.routes import chat

    metas_persistidas: dict = {}
    aluno_recebido_pela_sintese: dict = {}

    async def fake_atualizar(id_aluno, **kwargs):
        metas_persistidas["id_aluno"] = id_aluno
        metas_persistidas["metas"] = kwargs.get("metas_bimestre")
        return {}

    async def fake_sintese(**kwargs):
        aluno_recebido_pela_sintese["aluno"] = kwargs["aluno"]
        return ("perfil", True, [], [])

    monkeypatch.setattr(db_client, "atualizar_descricao_aluno", fake_atualizar)
    monkeypatch.setattr(dash, "gerar_contexto_sintetizado_aluno", fake_sintese)

    aluno = ALUNO_EXEMPLO.model_copy(
        update={"metas_bimestre": [dict(m) for m in METAS_EXEMPLO]}
    )

    asyncio.run(
        chat._executar_pos_processamento_chat_bg(
            id_aluno=1,
            conversa_id="con_teste",
            aluno=aluno,
            msg_segura="A meta 2 está completa, ele já faz sozinho.",
            resposta_ia="Ótimo, registrei o avanço.",
            titulo_resumo="meta",
            historico_conversa="",
            anexos_recebidos=[],
            anexos_resposta=[],
            persistido_pelo_gateway=True,
            deve_atualizar_memoria=True,
            indexar_relato_vetor=False,
            token_jwt=None,
        )
    )

    assert metas_persistidas["metas"][1]["status"] == "atingida"
    assert aluno_recebido_pela_sintese["aluno"].metas_bimestre[1]["status"] == "atingida"


def test_cliente_chroma_inicializa_uma_vez_por_diretorio(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from memoria import chroma_client
    import time
    aberturas = []
    def abrir(path):
        time.sleep(.03)
        aberturas.append(path)
        return object()
    monkeypatch.setattr(chroma_client.chromadb, "PersistentClient", abrir)
    with ThreadPoolExecutor(max_workers=8) as pool:
        clientes = list(pool.map(chroma_client.obter_cliente_chroma, [str(tmp_path)] * 8))
    assert len(aberturas) == 1
    assert all(c is clientes[0] for c in clientes)
    assert chroma_client.obter_cliente_chroma(str(tmp_path/"outro")) is not clientes[0]


def test_meta_nao_muda_por_pergunta_negacao_ou_conquista_sem_relacao():
    metas = [{"id":"m1", "titulo":"Ler frases curtas", "status":"em_progresso"}]
    for frase in ("A meta 1 está completa?", "Ele não atingiu a meta 1.",
                  "Ele já faz sozinho a contagem de blocos.", "A meta 1 está quase completa."):
        novas, alvo = aplicar_feedback_meta_concluida(metas, frase)
        assert alvo is None and novas == metas, frase
