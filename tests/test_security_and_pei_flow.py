from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import io
import os
from pathlib import Path
import sys
import tempfile
import zipfile

import httpx
import pytest


@pytest.fixture(scope="module")
def apps_e_clientes():
    tmp_dir = tempfile.mkdtemp(prefix="metamorphia_pytest_")
    os.environ["ENVIRONMENT"] = "test"
    os.environ["ENABLE_MOCK_ROUTES"] = "false"
    os.environ["LLM_PROVIDER"] = "mock"
    os.environ["SECRET_KEY"] = "chave_teste_integracao_muito_segura_com_mais_de_32_bytes_2026"
    os.environ["BD_ACCESS"] = f"sqlite:///{Path(tmp_dir) / 'test.db'}"
    os.environ["STORAGE_DIR"] = str(Path(tmp_dir) / "storage")
    os.environ["SUPABASE_URL"] = ""
    os.environ["SUPABASE_SERVICE_KEY"] = ""
    os.environ["SUPABASE_ASSETS_KEY"] = ""
    os.environ["AI_ALLOWED_EMAILS"] = ""
    os.environ["CHROMA_PATH"] = str(Path(tmp_dir) / "chroma")

    root = Path(__file__).resolve().parents[1]
    db_app_dir = root / "api_db" / "MetamorphIA_DB-API" / "app"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from config import get_settings as ia_get_settings
    import main as ia_main

    ia_get_settings.cache_clear()
    ia_cfg_mod = sys.modules.pop("config")
    ia_schemas_mod = sys.modules.pop("schemas", None)

    if str(db_app_dir) not in sys.path:
        sys.path.insert(0, str(db_app_dir))
    spec_db = importlib.util.spec_from_file_location("db_main_test", db_app_dir / "main.py")
    db_main = importlib.util.module_from_spec(spec_db)
    spec_db.loader.exec_module(db_main)

    import database as db_database
    import security as db_security
    # A API-DB mantém settings no módulo, compartilhado com outros testes de integração.
    ajustes = pytest.MonkeyPatch()
    ajustes.setattr(db_security.settings, "SECRET_KEY", os.environ["SECRET_KEY"])
    ajustes.setattr(db_security.settings, "STORAGE_DIR", os.environ["STORAGE_DIR"])
    from services.users import cria_prof, obter_claims_jwt_usuario
    from schemas.schemas import Professor

    sys.modules["config"] = ia_cfg_mod
    if ia_schemas_mod:
        sys.modules["schemas"] = ia_schemas_mod

    transport_db = httpx.ASGITransport(app=db_main.app)
    transport_ia = httpx.ASGITransport(app=ia_main.app)

    class InMemoryRouterTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            host_port = f"{request.url.host}:{request.url.port}"
            if "8000" in host_port:
                return await transport_db.handle_async_request(request)
            return await transport_ia.handle_async_request(request)

    router_transport = InMemoryRouterTransport()
    orig_async_client = httpx.AsyncClient

    class PatchedAsyncClient(orig_async_client):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", router_transport)
            super().__init__(*args, **kwargs)

    httpx.AsyncClient = PatchedAsyncClient

    with db_database.Session(db_database.engine) as sess:
        r1 = cria_prof(
            sess,
            Professor(
                nomeProf="Prof Ana",
                emailprof="ana@escola.com",
                senhaProf="SenhaForte@2026!",
                nome_escola_inicial="Escola A",
            ),
        )
        r2 = cria_prof(
            sess,
            Professor(
                nomeProf="Prof Bruno",
                emailprof="bruno@outra.com",
                senhaProf="SenhaForte@2026!",
                nome_escola_inicial="Escola B",
            ),
        )
        u1 = sess.get(db_database.Usuario, r1["id_usuario"])
        u2 = sess.get(db_database.Usuario, r2["id_usuario"])
        t1 = db_database.Turma(
            nome_turma="5º Ano A",
            disciplinas_json='["Matemática"]',
            fk_Escola_id_escola=r1["id_escola_inicial"],
            id_prof=u1.id_usuario,
        )
        sess.add(t1)
        sess.flush()
        al1 = db_database.Aluno(
            nome_aluno="Lucas Silva",
            idade_aluno=10,
            neuro_aluno="TEA Nível 1",
            desc_aluno=None,
            perfil_ia=None,
            fk_Turma_id_turma=t1.id_turma,
            id_prof=u1.id_usuario,
        )
        sess.add(al1)
        sess.commit()

        tok1 = db_security.criar_access_token(
            obter_claims_jwt_usuario(sess, u1), timedelta(minutes=60)
        )
        tok2 = db_security.criar_access_token(
            obter_claims_jwt_usuario(sess, u2), timedelta(minutes=60)
        )
        refresh1 = db_security.criar_access_token(
            {"sub": str(u1.id_usuario), "jti": "jti-test", "tv": 1, "purpose": "refresh"},
            timedelta(days=1),
        )

        yield {
            "id_aluno": al1.id_aluno,
            "id_escola_1": r1["id_escola_inicial"],
            "id_escola_2": r2["id_escola_inicial"],
            "id_user_1": u1.id_usuario,
            "id_user_2": u2.id_usuario,
            "tok1": tok1,
            "tok2": tok2,
            "refresh1": refresh1,
            "db_database": db_database,
            "db_security": db_security,
            "obter_claims": obter_claims_jwt_usuario,
            "chroma_path": os.environ["CHROMA_PATH"],
            "client_cls": PatchedAsyncClient,
        }

    httpx.AsyncClient = orig_async_client


@pytest.fixture(autouse=True)
def janela_de_limites_por_cenario(apps_e_clientes):
    # O transporte ASGI usa o mesmo endereço local para todos os cenários.
    apps_e_clientes["db_security"].limiter.reset()


