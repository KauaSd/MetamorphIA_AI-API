from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from auth_jwt import verificar_token_jwt
from config import get_settings


def test_bloco_documentos_inclui_chunks_diferentes_do_mesmo_arquivo():
    from api.routes.chat import _montar_bloco_documentos_referencia

    bloco = _montar_bloco_documentos_referencia(
        [
            {"texto": "Chunk A sobre DUA.", "titulo": "DUA 3.0", "source": "dua.pdf"},
            {"texto": "Chunk B sobre DUA.", "titulo": "DUA 3.0", "source": "dua.pdf"},
            {"texto": "Chunk A sobre DUA.", "titulo": "DUA 3.0", "source": "dua.pdf"},
        ]
    )

    assert "Chunk A sobre DUA." in bloco
    assert "Chunk B sobre DUA." in bloco
    assert bloco.count("Chunk A sobre DUA.") == 1


@pytest.fixture(autouse=True)
def _configuracao_limpa():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _fake_aluno() -> SimpleNamespace:
    return SimpleNamespace(
        id_aluno=1,
        nome_aluno="Lucas",
        idade_aluno=10,
        neurodiv_aluno="TEA",
        desc_aluno="Gosta de trens",
        perfil_ia="Perfil TEA",
        pei_ativo=True,
        pei_feito=True,
        todos_peis_concluidos=True,
        disciplinas_pendentes=[],
        disciplinas_concluidas=[],
        id_turma=None,
    )


async def test_conversa_existente_ainda_busca_e_envia_documentos_ao_modelo(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("ENABLE_MOCK_ROUTES", "false")
    get_settings.cache_clear()

    from api.routes import chat as chat_route

    chamadas_docs: list[dict] = []
    contextos_recebidos: list[str | None] = []

    async def fake_obter_aluno(_id_aluno, token=None):
        return _fake_aluno()

    async def fake_obter_mensagens(*_args, **_kwargs):
        return [{"role": "user", "conteudo": "Estávamos falando de frações."}]

    async def fake_vetores(*_args, **_kwargs):
        return {"trechos": [
            {"texto":"Com apoio de blocos.", "origem":"relato_chat", "registrado_em":"2025-10-01T10:00:00Z"},
            {"texto":"Já conta sem os blocos.", "origem":"relato_chat", "registrado_em":"2026-03-02T11:00:00Z"},
        ], "disciplinas_pei": []}

    def fake_buscar_docs(query: str, n_results: int = 4):
        chamadas_docs.append({"query": query, "n_results": n_results})
        return [
            {
                "texto": "Ofereça representação visual e material concreto antes da abstração.",
                "titulo": "DUA 3.0",
                "source": "dua.pdf",
                "pagina": 12,
            }
        ]

    async def fake_gerar_resposta(**kwargs):
        contextos_recebidos.append(kwargs.get("contexto_rag"))
        return "Resposta com apoio do documento."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", fake_buscar_docs)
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
    }

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resposta = await client.post(
            "/alunos/1/chat",
            json={
                "mensagem": "Explique melhor a estratégia com material concreto.",
                "conversa_id": "conv-existente",
            },
        )

    assert resposta.status_code == 200
    assert len(chamadas_docs) == 1
    assert chamadas_docs[0]["n_results"] >= 4
    assert contextos_recebidos
    contexto = contextos_recebidos[0] or ""
    assert "DOCUMENTOS DE REFERÊNCIA" in contexto
    assert "DUA 3.0" in contexto
    assert contexto.index("2026-03-02") < contexto.index("2025-10-01")
    assert "representação visual e material concreto" in contexto


