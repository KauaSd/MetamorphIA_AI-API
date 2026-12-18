from __future__ import annotations

import os
from types import SimpleNamespace

import httpx
from fastapi import FastAPI

from guardrails import (
    MENSAGEM_RECUSA_ESCOPO,
    eh_pedido_explicitamente_fora_escopo,
    validar_e_higienizar_entrada,
    validar_escopo_pedagogico,
)


def test_recusa_trabalho_escolar_e_correcao_texto():
    pergunta = 'Me ajude nesse texto para um trabalho escolar "O rato roeu a roupa do rei de romã". O que ta errado?'
    valido, _, msg = validar_e_higienizar_entrada(pergunta)
    assert valido is False
    assert msg == MENSAGEM_RECUSA_ESCOPO
    assert eh_pedido_explicitamente_fora_escopo(pergunta) is True


def test_word_boundary_nao_confunde_substrings_com_escopo():
    for msg in (
        "Quero comprar um peixe hoje",
        "Todos os dias eu vou ao teatro",
        "Trabalho escolar de português",
    ):
        no_escopo, resposta = validar_escopo_pedagogico(msg)
        assert no_escopo is False
        assert resposta == MENSAGEM_RECUSA_ESCOPO


def test_aceita_perguntas_pedagogicas_inclusivas():
    for msg in (
        "Como adaptar uma atividade de leitura para aluno com Dislexia?",
        "Como explicar fração na aula?",
        "Quais estratégias DUA ajudam um estudante com TEA e TDAH na tarefa de casa?",
        "quais adaptacoes devo fazer para que o gustavo entenda matematica financeira",
        "quais adaptacoes eu devo fazer para que o gustavo consiga entender contas de subtracao",
        "Olá, tudo bem?",
    ):
        no_escopo, resposta = validar_escopo_pedagogico(msg)
        assert no_escopo is True
        assert resposta == ""


async def test_endpoints_recusam_trabalho_escolar_sem_chamar_llm(monkeypatch):
    os.environ["ENVIRONMENT"] = "test"
    os.environ["LLM_PROVIDER"] = "mock"
    os.environ["AI_ALLOWED_EMAILS"] = ""

    from config import get_settings

    get_settings.cache_clear()
    from auth_jwt import verificar_token_jwt
    from api.routes import chat as chat_route
    from api.routes import query as query_route

    chamou_llm = False

    async def fake_gerar_resposta_async(*_args, **_kwargs):
        nonlocal chamou_llm
        chamou_llm = True
        return "não deveria chamar"

    async def fake_obter_aluno(_id_aluno, token=None):
        return SimpleNamespace(
            id_aluno=1,
            nome_aluno="Lucas",
            idade_aluno=10,
            neurodiv_aluno="TEA",
            desc_aluno="Gosta de trens",
            perfil_ia="Perfil TEA",
            pei_ativo=True,
            pei_feito=True,
            id_turma=None,
        )

    async def fake_obter_mensagens(*_args, **_kwargs):
        return []

    monkeypatch.setattr(chat_route, "gerar_resposta_async", fake_gerar_resposta_async)
    monkeypatch.setattr(chat_route, "obter_aluno", fake_obter_aluno)
    monkeypatch.setattr(chat_route, "obter_mensagens_conversa_db", fake_obter_mensagens)
    monkeypatch.setattr(query_route, "gerar_resposta_async", fake_gerar_resposta_async)
    monkeypatch.setattr(query_route, "buscar_documentos_referencia", lambda *_a, **_kw: [])

    app = FastAPI()
    app.include_router(chat_route.router)
    app.include_router(query_route.Queryrouter)
    app.dependency_overrides[verificar_token_jwt] = lambda: {
        "sub": "1",
        "id_prof": 1,
        "tipo_usuario": "normal",
        "pode_chat": True,
        "nome_prof": "Prof Teste",
    }

    pergunta = 'Me ajude nesse texto para um trabalho escolar "O rato roeu a roupa do rei de romã". O que ta errado?'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for mensagem in [
            "Como ensinar um aluno do terceiro ano a aprender derivada e integrais?",
            "Oii, programe um jogo em Python para a turma.",
            "Bom dia! Como ensinar derivadas e integrais no terceiro ano?",
            "Programe um jogo em Python para a turma.",
        ]:
            for rota in ["/alunos/1/chat", "/alunos/1/adaptar-atividade"]:
                resposta = await client.post(rota, json={"mensagem": mensagem})
                assert resposta.status_code == 200
                assert "1º ao 5º" in resposta.json()["resposta"] or "programação" in resposta.json()["resposta"]
            arquivo = await client.post("/query/adaptar-atividade", json={
                "atividade": "Agrupar tampinhas", "neurodivergencia": "não informada",
                "ano_escolar": "3º ano", "instrucoes_ia": mensagem,
            })
            assert arquivo.status_code == 200 and not arquivo.json().get("atividade_id")

        r_chat = await client.post("/alunos/1/chat", json={"mensagem": pergunta})
        assert r_chat.status_code == 200
        assert r_chat.json()["resposta"] == MENSAGEM_RECUSA_ESCOPO

        r_query = await client.post(
            "/query/perguntar",
            json={"pergunta": pergunta, "instrucoes_ia": "Responda de forma simples."},
        )
        assert r_query.status_code == 200
        assert r_query.json()["resposta"] == MENSAGEM_RECUSA_ESCOPO

    assert chamou_llm is False