async def test_jornada_pei_chat_memoria_e_expiracao(apps_e_clientes, monkeypatch):
    ctx = apps_e_clientes
    id_aluno = ctx["id_aluno"]
    h1 = {"Authorization": f"Bearer {ctx['tok1']}"}
    h2 = {"Authorization": f"Bearer {ctx['tok2']}"}

    async with ctx["client_cls"]() as client:
        # 1. Chat bloqueado antes do PEI (tanto API_DB quanto API_IA)
        r_chat_db = await client.post(
            f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
            json={"mensagem": "Como adaptar aula de matemática?"},
            headers=h1,
        )
        assert r_chat_db.status_code == 403

        r_chat_ia = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/chat",
            json={"mensagem": "Como adaptar aula de matemática?"},
            headers=h1,
        )
        assert r_chat_ia.status_code == 403

        # 2. 1ª vez do PEI exige pergunta "descreva como é o aluno"
        r_ini_1 = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/pei/inicial", json={}, headers=h1
        )
        assert r_ini_1.status_code == 200
        assert r_ini_1.json()["precisa_descricao_aluno"] is True

        # 3. Responder descrição libera múltiplas escolhas
        r_ini_2 = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/pei/inicial",
            json={
                "descricao_aluno": "Lucas tem hiperfoco em trens, aprende com apoio visual e se distrai com barulho.",
                "componente_curricular": "Matemática",
            },
            headers=h1,
        )
        assert r_ini_2.status_code == 200
        assert r_ini_2.json()["precisa_descricao_aluno"] is False
        assert len(r_ini_2.json()["perguntas"]) == 4

        # 4. Concluir PEI gera .docx no storage + perfil_ia + validade de 60 dias
        from datetime import datetime as Relogio
        from api.routes import pei as rota_pei

        class AnoSeguinte(Relogio):
            @classmethod
            def now(cls, tz=None):
                return cls(2027, 2, 15, 10, tzinfo=tz)

        monkeypatch.setattr(rota_pei, "datetime", AnoSeguinte)
        r_pei = await client.post(
            f"http://localhost:8000/AI/pei/aluno/{id_aluno}",
            json={
                "componente_curricular": "Matemática",
                "periodo_bimestre": 1,
                "respostas": [
                    {
                        "numero_pergunta_geral": 1,
                        "pergunta": "O que o estudante já consegue fazer?",
                        "resposta": "Soma com material concreto.",
                    }
                ],
            },
            headers=h1,
        )
        assert r_pei.status_code == 200
        d_pei = r_pei.json()
        assert d_pei["arquivo_nome"].endswith("_2027.docx")
        monkeypatch.setattr(rota_pei, "datetime", Relogio)
        for url in (f"http://localhost:8000/AI/pei/aluno/{id_aluno}", f"http://localhost:8001/alunos/{id_aluno}/pei"):
            lista = await client.get(url, headers=h1)
            assert lista.status_code == 200
            assert lista.json()[0]["disciplina"] == "Matemática"
            assert lista.json()[0]["bimestre"] == 1
        rotina = "http://localhost:8000/Alunos/rotina/pendencias"
        ano = int(lista.json()[0]["data"][:4])
        dados = (await client.get(rotina, headers=h1, params={"ano": ano, "bimestre": 1})).json()
        assert any(x["id_aluno"] == id_aluno and "matematica" in x["concluidas"] for x in dados)
        assert (await client.get(rotina, headers=h2, params={"ano": ano, "bimestre": 1})).json() == []
        outro = (await client.get(rotina, headers=h1, params={"ano": ano, "bimestre": 2})).json()
        assert all(not x["concluidas"] for x in outro)
        assert d_pei["pei_feito"] is True
        assert d_pei["perfil_atualizado"]
        pei_id = d_pei["pei_id"]

        # BOLA no download do PEI para outro professor
        assert (
            await client.get(f"http://localhost:8001/alunos/{id_aluno}/pei/{pei_id}/docx", headers=h1)
        ).status_code == 200
        assert (
            await client.get(f"http://localhost:8001/alunos/{id_aluno}/pei/{pei_id}/docx", headers=h2)
        ).status_code == 403

        # 5. Chat liberado; pergunta curta NÃO atualiza perfil_ia; feedback SIM
        r_c1 = await client.post(
            f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
            json={"mensagem": "Como explicar fração na aula?"},
            headers=h1,
        )
        assert r_c1.status_code == 200
        assert r_c1.json()["perfil_atualizado"] is None

        r_c2 = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/chat",
            json={
                "mensagem": "Hoje na aula testei blocos com tema de trens e funcionou muito bem, ele focou e fez rápido!"
            },
            headers=h1,
        )
        assert r_c2.status_code == 200
        # A síntese ocorre após o envio da resposta HTTP.
        perfil = await client.get(f"http://localhost:8000/Alunos/{id_aluno}", headers=h1)
        assert perfil.status_code == 200 and perfil.json()["perfil_ia"]
        historico = await client.get(
            f"http://localhost:8001/conversas/{r_c2.json()['conversa_id']}", headers=h1
        )
        assert historico.status_code == 200 and historico.json()["mensagens"]

        cid = r_c2.json()["conversa_id"]
        favoritos = "http://localhost:8000/Alunos/rotina/favoritos"
        dados = {"id_aluno": id_aluno, "conversa_id": cid, "texto": r_c2.json()["resposta"]}
        for _ in range(2):
            assert (await client.put(favoritos, json=dados, headers=h1)).status_code == 200
        itens = (await client.get(favoritos, headers=h1)).json()
        assert len(itens) == 1 and itens[0]["texto"] == dados["texto"]
        assert (await client.get(favoritos, headers=h2)).json() == []
        assert (await client.put(favoritos, json=dados, headers=h2)).status_code == 403
        assert (await client.delete(f"{favoritos}/{itens[0]['id']}", headers=h1)).status_code == 204
        assert (await client.get(favoritos, headers=h1)).json() == []
        total = len(historico.json()["mensagens"])
        for msg, inicio in [("oii", "Oi!"), ("Muito obrigada 😊", "Por nada")]:
            retorno = await client.post(
                f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
                headers=h1, json={"mensagem":msg, "conversa_id":cid},
            )
            assert retorno.status_code == 200
            assert retorno.json()["resposta"].startswith(inicio)
            assert retorno.json()["perfil_atualizado"] is None
            total += 2
            conversa = await client.get(f"http://localhost:8001/conversas/{cid}", headers=h1)
            assert len(conversa.json()["mensagens"]) == total
        depois = await client.get(f"http://localhost:8000/Alunos/{id_aluno}", headers=h1)
        assert depois.json()["perfil_ia"] == perfil.json()["perfil_ia"]

        # O gateway devolve a orientação ao docente sem gravar a entrada recusada.
        rejeitada = await client.post(
            f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
            headers=h1, json={"mensagem": "Incluir no PEI o contato ficticio@example.org"},
        )
        assert rejeitada.status_code == 200 and rejeitada.json()["descartar_entrada"]
        banco = ctx["db_database"]
        with banco.Session(banco.engine) as sess:
            assert sess.get(banco.conversas, rejeitada.json()["conversa_id"]) is None

        # A meta informada precisa estar visível já na primeira consulta após o chat.
        metas = [
            {"id": "m1", "titulo": "Reconhecimento de numerais 0–10", "status": "atingida"},
            {"id": "m2", "titulo": "Realizar subtrações simples com apoio visual/tátil", "status": "a_iniciar"},
        ]
        base = f"http://localhost:8000/Alunos/{id_aluno}"
        for url_chat in (f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
                         f"http://localhost:8001/alunos/{id_aluno}/chat"):
            salvo = await client.patch(base + "/descricao", headers=h1, json={"metas_bimestre": metas})
            salvo.raise_for_status()
            retorno = await client.post(url_chat, headers=h1, json={
                "mensagem": "A meta 2 foi atingida. Ele já consegue realizar subtrações simples com apoio visual."})
            assert retorno.status_code == 200, retorno.text
            assert retorno.json()["metas_bimestre"] == [metas[0], {**metas[1], "status":"atingida"}]
            painel = await client.get(f"http://localhost:8000/AI/dashboard/aluno/{id_aluno}", headers=h1)
            assert painel.status_code == 200
            atual = (await client.get(base, headers=h1)).json()
            assert atual["metas_bimestre"] == retorno.json()["metas_bimestre"], url_chat
            assert painel.json()["metas_bimestre"] == retorno.json()["metas_bimestre"], painel.json()["peis_por_disciplina"]

        for escolha, esperado in [
            ("Atingida com apoio visual ou tátil", "atingida"),
            ("Ele fez sozinho.", "atingida"),
            ("Ainda em progresso", "em_progresso"),
            ("Pular", "a_iniciar"),
        ]:
            (await client.patch(base + "/descricao", headers=h1, json={"metas_bimestre":metas})).raise_for_status()
            chat_url = f"http://localhost:8000/AI/chat/aluno/{id_aluno}"
            pergunta = await client.post(chat_url, headers=h1, json={
                "mensagem":"lucas ja coneugue Realizar subtrações simples"})
            pergunta.raise_for_status()
            assert pergunta.json()["pergunta_meta"]["titulo"] == metas[1]["titulo"]
            assert (await client.get(base, headers=h1)).json()["metas_bimestre"] == metas
            resposta = await client.post(chat_url, headers=h1, json={
                "mensagem":escolha, "conversa_id":pergunta.json()["conversa_id"]})
            resposta.raise_for_status()
            dashboard = (await client.get(f"http://localhost:8000/AI/dashboard/aluno/{id_aluno}",headers=h1)).json()
            assert dashboard["metas_bimestre"] == [metas[0], {**metas[1],"status":esperado}], escolha

        # 6. Renovação de PEI não pede descrição inicial novamente
        r_ini_renov = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/pei/inicial", json={}, headers=h1
        )
        assert r_ini_renov.status_code == 200
        assert r_ini_renov.json()["precisa_descricao_aluno"] is False

        # 7. Expiração de 60 dias volta a bloquear o chat
        db_database = ctx["db_database"]
        with db_database.Session(db_database.engine) as sess:
            al_exp = sess.get(db_database.Aluno, id_aluno)
            al_exp.pei_valido_ate = datetime.now(timezone.utc) - timedelta(days=1)
            sess.commit()

        r_chat_exp = await client.post(
            f"http://localhost:8001/alunos/{id_aluno}/chat",
            json={"mensagem": "Como adaptar aula de ciências?"},
            headers=h1,
        )
        assert r_chat_exp.status_code == 403

        # 8. ChromaDB sem coleção de memória de alunos
        from memoria.chroma_client import obter_cliente_chroma

        cols = [
            c if isinstance(c, str) else c.name
            for c in obter_cliente_chroma(ctx["chroma_path"]).list_collections()
        ]
        assert "metamorphia_memoria" not in cols


