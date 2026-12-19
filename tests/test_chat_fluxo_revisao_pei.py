from __future__ import annotations

from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from auth_jwt import verificar_token_jwt
from config import get_settings

from api.routes import chat as chat_route


PEDIDO_ATIVIDADE = (
    "Me ajude com uma atividade para aplicar os conceitos matemáticos de multiplicação"
)


def test_pedido_de_atividade_e_reconhecido_mesmo_sem_criar_ou_gerar():
    assert chat_route._detectar_pedido_atividade_conversa(PEDIDO_ATIVIDADE) is True


def test_nao_quero_alterar_cancela_revisao_em_vez_de_regerar_proposta():
    assert chat_route._classificar_confirmacao_revisao_pei("não quero alterar") == "cancelado"
    assert chat_route._classificar_confirmacao_revisao_pei("Não quero mudar nada") == "cancelado"
    assert chat_route._classificar_confirmacao_revisao_pei("pode manter como está") == "cancelado"


def test_pedido_de_atividade_nao_e_ajuste_de_pei():
    assert chat_route._classificar_confirmacao_revisao_pei(PEDIDO_ATIVIDADE) == "sair"


def test_adaptacao_de_atividade_em_conversa_nao_dispara_escolha_de_template():
    # Mensagem usada pelo teste do analisador: deve seguir o fluxo normal do chat.
    assert (
        chat_route._detectar_pedido_atividade_conversa(
            "Como adaptar atividade de frações para o Lucas?"
        )
        is False
    )
    assert (
        chat_route._detectar_pedido_atividade_conversa(
            "Como adaptar a atividade do Lucas?"
        )
        is False
    )


def test_conversa_comum_nao_e_ajuste_de_pei():
    assert chat_route._classificar_confirmacao_revisao_pei("Olá, tudo bem?") == "sair"


def test_ajuste_real_continua_sendo_ajuste():
    assert (
        chat_route._classificar_confirmacao_revisao_pei(
            "Troque a seção 2 para incluir apoio visual passo a passo"
        )
        == "ajuste"
    )


def test_documento_continua_gerando_documento():
    assert chat_route._classificar_confirmacao_revisao_pei("documento") == "gerar_documento"


PEDIDO_ATIVIDADE_HELICES = (
    "Preciso adaptar a atividade de multiplicação que apliquei à turma para o João. "
    "Ele tem dificuldade com o conceito e se distrai em tarefas longas, mas é fascinado por hélices. "
    "Gostaria de usar as hélices para introduzir a multiplicação. "
    "Pode sugerir uma atividade que mantenha o mesmo objetivo da turma?"
)


def test_pedido_de_atividade_com_tarefas_nao_vira_ajuste_de_pei():
    assert chat_route._parece_ajuste_proposta_pei(PEDIDO_ATIVIDADE_HELICES) is False


def test_tarefa_nao_e_confundido_com_verbo_de_edicao():
    assert chat_route._parece_ajuste_proposta_pei("A tarefa tem um objetivo claro.") is False
    assert chat_route._detectar_pedido_revisao_pei("A tarefa tem um objetivo claro.") is False


def test_ajuste_real_de_pei_continua_sendo_ajuste():
    assert (
        chat_route._parece_ajuste_proposta_pei(
            "Ajuste a seção 2 para incluir apoio visual."
        )
        is True
    )
    assert (
        chat_route._detectar_pedido_revisao_pei(
            "Altere a resposta 2 do PEI de Matemática."
        )
        is True
    )


PEDIDO_OPCOES_INSTRUMENTOS = (
    "quero mudar a de instrumentos de acompanhamento, "
    "sera que voce pode me dar opcoes possiveis para troca"
)


def test_campo_de_pei_com_verbo_de_edicao_e_revisao():
    assert chat_route._detectar_pedido_revisao_pei(PEDIDO_OPCOES_INSTRUMENTOS) is True
    assert chat_route._parece_ajuste_proposta_pei(PEDIDO_OPCOES_INSTRUMENTOS) is True
    assert chat_route._pedido_revisao_especifica(PEDIDO_OPCOES_INSTRUMENTOS) is True


