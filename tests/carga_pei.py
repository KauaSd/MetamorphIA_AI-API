"""Carga local: python tests/carga_pei.py 1000 5. Usa banco temporário e modelo simulado."""
import asyncio
import base64
import io
import json
import os
import math
import sys
import time
import zipfile
from collections import Counter
from datetime import timedelta
from pathlib import Path

os.environ.update(DB_API_URL="http://localhost:8000", IA_API_URL="http://localhost:8001",
                  LLM_PROVIDER="mock", ENVIRONMENT="test")
from test_security_and_pei_flow import apps_e_clientes


def contas(ctx, n):
    db = ctx["db_database"]
    if db.engine.url.get_backend_name() != "sqlite" or "metamorphia_pytest_" not in db.engine.url.database:
        raise RuntimeError("O teste requer um banco SQLite temporário.")
    assert Path(db.engine.url.database).resolve() == Path(os.environ["STORAGE_DIR"]).parent.resolve() / "test.db"
    with db.Session(db.engine) as s:
        ids = range(100, 100+n)
        s.add_all(db.Usuario(id_usuario=i, nome_usuario=f"Docente{i}", email_usuario=f"d{i}@example.org") for i in ids)
        s.flush()
        s.add_all(db.Grupo(id_grupo=i, nome_grupo=f"Grupo{i}", fk_Usuario_id_usuario=i) for i in ids)
        s.flush()
        s.add_all(db.Escola(id_escola=i, nome_escola=f"Escola{i}", fk_Grupo_id_grupo=i) for i in ids)
        s.flush()
        for i in ids:
            s.add(db.User_esc(fk_Usuario_id_usuario=i, fk_Escola_id_escola=i,papel="adm",pode_chat=True))
            s.add(db.Turma(id_turma=i, nome_turma="3º Ano A", serie_ano="3º ano",
                           fk_Escola_id_escola=i,id_prof=i,disciplinas_json='["Matemática"]'))
        s.flush()
        s.add_all(db.Aluno(id_aluno=i,nome_aluno=f"Estudante{i:05d}",idade_aluno=8,neuro_aluno="Outro",
                           fk_Turma_id_turma=i,id_prof=i,desc_aluno="Prefere material concreto.") for i in ids)
        s.commit()
        return {i: {"Authorization":"Bearer "+ctx["db_security"].criar_access_token(
            ctx["obter_claims"](s,s.get(db.Usuario,i)),timedelta(hours=2))} for i in ids}


async def medir(ctx, usuarios, limite, etapa):
    sem = asyncio.Semaphore(limite)
    codigos, duracoes, fila = Counter(), [], []
    base="http://localhost:8000"
    inicio=time.perf_counter()
    async with ctx["client_cls"]() as client:
        async def executar(i, h):
            async with sem:
                t=time.perf_counter()
                try:
                    if etapa=="pei":
                        r=await client.post(f"{base}/AI/pei/aluno/{i}",headers=h,json={
                            "componente_curricular":"Matemática","periodo_bimestre":2,
                            "respostas":[{"numero_pergunta_geral":j,"pergunta":q,"resposta":a}
                                for j,(q,a) in enumerate([
                                ("O que já faz?","Conta até cinco com objetos."),
                                ("Como ensinar?","Usar fichas e modelagem."),
                                ("Como avaliar?","Observar correspondência um a um."),
                                ("Quais recursos?","Fichas de papel.")],1)]})
                        if r.is_success:
                            dados=r.json()
                            with zipfile.ZipFile(io.BytesIO(base64.b64decode(dados["documento_docx_base64"]))) as doc:
                                assert f"Estudante{i:05d}".encode() in doc.read("word/document.xml")
                                assert len(dados["respostas_gerais"])==4
                    elif etapa == "perfil":
                        r = await client.get(base+"/autenticar/me",headers=h)
                        if r.is_success:
                            assert r.json()["id_usuario"] == i
                    else:
                        r=await client.get(base+["/autenticar/me","/escolas","/turma",f"/AI/dashboard/aluno/{i}"][i%4],headers=h)
                    codigos[r.status_code]+=1
                    if not r.is_success and codigos[r.status_code]==1:
                        print("erro",r.status_code,r.text[:150],flush=True)
                except Exception as exc:
                    codigos[type(exc).__name__]+=1
                    if codigos[type(exc).__name__]==1: print(type(exc).__name__,str(exc)[:100],flush=True)
                fim=time.perf_counter()
                duracoes.append(fim-t)
                fila.append(fim-inicio)
                if len(fila) % 250 == 0:
                    print(etapa, len(fila), "concluídos", flush=True)
        await asyncio.gather(*(executar(i,h) for i,h in usuarios.items()))
    def resumo(v):
        return [round(sorted(v)[math.ceil(len(v)*p)-1]*1000) for p in (.50,.95,.99)]
    print(json.dumps(dict(etapa=etapa,limite=limite,status=codigos,segundos=round(max(fila),2),
        execucao_ms=resumo(duracoes),com_fila_ms=resumo(fila))),flush=True)


async def main(n, limite):
    if not 1 <= n <= 1000 or not 1 <= limite <= 10:
        raise ValueError("Escolha de 1 a 1000 usuários e de 1 a 10 operações concorrentes.")
    fixture=apps_e_clientes.__wrapped__()
    ctx=next(fixture)
    try:
        usuarios=contas(ctx,n)
        if "--pico-perfil" in sys.argv:
            await medir(ctx,usuarios,n,"perfil")
            return
        for etapa in ("navegacao","pei"):
            await medir(ctx,usuarios,limite,etapa)
    finally:
        ctx["db_database"].engine.dispose()
        fixture.close()


if __name__=="__main__":
    asyncio.run(main(int(sys.argv[1]),int(sys.argv[2])))