async def test_controles_seguranca_token_revogacao_bola_e_uploads(apps_e_clientes):
    ctx = apps_e_clientes
    h1 = {"Authorization": f"Bearer {ctx['tok1']}"}
    h2 = {"Authorization": f"Bearer {ctx['tok2']}"}
    h_ref = {"Authorization": f"Bearer {ctx['refresh1']}"}

    async with ctx["client_cls"]() as client:
        # 1. Refresh token rejeitado na API_IA
        r_ref = await client.post(
            "http://localhost:8001/query/perguntar",
            json={"pergunta": "Como adaptar atividade para TEA?"},
            headers=h_ref,
        )
        assert r_ref.status_code == 401

        # 2. BOLA em /query/adaptar-atividade/{id}/docx
        r_q = await client.post(
            "http://localhost:8001/query/adaptar-atividade",
            json={"atividade": "Resolva 5 exercícios de soma.", "neurodivergencia": "TEA"},
            headers=h1,
        )
        assert r_q.status_code == 200
        ativ_id = r_q.json()["atividade_id"]
        assert (
            await client.get(f"http://localhost:8001/query/adaptar-atividade/{ativ_id}/docx", headers=h1)
        ).status_code == 200
        assert (
            await client.get(f"http://localhost:8001/query/adaptar-atividade/{ativ_id}/docx", headers=h2)
        ).status_code == 403

        # 3. Path traversal bloqueado no gateway /AI/*
        r_trav = await client.get(
            f"http://localhost:8000/AI/chat/aluno/{ctx['id_aluno']}/conversas/..%2Fhealth",
            headers=h1,
        )
        assert r_trav.status_code in (400, 404)

        # 4. Rotas /mock fechadas quando ENABLE_MOCK_ROUTES=false
        r_mock = await client.post("http://localhost:8001/mock/chat", json={"mensagem": "oi"})
        assert r_mock.status_code == 404

        # 5. Revogação via token_version (desconectar-todos) bloqueia token antigo na API_IA
        r_desc = await client.post("http://localhost:8000/autenticar/desconectar-todos", headers=h2)
        assert r_desc.status_code == 200

        r_pos_rev = await client.post(
            "http://localhost:8001/query/perguntar",
            json={"pergunta": "Como adaptar leitura para dislexia?"},
            headers=h2,
        )
        assert r_pos_rev.status_code == 401

        # 6. XML/XXE bloqueado no parser de DOCX
        from arquivo_utils import extrair_texto_docx_bytes
        from fastapi import HTTPException

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("word/document.xml", b'<!DOCTYPE foo [<!ENTITY xxe "bar">]><w:document/>')
        with pytest.raises(HTTPException) as exc_info:
            extrair_texto_docx_bytes(buf.getvalue())
        assert exc_info.value.status_code == 400

        # 7. /health real responde nas duas APIs
        assert (await client.get("http://localhost:8000/health")).status_code == 200
        assert (await client.get("http://localhost:8001/health")).status_code == 200