def test_selecao_de_opcao_pendente_e_ajuste_e_nao_saida():
    for mensagem in (
        "quero mudar entao para a 2",
        "pode ser a opção 2",
        "vou de 2",
        "2",
    ):
        assert (
            chat_route._classificar_confirmacao_revisao_pei(mensagem) == "ajuste"
        ), mensagem
    # Conversa comum continua saindo do fluxo.
    assert chat_route._classificar_confirmacao_revisao_pei("Olá, tudo bem?") == "sair"


def test_pergunta_generica_sobre_mudar_pei_nao_e_pedido_especifico():
    assert (
        chat_route._pedido_revisao_especifica(
            "queria mudar o pei agora, sera que consigo?"
        )
        is False
    )
    assert chat_route._pedido_revisao_especifica("Posso mudar o PEI?") is False
    assert (
        chat_route._pedido_revisao_especifica(
            "Troque a seção 2 para incluir apoio visual."
        )
        is True
    )
    assert (
        chat_route._pedido_revisao_especifica(
            "Ajuste a resposta 6 do PEI de Matemática."
        )
        is True
    )


def test_componente_revisao_nao_inventa_lingua_portuguesa():
    # Usa o componente do PEI real
    assert (
        chat_route._resolver_componente_revisao(
            tags=["Matemática"],
            mensagem="queria mudar o pei agora",
            texto_busca="",
            componente_pei="Matemática",
        )
        == "Matemática"
    )
    # Sem PEI detalhado, usa a disciplina do próprio professor
    assert (
        chat_route._resolver_componente_revisao(
            tags=["Matemática"],
            mensagem="queria mudar o pei agora",
            texto_busca="",
            componente_pei="",
        )
        == "Matemática"
    )
    # Sem qualquer referência, não inventa uma disciplina
    assert (
        chat_route._resolver_componente_revisao(
            tags=[],
            mensagem="queria mudar o pei agora",
            texto_busca="",
            componente_pei="",
        )
        == "Componente não informado"
    )


def _fake_aluno_teste() -> SimpleNamespace:
    return SimpleNamespace(
        id_aluno=1,
        nome_aluno="João",
        idade_aluno=9,
        neurodiv_aluno="TDAH",
        desc_aluno="Fascinado por hélices",
        perfil_ia="Perfil TDAH",
        pei_ativo=True,
        pei_feito=True,
        todos_peis_concluidos=True,
        disciplinas_pendentes=[],
        disciplinas_concluidas=[],
        id_turma=None,
    )


async def test_mensagem_de_atividade_em_modo_revisao_nao_cai_na_revisao_do_pei(
    monkeypatch,
):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return "Resposta genérica."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resposta = await client.post(
            "/alunos/1/chat",
            json={
                "mensagem": PEDIDO_ATIVIDADE_HELICES,
                "modo_revisao_pei": True,
                "persistido_pelo_gateway": True,
            },
        )

    assert resposta.status_code == 200
    corpo = resposta.json()["resposta"]
    # Não pode entrar no fluxo de revisão do PEI (que chama o LLM com o meta-prompt)
    assert "O que será alterado no PEI" not in corpo
    assert not any("O que será alterado no PEI" in p for p in prompts_llm)
    # Deve seguir o fluxo de pedido de atividade
    assert corpo == "Resposta genérica."
    assert not resposta.json().get("opcoes_adaptacao")
    assert len(prompts_llm) == 1
    assert PEDIDO_ATIVIDADE_HELICES.replace("João", "estudante") in prompts_llm[0]
    assert "João" not in prompts_llm[0]
    assert "Não peça ao professor que escolha um modelo" in prompts_llm[0]