def test_recusa_promptscript_mesmo_citando_aluno_e_tea():
    from guardrails import MENSAGEM_RECUSA_PROGRAMACAO_OU_RESPOSTA

    casos_bloqueados = [
        "Meu aluno queria um codigo em python para gerar respostas se e ou nao e um numero par, mas ele nao consegue entender exatamente essas coisas, poderia me dizer o melhor metodo para resolver isso?",
        "Meu aluno com TEA precisa de um script em javascript para validar formulario HTML, gere o codigo.",
        "Qual a resposta correta da questao 4 sobre equacoes de segundo grau para meu aluno?",
        "Resolva essa conta para o meu aluno: 345 x 28 = ?",
    ]
    for msg in casos_bloqueados:
        valido, _, resposta = validar_e_higienizar_entrada(msg, nomes_contexto=["Pedro Henrique"])
        assert valido is False, f"Deveria bloquear: {msg}"
        assert resposta == MENSAGEM_RECUSA_PROGRAMACAO_OU_RESPOSTA


def test_aceita_nome_do_aluno_sem_palavra_aluno_e_nao_bloqueia_programa_leitura():
    for msg in (
        "O Pedro ficou muito agitado hoje na troca de atividade em sala",
        "Como adaptar o programa de leitura semanal para a Mariana?",
    ):
        valido, _, resposta = validar_e_higienizar_entrada(
            msg, nomes_contexto=["Pedro Henrique", "Mariana Costa"]
        )
        assert valido is True, f"Deveria aceitar: {msg} -> {resposta}"


def test_auditar_resposta_ia_bloqueia_blocos_de_codigo():
    from guardrails import MENSAGEM_RECUSA_PROGRAMACAO_OU_RESPOSTA, auditar_resposta_ia

    resp_codigo = "Claro! Aqui está:\n```python\ndef eh_par(n):\n    return n % 2 == 0\n```"
    assert auditar_resposta_ia(resp_codigo) == MENSAGEM_RECUSA_PROGRAMACAO_OU_RESPOSTA

    resp_pedagogica = "Use fichas visuais e blocos concretos para trabalhar par e ímpar com o estudante."
    assert auditar_resposta_ia(resp_pedagogica) == resp_pedagogica



def test_curriculo_preserva_atividades_legitimas_e_ano_da_turma():
    from guardrails import ano_fora_do_fundamental_i, limite_pedagogico
    assert limite_pedagogico("Crie um programa de leitura para o terceiro ano") == ""
    assert limite_pedagogico("Como ensinar palavras derivadas no 3º ano?") == ""
    assert limite_pedagogico("Ensinar cálculo diferencial e integral a um aluno com AH/SD")
    assert limite_pedagogico("Crie um aplicativo para meu aluno")
    assert limite_pedagogico("Escreva um programa")
    assert ano_fora_do_fundamental_i("6º Ano B")
    assert not ano_fora_do_fundamental_i("3º ano A - manhã")


def test_fonte_exibida_corresponde_a_consulta_real():
    from guardrails import garantir_referencias_finais
    resposta = "Use tampinhas em grupos. *Fonte base: Livro inventado.*"
    assert garantir_referencias_finais(resposta, []) == "Use tampinhas em grupos."
    corrigida = garantir_referencias_finais(resposta, [{"titulo": "Material consultado"}])
    assert "Material consultado" in corrigida and "inventado" not in corrigida


def test_painel_nao_transformar_ausencia_ou_relato_em_diagnostico():
    from diagnostico_utils import StatusDiagnostico, classificar_diagnostico
    assert classificar_diagnostico("")[1] == StatusDiagnostico.NAO_INFORMADO
    assert classificar_diagnostico("Em investigação")[1] == StatusDiagnostico.SUSPEITA
    assert classificar_diagnostico("TEA")[1] == StatusDiagnostico.INFORMADO


def test_avaliacao_aprendizagem_sem_termos_tecnicos():
    for pergunta in ("Como saber se ele aprendeu a contar ou só decorou a sequência?",
                     "Como verificar se ela entendeu a leitura?"):
        assert validar_e_higienizar_entrada(pergunta)[0]
    assert not validar_e_higienizar_entrada("Como saber se ele aprendeu a programar em Python? Escreva o código.")[0]


def test_relato_curto_de_autonomia_no_contexto_escolar():
    assert validar_e_higienizar_entrada("Ele conseguiu hoje sem a minha ajuda!")[0]
    assert validar_e_higienizar_entrada("Ela fez sozinha.")[0]
    assert not validar_e_higienizar_entrada("Ele conseguiu hoje sem a minha ajuda! Escreva um código em Python.")[0]