async def test_escola_institucional_modo_professor_e_download_peis(apps_e_clientes):
    ctx = apps_e_clientes
    db_database = ctx["db_database"]
    db_security = ctx["db_security"]
    obter_claims = ctx["obter_claims"]

    with db_database.Session(db_database.engine) as sess:
        u_adm = sess.get(db_database.Usuario, ctx["id_user_1"])
        u_adm.tipo_usuario = "adm_escola"
        plano_inst = sess.execute(
            db_database.select(db_database.Plano).where(db_database.Plano.nome_plano == "institucional")
        ).scalars().first()
        esc1 = sess.get(db_database.Escola, ctx["id_escola_1"])
        cont_inst = db_database.Contrato(
            tipo_cont="cnpj",
            documento_cont="12345678000199",
            max_qtd_user=5,
            max_qtd_escolas=1,
            max_qtd_turmas=10,
            max_qtd_alunos=30,
            fk_Plano_id_plano=plano_inst.id_plano,
            status_contrato="ativo",
        )
        sess.add(cont_inst)
        sess.flush()
        esc1.fk_Contrato_id_cont = cont_inst.id_cont
        sess.commit()
        from services.planos import invalidar_cache_permissoes

        invalidar_cache_permissoes()
        tok_adm = db_security.criar_access_token(obter_claims(sess, u_adm), timedelta(minutes=60))

    h_adm = {"Authorization": f"Bearer {tok_adm}"}
    id_escola = ctx["id_escola_1"]

    async with ctx["client_cls"]() as client:
        # 1. ADM adiciona professor por e-mail na escola institucional (não-rede)
        r_add_prof = await client.post(
            f"http://localhost:8000/escolas/{id_escola}/professores",
            json={"email": "prof.convidado@escola.com", "nome": "Prof Convidado"},
            headers=h_adm,
        )
        assert r_add_prof.status_code == 201, r_add_prof.text
        id_prof_novo = r_add_prof.json()["id_usuario"]

        with db_database.Session(db_database.engine) as sess:
            u_prof = sess.get(db_database.Usuario, id_prof_novo)
            tok_prof = db_security.criar_access_token(obter_claims(sess, u_prof), timedelta(minutes=60))
        h_prof = {"Authorization": f"Bearer {tok_prof}"}

        # 2. Professor da escola NÃO pode criar turma nem aluno (403)
        assert (
            await client.post(
                "http://localhost:8000/turma/AdicionarTurma",
                json={"nome": "Turma Proibida", "id_escola": id_escola},
                headers=h_prof,
            )
        ).status_code == 403

        # 3. ADM no modo ADM cria turma e aluno
        r_turma = await client.post(
            "http://localhost:8000/turma/AdicionarTurma",
            json={"nome": "4º Ano B", "id_escola": id_escola, "disciplinas": ["Matemática"]},
            headers=h_adm,
        )
        assert r_turma.status_code == 201, r_turma.text
        id_turma_nova = r_turma.json()["id_turma"]
        from datetime import date
        with db_database.Session(db_database.engine) as sess:
            escola = sess.get(db_database.Escola, id_escola)
            contrato = sess.get(db_database.Contrato, escola.fk_Contrato_id_cont)
            fim = contrato.data_fim
            contrato.data_fim = date.today() - timedelta(days=5)
            sess.commit()
            try:
                url = f"http://localhost:8000/turma/{id_turma_nova}"
                assert (await client.get(url, headers=h_adm)).status_code == 200
                resposta = await client.put(url, headers=h_adm, json={"nome":"Teste", "disciplinas":["Arte"]})
                assert resposta.status_code == 403, resposta.text
                assert "renov" in resposta.text.lower()
                assert (await client.delete(url, headers=h_adm)).status_code == 403
                escola_url = f"http://localhost:8000/escolas/{id_escola}"
                assert (await client.delete(escola_url, headers=h_adm)).status_code == 403
                vinculo_url = f"{escola_url}/professores/{id_prof_novo}"
                assert (await client.delete(vinculo_url, headers=h_adm)).status_code == 403
                aluno_url = f"http://localhost:8000/Alunos/DeletaAluno/{ctx['id_aluno']}"
                assert (await client.delete(aluno_url, headers=h_adm)).status_code == 403
            finally:
                contrato.data_fim = fim
                sess.commit()


        r_al = await client.post(
            "http://localhost:8000/Alunos/RecebeAluno",
            json={
                "nome": "Mariana Costa",
                "idade": 11,
                "turma": id_turma_nova,
                "neurodivergencia": "TDAH",
                "descricao": "Aprende com jogos rápidos",
            },
            headers=h_adm,
        )
        assert r_al.status_code == 201, r_al.text
        id_al_novo = r_al.json()["id_aluno"]

        # Professor continua bloqueado de adicionar aluno na turma
        assert (
            await client.post(
                "http://localhost:8000/Alunos/RecebeAluno",
                json={
                    "nome": "Aluno Indevido",
                    "idade": 10,
                    "turma": id_turma_nova,
                    "neurodivergencia": "TEA",
                },
                headers=h_prof,
            )
        ).status_code == 403

        # Professor cria PEI para o aluno (liberado)
        r_pei_prof = await client.post(
            f"http://localhost:8000/AI/pei/aluno/{id_al_novo}",
            json={
                "componente_curricular": "Português",
                "respostas": [
                    {"numero_pergunta_geral": 1, "pergunta": "O que faz?", "resposta": "Lê frases curtas."}
                ],
            },
            headers=h_prof,
        )
        assert r_pei_prof.status_code == 200, r_pei_prof.text

        # Um PEI antigo de português não atende ao componente atual da turma.
        pendente = await client.post(
            f"http://localhost:8000/AI/chat/aluno/{id_al_novo}",
            headers=h_prof, json={"mensagem": "Sugira uma atividade de matemática."})
        assert pendente.status_code == 403
        assert "Matemática" in pendente.text
        matematica = await client.post(
            f"http://localhost:8000/AI/pei/aluno/{id_al_novo}",
            headers=h_prof, json={"componente_curricular": "Matemática",
            "respostas": [{"pergunta":"Observação", "resposta":"Conta com blocos."}]})
        matematica.raise_for_status()

        # 4. ADM alterna para modo professor -> bloqueado de criar turma/aluno e baixar PEIs em lote
        r_modo_prof = await client.post(
            "http://localhost:8000/autenticar/alternar-modo",
            json={"modo": "professor"},
            headers=h_adm,
        )
        assert r_modo_prof.status_code == 200, r_modo_prof.text
        assert r_modo_prof.json()["modo_ativo"] == "professor"
        h_adm_como_prof = {"Authorization": f"Bearer {r_modo_prof.json()['access_token']}"}

        assert (
            await client.post(
                "http://localhost:8000/turma/AdicionarTurma",
                json={"nome": "Turma Bloqueada", "id_escola": id_escola},
                headers=h_adm_como_prof,
            )
        ).status_code == 403
        assert (
            await client.get(f"http://localhost:8000/escolas/{id_escola}/peis/download", headers=h_adm_como_prof)
        ).status_code == 403

        # Mas no modo professor ele conversa no chat normalmente
        assert (
            await client.post(
                f"http://localhost:8000/AI/chat/aluno/{id_al_novo}",
                json={"mensagem": "Sugira uma atividade de leitura curta."},
                headers=h_adm_como_prof,
            )
        ).status_code == 200

        # 5. ADM volta para modo ADM e baixa PEIs da escola, da turma e do aluno específico
        r_modo_adm = await client.post(
            "http://localhost:8000/autenticar/alternar-modo",
            json={"modo": "adm"},
            headers=h_adm_como_prof,
        )
        assert r_modo_adm.status_code == 200
        h_adm_volta = {"Authorization": f"Bearer {r_modo_adm.json()['access_token']}"}

        for url_zip in (
            f"http://localhost:8000/escolas/{id_escola}/peis/download",
            f"http://localhost:8000/escolas/{id_escola}/turmas/{id_turma_nova}/peis/download",
            f"http://localhost:8000/escolas/{id_escola}/alunos/{id_al_novo}/peis/download",
        ):
            r_zip = await client.get(url_zip, headers=h_adm_volta)
            assert r_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                assert len(zf.namelist()) >= 1

        # 6. ADM convida professor existente (bruno@outra.com) por e-mail usando código da escola
        r_cod = await client.get(f"http://localhost:8000/escolas/{id_escola}/codigo", headers=h_adm_volta)
        assert r_cod.status_code == 200
        codigo_esc = r_cod.json()["codigo_convite"]
        assert codigo_esc.startswith("ESC-")

        base = "http://localhost:8000"
        cadastro = {"nomeProf": "Docente Solicitante", "emailprof": "pedido@example.org",
                    "senhaProf": "Teste!Pedido2026"}
        (await client.post(base + "/autenticar/cadastro", json=cadastro)).raise_for_status()
        acesso = await client.post(base + "/autenticar/login", data={
            "indentificador": cadastro["emailprof"], "senhaProf": cadastro["senhaProf"]})
        solicitante = {"Authorization": "Bearer " + acesso.json()["access_token"]}
        pedido = {"codigo_convite": codigo_esc.lower()}
        for _ in range(2):
            enviado = await client.post(base + "/escolas/solicitacoes", headers=solicitante, json=pedido)
            assert enviado.status_code == 202, enviado.text
        escolas = (await client.get(base + "/escolas", headers=solicitante)).json()
        assert id_escola not in [e["id_escola"] for e in escolas]
        fila = (await client.get(f"{base}/escolas/{id_escola}/convites", headers=h_adm_volta)).json()
        pendentes = [i for i in fila if i["status"] == "solicitado"]
        assert len(pendentes) == 1
        assert pendentes[0]["email_convidado"] == cadastro["emailprof"]

        consulta = f"{base}/escolas/{id_escola}/solicitacoes"
        assert (await client.get(consulta, headers=solicitante)).status_code == 403
        busca = await client.get(consulta, params={"busca": "Solicitante"}, headers=h_adm_volta)
        busca.raise_for_status()
        assert busca.json()["total"] == 1
        assert busca.json()["itens"][0]["nome"] == "Docente Solicitante"
        sem_resultado = await client.get(consulta, params={"busca": "inexistente"}, headers=h_adm_volta)
        assert sem_resultado.json()["itens"] == []

        def decisao(item):
            return f"{base}/escolas/{id_escola}/solicitacoes/{item['id_convite']}"
        url_pedido = decisao(pendentes[0])
        aprovar = {"aprovar": True}
        assert (await client.post(url_pedido, headers=solicitante, json=aprovar)).status_code == 403
        recusado = await client.post(url_pedido, headers=h_adm_volta, json={"aprovar": False})
        assert recusado.status_code == 200
        assert (await client.post(url_pedido, headers=h_adm_volta, json=aprovar)).status_code == 409
        (await client.post(base + "/escolas/solicitacoes", headers=solicitante, json=pedido)).raise_for_status()
        fila = (await client.get(f"{base}/escolas/{id_escola}/convites", headers=h_adm_volta)).json()
        novo = next(i for i in fila if i["status"] == "solicitado")
        (await client.post(decisao(novo), headers=h_adm_volta, json=aprovar)).raise_for_status()
        escolas = (await client.get(base + "/escolas", headers=solicitante)).json()
        assert id_escola in [e["id_escola"] for e in escolas]

        r_conv = await client.post(
            f"http://localhost:8000/escolas/{id_escola}/convites",
            json={"email": "bruno@outra.com", "tags_areas": ["Matemática"]},
            headers=h_adm_volta,
        )
        assert r_conv.status_code == 201, r_conv.text
        id_conv = r_conv.json()["id_convite"]
        assert "link_convite" in r_conv.json()
        assert f"convite={id_conv}" in r_conv.json()["link_convite"]

        with db_database.Session(db_database.engine) as sess:
            u_bruno = sess.get(db_database.Usuario, ctx["id_user_2"])
            tok_bruno = db_security.criar_access_token(obter_claims(sess, u_bruno), timedelta(minutes=60))
        h_bruno = {"Authorization": f"Bearer {tok_bruno}"}

        # Notificação aparece para Bruno em /escolas/convites/pendentes e /autenticar/me
        r_notif = await client.get("http://localhost:8000/escolas/convites/pendentes", headers=h_bruno)
        assert r_notif.status_code == 200
        assert any(c["id_convite"] == id_conv and "codigo_convite" not in c for c in r_notif.json())

        # Código errado é rejeitado (400)
        r_err = await client.post(
            "http://localhost:8000/escolas/convites/aceitar",
            json={"codigo_convite": "ERRADO1"},
            headers=h_bruno,
        )
        assert r_err.status_code == 400

        with db_database.Session(db_database.engine) as sess:
            escola = sess.get(db_database.Escola, id_escola)
            contrato = sess.get(db_database.Contrato, escola.fk_Contrato_id_cont)
            fim = contrato.data_fim
            contrato.data_fim = date.today() - timedelta(days=5)
            sess.commit()
            try:
                expirado = await client.post(f"{base}/escolas/convites/aceitar",
                    json={"codigo_convite": codigo_esc}, headers=h_bruno)
                assert expirado.status_code == 403
            finally:
                contrato.data_fim = fim
                sess.commit()

        # Código correto aceita e vincula Bruno à escola
        r_ok = await client.post(
            "http://localhost:8000/escolas/convites/aceitar",
            json={"codigo_convite": codigo_esc},
            headers=h_bruno,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["id_escola"] == id_escola

        # 7. Resumo de PEIs por professor na escola
        r_res = await client.get(f"http://localhost:8000/escolas/{id_escola}/peis/resumo", headers=h_adm_volta)
        assert r_res.status_code == 200
        res_peis = r_res.json()
        assert "concluidos" in res_peis and "total" in res_peis
        assert any("peis_concluidos" in p and "peis_total" in p for p in res_peis["professores"])


async def test_recuperacao_email_renova_sessao(apps_e_clientes, monkeypatch):
    import re
    from unittest.mock import MagicMock
    from services.password_reset import settings

    smtp = MagicMock()
    monkeypatch.setattr("smtplib.SMTP", smtp)
    monkeypatch.setattr(settings, "MAIL_USERNAME", "no-reply@example.org")
    monkeypatch.setattr(settings, "MAIL_PASSWORD", "local")
    email = "recuperacao@example.org"
    senha = "Inicial!Ficticia2026"
    base = "http://localhost:8000/autenticar"
    async with apps_e_clientes["client_cls"]() as client:
        cadastro = await client.post(base + "/cadastro", json={
            "nomeProf": "Docente Teste", "emailprof": email, "senhaProf": senha,
        })
        cadastro.raise_for_status()

        async def login(valor):
            resposta = await client.post(base + "/login", data={
                "indentificador": email, "senhaProf": valor,
            })
            resposta.raise_for_status()
            return {"Authorization": "Bearer " + resposta.json()["access_token"]}

        anterior = await login(senha)
        dados = {"identificador": email}
        (await client.post(base + "/recuperar-senha", json=dados)).raise_for_status()
        carta = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        assert carta["To"] == email
        codigo = re.search(r"\b\d{6}\b", carta.get_content()).group()
        verificacao = await client.post(base + "/verificar-codigo-senha",
                                        json={**dados, "codigo": codigo})
        verificacao.raise_for_status()
        nova = "Alterada!Ficticia2026"
        troca = {"reset_token": verificacao.json()["reset_token"], "nova_senha": nova}
        (await client.post(base + "/redefinir-senha", json=troca)).raise_for_status()
        assert (await client.get(base + "/me", headers=anterior)).status_code == 401
        assert (await client.get(base + "/me", headers=await login(nova))).status_code == 200


async def test_checkout_notificacoes_e_estorno(apps_e_clientes, monkeypatch):
    from services.pagamentos import settings

    monkeypatch.setattr(settings, "MP_ACCESS_TOKEN", "TEST-local")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "MP_WEBHOOK_SECRET", "")

    def resposta(url, dados):
        return httpx.Response(200, json=dados, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "post", lambda url, **kw: resposta(url, {
        "id": "local", "sandbox_init_point": "https://example.org/test",
    }))
    headers = {"Authorization": "Bearer " + apps_e_clientes["tok1"]}
    base = "http://localhost:8000/pagamentos"
    async with apps_e_clientes["client_cls"]() as client:
        inicio = await client.post(base + "/checkout", headers=headers, json={
            "nome_plano": "pro", "tipo_cont": "cpf", "documento_cont": "00000000000",
        })
        inicio.raise_for_status()
        compra = inicio.json()
        assert compra["status"] == "pendente"
        evento = {"id": 123, "external_reference": compra["external_reference"],
                  "transaction_amount": compra["valor"], "payment_method_id": "pix"}
        monkeypatch.setattr(httpx, "get", lambda url, **kw: resposta(url, evento))
        for status, esperado in [("approved", "ativo"), ("approved", "ativo"),
                                 ("refunded", "cancelado")]:
            evento["status"] = status
            aviso = await client.post(base + "/webhook/mercadopago",
                                      json={"type": "payment", "data": {"id": 123}})
            aviso.raise_for_status()
            lista = await client.get(base + "/meus", headers=headers)
            lista.raise_for_status()
            itens = [p for p in lista.json() if p["id_pgto"] == compra["id_pgto"]]
            assert [p["status_contrato"] for p in itens] == [esperado]