async def test_pergunta_generica_sobre_mudar_pei_pede_esclarecimento(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return "Resposta genérica."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resposta = await client.post(
            "/alunos/1/chat",
            json={
                "mensagem": "queria mudar o pei agora, sera que consigo?",
                "modo_revisao_pei": True,
                "persistido_pelo_gateway": True,
            },
        )

    assert resposta.status_code == 200
    corpo = resposta.json()["resposta"]
    # Deve pedir o que mudar, sem inventar componente nem propor alteração
    assert "quer mudar" in corpo.lower()
    assert "Língua Portuguesa" not in corpo
    assert prompts_llm == []


async def test_escolha_de_opcao_pendente_aplica_a_opcao_no_prompt(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return "Aplicado à opção 2. Digite documento para gerar o PEI."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    conversa_id = "conv-teste-opcao"
    chave_teste = (1, 1, conversa_id)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES[chave_teste] = {
        "solicitacao": "quero mudar os instrumentos de acompanhamento",
        "proposta": (
            "1. Checklist de micro-etapas\n"
            "2. Fotografia ou captura rápida\n"
            "3. Escala de atenção em emojis"
        ),
        "pei_anterior": "PEI anterior do aluno.",
        "componente": "Matemática",
        "ano_escolar": "3º ano",
        "bimestre": 1,
    }

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resposta = await client.post(
                "/alunos/1/chat",
                json={
                    "mensagem": "quero mudar entao para a 2",
                    "conversa_id": conversa_id,
                    "modo_revisao_pei": True,
                    "persistido_pelo_gateway": True,
                },
            )
    finally:
        chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)

    assert resposta.status_code == 200
    corpo = resposta.json()["resposta"]
    # Não pode cair na pergunta genérica: a escolha da opção é um ajuste concreto.
    assert "Me diga o que você quer mudar" not in corpo
    assert corpo.startswith("Aplicado à opção 2")
    assert len(prompts_llm) == 1
    prompt = prompts_llm[0]
    # O prompt precisa carregar as opções anteriores para saber o que é "opção 2".
    assert "Fotografia ou captura rápida" in prompt
    assert "opção 2" in prompt.lower() or "opcao 2" in prompt.lower()


async def test_pedido_de_opcoes_de_instrumentos_entra_na_revisao_e_guarda_pendencia(
    monkeypatch,
):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    from unittest.mock import AsyncMock
    from api.routes import pei, dashboard_aluno

    async def fake_listar_peis(*_args, **_kwargs):
        return [{"pei_id":"teste", "bimestre":3, "disciplina":"Matemática"}]

    monkeypatch.setattr(chat_route, "obter_pei_detalhe_db", AsyncMock(return_value={"documento_gerado":"Soma de blocos."}))
    monkeypatch.setattr(pei, "_buscar_habilidades_curriculares", lambda *args: [])
    monkeypatch.setattr(pei, "gerar_respostas_gerais_pei", lambda **kw: {i: f"Seção {i}" for i in range(1,5)})
    monkeypatch.setattr(dashboard_aluno, "gerar_contexto_sintetizado_aluno", AsyncMock(return_value=("perfil",None,[],[])))
    gravar = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(chat_route, "salvar_pei_arquivo_db", gravar)

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return (
            "1. Checklist de micro-etapas\n"
            "2. Fotografia ou captura rápida\n"
            "3. Escala de atenção em emojis\n\n"
            "Qual número você prefere?"
        )

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "listar_peis_aluno_db", fake_listar_peis)
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    conversa_id = "conv-teste-instrumentos"
    chave_teste = (1, 1, conversa_id)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resposta = await client.post(
                "/alunos/1/chat",
                json={
                    "mensagem": PEDIDO_OPCOES_INSTRUMENTOS,
                    "conversa_id": conversa_id,
                    "modo_revisao_pei": True,
                    "persistido_pelo_gateway": True,
                },
            )

        assert resposta.status_code == 200
        assert len(prompts_llm) == 1, resposta.json()
        prompt = prompts_llm[0]
        # Entrou na revisão do PEI, não no chat comum.
        assert "instrumentos de acompanhamento" in prompt.lower()
        assert "assistente pedagógico parceiro" not in prompt.lower()
        # Como o professor pediu opções, a revisão deve pedir alternativas numeradas.
        assert "opç" in prompt.lower() or "opc" in prompt.lower()

        pendente = chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.get((1, 1, conversa_id))
        assert isinstance(pendente, dict)
        assert "Fotografia ou captura rápida" in pendente["proposta"]
        assert pendente["componente"] == "Matemática"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pedido = {"mensagem":"documento", "conversa_id":conversa_id, "persistido_pelo_gateway":True}
            falha = await client.post("/alunos/1/chat", json=pedido)
            assert falha.status_code == 503
            gravar.side_effect = None
            sucesso = await client.post("/alunos/1/chat", json=pedido)
            assert sucesso.status_code == 200
            assert "3Bim_" in sucesso.json()["arquivo_nome"]
            assert gravar.await_args.kwargs["periodo_bimestre"] == 3
    finally:
        chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)


