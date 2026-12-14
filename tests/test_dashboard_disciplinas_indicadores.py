from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import tempfile

import httpx
import pytest


@pytest.fixture(scope="module")
def clientes_dashboard():
    tmp_dir = tempfile.mkdtemp(prefix="metamorphia_dash_")
    os.environ["ENVIRONMENT"] = "test"
    os.environ["ENABLE_MOCK_ROUTES"] = "false"
    os.environ["LLM_PROVIDER"] = "mock"
    os.environ["SECRET_KEY"] = "chave_teste_integracao_muito_segura_com_mais_de_32_bytes_2026"
    os.environ["BD_ACCESS"] = f"sqlite:///{Path(tmp_dir) / 'test_dash.db'}"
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
    spec_db = importlib.util.spec_from_file_location("db_main_dash_test", db_app_dir / "main.py")
    db_main = importlib.util.module_from_spec(spec_db)
    spec_db.loader.exec_module(db_main)

    import database as db_database
    from schemas.schemas import Professor
    from services.users import cria_prof, emitir_par_tokens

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
                nomeProf="Maria Silva Santos",
                emailprof="maria@escola.com",
                senhaProf="SenhaForte@2026!",
                nome_escola_inicial="Escola Teste",
            ),
        )
        u1 = sess.get(db_database.Usuario, r1["id_usuario"])
        escola = sess.execute(db_database.select(db_database.Escola)).scalars().first()
        turma = db_database.Turma(
            nome_turma="3º Ano B",
            fk_Escola_id_escola=escola.id_escola,
            fk_Usuario_id_usuario=u1.id_usuario,
        )
        sess.add(turma)
        sess.flush()
        aluno = db_database.Aluno(
            nome_aluno="Lucas Teste",
            idade_aluno=12,
            neuro_aluno="TDAH",
            desc_aluno="Atenção fragmentada em tarefas longas.",
            fk_Turma_id_turma=turma.id_turma,
            fk_Usuario_id_usuario=u1.id_usuario,
        )
        sess.add(aluno)
        sess.commit()
        token = emitir_par_tokens(sess, u1).access_token
        id_aluno = aluno.id_aluno

    try:
        yield transport_db, transport_ia, token, id_aluno
    finally:
        httpx.AsyncClient = orig_async_client