async def test_perfil_visivel_apenas_ao_docente_vinculado(apps_e_clientes):
    ctx = apps_e_clientes
    url = "http://localhost:8000/Alunos/" + str(ctx["id_aluno"])
    titular = {"Authorization": "Bearer " + ctx["tok1"]}
    async with ctx["client_cls"]() as client:
        conta = {"nomeProf": "Docente Externo", "emailprof": "externo@example.org",
                 "senhaProf": "Externo!Ficticio2026"}
        (await client.post("http://localhost:8000/autenticar/cadastro", json=conta)).raise_for_status()
        login = await client.post("http://localhost:8000/autenticar/login", data={
            "indentificador": conta["emailprof"], "senhaProf": conta["senhaProf"],
        })
        login.raise_for_status()
        outro = {"Authorization": "Bearer " + login.json()["access_token"]}
        assert (await client.get("http://localhost:8000/autenticar/me", headers=outro)).is_success
        salvo = await client.patch(url + "/descricao", headers=titular,
                                   json={"desc_aluno": "Anotação da turma"})
        salvo.raise_for_status()
        assert (await client.get(url, headers=titular)).json()["desc_aluno"] == "Anotação da turma"
        assert (await client.get(url, headers=outro)).status_code in (403, 404)
        assert (await client.get(url + "/acompanhamento", headers=outro)).status_code in (403, 404)
        negado = await client.post(url + "/acompanhamento", headers=outro, json={
            "ano": 2026, "bimestre": 1, "disciplina": "Matemática", "observacao": "Teste",
        })
        assert negado.status_code in (403, 404)


async def test_acompanhamento_preserva_observacoes_por_bimestre(apps_e_clientes):
    ctx = apps_e_clientes
    url = f"http://localhost:8000/Alunos/{ctx['id_aluno']}/acompanhamento"
    titular = {"Authorization": "Bearer " + ctx["tok1"]}
    async with ctx["client_cls"]() as client:
        inicial = await client.get(url, headers=titular)
        inicial.raise_for_status()
        assert inicial.json() == []
        for bimestre, texto in [(1, "Com apoio"), (2, "Com pistas")]:
            registro = await client.post(url, headers=titular, json={
                "ano": 2026, "bimestre": bimestre, "disciplina": "Matemática",
                "observacao": texto, "sugestao": "Usar material concreto" if bimestre == 2 else None,
            })
            registro.raise_for_status()
        alunos = (await client.get("http://localhost:8000/Alunos", headers=titular)).json()
        aluno = next(a for a in alunos if a["id_aluno"] == ctx["id_aluno"])
        assert aluno["ultima_atividade"] == registro.json()["criado_em"]
        lista = (await client.get(url, headers=titular)).json()
        assert [(r["bimestre"], r["observacao"], r["sugestao"]) for r in lista] == [
            (2, "Com pistas", "Usar material concreto"), (1, "Com apoio", None),
        ]


async def test_saude_distingue_acervo_vazio(apps_e_clientes):
    async with apps_e_clientes["client_cls"]() as client:
        r = await client.get("http://localhost:8001/health/deep")
        assert r.json()["chroma_documentos"] == "empty"


async def test_contato_rede_envia_para_comercial(apps_e_clientes, monkeypatch):
    from unittest.mock import MagicMock
    from services.planos import settings

    smtp = MagicMock()
    monkeypatch.setattr("smtplib.SMTP", smtp)
    monkeypatch.setattr(settings, "MAIL_USERNAME", "local@example.org")
    monkeypatch.setattr(settings, "MAIL_PASSWORD", "local")
    base = "http://localhost:8000"
    async with apps_e_clientes["client_cls"]() as client:
        contato = await client.post(base + "/escolas/contato-rede", json={"email":"rede@example.org"})
        assert contato.status_code == 201
        carta = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        assert carta["To"] == "metamorphialtda@gmail.com"
        assert carta["Reply-To"] == "rede@example.org"
        assert contato.json()["email_enviado"] is True
        comum = {"Authorization": "Bearer " + apps_e_clientes["tok1"]}
        assert (await client.get(base + "/admin/sistema/contatos", headers=comum)).status_code == 403


@pytest.mark.parametrize(("plano", "meses", "valor"), [
    ("pro", 1, 44.90), ("pro", 6, 242.46), ("pro", 12, 431.04),
    ("institucional", 1, 199.90), ("institucional", 6, 1079.46), ("institucional", 12, 1919.04),
])
async def test_precos_checkout(apps_e_clientes, monkeypatch, plano, meses, valor):
    from services.pagamentos import settings

    monkeypatch.setattr(settings, "MP_ACCESS_TOKEN", "TEST-local")
    def provedor(url, **kw):
        assert kw["json"]["items"][0]["unit_price"] == valor
        return httpx.Response(201, json={"id": "preferencia"}, request=httpx.Request("POST",url))
    monkeypatch.setattr(httpx, "post", provedor)
    async with apps_e_clientes["client_cls"]() as client:
        r = await client.post("http://localhost:8000/pagamentos/checkout",
            headers={"Authorization": "Bearer "+apps_e_clientes["tok1"]},
            json={"nome_plano": plano, "documento_cont":"00000000000", "meses":meses})
        r.raise_for_status()
        assert r.json()["valor"] == valor


async def test_extras_institucional_semestral(apps_e_clientes, monkeypatch):
    from services.pagamentos import settings
    monkeypatch.setattr(settings, "MP_ACCESS_TOKEN", "TEST-local")
    monkeypatch.setattr(httpx,"post",lambda url,**kw: httpx.Response(
        201,json={"id":"local"},request=httpx.Request("POST",url)))
    async with apps_e_clientes["client_cls"]() as client:
        r = await client.post("http://localhost:8000/pagamentos/checkout",
            headers={"Authorization": "Bearer "+apps_e_clientes["tok1"]},
            json={"nome_plano":"institucional", "documento_cont":"00000000000",
                  "meses":6, "professores":7})
        r.raise_for_status()
        assert r.json()["valor"] == 1392.66
        assert r.json()["professores"] == 7


