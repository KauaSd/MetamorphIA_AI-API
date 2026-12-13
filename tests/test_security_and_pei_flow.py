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


async def test_jornada_pei_chat_memoria_e_expiracao(apps_e_clientes):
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

        # O gateway devolve a orientação ao docente sem gravar a entrada recusada.
        rejeitada = await client.post(
            f"http://localhost:8000/AI/chat/aluno/{id_aluno}",
            headers=h1, json={"mensagem": "Incluir no PEI o contato ficticio@example.org"},
        )
        assert rejeitada.status_code == 200 and rejeitada.json()["descartar_entrada"]
        banco = ctx["db_database"]
        with banco.Session(banco.engine) as sess:
            assert sess.get(banco.conversas, rejeitada.json()["conversa_id"]) is None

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
        lista = (await client.get(url, headers=titular)).json()
        assert [(r["bimestre"], r["observacao"], r["sugestao"]) for r in lista] == [
            (2, "Com pistas", "Usar material concreto"), (1, "Com apoio", None),
        ]


async def test_saude_distingue_acervo_vazio(apps_e_clientes):
    async with apps_e_clientes["client_cls"]() as client:
        r = await client.get("http://localhost:8001/health/deep")
        assert r.json()["chroma_documentos"] == "empty"