async def test_escolha_de_opcao_de_atividade_pendente_nao_vira_revisao_de_pei(
    monkeypatch,
):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return "Ideias de adaptação para a atividade."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    conversa_id = "conv-teste-atividade-opcao"
    chave_teste = (1, 1, conversa_id)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)
    chat_route._PEDIDOS_ATIVIDADE_PENDENTES.pop(chave_teste, None)
    chat_route._PEDIDOS_ATIVIDADE_PENDENTES[chave_teste] = {
        "tema": "atividade de multiplicação com hélices",
        "opcoes": [
            {"id": "tea_rotina_visual"},
            {"id": "tdah_blocos_foco"},
            {"id": "dislexia_leitura_facilitada"},
        ],
    }

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resposta = await client.post(
                "/alunos/1/chat",
                json={
                    "mensagem": "2",
                    "conversa_id": conversa_id,
                    "modo_revisao_pei": True,
                    "persistido_pelo_gateway": True,
                },
            )
    finally:
        chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)
        chat_route._PEDIDOS_ATIVIDADE_PENDENTES.pop(chave_teste, None)

    assert resposta.status_code == 200
    assert len(prompts_llm) == 1, resposta.json()
    prompt = prompts_llm[0]
    # Segue o fluxo de atividade escolhida, não a revisão do PEI.
    assert "Referência selecionada: Missões Curtas com Checklist de Foco" in prompt
    assert "O que será alterado no PEI" not in prompt
    assert "Proposta/opções apresentadas anteriormente" not in prompt


async def test_revisao_de_pei_em_conversa_em_andamento_nao_repete_saudacao(
    monkeypatch,
):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    get_settings.cache_clear()

    prompts_llm: list[str] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno_teste()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [], "disciplinas_pei": []}

    async def fake_gerar_resposta(**kwargs):
        prompts_llm.append(kwargs.get("prompt") or "")
        return (
            "Olá, professor!\n\n"
            "Portfólio digital aplicado. Digite documento para gerar o PEI."
        )

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])
    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta)
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", fake_background)

    conversa_id = "conv-teste-continuidade"
    chave_teste = (1, 1, conversa_id)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)
    chat_route._PEDIDOS_REVISAO_PEI_PENDENTES[chave_teste] = {
        "solicitacao": "quero mudar os instrumentos de acompanhamento",
        "proposta": (
            "1. Checklist de micro-etapas\n"
            "2. Fotografia ou captura rápida\n"
            "3. Portfólio digital de evidências"
        ),
        "pei_anterior": "PEI anterior do aluno.",
        "componente": "Matemática",
        "ano_escolar": "3º ano",
        "bimestre": 1,
    }

    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
        "tags": ["Matemática"],
    }

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            resposta = await client.post(
                "/alunos/1/chat",
                json={
                    "mensagem": "quero o número 3",
                    "conversa_id": conversa_id,
                    "modo_revisao_pei": True,
                    "persistido_pelo_gateway": True,
                    "historico": [
                        {
                            "role": "user",
                            "conteudo": "quero mudar os instrumentos de acompanhamento",
                        },
                        {
                            "role": "assistant",
                            "conteudo": "1. Checklist\n2. Fotografia\n3. Portfólio digital",
                        },
                    ],
                },
            )
    finally:
        chat_route._PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_teste, None)

    assert resposta.status_code == 200
    assert len(prompts_llm) == 1, resposta.json()
    prompt = prompts_llm[0]
    # Conversa em andamento: nada de saudação repetida.
    assert "NÃO use saudações repetitivas" in prompt
    assert "Dê uma breve saudação inicial" not in prompt
    assert "HISTÓRICO DESTA CONVERSA" in prompt
    # E continua aplicando a opção escolhida.
    assert "Portfólio digital de evidências" in prompt
    # Mesmo que o modelo insista, a saudação repetida é removida da resposta.
    corpo = resposta.json()["resposta"]
    assert not corpo.lstrip().lower().startswith("olá")
    assert "Olá, professor" not in corpo