async def test_antecipacao_acumula_meses_sem_duplicar(apps_e_clientes, monkeypatch):
    from services.pagamentos import settings
    from datetime import date
    from calendar import monthrange
    monkeypatch.setattr(settings, "MP_ACCESS_TOKEN", "TEST-local")
    monkeypatch.setattr(settings, "MP_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    def resposta(url, dados):
        return httpx.Response(200,json=dados,request=httpx.Request("GET",url))
    monkeypatch.setattr(httpx,"post",lambda url,**kw: resposta(url,{"id":"pref-local"}))
    base = "http://localhost:8000/pagamentos"
    headers = {"Authorization":"Bearer "+apps_e_clientes["tok1"]}
    hoje = date.today()
    async with apps_e_clientes["client_cls"]() as client:
        for pid in [400,401]:
            compra = (await client.post(base+"/checkout",headers=headers,json={
                "nome_plano":"pro","meses":6,"documento_cont":"00000000000"})).json()
            evento = {"id":pid,"external_reference":compra["external_reference"],
                      "transaction_amount":242.46,"status":"approved","currency_id":"BRL"}
            monkeypatch.setattr(httpx,"get",lambda url,**kw: resposta(url,evento))
            for _ in range(2):
                (await client.post(base+"/webhook/mercadopago",json={
                    "type":"payment","data":{"id":pid}})).raise_for_status()
            consulta = await client.get(base+"/"+str(compra["id_pgto"]),headers=headers)
            consulta.raise_for_status()
            mes = (hoje.month+5)%12+1
            dia = min(hoje.day,monthrange(hoje.year+int(hoje.month>6),mes)[1])
            esperado = date(hoje.year+int(hoje.month>6),mes,dia)
            assert consulta.json()["data_fim"] == esperado.isoformat()
            hoje = esperado


async def test_assinatura_exige_pagamento_e_cancelamento_preserva_periodo(apps_e_clientes, monkeypatch):
    from services.pagamentos import settings
    monkeypatch.setattr(settings,"MP_ACCESS_TOKEN","TEST-local")
    monkeypatch.setattr(settings,"MP_WEBHOOK_SECRET","")
    monkeypatch.setattr(settings,"ENVIRONMENT","test")
    monkeypatch.setattr(settings,"MP_SUCCESS_URL","https://example.org/retorno")
    base = "http://localhost:8000/pagamentos"
    def resposta(url, dados):
        return httpx.Response(200, json=dados, request=httpx.Request("GET",url))
    assinatura = {"id":"abc123","init_point":"https://example.org/assinar","status":"pending"}
    def criar(url, **kw):
        assert url.endswith("/preapproval")
        payload = kw["json"]
        assert payload["auto_recurring"]["frequency_type"] == "months"
        assert payload["auto_recurring"]["transaction_amount"] == 44.90
        assinatura["external_reference"] = payload["external_reference"]
        return resposta(url,assinatura)
    monkeypatch.setattr(httpx,"post",criar)
    async with apps_e_clientes["client_cls"]() as client:
        cadastro = {"nomeProf":"Assinante Teste","emailprof":"assinante@example.org","senhaProf":"Pagamento!Local2026"}
        (await client.post("http://localhost:8000/autenticar/cadastro",json=cadastro)).raise_for_status()
        login = await client.post("http://localhost:8000/autenticar/login",data={
            "indentificador":cadastro["emailprof"],"senhaProf":cadastro["senhaProf"]})
        headers = {"Authorization":"Bearer "+login.json()["access_token"]}
        dados = {"nome_plano":"pro","documento_cont":"00000000000"}
        inicio = await client.post(base+"/assinaturas",headers=headers,json=dados)
        assert inicio.status_code==201, inicio.text
        compra = inicio.json()
        assert compra["status"] == "pendente"
        assert (await client.post(base+"/assinaturas",headers=headers,json=dados)).status_code==409
        assert (await client.post(base+"/checkout",headers=headers,json=dados)).status_code==409
        url = base+"/"+str(compra["id_pgto"])
        assert not (await client.get(url,headers=headers)).json()["permissoes_liberadas"]
        assinatura["status"] = "authorized"
        def consultar(url, **kw):
            if "/preapproval/" in url:
                return resposta(url, assinatura)
            if "/authorized_payments/" in url:
                return resposta(url, {"preapproval_id":"abc123","payment":{"id":url.split("/")[-1]}})
            return resposta(url,{"id":url.split("/")[-1],"external_reference":compra["external_reference"],
                                 "transaction_amount":44.90,"currency_id":"BRL","status":"approved"})
        monkeypatch.setattr(httpx,"get",consultar)
        async def notificar(tipo, identificador):
            r = await client.post(base+"/webhook/mercadopago",json={"type":tipo,"data":{"id":identificador}})
            r.raise_for_status()
            return r.json()
        await notificar("subscription_preapproval","abc123")
        assert not (await client.get(url,headers=headers)).json()["permissoes_liberadas"]
        await notificar("subscription_authorized_payment",9001)
        primeiro = (await client.get(url,headers=headers)).json()
        assert primeiro["permissoes_liberadas"]
        await notificar("subscription_authorized_payment",9002)
        segundo = (await client.get(url,headers=headers)).json()
        assert segundo["data_fim"] > primeiro["data_fim"]
        await notificar("subscription_authorized_payment",9002)
        assert (await client.get(url,headers=headers)).json()["data_fim"] == segundo["data_fim"]
        lista = await client.get(base+"/assinaturas", headers=headers)
        lista.raise_for_status()
        assert len(lista.json()) == 1
        def cancelar(url, **kw):
            assert url.endswith("/preapproval/abc123")
            assert kw["json"]["status"] == "cancelled"
            return resposta(url,{"status":"cancelled"})
        monkeypatch.setattr(httpx,"put",cancelar)
        cancelar_url = base + "/assinaturas/" + str(compra["id_contrato"]) + "/cancelar"
        estranho = {"Authorization":"Bearer "+apps_e_clientes["tok1"]}
        assert (await client.post(cancelar_url,headers=estranho)).status_code == 404
        (await client.post(cancelar_url,headers=headers)).raise_for_status()
        apos = (await client.get(url,headers=headers)).json()
        assert apos["permissoes_liberadas"] and apos["data_fim"] == segundo["data_fim"]
        assert (await client.get(base+"/assinaturas", headers=headers)).json() == []


async def test_gratuito_escolhe_turmas_e_preserva_historico(apps_e_clientes):
    ctx = apps_e_clientes
    db = ctx["db_database"]
    base = "http://localhost:8000"
    async with ctx["client_cls"]() as client:
        cadastro = {"nomeProf":"Docente Exemplo","emailprof":"limite@example.org","senhaProf":"Limite@Seguro2026"}
        resposta = await client.post(base+"/autenticar/cadastro",json=cadastro)
        resposta.raise_for_status()
        login = await client.post(base+"/autenticar/login",data={
            "indentificador":cadastro["emailprof"],"senhaProf":cadastro["senhaProf"]})
        headers = {"Authorization":"Bearer "+login.json()["access_token"]}
        perfil = (await client.get(base+"/autenticar/me",headers=headers)).json()
        uid = perfil["id_usuario"]
        escola = (await client.get(base+"/escolas",headers=headers)).json()[0]["id_escola"]
        with db.Session(db.engine) as sess:
            pro = sess.scalar(db.select(db.Plano).filter_by(nome_plano="pro"))
            contrato = db.Contrato(fk_Plano_id_plano=pro.id_plano,status_contrato="ativo",
                                   data_fim=datetime.now().date()-timedelta(days=10))
            sess.add(contrato)
            sess.flush()
            sess.get(db.Escola,escola).fk_Contrato_id_cont=contrato.id_cont
            sess.add(db.User_cont(fk_Usuario_id_usuario=uid,fk_Contrato_id_cont=contrato.id_cont,eh_pagador=True))
            turmas = []
            for letra in "ABC":
                turma = db.Turma(nome_turma="3º "+letra,id_prof=uid,fk_Escola_id_escola=escola)
                sess.add(turma)
                sess.flush()
                turmas.append(turma.id_turma)
            aluno = db.Aluno(nome_aluno="Estudante",idade_aluno=8,neuro_aluno="Não informada",
                             fk_Turma_id_turma=turmas[2],id_prof=uid)
            sess.add(aluno)
            sess.commit()
            aid=aluno.id_aluno
        url=base+"/planos/selecao"
        estado=await client.get(url,headers=headers)
        estado.raise_for_status()
        assert estado.json()["obrigatoria"]
        dados={"escolas":[escola],"turmas":turmas,"alunos":[]}
        assert (await client.put(url,headers=headers,json=dados)).status_code==422
        dados["turmas"]=turmas[:2]
        (await client.put(url,headers=headers,json=dados)).raise_for_status()
        assert (await client.get(base+f"/Alunos/{aid}",headers=headers)).status_code==200
        assert (await client.patch(base+f"/Alunos/{aid}/descricao",headers=headers,
                                  json={"desc_aluno":"Novo perfil"})).status_code==403
        dados["turmas"]=turmas[1:]
        assert (await client.put(url,headers=headers,json=dados)).status_code==409
        assert (await client.put(base+f"/Alunos/{aid}",headers=headers,json={
            "nome":"Outro","idade":8,"turma":turmas[2],"neurodivergencia":"Não informada"})).status_code==403
        assert (await client.put(base+f"/turma/{turmas[2]}",headers=headers,json={
            "nome":"Outro","disciplinas":["Ciências"]})).status_code==403
        assert (await client.post(base+"/Alunos/RecebeAluno",headers=headers,json={
            "nome":"Novo","idade":8,"turma":turmas[2],"neurodivergencia":"Não informada"})).status_code==403
        assert (await client.get(base+"/autenticar/me",headers=headers)).json()["plano"]=="normal"


async def test_institucional_plus_exclusivo_da_equipe(apps_e_clientes, monkeypatch):
    from services.pagamentos import settings
    monkeypatch.setattr(settings,"MP_ACCESS_TOKEN","")
    headers = {"Authorization":"Bearer "+apps_e_clientes["tok1"]}
    async with apps_e_clientes["client_cls"]() as client:
        for rota in ["checkout","assinaturas"]:
            r = await client.post("http://localhost:8000/pagamentos/"+rota, headers=headers,
                json={"nome_plano":"institucional_plus","email_institucional":"rede@example.org",
                      "documento_cont":"00000000000"})
            assert r.status_code == 403


@pytest.fixture
def rede_teste(apps_e_clientes, request):
    ctx = apps_e_clientes
    db, seguranca = ctx["db_database"],ctx["db_security"]
    with db.Session(db.engine) as sess:
        gestor = db.Usuario(nome_usuario="Gestor Rede",email_usuario=f"diretor{request.node.name[:45]}@example.org",tipo_usuario="adm_institucional")
        equipe = db.Usuario(nome_usuario="Equipe",email_usuario=f"equipe{request.node.name[:45]}@example.org",tipo_usuario="adm_sistema")
        sess.add_all([gestor,equipe])
        sess.flush()
        plano=sess.scalar(db.select(db.Plano).filter_by(nome_plano="institucional_plus"))
        contrato=db.Contrato(status_contrato="ativo",fk_Plano_id_plano=plano.id_plano,max_qtd_user=50)
        sess.add(contrato)
        sess.flush()
        grupo=db.Grupo(nome_grupo="Rede Exemplo",fk_Usuario_id_usuario=gestor.id_usuario,fk_Contrato_id_cont=contrato.id_cont)
        sess.add(grupo)
        sess.flush()
        sess.add(db.User_grupo(fk_Grupo_id_grupo=grupo.id_grupo,fk_Usuario_id_usuario=gestor.id_usuario,papel="adm"))
        sess.add(db.Escola(nome_escola="Horizonte",fk_Grupo_id_grupo=grupo.id_grupo,fk_Contrato_id_cont=contrato.id_cont))
        sess.commit()
        def cabecalho(u):
            return {"Authorization":"Bearer "+seguranca.criar_access_token(ctx["obter_claims"](sess,u),timedelta(minutes=30))}
        return grupo.id_grupo,contrato.id_cont,cabecalho(gestor),cabecalho(equipe)


async def test_rede_protege_conta_pessoal(apps_e_clientes, rede_teste):
    grupo,_,gestor,equipe = rede_teste
    url = f"http://localhost:8000/grupos/{grupo}/professores"
    async with apps_e_clientes["client_cls"]() as client:
        pedido={"email":"ana@escola.com"}
        assert (await client.post(url,headers=gestor,json=pedido)).status_code == 403
        assert (await client.post(url,headers=equipe,json=pedido)).status_code == 409


async def test_importar_rede_modelo_previa_confirmacao(apps_e_clientes,rede_teste):
    import openpyxl
    grupo,_,gestor,equipe=rede_teste
    base="http://localhost:8000/admin/sistema"
    async with apps_e_clientes["client_cls"]() as client:
        modelo=await client.get(base+"/modelo-professores",headers=equipe)
        modelo.raise_for_status()
        livro=openpyxl.load_workbook(io.BytesIO(modelo.content))
        assert [c.value for c in livro.active[1]]==["Nome","E-mail","Escola","Disciplinas","Perfil"]
        livro.active.append(["Ana Modelo","rede-teste@example.org","Horizonte","Ciências, Artes","Professor"])
        conteudo=io.BytesIO()
        livro.save(conteudo)
        arquivos={"arquivo":("rede.xlsx",conteudo.getvalue())}
        url=f"{base}/redes/{grupo}/importar"
        assert (await client.post(url,headers=gestor,files=arquivos)).status_code==403
        previa=await client.post(url,headers=equipe,files=arquivos)
        previa.raise_for_status()
        assert previa.json()["validos"]==1 and not previa.json()["confirmado"]
        aplicado=await client.post(url+"?confirmar=true",headers=equipe,files=arquivos)
        aplicado.raise_for_status()
        assert aplicado.json()["confirmado"]
        repetido=await client.post(url,headers=equipe,files=arquivos)
        assert repetido.json()["validos"]==0 and repetido.json()["erros"]


async def test_rede_vencida_bloqueia_sessao_e_reabre(apps_e_clientes, rede_teste):
    from datetime import date
    _,cid,gestor,equipe=rede_teste
    db=apps_e_clientes["db_database"]
    url="http://localhost:8000/autenticar/me"
    async with apps_e_clientes["client_cls"]() as client:
        assert (await client.get(url,headers=gestor)).status_code==200
        with db.Session(db.engine) as s:
            contrato=s.get(db.Contrato,cid)
            contrato.data_fim=date.today()-timedelta(days=1)
            s.commit()
            bloqueio=await client.get(url,headers=gestor)
            assert bloqueio.status_code==403
            assert "renov" in bloqueio.json()["detail"].lower()
            assert (await client.get(url,headers=equipe)).status_code==200
            contrato.data_fim=date.today()+timedelta(days=30)
            s.commit()
            assert (await client.get(url,headers=gestor)).status_code==200


async def test_pei_disponivel_antes_do_storage(apps_e_clientes, monkeypatch):
    import time
    import base64
    from services import storage
    ctx = apps_e_clientes
    from api.routes import pei
    from unittest.mock import AsyncMock
    from api.routes import dashboard_aluno
    sintese = AsyncMock(wraps=dashboard_aluno.gerar_contexto_sintetizado_aluno)
    indexar = AsyncMock()
    monkeypatch.setattr(dashboard_aluno, "gerar_contexto_sintetizado_aluno", sintese)
    monkeypatch.setattr(pei, "indexar_contexto_aluno_pgvector", indexar)
    obter_turma = AsyncMock(wraps=pei.obter_turma)
    monkeypatch.setattr(pei, "obter_turma", obter_turma)
    consultas = []
    monkeypatch.setattr(pei, "_buscar_habilidades_curriculares",
                        lambda disciplina, ano, contexto: consultas.append(contexto) or [])
    enviados = []
    def enviar(chave, dados, mime):
        time.sleep(1)
        enviados.append(dados)
        return "supabase://teste/" + chave

    monkeypatch.setattr(storage, "_supabase_configurado", lambda: True)
    monkeypatch.setattr(storage, "_upload_supabase", enviar)
    monkeypatch.setattr(storage, "_download_supabase", lambda caminho: enviados[-1])
    headers = {"Authorization": f"Bearer {ctx['tok1']}"}
    url = f"http://localhost:8000/AI/pei/aluno/{ctx['id_aluno']}"
    async with ctx["client_cls"]() as cliente:
        inicio = time.perf_counter()
        resposta = await cliente.post(url, headers=headers, json={
            "nome_professor_regente":"Mariana Ficticia",
            "componente_curricular":"Matemática",
            "respostas":[{"numero_pergunta_geral":1,"pergunta":"O que consegue fazer?",
                          "resposta":"Lucas Silva soma com material concreto."}]})
        resposta.raise_for_status()
        assert obter_turma.await_count == 1
        assert consultas and "Lucas" not in consultas[0] and "material concreto" in consultas[0]
        assert "Mariana Ficticia" in resposta.json()["documento_gerado"]
        for enviado in (sintese.await_args.kwargs["contexto_pei"], " ".join(indexar.await_args.kwargs["textos"])):
            assert "Mariana Ficticia" not in enviado
            assert "Lucas Silva" not in enviado
            assert "material concreto" in enviado
        print("TEMPO_PEI_MS", round((time.perf_counter()-inicio)*1000))
        dados = resposta.json()
        doc = base64.b64decode(dados["documento_docx_base64"])
        assert doc.startswith(b"PK") and not enviados
        download = url + "/" + dados["pei_id"] + "/docx"
        assert (await cliente.get(download,headers=headers)).content == doc
        db = ctx["db_database"]
        with db.Session(db.engine) as s:
            outro = db.Usuario(nome_usuario="Docente externo", email_usuario="externo-pei@example.org", tipo_usuario="normal")
            s.add(outro)
            s.commit()
            token = ctx["db_security"].criar_access_token(ctx["obter_claims"](s, outro), timedelta(minutes=10))
        assert (await cliente.get(download,headers={"Authorization":f"Bearer {token}"})).status_code == 403
        with monkeypatch.context() as falha:
            def indisponivel(*args):
                raise TimeoutError()
            falha.setattr(storage, "_upload_supabase", indisponivel)
            storage.processar_fila_pei()
        assert not enviados
        assert (await cliente.get(download,headers=headers)).content == doc
        db = ctx["db_database"]
        with db.Session(db.engine) as sessao:
            pendente = sessao.get(db.EnvioPei, dados["pei_id"])
            assert pendente.tentativas == 1
            pendente.proxima_tentativa = datetime.now(timezone.utc) - timedelta(seconds=1)
            sessao.commit()
        storage.processar_fila_pei()
        assert enviados == [doc]
        assert (await cliente.get(download,headers=headers)).content == doc
        storage.processar_fila_pei()
        assert enviados == [doc]


async def test_sugestao_personalizada(apps_e_clientes, monkeypatch):
    from api.routes import query
    ctx = apps_e_clientes
    db = ctx["db_database"]
    prompts = []
    async def gerar(prompt, **kwargs):
        prompts.append(prompt)
        return "Use cartões de animais em pares."
    monkeypatch.setattr(query, "gerar_resposta_async", gerar)
    buscas = []
    monkeypatch.setattr(query, "buscar_documentos_referencia", lambda texto, **k: buscas.append(texto) or [])
    with db.Session(db.engine) as sess:
        aluno = db.Aluno(nome_aluno="Zuleica Exemplo", idade_aluno=9, neuro_aluno="TEA",
            desc_aluno="Zuleica prefere cartões de animais.", perfil_ia="Evitar estímulos sonoros.",
            fk_Turma_id_turma=sess.get(db.Aluno,ctx["id_aluno"]).fk_Turma_id_turma,id_prof=ctx["id_user_1"])
        sess.add(aluno)
        sess.commit()
        url=f"http://localhost:8000/AI/acompanhamento/aluno/{aluno.id_aluno}/sugestao"
        pedido={"disciplina":"Matemática","foco":"Foco e atenção","bimestre":2,
                "observacao":"Zuleica Exemplo contou em pares."}
        headers={"Authorization":"Bearer "+ctx["tok1"]}
        async with ctx["client_cls"]() as client:
            r=await client.post(url,headers=headers,json=pedido)
            assert r.status_code==200, r.text
            assert len(prompts)==1
            for termo in ["cartões de animais","Evitar estímulos sonoros","contou em pares","Matemática","Foco e atenção"]:
                assert termo in prompts[0]
            assert "zuleica" not in prompts[0].lower()
            assert "Matemática" in buscas[0] and "contou em pares" not in buscas[0]
            aluno.desc_aluno = aluno.perfil_ia = None
            sess.commit()
            pedido["observacao"]=""
            assert (await client.post(url,headers=headers,json=pedido)).status_code==422
            assert len(prompts)==1


def test_pei_reutiliza_apenas_modelo_sem_misturar_documentos(monkeypatch, tmp_path):
    import shutil
    from api.routes import pei
    modelo = tmp_path / "base.docx"
    shutil.copyfile(pei._localizar_modelo_docx(), modelo)
    monkeypatch.setattr(pei, "_localizar_modelo_docx", lambda: modelo)
    leituras = []
    abrir = zipfile.ZipFile.__init__
    def contar(self, arquivo, *args, **kwargs):
        if arquivo == modelo:
            leituras.append(arquivo)
        abrir(self, arquivo, *args, **kwargs)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", contar)
    def criar(nome):
        doc = pei.montar_docx_pei(nome, {i: f"Registro exclusivo {nome}" for i in range(1,5)})
        with zipfile.ZipFile(io.BytesIO(doc)) as pacote:
            assert pacote.testzip() is None
            assert pacote.namelist().count("word/document.xml") == 1
            return pacote.read("word/document.xml").decode()
    a, b = criar("TesteAlfa"), criar("TesteBeta")
    assert "TesteAlfa" in a and "TesteBeta" not in a
    assert "TesteBeta" in b and "TesteAlfa" not in b
    assert len(leituras) == 1


@pytest.mark.parametrize("repetidas", [2, 4])
def test_pei_recusa_secoes_duplicadas(monkeypatch, repetidas):
    from api.routes import pei
    from types import SimpleNamespace
    import json
    monkeypatch.setattr(pei,"get_settings",lambda:SimpleNamespace(LLM_PROVIDER="gemini"))
    monkeypatch.setattr(pei,"gerar_resposta",lambda **kw:json.dumps({
        str(i): ("O estudante terá apoio individual na atividade." if i <= repetidas
                 else f"Para o objetivo {i}, ofereça material concreto.") for i in range(1,5)
    }))
    with pytest.raises(pei.LLMIndisponivelError):
        pei.gerar_respostas_gerais_pei("Estudante",8,"Outro","Conta objetos.",[])


@pytest.mark.asyncio
async def test_rascunho_pei_privado_com_controle_de_versao(apps_e_clientes):
    ctx = apps_e_clientes
    url = f"http://localhost:8000/Alunos/{ctx['id_aluno']}/rascunho-pei"
    h = {"Authorization": f"Bearer {ctx['tok1']}"}
    db = ctx["db_database"]
    with db.Session(db.engine) as sessao:
        externo = db.Usuario(nome_usuario="Externo", email_usuario="externo-rascunho@example.org", tipo_usuario="normal")
        sessao.add(externo)
        sessao.commit()
        token = ctx["db_security"].criar_access_token(
            ctx["obter_claims"](sessao, externo), timedelta(minutes=10)
        )
    outro = {"Authorization": f"Bearer {token}"}
    filtro = {"disciplina": "Matemática", "bimestre": 1, "ano": 2026}
    dados = {"conteudo": {"respostas": {"q1": {"freeText": "Usa blocos"}}}, "versao": 0}
    async with ctx["client_cls"]() as client:
        async def salvar():
            return await client.put(url, params=filtro, headers=h, json=dados)
        assert (await salvar()).status_code == 200
        assert (await salvar()).status_code == 409
        proximo = {**filtro, "ano": 2027}
        assert (await client.get(url, params=proximo, headers=h)).json() is None
        assert (await client.put(url, params=proximo, headers=h, json=dados)).status_code == 200
        rotina = "http://localhost:8000/Alunos/rotina/pendencias"
        antigas = (await client.get(rotina, params={"ano": 2025, "bimestre": 1}, headers=h)).json()
        assert all(not item["rascunhos"] for item in antigas)
        assert (await client.delete(url, params={**proximo, "versao": 1}, headers=h)).status_code == 204
        assert (await client.get(url, params=filtro, headers=outro)).status_code == 403
        assert (await client.get(url, params={**filtro, "bimestre": 2}, headers=h)).json() is None
        registro = (await client.get(url, params=filtro, headers=h)).json()
        assert registro["conteudo"] == dados["conteudo"]
        assert (await client.delete(url, params={**filtro, "versao": registro["versao"]}, headers=h)).status_code == 204
        assert (await client.get(url, params=filtro, headers=h)).json() is None


def test_migracao_rascunho_legado_preserva_conteudo_e_versao(apps_e_clientes):
    db = apps_e_clientes["db_database"]
    with db.create_engine("sqlite://").begin() as conn:
        eng = conn.engine
        conn.exec_driver_sql("""CREATE TABLE rascunho_pei (
            id_aluno INTEGER, id_prof INTEGER, disciplina TEXT, bimestre INTEGER,
            conteudo TEXT, versao INTEGER, PRIMARY KEY (id_aluno,id_prof,disciplina,bimestre)
        )""")
        conn.exec_driver_sql("INSERT INTO rascunho_pei VALUES (1,2,'arte',3,'rascunho original',4)")
    db._migrar_rascunhos_anuais(eng)
    db._migrar_rascunhos_anuais(eng)
    with eng.begin() as conn:
        assert conn.exec_driver_sql("SELECT ano, conteudo, versao FROM rascunho_pei").all() == [
            (2026, "rascunho original", 4)]
        conn.exec_driver_sql("INSERT INTO rascunho_pei VALUES (2027,1,2,'arte',3,'texto novo',1)")
    eng.dispose()