async def test_serie_da_turma_enriquece_busca_vetorial_e_prompt(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("ENABLE_MOCK_ROUTES", "false")
    get_settings.cache_clear()

    from api.routes import chat as chat_route

    consultas_vetoriais: list[str] = []
    prompts_recebidos: list[str] = []
    estilos = []

    async def fake_obter_aluno(_id_aluno, token=None):
        aluno = _fake_aluno()
        aluno.id_turma = 8
        return aluno

    async def fake_obter_turma(_id_turma, token=None, **_kwargs):
        return SimpleNamespace(
            id_turma=8,
            nome_turma="3º ano A - Manhã",
            serie_ano="3º ano",
            disciplinas=["Matemática"],
        )

    async def fake_obter_mensagens(*_args, **_kwargs):
        return [
            {"role": "user", "conteudo": "Como ensinar derivada e integrais?"},
            {"role": "user", "conteudo": "Crie um jogo em Python."},
            {"role": "user", "conteudo": "Estávamos falando de multiplicação."},
        ]

    async def fake_vetores(*_args, **kwargs):
        consultas_vetoriais.append(kwargs.get("query", ""))
        return {"trechos": [], "disciplinas_pei": []}

    def fake_buscar_docs(query: str, n_results: int = 4):
        return []

    async def fake_gerar_resposta(**kwargs):
        if kwargs["prompt"].endswith("Como avaliar a contagem com blocos?"):
            if "REVISÃO DE QUALIDADE" in kwargs["system_prompt"]:
                raise TimeoutError()
            return "O olhar confirma que ele sabe contar."
        if kwargs["prompt"].endswith("Como avaliar a contagem de peças?"):
            if "REVISÃO DE QUALIDADE" in kwargs["system_prompt"]:
                return "Peça três peças e observe se ele separa a quantidade pedida."
            return "Se ele acompanhar o seu apontar com o olhar, isso já indica uma compreensão importante."
        if kwargs["prompt"].endswith("A carinha triste mostra que não aprendeu a contar?"):
            return "A carinha triste indica que ele não aprendeu a contar."
        if kwargs["prompt"].endswith("Como adaptar a contagem em três passos?"):
            return "🎯 **Contagem**\n\n1️⃣ Conte 1️⃣ → 2️⃣ → 3️⃣.\n2️⃣ Compare 3 × 2 e 5 + 1. 👩🏽‍🏫\n3️⃣ Faça uma pausa. ✨"
        if kwargs["prompt"] == "Ela conseguiu com uma pista.":
            return "Que vitória maravilhosa! Ela já domina tudo sozinha!"
        estilos.append(kwargs["system_prompt"])
        prompts_recebidos.append(kwargs.get("prompt", ""))
        return "Resposta."

    async def fake_background(**_kwargs):
        return None

    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_turma", fake_obter_turma)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", fake_vetores)
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", fake_buscar_docs)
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
    }

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resposta = await client.post(
            "/alunos/1/chat",
            json={
                "mensagem": "Como explicar multiplicação com hélices?",
                "conversa_id": "conv-serie",
            },
        )

    assert resposta.status_code == 200
    assert consultas_vetoriais
    assert consultas_vetoriais[0].startswith("3º ano")
    assert "Como explicar multiplicação com hélices?" in consultas_vetoriais[0]
    assert prompts_recebidos
    assert "Série/Ano Escolar: 3º ano" in prompts_recebidos[0]
    assert "derivada e integrais" not in prompts_recebidos[0]
    assert "jogo em Python" not in prompts_recebidos[0]
    assert "Estávamos falando de multiplicação." in prompts_recebidos[0]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for mensagem in [
            "Oii, pode me ajudar com contagem?",
            "Bom dia! Como adaptar a leitura?",
            "Obrigada! Como avaliar a leitura?",
            "Crie uma atividade de multiplicação com hélices.",
            "E se eu só tiver papel na aula?",
        ]:
            r = await client.post("/alunos/1/chat", json={"mensagem":mensagem, "conversa_id":"conv-serie"})
            assert r.status_code == 200
            assert not r.json().get("opcoes_adaptacao")
            assert r.json()["resposta"] == "Resposta."
            assert mensagem in prompts_recebidos[-1]
            assert "sinal observável" in prompts_recebidos[-1]
            assert "hipótese pedagógica" in prompts_recebidos[-1]
            assert "materiais disponíveis" in prompts_recebidos[-1]
            assert "contato visual" in prompts_recebidos[-1]
            assert "conduzir a mão" in prompts_recebidos[-1]
        assert "papel em branco" in estilos[-1]
        assert "até 60 palavras" in estilos[-1]
        for pedido in [
            "Como analisar por que ele erra ao contar na aula de Matemática?",
            "Explique com detalhes como adaptar a atividade de multiplicação.",
            "Quais duas alternativas para ensinar multiplicação e quando usar cada uma?",
        ]:
            r = await client.post("/alunos/1/chat",json={"mensagem":pedido,"conversa_id":"conv-serie"})
            assert r.json()["resposta"] == "Resposta."
            assert "até 60 palavras" not in estilos[-1]
            assert "papel em branco" not in estilos[-1]
            assert prompts_recebidos[-1].rstrip().endswith(pedido)
        assert "quando usar cada uma" in estilos[-1]
        for pedido, instrucao in [
            ("Resuma em uma frase como adaptar a contagem.", "uma única frase"),
            ("Ele conseguiu hoje sem a minha ajuda!", "acolha o relato"),
            ("E se ela continuar escolhendo a primeira?", "não repita a estratégia"),
        ]:
            r = await client.post("/alunos/1/chat", json={"mensagem":pedido, "conversa_id":"conv-serie"})
            assert r.json()["resposta"] == "Resposta."
            assert instrucao in estilos[-1]
            if pedido.startswith("Ele conseguiu"):
                assert prompts_recebidos[-1] == pedido
            assert "100 a 170 palavras" not in prompts_recebidos[-1]
        relato = await client.post("/alunos/1/chat", json={
            "mensagem":"Ela conseguiu com uma pista.", "conversa_id":"conv-serie",
        })
        texto = relato.json()["resposta"].lower()
        assert "pista" in texto
        assert not any(t in texto for t in ("vitória", "maravilhosa", "domina", "sozinha", "!"))
        passos = await client.post("/alunos/1/chat", json={
            "mensagem":"Como adaptar a contagem em três passos?", "conversa_id":"conv-serie",
        })
        assert passos.json()["resposta"] == (
            "**Contagem**\n\n1. Conte 1 → 2 → 3.\n2. Compare 3 × 2 e 5 + 1.\n3. Faça uma pausa."
        )
        for pergunta, esperado in [
            ("Como avaliar a contagem de peças?", "separa a quantidade"),
            ("Como avaliar a contagem com blocos?", "não permite concluir"),
            ("A carinha triste mostra que não aprendeu a contar?", "não permite concluir"),
        ]:
            aval = await client.post("/alunos/1/chat", json={"mensagem":pergunta, "conversa_id":"conv-serie"})
            assert esperado in aval.json()["resposta"]
        modelos = await client.post("/alunos/1/chat", json={
            "mensagem":"Mostre modelos para adaptar a atividade de matemática.",
            "modo_adaptacao":"template", "conversa_id":"conv-modelos",
        })
        assert modelos.status_code == 200
        assert modelos.json()["opcoes_adaptacao"]