@pytest.mark.asyncio
async def test_disciplinas_peis_por_disciplina_e_indicadores(clientes_dashboard):
    transport_db, transport_ia, token, id_aluno = clientes_dashboard
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=transport_db, base_url="http://localhost:8000") as db_cli, \
               httpx.AsyncClient(transport=transport_ia, base_url="http://localhost:8001") as ia_cli:
        # 1. Catálogo de disciplinas
        r_disc_db = await db_cli.get("/disciplinas")
        assert r_disc_db.status_code == 200
        assert any(d["id"] == "mat" and d["nome"] == "Matemática" for d in r_disc_db.json())

        r_disc_ia = await ia_cli.get("/disciplinas")
        assert r_disc_ia.status_code == 200
        assert len(r_disc_ia.json()) >= 5

        # 2. Verifica flags iniciais em /autenticar/me e /escolas
        r_me_ini = await db_cli.get("/autenticar/me", headers=headers)
        assert r_me_ini.status_code == 200
        assert r_me_ini.json()["perfil_professor_feito"] is True
        assert r_me_ini.json()["identificacao_feita"] is False
        assert r_me_ini.json()["tutorial_visto"] is False
        assert r_me_ini.json()["tutorial_institucional_visto"] is False
        assert r_me_ini.json()["escola_institucional"] is False

        r_esc = await db_cli.get("/escolas", headers=headers)
        assert r_esc.status_code == 200
        assert len(r_esc.json()) >= 1
        assert "institucional" in r_esc.json()[0]
        assert r_esc.json()[0]["institucional"] is False

        # 2b. Modal 1 (FormIdentificacaoProfessor): envia nomeReal + tags sem alterar identificacao_feita
        tags_prof = ["Matemática", "L. Portuguesa", "Ciências", "L. Inglesa", "História"]
        r_modal1 = await db_cli.put(
            "/autenticar/EditaProfessor/",
            headers=headers,
            json={
                "nomeReal": "Maria Silva Santos",
                "emailprof": "maria@escola.com",
                "numprof": "11999999999",
                "tags": tags_prof,
            },
        )
        assert r_modal1.status_code == 200
        assert r_modal1.json()["perfil_professor_feito"] is True
        assert r_modal1.json()["identificacao_feita"] is False
        assert r_modal1.json()["nome_real"] == "Maria Silva Santos"

        # 2c. Modal 2 (FormIdentificacao): envia nomeProf ("Como devemos te chamar?") -> marca identificacao_feita=True
        r_edit = await db_cli.put(
            "/autenticar/EditaProfessor/",
            headers=headers,
            json={
                "nomeProf": "Prof. Maria",
                "nomeReal": "Maria Silva Santos",
                "emailprof": "maria@escola.com",
                "numprof": "11999999999",
                "tags": tags_prof,
            },
        )
        assert r_edit.status_code == 200
        assert r_edit.json()["perfil_professor_feito"] is True
        assert r_edit.json()["identificacao_feita"] is True

        # 2c. Marca tutorial normal e institucional via PATCH /autenticar/tutorial
        r_tut = await db_cli.patch(
            "/autenticar/tutorial",
            headers=headers,
            json={"tutorial_visto": True},
        )
        assert r_tut.status_code == 200
        assert r_tut.json() == {"tutorial_visto": True, "tutorial_institucional_visto": False}

        r_tut_inst = await db_cli.patch(
            "/autenticar/tutorial",
            headers=headers,
            json={"tutorial_institucional_visto": True, "tutorial_visto": True},
        )
        assert r_tut_inst.status_code == 200
        assert r_tut_inst.json() == {"tutorial_visto": True, "tutorial_institucional_visto": True}

        r_me_fim = await db_cli.get("/autenticar/me", headers=headers)
        assert r_me_fim.status_code == 200
        assert r_me_fim.json()["identificacao_feita"] is True
        assert r_me_fim.json()["tutorial_visto"] is True
        assert r_me_fim.json()["tutorial_institucional_visto"] is True

        # 3. Inicia PEI de L. Portuguesa -> deve marcar como em_andamento
        r_ini = await db_cli.post(
            f"/AI/pei/aluno/{id_aluno}/inicial",
            headers=headers,
            json={"componente_curricular": "L. Portuguesa"},
        )
        assert r_ini.status_code == 200

        # 4. Conclui PEI de Matemática -> deve marcar como concluido e gerar indicadores + metas
        r_pei = await db_cli.post(
            f"/AI/pei/aluno/{id_aluno}",
            headers=headers,
            json={
                "componente_curricular": "Matemática",
                "ano_escolar": "3º Ano",
                "periodo_bimestre": 1,
                "respostas": [
                    {"pergunta": "Habilidades", "resposta": "Comandos curtos e apoio visual."}
                ],
            },
        )
        assert r_pei.status_code == 200
        body_pei = r_pei.json()
        assert not body_pei.get("indicadores_desenvolvimento")
        assert not body_pei.get("metas_bimestre")

        # 6. Dashboard consolidado e descrição breve
        r_dash = await db_cli.get(f"/AI/dashboard/aluno/{id_aluno}", headers=headers)
        assert r_dash.status_code == 200
        dash = r_dash.json()
        assert dash.get("desc_aluno") == "Atenção fragmentada em tarefas longas."
        assert dash.get("descricao_breve")

        r_breve = await db_cli.get(f"/AI/aluno/{id_aluno}/descricao-breve", headers=headers)
        assert r_breve.status_code == 200
        assert r_breve.json()["id_aluno"] == id_aluno
        assert r_breve.json()["descricao_breve"]

        peis_disc = dash["peis_por_disciplina"]
        assert peis_disc["status_geral"] == "EM ANDAMENTO"
        assert peis_disc["atrasado"] is False
        assert peis_disc["prazo_expirado"] is False
        assert peis_disc["concluidos"] == 1
        assert peis_disc["total"] == 5
        mapa_status = {d["disciplina"]: d["status"] for d in peis_disc["disciplinas"]}
        assert mapa_status == {
            "Matemática": "concluido",
            "L. Portuguesa": "em_andamento",
            "Ciências": "nao_iniciado",
            "L. Inglesa": "nao_iniciado",
            "História": "nao_iniciado",
        }

        assert dash["indicadores_desenvolvimento"] == []
        assert dash["metas_bimestre"] == []

        # Trocar matérias deve recalcular o acesso usando a turma, sem apagar PEIs anteriores.
        aluno_url = f"/Alunos/{id_aluno}"
        turma_id = (await db_cli.get(aluno_url, headers=headers)).json()["id_turma"]

        async def editar_materias(materias, faltantes):
            alteracao = await db_cli.put(f"/turma/{turma_id}", headers=headers,
                                         json={"nome":"3º Ano B", "disciplinas":materias})
            alteracao.raise_for_status()
            turma = (await db_cli.get(f"/turma/{turma_id}", headers=headers)).json()
            assert turma["disciplinas"] == materias
            perfil = (await db_cli.get(aluno_url, headers=headers)).json()
            painel = (await db_cli.get(f"/AI/dashboard/aluno/{id_aluno}", headers=headers)).json()
            resumo = painel["peis_por_disciplina"]
            assert [d["disciplina"] for d in resumo["disciplinas"]] == materias
            assert perfil["disciplinas_pendentes"] == resumo["pendentes"] == faltantes
            assert perfil["todos_peis_concluidos"] == resumo["todos_concluidos"] == (not faltantes)

        duplicadas = await db_cli.put(f"/turma/{turma_id}", headers=headers,
            json={"nome":"3º Ano B", "disciplinas":["Ed. Física", "Educação Física", "Matemática", "Matematica"]})
        duplicadas.raise_for_status()
        assert duplicadas.json()["disciplinas"] == ["Ed. Física", "Matemática"]

        perfil_atual = (await db_cli.get("/autenticar/me", headers=headers)).json()
        await editar_materias(["Matemática", "Ciências"], ["Ciências"])
        atribuicao = await db_cli.put(f"/turma/{turma_id}/professores", headers=headers, json={
            "id_usuario":perfil_atual["id_usuario"], "disciplinas":["Matemática","Ciências"]})
        atribuicao.raise_for_status()
        await editar_materias(["Matemática"], [])
        await editar_materias(["Matemática", "Geografia"], ["Geografia"])
        bloqueado = await db_cli.post(f"/AI/chat/aluno/{id_aluno}", headers=headers,
                                      json={"mensagem":"Como trabalhar com mapas?"})
        assert bloqueado.status_code == 403
        assert "Geografia" in bloqueado.text
        await editar_materias(["Geografia"], ["Geografia"])
        await editar_materias(["Matemática"], [])
        liberado = await db_cli.post(f"/AI/chat/aluno/{id_aluno}", headers=headers,
                                    json={"mensagem":"Como trabalhar com material concreto?"})
        assert liberado.status_code == 200
        await editar_materias(tags_prof, tags_prof[1:])

        # O chat é liberado após a conclusão dos PEIs de todas as disciplinas do docente.
        for componente in tags_prof:
            if componente != "Matemática":
                pei = await db_cli.post(f"/AI/pei/aluno/{id_aluno}", headers=headers, json={
                    "componente_curricular": componente,
                    "respostas": [{"pergunta": "Observação", "resposta": "Participa com apoio visual."}],
                })
                assert pei.status_code == 200
        # 5. Chat com feedback e conversa_id inédito gerado pelo frontend (con_...)
        r_chat = await db_cli.post(
            f"/AI/chat/aluno/{id_aluno}",
            headers=headers,
            json={
                "conversa_id": "con_frontend_999",
                "mensagem": "Na aula hoje o aluno adorou a atividade visual e focou muito bem!",
            },
        )
        assert r_chat.status_code == 200
        body_chat = r_chat.json()
        assert body_chat["conversa_id"] == "con_frontend_999"
        assert not body_chat.get("indicadores_desenvolvimento")

        # 7. Conversas em lote (GET /conversas e GET /AI/conversas)
        r_lote_ia = await ia_cli.get(f"/conversas?aluno_ids={id_aluno}", headers=headers)
        assert r_lote_ia.status_code == 200
        lote_ia = r_lote_ia.json()
        assert str(id_aluno) in lote_ia
        assert any(c["conversa_id"] == "con_frontend_999" for c in lote_ia[str(id_aluno)])

        r_lote_db = await db_cli.get(f"/AI/conversas?aluno_ids={id_aluno}", headers=headers)
        assert r_lote_db.status_code == 200
        assert str(id_aluno) in r_lote_db.json()

        # 7b. Conversas recentes (GET /conversas/recentes, GET /AI/conversas/recentes, GET /Alunos/conversas-recentes)
        r_rec_ia = await ia_cli.get("/conversas/recentes?limit=3", headers=headers)
        assert r_rec_ia.status_code == 200
        rec_ia = r_rec_ia.json()
        assert isinstance(rec_ia, list)
        assert any(
            c["conversa_id"] == "con_frontend_999"
            and c["id_aluno"] == id_aluno
            and c["nome_aluno"]
            and c["neuro_aluno"]
            and "nome_turma" in c
            for c in rec_ia
        )

        r_rec_db = await db_cli.get("/AI/conversas/recentes?ordenar_por=aluno&ordem=asc", headers=headers)
        assert r_rec_db.status_code == 200
        assert isinstance(r_rec_db.json(), list)

        r_rec_db_root = await db_cli.get("/conversas/recentes?ordenar_por=data&ordem=desc&limit=100", headers=headers)
        assert r_rec_db_root.status_code == 200
        assert isinstance(r_rec_db_root.json(), list)

        r_rec_alunos = await db_cli.get("/Alunos/conversas-recentes?busca=con_frontend_999", headers=headers)
        assert r_rec_alunos.status_code == 200
        assert isinstance(r_rec_alunos.json(), list)

        # 7c. Chat completo por conversa_id (GET /conversas/{id}, GET /AI/conversas/{id}, GET /Alunos/conversas/{id})
        r_conv_ia = await ia_cli.get("/conversas/con_frontend_999", headers=headers)
        assert r_conv_ia.status_code == 200
        conv_ia = r_conv_ia.json()
        assert conv_ia["conversa_id"] == "con_frontend_999"
        assert conv_ia["id_aluno"] == id_aluno
        assert "pei_ativo" in conv_ia
        assert isinstance(conv_ia["mensagens"], list) and len(conv_ia["mensagens"]) >= 2

        r_conv_db = await db_cli.get("/AI/conversas/con_frontend_999", headers=headers)
        assert r_conv_db.status_code == 200
        assert r_conv_db.json()["conversa_id"] == "con_frontend_999"

        r_conv_db_root = await db_cli.get("/conversas/con_frontend_999", headers=headers)
        assert r_conv_db_root.status_code == 200
        assert r_conv_db_root.json()["conversa_id"] == "con_frontend_999"

        r_conv_db_404 = await db_cli.get("/conversas/conversa_inexistente_xyz", headers=headers)
        assert r_conv_db_404.status_code == 404

        r_conv_alunos = await db_cli.get("/Alunos/conversas/con_frontend_999", headers=headers)
        assert r_conv_alunos.status_code == 200
        assert r_conv_alunos.json()["conversa_id"] == "con_frontend_999"

        # 8. Health leve e health/deep
        assert (await db_cli.get("/health")).status_code == 200
        assert (await db_cli.get("/health/deep")).status_code == 200
        assert (await ia_cli.get("/health")).status_code == 200
        assert (await ia_cli.get("/health/deep")).status_code == 200

        for campos in [{}, {"disciplinas": []}, {"disciplinas": ["  "]}, {"materias": ", "}]:
            recusada = await db_cli.post(
                "/turma/AdicionarTurma", headers=headers, json={"serie_ano": "3º ano", **campos},
            )
            assert recusada.status_code == 422

        # 9. Turma com serie_ano, letra e horario
        r_turma = await db_cli.post(
            "/turma/AdicionarTurma",
            headers=headers,
            json={"serie_ano": "3º ano", "letra": "A", "horario": "Manhã", "disciplinas": ["Matemática"]},
        )
        assert r_turma.status_code == 201
        turma_criada = r_turma.json()
        assert turma_criada["disciplinas"] == ["Matemática"]
        edicao = await db_cli.put(
            f"/turma/{turma_criada['id_turma']}", headers=headers,
            json={"nome": "3º ano A", "disciplinas": []},
        )
        assert edicao.status_code == 422
        assert turma_criada["serie_ano"] == "3º ano"
        assert turma_criada["letra"] == "A"
        assert turma_criada["horario"] == "Manhã"
        assert turma_criada["nome_turma"] == "3º ano A - Manhã"

        # 10. Fluxo de alteração do PEI pelo chat: só gera novo .docx quando escrever "documento"
        r_rev_pei = await db_cli.post(
            f"/AI/chat/aluno/{id_aluno}",
            headers=headers,
            json={
                "conversa_id": "con_revisao_pei_1",
                "mensagem": "Quero trocar no PEI de Matemática as estratégias visuais para usar jogos de tabuleiro.",
            },
        )
        assert r_rev_pei.status_code == 200
        assert not r_rev_pei.json().get("documento_docx_base64")
        assert "documento" in r_rev_pei.json()["resposta"].lower()

        r_ajuste_pei = await db_cli.post(
            f"/AI/chat/aluno/{id_aluno}",
            headers=headers,
            json={
                "conversa_id": "con_revisao_pei_1",
                "mensagem": "Altera também para incluir atividades em dupla.",
            },
        )
        assert r_ajuste_pei.status_code == 200
        assert not r_ajuste_pei.json().get("documento_docx_base64")

        r_conf_pei = await db_cli.post(
            f"/AI/chat/aluno/{id_aluno}",
            headers=headers,
            json={
                "conversa_id": "con_revisao_pei_1",
                "mensagem": "documento",
            },
        )
        assert r_conf_pei.status_code == 200
        body_conf = r_conf_pei.json()
        assert body_conf.get("documento_docx_base64")
        assert body_conf.get("arquivo_nome", "").endswith(".docx")
