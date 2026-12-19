from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

import httpx
import pytest


@pytest.fixture(scope="module")
def db_ctx():
    tmp_dir = tempfile.mkdtemp(prefix="metamorphia_vec_test_")
    os.environ["ENVIRONMENT"] = "test"
    os.environ["SECRET_KEY"] = "chave_teste_pgvector_muito_segura_com_mais_de_32_bytes_2026"
    os.environ["BD_ACCESS"] = f"sqlite:///{Path(tmp_dir) / 'test_vec.db'}"
    os.environ["STORAGE_DIR"] = str(Path(tmp_dir) / "storage")

    root = Path(__file__).resolve().parents[1]
    db_app_dir = root / "api_db" / "MetamorphIA_DB-API" / "app"
    if str(db_app_dir) not in sys.path:
        sys.path.insert(0, str(db_app_dir))

    ia_cfg_mod = sys.modules.pop("config", None)
    ia_schemas_mod = sys.modules.pop("schemas", None)
    import config.settings as db_settings
    db_settings.settings.ENVIRONMENT = "test"
    db_settings.settings.SECRET_KEY = os.environ["SECRET_KEY"]
    db_settings.settings.BD_ACCESS = os.environ["BD_ACCESS"]
    db_settings.settings.STORAGE_DIR = os.environ["STORAGE_DIR"]

    spec_db = importlib.util.spec_from_file_location("db_main_vec_test", db_app_dir / "main.py")
    db_main = importlib.util.module_from_spec(spec_db)
    spec_db.loader.exec_module(db_main)

    if ia_cfg_mod is not None:
        sys.modules["config"] = ia_cfg_mod
    if ia_schemas_mod is not None:
        sys.modules["schemas"] = ia_schemas_mod

    import database as db_database
    import security as db_security
    from services.users import cria_prof, obter_claims_jwt_usuario
    from schemas.schemas import Professor

    with db_database.Session(db_database.engine) as sess:
        r1 = cria_prof(
            sess,
            Professor(
                nomeProf="Prof Vetor",
                emailprof="vetor@escola.com",
                senhaProf="SenhaForte@2026!",
                nome_escola_inicial="Escola Vetor",
            ),
        )
        u1 = sess.get(db_database.Usuario, r1["id_usuario"])
        t1 = db_database.Turma(
            nome_turma="6º Ano A",
            fk_Escola_id_escola=r1["id_escola_inicial"],
            id_prof=u1.id_usuario,
        )
        sess.add(t1)
        sess.flush()
        al1 = db_database.Aluno(
            nome_aluno="Pedro Henrique",
            idade_aluno=11,
            neuro_aluno="TDAH",
            desc_aluno="Gosta de jogos de lógica",
            fk_Turma_id_turma=t1.id_turma,
            id_prof=u1.id_usuario,
        )
        sess.add(al1)
        sess.commit()

        tok1 = db_security.criar_access_token(
            obter_claims_jwt_usuario(sess, u1), timedelta(minutes=60)
        )
        yield {
            "app": db_main.app,
            "id_aluno": al1.id_aluno,
            "id_user": u1.id_usuario,
            "tok": tok1,
            "db_database": db_database,
        }


def _vec(idx_quente: int) -> list[float]:
    v = [0.0] * 384
    v[idx_quente] = 1.0
    return v


async def test_vetores_aluno_upsert_busca_e_limpeza_conversa(db_ctx):
    id_aluno = db_ctx["id_aluno"]
    headers = {"Authorization": f"Bearer {db_ctx['tok']}"}
    transport = httpx.ASGITransport(app=db_ctx["app"])

    async with httpx.AsyncClient(transport=transport, base_url="http://dbtest") as client:
        # 1. Salva PEI de Matemática, PEI de Física e relato de chat
        r_mat = await client.post(
            f"/Alunos/{id_aluno}/vetores",
            headers=headers,
            json={
                "origem": "pei",
                "disciplina": "Matemática",
                "pei_id": "pei-mat-1",
                "substituir_origem_disciplina": True,
                "itens": [
                    {
                        "texto": "[PEI Matemática] Pedro resolve bem cálculos visuais com material dourado.",
                        "embedding": _vec(0),
                    }
                ],
            },
        )
        assert r_mat.status_code == 201

        r_fis = await client.post(
            f"/Alunos/{id_aluno}/vetores",
            headers=headers,
            json={
                "origem": "pei",
                "disciplina": "Física",
                "pei_id": "pei-fis-1",
                "substituir_origem_disciplina": True,
                "itens": [
                    {
                        "texto": "[PEI Física] Pedro precisa de experimentos práticos curtos.",
                        "embedding": _vec(1),
                    }
                ],
            },
        )
        assert r_fis.status_code == 201

        # Cria conversa e salva relato vetorial vinculado a ela
        r_turno = await client.post(
            f"/Alunos/{id_aluno}/conversas-db",
            headers=headers,
            json={
                "conversa_id": "conv-vec-1",
                "titulo": "Aula de Matemática",
                "mensagem_usuario": "Hoje o Pedro se concentrou usando blocos lógicos.",
                "resposta_ia": "Ótimo, continue com blocos lógicos.",
            },
        )
        assert r_turno.status_code == 201

        r_rel = await client.post(
            f"/Alunos/{id_aluno}/vetores",
            headers=headers,
            json={
                "origem": "relato_chat",
                "conversa_id": "conv-vec-1",
                "itens": [
                    {
                        "texto": "Professor relatou: Hoje o Pedro se concentrou usando blocos lógicos.",
                        "embedding": _vec(2),
                    }
                ],
            },
        )
        assert r_rel.status_code == 201

        # 2. Substitui apenas o PEI de Matemática; Física e relato devem permanecer
        r_mat2 = await client.post(
            f"/Alunos/{id_aluno}/vetores",
            headers=headers,
            json={
                "origem": "pei",
                "disciplina": "Matemática",
                "pei_id": "pei-mat-2",
                "substituir_origem_disciplina": True,
                "itens": [
                    {
                        "texto": "[PEI Matemática v2] Pedro prefere problemas contextualizados em futebol.",
                        "embedding": _vec(0),
                    }
                ],
            },
        )
        assert r_mat2.status_code == 201

        # 3. Busca vetorial apontando para Física (_vec(1))
        r_busca = await client.post(
            f"/Alunos/{id_aluno}/vetores/busca",
            headers=headers,
            json={"embedding": _vec(1), "top_k": 5},
        )
        assert r_busca.status_code == 200
        dados = r_busca.json()
        assert len(dados["trechos"]) == 3
        assert all(t["registrado_em"] for t in dados["trechos"])
        assert dados["trechos"][0]["disciplina"] == "Física"
        assert dados["trechos"][0]["similaridade"] >= 0.99
        assert set(dados["disciplinas_pei"]) == {"Matemática", "Física"}
        textos = [t["texto"] for t in dados["trechos"]]
        assert not any("material dourado" in t for t in textos)
        assert any("futebol" in t for t in textos)

        # 4. Exclui a conversa e confirma remoção do relato vinculado
        r_del = await client.delete(
            f"/Alunos/{id_aluno}/conversas-db/conv-vec-1",
            headers=headers,
        )
        assert r_del.status_code == 200

        r_busca2 = await client.post(
            f"/Alunos/{id_aluno}/vetores/busca",
            headers=headers,
            json={"embedding": _vec(2), "top_k": 5},
        )
        assert r_busca2.status_code == 200
        assert len(r_busca2.json()["trechos"]) == 2