def test_gemini_separa_instrucoes_do_texto_do_professor(monkeypatch):
    import llm_client
    chamadas = []
    def gerar(**dados):
        chamadas.append(dados)
        return SimpleNamespace(text="ok")
    cliente = SimpleNamespace(models=SimpleNamespace(generate_content=gerar))
    monkeypatch.setattr(llm_client, "genai", SimpleNamespace(Client=lambda **kw: cliente))
    monkeypatch.setattr(llm_client, "_aguardar_cota_gemini", lambda: None)
    llm_client._gerar_via_gemini("Só tenho papel.", "teste", "teste", system_prompt="Respeite os materiais.")
    assert chamadas[0]["contents"] == "Só tenho papel."
    assert chamadas[0]["config"]["system_instruction"] == "Respeite os materiais."


@pytest.mark.parametrize("mensagem", [
    "oii", " OIII!!! ", "Olá, tudo bem?", "Oi 👋🏽", "bom dia!", "Boa tarde",
    "Boa noite!", "E aí?", "oi, bom dia!", "👋", "Olaaa", "oii, pode me ajudar?", "Olá 😊", "Bom dia, tudo certo?",
])
async def test_saudacao_isolada_nao_inicia_atividade(monkeypatch, mensagem):
    from api.routes import chat
    from unittest.mock import AsyncMock, Mock

    aluno = _fake_aluno()
    aluno.perfil_ia = "Gosta de hélices. Trabalhar contagem até cinco."
    monkeypatch.setattr(chat, "obter_aluno", AsyncMock(return_value=aluno))
    gravar = AsyncMock()
    monkeypatch.setattr(chat, "registrar_turno_conversa_db", gravar)
    buscas = {
        "obter_mensagens_conversa_db": AsyncMock(return_value=[]),
        "buscar_contexto_vetorial_aluno": AsyncMock(return_value={"trechos":[]}),
        "buscar_documentos_referencia": Mock(return_value=[]),
        "gerar_resposta_async": AsyncMock(return_value="Plano de aula"),
        "_executar_pos_processamento_chat_bg": AsyncMock(),
    }
    for nome, funcao in buscas.items():
        monkeypatch.setattr(chat, nome, funcao)
    app = FastAPI()
    app.include_router(chat.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub":"1","id_prof":1,"tipo_usuario":"normal","pode_chat":True,"nome_prof":"Docente"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        for gateway in (True, False):
            r = await client.post("/alunos/1/chat", json={
                "mensagem":mensagem, "persistido_pelo_gateway":gateway,
                "conversa_id":"existente", "modo_revisao_pei":not gateway,
            })
            assert r.status_code == 200
            dados = r.json()
            assert dados["conversa_id"] == "existente"
            assert "ajudar" in dados["resposta"] and len(dados["resposta"]) < 90
            assert not dados.get("perfil_atualizado")
            assert not dados.get("opcoes_adaptacao")
            assert gravar.await_count == int(not gateway)
    for funcao in buscas.values():
        funcao.assert_not_called()


@pytest.fixture
def conversa_conquista(monkeypatch):
    from api.routes import chat as chat_route
    from unittest.mock import AsyncMock, Mock
    aluno = _fake_aluno()
    aluno.nome_aluno = "Gustavo"
    aluno.perfil_ia = "Trabalhar contagem e subtrações simples."
    monkeypatch.setattr(chat_route, "obter_aluno", AsyncMock(return_value=aluno))
    monkeypatch.setattr(chat_route, "buscar_contexto_vetorial_aluno", AsyncMock(return_value={"trechos":[]}))
    monkeypatch.setattr(chat_route, "buscar_documentos_referencia", Mock(return_value=[]))
    monkeypatch.setattr(chat_route, "_executar_pos_processamento_chat_bg", AsyncMock())
    modelo = AsyncMock(return_value="Monte duas caixas e trabalhe multiplicação.")
    monkeypatch.setattr(chat_route, "gerar_resposta_async", modelo)
    app = FastAPI()
    app.include_router(chat_route.router)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub":"1", "id_prof":1, "tipo_usuario":"normal", "pode_chat":True, "nome_prof":"Docente"}

    async def enviar(mensagem, historico=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
            r = await client.post("/alunos/1/chat", json={
                "mensagem": mensagem, "conversa_id":"progresso", "historico":historico or [],
                "persistido_pelo_gateway": True,
            })
            assert r.status_code == 200, r.text
            return r.json()["resposta"].lower()
    return enviar, modelo


async def test_conquista_declarada_nao_vira_avaliacao(conversa_conquista):
    enviar, _ = conversa_conquista
    resposta = await enviar("gustavo ja coneugue Realizar subtrações simples")
    assert "subtrações simples" in resposta
    assert not any(p in resposta for p in ("teste", "monte", "fones", "multiplica", "sem ajuda", "?"))


async def test_conquista_corrigida_retoma_so_o_que_o_docente_disse(conversa_conquista):
    enviar, _ = conversa_conquista
    resposta = await enviar("mas ele ja consegue", [
        {"role":"user", "conteudo":"gustavo ja coneugue Realizar subtrações simples"},
        {"role":"assistant", "conteudo":"Teste prático: prepare duas caixas, use fones e observe se retira três fichas."},
    ])
    assert "subtrações simples" in resposta
    assert not any(p in resposta for p in ("multiplica", "caixas", "fones", "sem ajuda", "monte", "?"))


@pytest.mark.parametrize("mensagem, trecho", [
    ("Gustavo já consegue realizar subtrações simples com apoio visual.", "com apoio visual"),
    ("Ela já sabe ler frases curtas!", "ler frases curtas"),
    ("Ele já faz subtrações simples", "subtrações simples"),
    ("O aluno já consegue subtrair com uma pista", "com uma pista"),
    ("Gustavo já resolve problemas de adição", "problemas de adição"),
])
async def test_conquista_preserva_descricao_e_apoio(conversa_conquista, mensagem, trecho):
    enviar, modelo = conversa_conquista
    resposta = await enviar(mensagem)
    assert trecho in resposta
    assert "sozinho" not in resposta and "sem apoio" not in resposta
    modelo.assert_not_awaited()


@pytest.mark.parametrize("mensagem", [
    "Gustavo já consegue realizar subtrações simples. O que proponho agora?",
    "Gustavo já consegue realizar subtrações simples mas ainda erra com dezenas",
    "Gustavo ainda não consegue subtrair",
    "Gustavo já consegue subtrair?",
    "Gustavo já consegue resolver subtrações e quero uma atividade de revisão",
])
async def test_conquista_nao_intercepta_pergunta_ou_ressalva(conversa_conquista, mensagem):
    enviar, modelo = conversa_conquista
    resposta = await enviar(mensagem, [{"role":"user", "conteudo":"Falamos de Matemática."}])
    assert "vale destacar essa conquista" not in resposta
    assert modelo.await_count >= 1


async def test_conquista_correcao_sem_contexto_nao_inventa_a_habilidade(conversa_conquista):
    enviar, modelo = conversa_conquista
    resposta = await enviar("Mas ele já consegue!", [{"role":"assistant","conteudo":"Vamos multiplicar."}])
    assert "multiplica" not in resposta
    modelo.assert_not_awaited()
