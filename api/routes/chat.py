from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import re
import logging
import uuid
from typing import Any, Literal, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status

from arquivo_utils import (
    DOCX_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    decodificar_base64_ou_data_url,
    extrair_texto_arquivo,
    montar_docx_atividade_adaptada,
    montar_pdf_atividade_adaptada,
    para_data_url_docx,
    para_data_url_pdf,
)
from templates_atividades import (
    identificar_template_na_mensagem,
    obter_template_por_id,
    recomendar_templates_para_perfil,
)
from auth_jwt import validar_permissao_chat_usuario, verificar_token_jwt
from cache_utils import BoundedTTLCache
from db_client import (
    baixar_pei_docx_db,
    excluir_conversa_aluno_db,
    levantar_http_de_erro_db,
    listar_conversas_aluno_db,
    listar_conversas_lote_db,
    listar_conversas_recentes_db,
    listar_peis_aluno_db,
    obter_aluno,
    obter_conversa_por_id_db,
    obter_mensagens_conversa_db,
    obter_pei_detalhe_db,
    obter_turma,
    registrar_turno_conversa_db,
    salvar_pei_arquivo_db,
)
from guardrails import (
    MENSAGEM_ALERTA_DADOS_SENSIVEIS,
    MENSAGEM_RECUSA_ESCOPO,
    auditar_resposta_ia,
    ano_fora_do_fundamental_i,
    limite_pedagogico,
    eh_pedido_explicitamente_fora_escopo,
    sanitizar_dados_sensiveis,
    validar_escopo_pedagogico,
    relato_curto_autonomia,
)
from config import get_settings
from llm_client import PROMPT_SISTEMA_METAMORPHIA, gerar_resposta_async
from memoria.queries import buscar_documentos_referencia, montar_bloco_documentos_referencia as _montar_bloco_documentos_referencia
from memoria.student_vectors import (
    buscar_contexto_vetorial_aluno,
    indexar_contexto_aluno_pgvector,
)
from schemas import (
    AnaliseEntradaTeste,
    AnexoItem,
    ChatRequest,
    ChatResponse,
    ConversaCompleta,
    ConversaDetalhe,
    ConversaRecenteItem,
    ConversaResumo,
    IndicadorDesenvolvimentoItem,
    MensagemItem,
    MetaBimestreItem,
)
from verificador_pertinencia import analisar_entrada_com_ia

router = APIRouter(tags=["chat"])

# Estado efêmero com TTL (1h) e limite de itens para evitar crescimento ilimitado em RAM
_PEDIDOS_ATIVIDADE_PENDENTES: BoundedTTLCache[tuple[int, int, str], dict[str, Any]] = BoundedTTLCache(ttl_seconds=1800, max_items=200)
_PEDIDOS_REVISAO_PEI_PENDENTES: BoundedTTLCache[tuple[int, int, str], dict[str, Any]] = BoundedTTLCache(ttl_seconds=1800, max_items=200)
_ATIVIDADES_DOCX_MEMORIA: BoundedTTLCache[str, tuple[int, str, bytes]] = BoundedTTLCache(ttl_seconds=3600, max_items=100)
_ATIVIDADES_PDF_MEMORIA: BoundedTTLCache[str, tuple[int, str, bytes]] = BoundedTTLCache(ttl_seconds=3600, max_items=100)

_TERMOS_PEDIDO_ATIVIDADE = (
    "criar uma atividade",
    "criar atividade",
    "crie uma atividade",
    "gerar uma atividade",
    "gerar atividade",
    "gere uma atividade",
    "fazer uma atividade",
    "faça uma atividade",
    "quero uma atividade",
    "monte uma atividade",
    "montar uma atividade",
    "elabore uma atividade",
    "elaborar uma atividade",
    "atividade adaptada",
    "adaptar uma atividade",
    "uma atividade",
    "preciso de uma atividade",
    "me ajude com uma atividade",
)


def _habilidade_relatada(texto: str, nome: str) -> str | None:
    """Reconhece uma conquista afirmada, sem transformar perguntas ou ressalvas em progresso."""
    texto = " ".join(texto.split()).rstrip(".! ")
    if not texto or len(texto) > 180 or "?" in texto:
        return None
    sujeito = r"ele|ela|o aluno|a aluna|a criança|o estudante|a estudante"
    if nome.strip():
        sujeito += rf"|(?:[oa] )?{re.escape(nome.strip())}|(?:[oa] )?{re.escape(nome.split()[0])}"
    # Normaliza apenas o verbo logo após o sujeito. "Já faz" não inclui pedidos.
    direto = re.fullmatch(
        rf"(?:(?:hoje|agora)[, ]+)?({sujeito}) j[aá] (faz|resolve|realiza|lê|escreve|soma|subtrai|conta) (.+)",
        texto, re.I,
    )
    if direto:
        infinitivo = {"faz":"fazer", "resolve":"resolver", "realiza":"realizar", "lê":"ler",
                      "escreve":"escrever", "soma":"somar", "subtrai":"subtrair", "conta":"contar"}
        texto = f"{direto[1]} já consegue {infinitivo[direto[2].lower()]} {direto[3]}"
    relato = re.fullmatch(
        rf"(?:(?:hoje|agora)[, ]+)?(?:{sujeito}) j[aá] "
        r"(?:consegue|coneugue|conseguiu|sabe) "
        r"((?:realizar|resolver|fazer|efetuar|calcular|ler|escrever|reconhecer|identificar|"
        r"contar|somar|subtrair|multiplicar|dividir|comparar|ordenar|separar|associar|"
        r"participar|organizar|copiar|interpretar|formar|desenhar|pedir|explicar)"
        r"(?: [\wÀ-ÿ +×÷'’/–-]+)?)",
        texto, re.I,
    )
    if not relato or re.search(
        r"\b(?:mas|porém|porem|ainda|só|apenas|n[aã]o|como|agora|preciso|quero|pode|"
        r"sugira|crie|monte|faça|me ajude|qual|quando|pr[oó]ximo|ser[aá]|dificuldade)\b",
        relato[1], re.I,
    ):
        return None
    habilidade = relato[1][0].lower() + relato[1][1:]
    if not re.search(
        r"\b(?:ler|escrever|contar|somar|subtrair|multiplicar|dividir|adi[çc]|subtra|somas?|"
        r"divis|multiplica|matem[aá]tica|contas?|fra[çc]|n[uú]mero|letras?|s[ií]laba|palavra|"
        r"frase|texto|leitura|escrita|vogais|alfabeto|tarefa|atividade|colegas?|turnos?|"
        r"ajuda|instru[çc]|materia(?:l|is)|cores|formas|desenhar|rotina|grupo|aula)\w*\b",
        habilidade, re.I,
    ):
        return None
    return habilidade


def _meta_da_habilidade(metas, habilidade):
    from api.routes.dashboard_aluno import _normalizar_texto_busca

    def nucleo(texto):
        texto = " ".join(_normalizar_texto_busca(texto).split())
        texto = re.split(r"\b(?:com apoio|sem apoio|com ajuda|sem ajuda|sozinho|sozinha|com uma pista)\b", texto)[0]
        return re.sub(r"^(?:realizar|resolver|fazer|efetuar) ", "", texto.strip())

    foco = nucleo(habilidade)
    candidatas = [m for m in metas if m.get("titulo") and nucleo(m["titulo"]) == foco]
    if len(candidatas) == 1 and candidatas[0].get("status") != "atingida":
        return candidatas[0]
    return None


def _pergunta_meta(titulo):
    apoio = re.search(r"\bcom apoio\s+(.+)$", titulo, re.I)
    if apoio:
        recurso = apoio[1].strip(" .").replace("/", " ou ")
        opcoes = [f"Atingida com apoio {recurso}", "Atingida sem apoio"]
    else:
        opcoes = ["Meta atingida"]
    return {
        "titulo": titulo,
        "pergunta": f"Como você quer registrar o avanço na meta **{titulo}**?",
        "opcoes": [*opcoes, "Ainda em progresso"],
    }


def _decisao_meta(texto):
    from api.routes.dashboard_aluno import _normalizar_texto_busca
    if "?" in texto:
        return None
    frase = " ".join(_normalizar_texto_busca(texto).split())
    if frase in {"pular", "deixar como esta", "manter como esta"}:
        return "pular"
    if frase in {"ainda em progresso", "em progresso", "ainda nao", "esta em progresso"}:
        return "em_progresso"
    if re.fullmatch(
        r"(?:(?:ele|ela) )?(?:(?:ja )?(?:fez|conseguiu|realizou|resolveu) )?"
        r"(?:sozinh[oa]|sem (?:apoio|ajuda)|com apoio (?:visual|tatil|visual ou tatil))", frase
    ):
        return "atingida"
    if frase in {"meta atingida", "atingida sem apoio"} or frase.startswith("atingida com apoio "):
        return "atingida"
    return None


_CUMPRIMENTO = re.compile(
    r"(?:(?:o+i+|ol[aá]+|opa|e\s*a[ií]+|eae|hey|ei+|hello|hi)\s*)?"
    r"(?:(bom dia+|boa tarde+|boa noite+)\s*)?"
    r"(?:tudo (?:bem|bom|certo)|como vai|como est[aá]|pode me ajudar|me ajuda)?",
    re.I,
)


def _responder_mensagem_social(mensagem: str) -> str | None:
    """Só intercepta cumprimentos e agradecimentos completos, nunca um pedido que começa com oi."""
    texto = re.sub(r"[\s!?,.:;…👋😊🙂🙏😄😁🏻-🏿️]+", " ", mensagem).strip()
    if not texto:
        return "Oi! Como posso ajudar?" if "👋" in mensagem else None
    if re.fullmatch(r"(?:muito )?(?:obrigad[oa]+|valeu+|vlw|obg)(?: pela ajuda)?", texto, re.I):
        return "Por nada! Estou por aqui."
    match = _CUMPRIMENTO.fullmatch(texto)
    if not match:
        return None
    periodo = (match.group(1) or "").lower()
    saudacao = next((s for s in ("Bom dia", "Boa tarde", "Boa noite")
                     if periodo.startswith(s.lower())), "Oi")
    return f"{saudacao}! Como posso ajudar?"


def _inferencia_fragil(texto: str) -> bool:
    """Detecta afirmações que usam uma reação isolada como prova de aprendizagem."""
    for frase in re.split(r"[.!?\n]", texto.casefold().replace("*", "")):
        sinal = re.search(r"\b(?:carinha|olhar|contato visual|hesita\w*|demora\w*|sorriso)\b", frase)
        if not sinal:
            continue
        trecho = frase[sinal.end():][:200]
        conclusao = re.search(r"\b(?:indica|mostra|prova|significa|demonstra|confirma|revela|comprova|podemos concluir)\b", trecho)
        if not conclusao or re.search(r"\b(?:não|nunca|nem)\b", trecho[:conclusao.start()]):
            continue
        if re.search(r"\b(?:aprend\w*|domin\w*|consolid\w*|compreen\w*|entend\w*|sab\w*)\b", trecho[conclusao.end():]):
            return True
    return False


def _formatar_resposta_chat(texto: str) -> str:
    """Converte teclas numéricas em Markdown sem apagar quantidades ou operadores."""
    texto = texto.replace("🔟", "10\u20e3")
    texto = re.sub(r"(?m)^([ \t]*)(10|[0-9])\ufe0f?\u20e3[ \t]+(?=[^\W\d_]|[*])",
                   r"\1\2. ", texto)
    texto = re.sub(r"([0-9])\ufe0f?\u20e3", r"\1", texto)
    texto = re.sub(r"(?:[\U0001F300-\U0001FAFF✨⭐✅☑⚠❗❓✔✏▪▶]\ufe0f?\u200d?)+", "", texto)
    texto = re.sub(r"(?m)^[ \t]+(?=\*\*)|[ \t]+$", "", texto)
    return re.sub(r"\n{3,}", "\n\n", texto).strip()


def _moderar_relato(mensagem: str, resposta: str) -> str:
    """Mantém o grau de ajuda observado se o modelo exagerar a conquista."""
    pista = bool(re.search(r"\bpista\b", mensagem, re.I))
    exagero = re.search(
        r"\b(vitória|maravilh\w*|incrível|fantástic\w*|sensacional|consolid\w*|"
        r"dominou|domina|comprova|garante|definitivamente|extraordinári\w*)\b|!{2,}",
        resposta, re.I,
    )
    contradicao = (
        not re.search(r"\bpista\b", resposta, re.I)
        or re.search(r"\b(sozinh\w*|sem ajuda|por conta própria)\b", resposta, re.I)
    ) if pista else re.search(r"\b(com ajuda|com uma pista|com a sua ajuda)\b", resposta, re.I)
    relato_inventado = re.search(
        r"\b(registro que|foi registrad[oa]|em relação|mudança|anteriormente|antes|consolidou|"
        r"mediação|intervenção|compreendo que|você acompanhou)\b", resposta, re.I,
    )
    if not exagero and not contradicao and not relato_inventado:
        return resposta
    if pista:
        return "Que bom que deu certo com uma pista. Vale lembrar qual foi a dica para a próxima vez."
    if re.search(r"\b(terminou|completou)\b", mensagem, re.I):
        return "Foi bom saber que a criança chegou ao fim da tarefa por conta própria."
    return "Que bom que dessa vez deu certo sem a sua ajuda."


def _orientar_conversa(mensagem: str, continuacao: bool, tem_fontes: bool) -> str:
    """Escolhe a profundidade da orientação conforme a intenção do professor."""
    texto = mensagem.casefold()
    estilo = [
        "Prefira até 140 palavras para uma sugestão comum. Em avaliações, mostre como verificar o objetivo "
        "em vez de medir atenção. Contar objetos e reconhecer o total são habilidades diferentes. "
        "Se houver apenas papel, explique como preparar todas as peças com a própria folha. "
        "Escreva sem emojis, carinhas e marcadores decorativos. Use palavras para figuras, cores e quantidades. "
        "Separe parágrafos com uma linha em branco. Use uma lista numerada só quando a ordem importar, "
        "com até três passos, salvo pedido explícito. Priorize uma intervenção viável com o material disponível. "
        "Não acrescente telas, sons, pausas cronometradas ou recursos sem justificativa no relato. "
        "Avalie a habilidade pela ação da criança em mais de uma tentativa. Uma carinha, hesitação, "
        "rapidez ou expressão de preferência não prova compreensão nem falta de aprendizagem.",
        "Converse diretamente com o professor em português brasileiro. Prefira verbos simples, "
        "como 'mostre', 'espere', 'pergunte'. Comece com uma ideia que ele possa testar. A primeira frase já "
        "deve ajudar a decidir o que fazer. Não devolva a pergunta como introdução. Mostre atenção "
        "a um detalhe do caso, sem usar o diagnóstico como explicação. Um gosto não implica hiperfoco.",
        "Acompanhe os pronomes usados pelo docente na última mensagem. Se houver dúvida, prefira 'a criança'. "
        "Interesses são opcionais. Não transforme toda aula no tema favorito do estudante. Se o texto da leitura "
        "não foi informado, trabalhe com cenas e personagens do próprio texto, sem inventar um tema. "
        "Prefira palavras da sala de aula. Por exemplo, em vez de 'reduza a carga cognitiva', "
        "diga 'termine de explicar antes de entregar as peças'. Não use esse exemplo como fórmula. "
        "Não atribua dificuldades a uma causa clínica nem diga que algo funcionou sem evidência.",
    ]
    if not tem_fontes:
        estilo.append("Nenhum documento foi recuperado. Não atribua a proposta a autores, siglas ou diretrizes.")
    if re.search(r"\b(?:uma|1|uma única|uma só) frase\b", texto):
        estilo.append("Responda em uma única frase prática de até 35 palavras. Sem introdução ou complemento.")
    elif re.search(r"\b(alternativas|opções|opcoes|comparar|compare|outras ideias)\b", texto):
        estilo.append("Diferencie as alternativas pelo que o professor pode observar. Explique quando usar cada uma "
                      "e respeite a quantidade solicitada. Dispense introdução e resumo final.")
    elif re.search(r"\b(analis\w*|por qu[eê]|porque|detalh\w*|aprofund\w*|passo a passo|como saber|como avaliar|como observar|como verificar|o que observar|como perceber|como distinguir)\b", texto):
        estilo.append(
            "Mostre como testar uma hipótese pedagógica sem inferir causas emocionais, clínicas ou motoras. "
            "Em dois ou três parágrafos curtos, varie um único apoio mantendo o objetivo. "
            "Em vez de listar causas possíveis, explique em linguagem comum o que o professor pode verificar "
            "em várias tentativas. Se a resposta muda, explique o que a mudança sugere e o que permanece em aberto. "
            "Exemplo de tom e precisão, sem copiar o assunto: ‘Eu manteria a mesma pergunta e trocaria "
            "só a ordem das opções. Se ela acompanhar a imagem em posições diferentes, vale repetir com outra "
            "pergunta sobre o texto. Uma escolha isolada ainda pode ser acaso.’ "
            "Prefira linguagem cotidiana. Preserve a modalidade de acesso: uma marca desenhada não é tátil."
        )
    elif continuacao and re.search(r"^(e se|e com|e sem|mas|s[oó]|n[aã]o tenho|pode ser|d[aá] pra|d[aá] para|como substituir|posso usar)\b", texto.strip()):
        estilo.append("Responda apenas ao ajuste em até 60 palavras. Se o professor já tentou algo, não repita a estratégia. Mude uma condição e explique o que observar.")
    else:
        estilo.append("Desenvolva uma proposta principal com um exemplo que o docente consiga usar. "
                      "Se for uma dúvida simples, vá direto à resposta. Não imponha um formato fixo.")
    if re.search(r"\b(s[oó]|apenas|somente|sem|n[aã]o tenho)\b", texto):
        estilo.append("Confira as restrições de recursos da última mensagem, inclusive durante a preparação.")
    if re.search(r"\b(?:s[oó]|apenas|somente)\s+(?:(?:tenho|tiver|com|temos)\s+)?(?:uma?\s+)?(?:folhas?\s+de\s+)?papel(?:\s+(?:na aula|na sala|em sala|hoje))?[.!? ]*$", texto):
        estilo.append("Só há papel em branco. Use dobras ou rasgos manuais, sem desenhos, marcas, escrita ou ferramentas.")
    return "\n" + "\n".join(estilo)


def _detectar_pedido_atividade_conversa(texto: str) -> bool:
    t = (texto or "").strip().lower()
    return any(termo in t for termo in _TERMOS_PEDIDO_ATIVIDADE)


_RADICAIS_EDICAO = (
    "troc",
    "alter",
    "mud",
    "modific",
    "atualiz",
    "edit",
    "ajust",
    "inclu",
    "remov",
    "substitu",
    "refa",
    "revis",
    "adicione",
    "coloque",
)
_RE_VERBO_EDICAO = re.compile(r"\b(?:" + "|".join(_RADICAIS_EDICAO) + r")")


def _tem_verbo_edicao(texto: str) -> bool:
    """Detecta verbos de edição no início da palavra (evita 'tarefa' -> 'refa')."""
    return bool(_RE_VERBO_EDICAO.search((texto or "").lower()))


_TERMOS_REVISAO_PEI = (
    "trocar no pei",
    "trocar algo no pei",
    "trocar uma coisa no pei",
    "alterar o pei",
    "alterar no pei",
    "mudar o pei",
    "mudar no pei",
    "modificar o pei",
    "modificar no pei",
    "atualizar o pei",
    "editar o pei",
    "revisar o pei",
    "refazer o pei",
    "ajustar o pei",
    "ajustar no pei",
    "novo pei",
)

# Campos/seções do PEI que podem ser citados sem a palavra "PEI".
_TERMOS_CAMPO_PEI = (
    "instrumento de acompanhamento",
    "instrumentos de acompanhamento",
    "instrumento avaliativo",
    "instrumentos avaliativos",
    "estratégia de apoio",
    "estrategia de apoio",
    "estratégias de apoio",
    "estrategias de apoio",
    "estratégia de acessibilidade",
    "estrategia de acessibilidade",
    "objetivo de aprendizagem",
    "objetivos de aprendizagem",
    "critério de avaliação",
    "criterio de avaliacao",
    "critérios de avaliação",
    "criterios de avaliacao",
    "conteúdo curricular",
    "conteudo curricular",
    "conteúdos curriculares",
    "conteudos curriculares",
    "adaptação curricular",
    "adaptacao curricular",
    "recurso de acessibilidade",
    "recursos de acessibilidade",
    "metodologia",
)

_RE_OPCAO_FINAL = re.compile(
    r"(?:^|\b)(?:op[cç][aã]o|alternativa|item|n[º°])?\s*(\d{1,2})\s*[.!]?\s*$",
    re.IGNORECASE,
)


def _eh_selecao_de_opcao(texto: str) -> bool:
    """Detecta escolhas curtas de uma opção já apresentada (ex.: 'a 2', 'opção 2')."""
    t = (texto or "").strip().lower()
    if not t or len(t) > 80:
        return False
    if not _RE_OPCAO_FINAL.search(t):
        return False
    if re.fullmatch(r"\s*(?:op[cç][aã]o\s*)?n?[º°.]?\s*\d{1,2}\s*[.!]?\s*", t):
        return True
    return bool(
        re.search(
            r"\b(?:quero|prefiro|escolho|escolha|pode ser|vou de|fica|ficar|usar|use|"
            r"aplicar|aplique|mudar|trocar|alterar|ajustar|para|n[úu]mero|op[cç][aã]o|"
            r"alternativa|item)\b",
            t,
        )
    )


_RE_SAUDACAO_INICIAL = re.compile(
    r"^\s*(?:ol[áa]|oi|bom dia|boa tarde|boa noite)\b[\s,!.]*"
    r"(?:professor(?:\(a\)|a)?\b)?[\s,!.]*",
    re.IGNORECASE,
)


def _remover_saudacao_inicial(texto: str) -> str:
    """Remove 'Olá, professor!' do início quando a conversa já está em andamento."""
    return _RE_SAUDACAO_INICIAL.sub("", texto or "", count=1).lstrip()


def _detectar_pedido_preencher_pei_sozinha(texto: str) -> bool:
    t = (texto or "").strip().lower()
    if "pei" not in t:
        return False
    return any(
        p in t
        for p in (
            "não quero escolher",
            "nao quero escolher",
            "preencha o pei inteiro",
            "preencher o pei inteiro",
            "preencha tudo",
            "do jeito que achar melhor",
            "do jeito que você achar melhor",
            "do jeito que voce achar melhor",
        )
    )


def _detectar_pedido_revisao_pei(texto: str) -> bool:
    if _eh_comando_documento_pei(texto) or _detectar_pedido_preencher_pei_sozinha(texto):
        return False
    t = (texto or "").strip().lower()
    if any(termo in t for termo in _TERMOS_REVISAO_PEI):
        return True
    tem_verbo_edicao = _tem_verbo_edicao(t)
    if "pei" in t and tem_verbo_edicao:
        return True
    if tem_verbo_edicao and any(termo in t for termo in _TERMOS_CAMPO_PEI):
        return True
    if tem_verbo_edicao and (
        re.search(r"\b(?:resposta|pergunta|parte|item|quest[aã]o|a|o|n[º°]?)\s*\d+\b", t)
        or any(alvo in t for alvo in ("a resposta", "essa resposta", "seção"))
    ):
        return True
    return False


def _eh_comando_documento_pei(texto: str) -> bool:
    t = (texto or "").strip().lower().strip(".!?,; ")
    if t in ("documento", "gerar documento", "baixar pei", "enviar documento"):
        return True
    if ("documento" in t or ".docx" in t) and any(
        k in t for k in ("gere", "gerar", "envie", "enviar", "baixar", "pei")
    ):
        return True
    return False


def _eh_cancelamento_revisao_pei(texto: str) -> bool:
    """Detecta recusa de alterar o PEI sem exigir uma frase exata."""
    t = (texto or "").strip().lower().strip(".!?,; ")
    if t in {"não", "nao", "n", "cancelar", "cancela", "não quero", "nao quero", "deixa", "desistir"}:
        return True
    if t.startswith(("não,", "nao,", "cancelar", "cancela", "desistir")):
        return True
    return any(
        trecho in t
        for trecho in (
            "não quero",
            "nao quero",
            "não pretendo",
            "nao pretendo",
            "não desejo",
            "nao desejo",
            "deixa como está",
            "deixa como esta",
            "manter como está",
            "manter como esta",
            "sem alteração",
            "sem alteracao",
            "mantém o pei",
            "mantem o pei",
        )
    )


def _parece_ajuste_proposta_pei(texto: str) -> bool:
    """Só considera ajuste quando há verbo de edição e um alvo da proposta do PEI."""
    t = (texto or "").strip().lower()
    if _eh_selecao_de_opcao(t):
        return True
    if not _tem_verbo_edicao(t):
        return False
    alvos = (
        "proposta", "seção", "secao", "resposta", "parte", "item", "questão",
        "questao", "objetivo", "critério", "criterio", "estratégia", "estrategia",
        "texto", "redação", "redacao", "recurso", "checklist", "diário", "diario",
        "pei", "bimestre", "componente", "instrumento", "acompanhamento",
        "metodologia", "avaliação", "avaliacao",
    )
    return any(alvo in t for alvo in alvos) or bool(
        re.search(r"\b(?:n[º°]?|numero|número)\s*\d+\b", t)
    )


_ALVOS_REVISAO_CONCRETA = (
    "seção", "secao", "resposta", "pergunta", "item", "questão", "questao",
    "objetivo", "estratégia", "estrategia", "recurso", "avaliação", "avaliacao",
    "conteúdo", "conteudo", "habilidade", "bimestre", "texto", "redação", "redacao",
    "critério", "criterio", "checklist", "instrumento", "metodologia",
    "atividade", "exercício", "exercicio", "apoio visual", "pausa", "tempo",
    "instrução", "instrucao", "leitura", "escrita", "cópia", "copia", "prova",
    "material", "concreto", "tablet", "computador",
    "matemática", "matematica", "português", "portugues", "ciências", "ciencias",
    "história", "historia", "geografia", "arte", "educação física", "educacao fisica",
    "inglês", "ingles",
)


def _pedido_revisao_especifica(texto: str) -> bool:
    """Diferencia um pedido concreto de mudança de uma pergunta genérica sobre o PEI."""
    t = (texto or "").strip().lower()
    if not t:
        return False
    if _eh_selecao_de_opcao(t):
        return True
    if re.search(r"\b(?:seção|secao|resposta|pergunta|item|quest[aã]o)\s*\d+", t):
        return True
    if re.search(r"\bde\s+.+?\s+para\s+.+", t):
        return True
    return any(alvo in t for alvo in _ALVOS_REVISAO_CONCRETA)


def _resolver_componente_revisao(
    *,
    tags: list[str],
    mensagem: str,
    texto_busca: str,
    componente_pei: str = "",
    componente_pendente: str = "",
) -> str:
    """Define o componente do PEI sem inventar disciplinas que o professor não leciona."""
    if componente_pendente:
        return componente_pendente

    tags_validas = [str(t).strip() for t in tags if str(t).strip()]
    msg_lower = (mensagem or "").lower()
    for tag in tags_validas:
        if tag.lower() in msg_lower:
            return tag

    busca_lower = (texto_busca or "").lower()
    for tag in tags_validas:
        if tag.lower() in busca_lower:
            return tag

    if componente_pei:
        return componente_pei

    if tags_validas:
        return tags_validas[0]

    return "Componente não informado"


def _classificar_confirmacao_revisao_pei(texto: str) -> str:
    t = (texto or "").strip().lower().strip(".!?,; ")
    if _eh_comando_documento_pei(t):
        return "gerar_documento"
    if _eh_cancelamento_revisao_pei(t):
        return "cancelado"
    if _detectar_pedido_atividade_conversa(t):
        return "sair"
    if _parece_ajuste_proposta_pei(t):
        return "ajuste"
    return "sair"


def _exigir_pei_valido_aluno(
    aluno,
    usuario_autenticado: Optional[dict[str, Any]] = None,
    permitir_revisao_pei: bool = False,
    disciplinas_turma: Optional[list[str]] = None,
) -> None:
    """Garante que o aluno possui todos os PEIs das disciplinas do professor concluídos e dentro da validade (60 dias)."""
    if not aluno.pei_ativo:
        if aluno.pei_feito:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A validade bimestral (60 dias) do PEI deste aluno expirou. Renove o PEI antes de conversar no chat.",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="É obrigatório concluir o PEI deste aluno antes de conversar com a IA.",
        )

    if permitir_revisao_pei:
        return

    todos_concluidos = getattr(aluno, "todos_peis_concluidos", None)
    pendentes = list(getattr(aluno, "disciplinas_pendentes", None) or [])
    if todos_concluidos is None and usuario_autenticado is not None:
        tags_jwt = (
            list(disciplinas_turma)
            if disciplinas_turma
            else (usuario_autenticado.get("tags") or [])
        )
        if tags_jwt:
            from api.routes.dashboard_aluno import calcular_status_multi_pei_usuario

            status_multi = calcular_status_multi_pei_usuario(aluno, tags_jwt)
            todos_concluidos = status_multi["todos_concluidos"]
            pendentes = status_multi["pendentes"]
        else:
            todos_concluidos = True

    if todos_concluidos is False:
        faltantes = ", ".join(pendentes) if pendentes else "suas disciplinas"
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Para conversar no chat deste aluno, conclua primeiro todos os PEIs das suas disciplinas. "
                f"Pendentes: {faltantes}."
            ),
        )


async def _executar_pos_processamento_chat_bg(
    *,
    id_aluno: int,
    conversa_id: str,
    aluno: Any,
    msg_segura: str,
    resposta_ia: str,
    titulo_resumo: str,
    historico_conversa: str,
    anexos_recebidos: list[AnexoItem],
    anexos_resposta: list[AnexoItem],
    persistido_pelo_gateway: bool,
    deve_atualizar_memoria: bool,
    indexar_relato_vetor: bool,
    token_jwt: Optional[str],
) -> None:
    """Executa persistência de turno, indexação no pgvector e síntese de perfil sem bloquear a resposta do chat."""
    if not persistido_pelo_gateway:
        try:
            await registrar_turno_conversa_db(
                id_aluno=id_aluno,
                conversa_id=conversa_id,
                mensagem_usuario=msg_segura,
                resposta_ia=resposta_ia,
                titulo=titulo_resumo,
                anexos_usuario=[a.model_dump() for a in anexos_recebidos] if anexos_recebidos else None,
                anexos_ia=[a.model_dump() for a in anexos_resposta] if anexos_resposta else None,
                token=token_jwt,
            )
        except Exception:
            pass

    if indexar_relato_vetor and len(msg_segura.strip()) >= 15:
        try:
            nome_limpo, _ = sanitizar_dados_sensiveis(aluno.nome_aluno)
            await indexar_contexto_aluno_pgvector(
                id_aluno=id_aluno,
                origem="relato_chat",
                textos=[f"[Vivência / Relato sobre {nome_limpo}]: {msg_segura}"],
                conversa_id=conversa_id,
                token=token_jwt,
            )
        except Exception:
            pass

    if deve_atualizar_memoria:
        try:
            from api.routes.dashboard_aluno import (
                aplicar_feedback_meta_concluida,
                gerar_contexto_sintetizado_aluno,
            )

            metas_ajustadas, meta_marcada = aplicar_feedback_meta_concluida(
                getattr(aluno, "metas_bimestre", None),
                msg_segura,
                historico_conversa,
            )
            if meta_marcada:
                try:
                    from db_client import atualizar_descricao_aluno

                    await atualizar_descricao_aluno(
                        id_aluno=id_aluno,
                        metas_bimestre=metas_ajustadas,
                        token=token_jwt,
                    )
                except Exception:
                    pass
                try:
                    aluno.metas_bimestre = metas_ajustadas
                except Exception:
                    pass

            trecho_para_sintese = (
                f"{historico_conversa}Professor: {msg_segura}\nAssistente: {resposta_ia[:600]}"
            )
            await gerar_contexto_sintetizado_aluno(
                aluno=aluno,
                historico_conversas=trecho_para_sintese,
                sincronizar_db=not persistido_pelo_gateway,
                token=token_jwt,
            )
        except Exception:
            pass


@router.post("/alunos/{id_aluno}/chat", response_model=ChatResponse)
async def post_chat(
    id_aluno: int,
    payload: ChatRequest,
    background_tasks: BackgroundTasks,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> ChatResponse:
    validar_permissao_chat_usuario(usuario_autenticado)
    id_prof_raw = usuario_autenticado.get("id_prof")
    if id_prof_raw is None:
        id_prof_raw = usuario_autenticado["sub"]
    id_prof_token = int(id_prof_raw)
    token_jwt = usuario_autenticado.get("_raw_token")

    try:
        aluno = await obter_aluno(id_aluno, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado=f"Aluno {id_aluno} não encontrado na base de dados.")

    cid = payload.conversa_id
    if cid in ("string", "", "null", "None"):
        cid = None
    conversa_id = cid or str(uuid.uuid4())
    chave_pendente = (id_prof_token, id_aluno, conversa_id)

    msg_bruta = (payload.mensagem or "").strip()
    _, dados_sensiveis = sanitizar_dados_sensiveis(msg_bruta)
    if dados_sensiveis or sanitizar_dados_sensiveis(payload.instrucoes_ia or "")[1]:
        return ChatResponse(resposta=MENSAGEM_ALERTA_DADOS_SENSIVEIS, conversa_id=conversa_id, descartar_entrada=True)
    eh_fluxo_revisao_pei = bool(
        not payload.anexos
        and not payload.gerar_arquivo_atividade
        and (
            payload.modo_revisao_pei
            or _PEDIDOS_REVISAO_PEI_PENDENTES.get(chave_pendente) is not None
            or _detectar_pedido_revisao_pei(msg_bruta)
            or _eh_comando_documento_pei(msg_bruta)
        )
    )
    disciplinas_turma_aluno: Optional[list[str]] = None
    serie_ano_aluno: Optional[str] = None
    turma_chat = None
    if getattr(aluno, "id_turma", None):
        try:
            turma_chat = await obter_turma(aluno.id_turma, token=token_jwt)
            serie_ano_aluno = (getattr(turma_chat, "serie_ano", None) or "").strip() or None
            if not eh_fluxo_revisao_pei and getattr(turma_chat, "disciplinas", None):
                disciplinas_turma_aluno = list(turma_chat.disciplinas)
        except Exception:
            pass

    if ano_fora_do_fundamental_i(serie_ano_aluno or getattr(turma_chat, "nome_turma", "")):
        return ChatResponse(resposta="O planejamento desta plataforma atende turmas do 1º ao 5º ano.", conversa_id=conversa_id)

    _exigir_pei_valido_aluno(
        aluno,
        usuario_autenticado,
        permitir_revisao_pei=eh_fluxo_revisao_pei,
        disciplinas_turma=disciplinas_turma_aluno,
    )

    anexos_recebidos = payload.anexos or []
    textos_anexos: list[str] = []
    nomes_anexos: list[str] = []
    for anexo in anexos_recebidos:
        nomes_anexos.append(anexo.name)
        if anexo.dataUrl:
            raw_bytes = decodificar_base64_ou_data_url(anexo.dataUrl)
            texto_extraido = extrair_texto_arquivo(
                nome_arquivo=anexo.name,
                conteudo_bytes=raw_bytes,
                mime_type=anexo.type or "",
            )
            if texto_extraido:
                texto_limpo, dados_anexo = sanitizar_dados_sensiveis(texto_extraido)
                if dados_anexo:
                    return ChatResponse(resposta=MENSAGEM_ALERTA_DADOS_SENSIVEIS, conversa_id=conversa_id, descartar_entrada=True)
                textos_anexos.append(f"[Arquivo: {anexo.name}]\n{texto_limpo[:4000]}")
        else:
            textos_anexos.append(f"[Arquivo anexado pelo professor: {anexo.name}]")

    mensagem_base = (payload.mensagem or "").strip()
    if not mensagem_base and nomes_anexos:
        mensagem_base = f"Adapte a atividade do arquivo anexado ({', '.join(nomes_anexos)}) para este estudante."

    pedido_pendente = _PEDIDOS_ATIVIDADE_PENDENTES.get(chave_pendente)
    revisao_pei_pendente = _PEDIDOS_REVISAO_PEI_PENDENTES.get(chave_pendente)
    texto_para_validacao = mensagem_base
    if (
        textos_anexos
        or pedido_pendente
        or revisao_pei_pendente
        or payload.template_id
        or payload.modo_adaptacao
        or eh_fluxo_revisao_pei
    ):
        texto_para_validacao = f"{mensagem_base} (adaptação de atividade pedagógica e PEI para o aluno)"

    from guardrails import detectar_prompt_injection

    if not mensagem_base:
        return ChatResponse(
            resposta="Por favor, digite sua pergunta pedagógica ou solicitação de adaptação.",
            conversa_id=conversa_id,
        )
    material = "\n".join([mensagem_base, payload.instrucoes_ia or "", *textos_anexos])
    eh_injection, alerta_injection = detectar_prompt_injection(material)
    if eh_injection:
        return ChatResponse(resposta=alerta_injection, conversa_id=conversa_id)

    alerta_proibido = limite_pedagogico(material)
    if alerta_proibido:
        return ChatResponse(resposta=alerta_proibido, conversa_id=conversa_id)

    msg_segura, dados_sensiveis_encontrados = sanitizar_dados_sensiveis(mensagem_base)
    if dados_sensiveis_encontrados:
        return ChatResponse(resposta=MENSAGEM_ALERTA_DADOS_SENSIVEIS, conversa_id=conversa_id, descartar_entrada=True)

    if not (anexos_recebidos or payload.template_id or payload.modo_adaptacao or payload.gerar_arquivo_atividade):
        cumprimento = _responder_mensagem_social(msg_segura)
        if cumprimento:
            if not payload.persistido_pelo_gateway:
                try:
                    await registrar_turno_conversa_db(
                        id_aluno=id_aluno, conversa_id=conversa_id, mensagem_usuario=msg_segura,
                        resposta_ia=cumprimento, titulo="Conversa", token=token_jwt,
                    )
                except Exception as exc:
                    levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversa não encontrada.")
            return ChatResponse(resposta=cumprimento, conversa_id=conversa_id)

    if _detectar_pedido_preencher_pei_sozinha(msg_segura):
        resp_autonomia = (
            f"O PEI de **{aluno.nome_aluno}** depende das suas escolhas como professor(a), pois é você quem "
            f"acompanha o estudante em sala. Não posso preencher o documento inteiro como definitivo por conta própria.\n\n"
            f"Vamos seguir o fluxo normal por etapas! Na **Parte 1 (O que o estudante já consegue fazer e conteúdos do Currículo Paulista)**, "
            f"você pode escolher uma das opções (A a D) ou digitar livremente o que observa no aluno para iniciarmos."
        )
        return ChatResponse(resposta=resp_autonomia, conversa_id=conversa_id)

    if eh_pedido_explicitamente_fora_escopo(mensagem_base):
        return ChatResponse(resposta=MENSAGEM_RECUSA_ESCOPO, conversa_id=conversa_id)

    # Paraleliza busca de histórico, vetores do aluno no pgvector e documentos DUA/WWC
    async def _carregar_historico():
        if payload.historico is not None:
            return payload.historico
        if cid:
            return await obter_mensagens_conversa_db(
                id_aluno=id_aluno, conversa_id=conversa_id, token=token_jwt
            )
        return []

    if not (anexos_recebidos or payload.template_id or payload.modo_adaptacao
            or payload.gerar_arquivo_atividade or pedido_pendente or revisao_pei_pendente
            or payload.modo_revisao_pei):
        correcao = bool(re.fullmatch(
            r"(?:(?:mas|só que|so que)[, ]+)?(?:ele|ela|o aluno|a aluna) j[aá] "
            r"(?:consegue|sabe|faz)(?: (?:fazer )?isso)?[.! ]*",
            " ".join(msg_segura.split()), re.I,
        ))
        origem = msg_segura
        if correcao:
            try:
                historico = await _carregar_historico()
            except Exception:
                historico = []
            # Não confundir uma sugestão anterior da IA com evidência sobre o aluno.
            origem = next((m.get("conteudo", "") for m in reversed(historico)
                           if m.get("role") == "user"), "")
            if (sanitizar_dados_sensiveis(origem)[1] or limite_pedagogico(origem)
                    or detectar_prompt_injection(origem)[0]):
                origem = ""
        habilidade = _habilidade_relatada(origem, aluno.nome_aluno)
        metas = getattr(aluno, "metas_bimestre", None) or []
        alvo = None
        pergunta_meta = None
        decisao = _decisao_meta(msg_segura)
        resposta_pendente = False
        if decisao and cid:
            try:
                anteriores = await _carregar_historico()
            except Exception as exc:
                raise HTTPException(503, "Não foi possível verificar a meta da conversa.") from exc
            ultima = anteriores[-1] if anteriores else {}
            anterior = ultima.get("conteudo", "") if ultima.get("role") == "assistant" else ""
            resposta_pendente = "Como você quer registrar o avanço na meta **" in anterior
            if resposta_pendente and decisao != "pular":
                candidatas = [m for m in metas if m.get("titulo")
                              and anterior.endswith(_pergunta_meta(m["titulo"])["pergunta"])]
                if len(candidatas) == 1 and candidatas[0].get("status") != "atingida":
                    alvo = candidatas[0].get("id")
                    metas = [{**m, "status": decisao} if m is candidatas[0] else m for m in metas]
        if metas and re.fullmatch(
            r"(?:a )?meta\s*\d+\s+(?:(?:foi|est[áa])\s+)?(?:atingida|conclu[ií]da|completa)"
            r"(?:[.! ]*|[.] (?:ele|ela) j[áa] consegue [^?.!]+[.!]?)", msg_segura, re.I,
        ):
            from api.routes.dashboard_aluno import aplicar_feedback_meta_concluida
            metas, alvo = aplicar_feedback_meta_concluida(metas, msg_segura)
        if habilidade or correcao or alvo or resposta_pendente:
            nome = next(iter(aluno.nome_aluno.split()), "O estudante")
            if nome.casefold() not in origem.casefold().split():
                nome = "Ela" if re.search(r"\b(ela|a aluna|a estudante)\b", origem, re.I) else "O estudante"
            if alvo:
                titulo = next(m["titulo"] for m in metas if m.get("id") == alvo)
                if not payload.persistido_pelo_gateway:
                    from db_client import atualizar_descricao_aluno
                    try:
                        await atualizar_descricao_aluno(id_aluno, metas_bimestre=metas, token=token_jwt)
                    except Exception as exc:
                        raise HTTPException(503, "Não foi possível confirmar a atualização da meta.") from exc
                status_meta = "em progresso" if decisao == "em_progresso" else "atingida"
                resposta = f"Marquei **{titulo}** como {status_meta} no acompanhamento do bimestre."
            elif resposta_pendente:
                resposta = "Mantive a meta como está." if decisao == "pular" else "A meta mudou desde a pergunta. Confira o painel antes de atualizar."
            elif correcao and habilidade:
                resposta = (
                    f"Você já tinha me dito que {nome.lower() if nome in ('Ela', 'O estudante') else nome} consegue {habilidade}. "
                    "Desculpe, eu deveria ter partido dessa informação."
                )
            elif correcao:
                resposta = "Entendi, essa parte já está ao alcance do estudante. Obrigado por esclarecer."
            else:
                resposta = (
                    f"Que bom! {nome} já consegue {habilidade}. "
                    "Vale destacar essa conquista no PEI, entre as habilidades já observadas."
                )
            if habilidade and not alvo and not resposta_pendente:
                candidata = _meta_da_habilidade(metas, habilidade)
                if candidata:
                    pergunta_meta = _pergunta_meta(candidata["titulo"])
                    resposta = f"Entendi. {nome} já consegue {habilidade}.\n\n" + pergunta_meta["pergunta"]
            background_tasks.add_task(
                _executar_pos_processamento_chat_bg,
                id_aluno=id_aluno, conversa_id=conversa_id, aluno=aluno,
                msg_segura=msg_segura, resposta_ia=resposta, titulo_resumo=(habilidade or "Observação do professor")[:40],
                historico_conversa="", anexos_recebidos=[], anexos_resposta=[],
                persistido_pelo_gateway=bool(payload.persistido_pelo_gateway),
                deve_atualizar_memoria=False, indexar_relato_vetor=bool(habilidade and not correcao), token_jwt=token_jwt,
            )
            return ChatResponse(
                resposta=resposta, conversa_id=conversa_id,
                metas_bimestre=metas if alvo else None, pergunta_meta=pergunta_meta,
            )

    async def _carregar_docs():
        # Documentos de referência são úteis em qualquer turno, não só no
        # primeiro: o professor frequentemente continua a conversa pedindo
        # fundamentação para a estratégia que está sendo construída.
        return await asyncio.to_thread(
            buscar_documentos_referencia, query=query_vetorial, n_results=4
        )

    # A série/ano da turma entra na consulta ao pgvector para que a recuperação
    # priorize conteúdos e vivências adequados ao nível escolar do estudante.
    query_vetorial = msg_segura
    if serie_ano_aluno:
        query_vetorial = f"{serie_ano_aluno} {msg_segura}"

    try:
        mensagens_anteriores, busca_vetorial, fontes_docs = await asyncio.gather(
            _carregar_historico(),
            buscar_contexto_vetorial_aluno(
                id_aluno=id_aluno, query=query_vetorial, top_k=6, token=token_jwt
            ),
            _carregar_docs(),
        )
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversa não encontrada.")

    trechos_vetoriais = list(busca_vetorial.get("trechos") or [])
    disciplinas_pei_vetor = list(busca_vetorial.get("disciplinas_pei") or [])
    melhor_similaridade_vetor = max(
        (float(t.get("similaridade", 0.0)) for t in trechos_vetoriais),
        default=0.0,
    )

    historico_conversa = ""
    eh_conversa_em_andamento = bool(mensagens_anteriores)

    if not eh_conversa_em_andamento:
        no_escopo, msg_escopo = validar_escopo_pedagogico(
            texto_para_validacao,
            nomes_contexto=[aluno.nome_aluno],
            similaridade_vetorial=melhor_similaridade_vetor,
        )
        if not no_escopo:
            return ChatResponse(resposta=msg_escopo, conversa_id=conversa_id)

    # Modo Teste opcional (ou global via ENABLE_ANALYZER_AI): 1ª IA Analisadora com % de corte
    settings = get_settings()
    usar_analisador = bool(payload.modo_teste_analisador or settings.ENABLE_ANALYZER_AI)
    analise_teste_resp: Optional[AnaliseEntradaTeste] = None
    if usar_analisador and not anexos_recebidos and not pedido_pendente and not revisao_pei_pendente:
        res_analise = await analisar_entrada_com_ia(
            mensagem=msg_segura,
            nome_aluno=aluno.nome_aluno,
            neurodivergencia=aluno.neurodiv_aluno,
            trechos_vetoriais=trechos_vetoriais,
            disciplinas_pei=disciplinas_pei_vetor or list(getattr(aluno, "disciplinas_concluidas", []) or []),
            limiar=payload.limiar_analisador,
        )
        analise_teste_resp = AnaliseEntradaTeste(
            porcentagem=res_analise.porcentagem,
            limiar=res_analise.limiar,
            aprovado=res_analise.aprovado,
            motivo=res_analise.motivo,
            relacionado_ao_aluno_ou_pei=res_analise.relacionado_ao_aluno_ou_pei,
            pede_resposta_pronta_ou_codigo=res_analise.pede_resposta_pronta_ou_codigo,
            disciplina_identificada=res_analise.disciplina_identificada,
            similaridade_pgvector=round(melhor_similaridade_vetor, 4),
            chunks_utilizados=len(trechos_vetoriais),
            latencia_analisador_ms=res_analise.latencia_ms,
        )
        if not res_analise.aprovado:
            msg_bloqueio = (
                f"Não foi possível processar esta solicitação para **{aluno.nome_aluno}** "
                f"(aderência estimada: {res_analise.porcentagem:.0f}%, mínimo: {res_analise.limiar:.0f}%). "
                f"{res_analise.motivo}"
            )
            return ChatResponse(
                resposta=msg_bloqueio,
                conversa_id=conversa_id,
                analise_entrada=analise_teste_resp,
            )

    if mensagens_anteriores:
        linhas_historico = []
        for m in mensagens_anteriores[-6:]:
            remetente = "Professor" if m.get("role") == "user" else "Assistente"
            conteudo, _ = sanitizar_dados_sensiveis(m.get("conteudo", ""))
            # Uma entrada recusada no histórico não pode bloquear o próximo turno.
            if limite_pedagogico(conteudo) or detectar_prompt_injection(conteudo)[0]:
                continue
            if remetente == "Assistente" and len(conteudo) > 400:
                conteudo = conteudo[:400] + "..."
            linhas_historico.append(f"{remetente}: {conteudo}")
        historico_conversa = "HISTÓRICO DESTA CONVERSA:\n" + "\n".join(linhas_historico) + "\n\n"

    # Contexto combinado: trechos do pgvector (todos os PEIs + vivências) + perfil consolidado
    perfil_contexto = aluno.perfil_ia or aluno.desc_aluno or ""
    blocos_contexto_aluno: list[str] = []
    if disciplinas_pei_vetor or getattr(aluno, "disciplinas_concluidas", None):
        lista_discs = disciplinas_pei_vetor or list(getattr(aluno, "disciplinas_concluidas", []))
        blocos_contexto_aluno.append(f"PEIs CONCLUÍDOS DO ESTUDANTE: {', '.join(lista_discs)}")
    if trechos_vetoriais:
        # A similaridade seleciona os trechos; a data organiza os registros recuperados.
        linhas_vec = []
        for trecho in sorted(trechos_vetoriais, key=lambda t: t.get("registrado_em") or "", reverse=True):
            texto, _ = sanitizar_dados_sensiveis(trecho.get("texto") or "")
            if not texto or detectar_prompt_injection(texto)[0]:
                continue
            data = (trecho.get("registrado_em") or "")[:10] or "sem data"
            linhas_vec.append(
                f"- [registro: {data} | {trecho.get('origem', 'vetor')} | "
                f"{trecho.get('disciplina') or 'Geral'}]: {texto}"
            )
        blocos_contexto_aluno.append("TRECHOS RECUPERADOS DO BANCO VETORIAL (pgvector) DO ALUNO:\n" + "\n".join(linhas_vec))
    bloco_documentos = _montar_bloco_documentos_referencia(fontes_docs)
    if bloco_documentos:
        blocos_contexto_aluno.append(bloco_documentos)
    if perfil_contexto:
        perfil_contexto, _ = sanitizar_dados_sensiveis(perfil_contexto)
        blocos_contexto_aluno.append(f"PERFIL CONSOLIDADO DO ALUNO:\n{perfil_contexto}")
    contexto_combinado = "\n\n".join(blocos_contexto_aluno)

    if eh_conversa_em_andamento:
        instrucao_continuidade = (
            "- ATENÇÃO: Esta é uma MENSAGEM DE CONTINUAÇÃO de uma conversa já em andamento.\n"
            "- NÃO use saudações repetitivas (como 'Olá, professor!', 'Oi, professor!'). Entre direto na resposta de forma natural e fluida, como em um chat real.\n"
            "- Responda diretamente e com simpatia ao comentário ou pergunta do professor, mantendo o assunto e o contexto que já estavam combinando (ex: atividade de frações).\n"
            "- Fale de forma leve, prática e conversacional, como um professor parceiro trocando ideias com um colega.\n"
            "- NÃO recomece o plano do zero e NÃO gere tabelas gigantescas ou ementas formais a cada mensagem simples."
        )
    else:
        instrucao_continuidade = (
            "- Esta é a PRIMEIRA mensagem desta conversa.\n"
            "- Comece pela necessidade concreta do professor. Cumprimente apenas se ele estiver cumprimentando."
        )

    nome_aluno_limpo, _ = sanitizar_dados_sensiveis(aluno.nome_aluno)
    desc_aluno_limpa, _ = sanitizar_dados_sensiveis(aluno.desc_aluno or "")

    # Fluxo 1: Confirmação ou ajuste de revisão de PEI pendente
    if isinstance(revisao_pei_pendente, dict) and not anexos_recebidos:
        decisao = _classificar_confirmacao_revisao_pei(msg_segura)
        if decisao == "sair":
            # Pedido de atividade ou conversa comum: sai do fluxo de revisão do PEI.
            _PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_pendente, None)
        if decisao == "cancelado":
            _PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_pendente, None)
            resp_cancel = "Tudo bem! Mantive o PEI atual sem alterações. Se quiser ajustar outro ponto depois, é só me avisar."
            if not payload.persistido_pelo_gateway:
                try:
                    await registrar_turno_conversa_db(
                        id_aluno=id_aluno, conversa_id=conversa_id,
                        mensagem_usuario=msg_segura, resposta_ia=resp_cancel,
                        titulo="Revisão de PEI", token=token_jwt,
                    )
                except Exception:
                    pass
            return ChatResponse(resposta=resp_cancel, conversa_id=conversa_id)

        if decisao == "gerar_documento":
            from api.routes.dashboard_aluno import gerar_contexto_sintetizado_aluno
            from api.routes.pei import (
                _buscar_habilidades_curriculares,
                PERGUNTAS_GERAIS_MODELO,
                formatar_texto_pei_completo,
                gerar_respostas_gerais_pei,
                montar_docx_pei,
            )
            from schemas import PeiRespostaItem

            componente_rev = (
                revisao_pei_pendente.get("componente") or "Componente não informado"
            )
            ano_rev = revisao_pei_pendente.get("ano_escolar") or "Ensino Fundamental"
            bimestre_rev = int(revisao_pei_pendente.get("bimestre") or 1)
            solicitacao_rev = revisao_pei_pendente.get("solicitacao") or ""
            proposta_rev = revisao_pei_pendente.get("proposta") or ""
            pei_anterior_rev = revisao_pei_pendente.get("pei_anterior") or ""

            fontes_pei = await asyncio.to_thread(
                _buscar_habilidades_curriculares, componente_rev, ano_rev, solicitacao_rev,
            )
            textos_rag_pei = "\n\n".join(f"[{f['titulo']}]: {f['texto']}" for f in fontes_pei)
            respostas_sub = [
                PeiRespostaItem(pergunta="Alteração solicitada pelo professor", resposta=solicitacao_rev),
                PeiRespostaItem(pergunta="Proposta aprovada para o novo PEI", resposta=proposta_rev[:2000]),
            ]
            contexto_rev = f"{perfil_contexto}\n\nPEI ANTERIOR (resumo):\n{pei_anterior_rev[:1500]}".strip()
            respostas_gerais_int = await asyncio.to_thread(
                gerar_respostas_gerais_pei,
                nome_aluno=nome_aluno_limpo,
                idade_aluno=aluno.idade_aluno,
                neurodivergencia=aluno.neurodiv_aluno,
                contexto_aluno=contexto_rev,
                respostas_subperguntas=respostas_sub,
                componente_curricular=componente_rev,
                ano_escolar=ano_rev,
                periodo_bimestre=bimestre_rev,
                contexto_rag=textos_rag_pei,
                fontes_docs=fontes_pei,
            )
            prof_nome = str(usuario_autenticado.get("nome_prof") or "")
            doc_gerado = formatar_texto_pei_completo(
                nome_aluno=nome_aluno_limpo,
                nome_professor_regente=prof_nome,
                nome_professor_especializado="",
                componente_curricular=componente_rev,
                periodo_bimestre=bimestre_rev,
                respostas_gerais=respostas_gerais_int,
            )
            docx_bytes = await asyncio.to_thread(
                montar_docx_pei,
                nome_aluno=nome_aluno_limpo,
                respostas_gerais=respostas_gerais_int,
                nome_professor_regente=prof_nome,
                nome_professor_especializado="",
                componente_curricular=componente_rev,
                periodo_bimestre=bimestre_rev,
            )
            perfil_sint, _, inds_raw, metas_raw = await gerar_contexto_sintetizado_aluno(
                aluno=aluno,
                contexto_pei=doc_gerado,
                sincronizar_db=False,
                token=token_jwt,
            )
            novo_pei_id = str(uuid.uuid4())
            nome_seg = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in nome_aluno_limpo).strip("_") or f"aluno_{id_aluno}"
            arq_nome = f"PEI_{nome_seg}_{bimestre_rev}Bim_{datetime.now(timezone(timedelta(hours=-3))).year}.docx"
            docx_b64 = base64.b64encode(docx_bytes).decode("ascii")
            try:
                await salvar_pei_arquivo_db(
                    id_aluno=id_aluno,
                    pei_id=novo_pei_id,
                    arquivo_nome=arq_nome,
                    documento_docx_base64=docx_b64,
                    componente_curricular=componente_rev,
                    periodo_bimestre=bimestre_rev,
                    perfil_ia=perfil_sint,
                    indicadores_desenvolvimento=inds_raw,
                    metas_bimestre=metas_raw,
                    validade_dias=60,
                    token=token_jwt,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=503,
                    detail="Não foi possível confirmar o salvamento do PEI. Confira o histórico antes de tentar novamente.",
                ) from exc
            _PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_pendente, None)

            resp_ok = (
                f"Pronto! Gerei e salvei o **novo PEI atualizado de {nome_aluno_limpo}** ({componente_rev}) "
                f"com a alteração confirmada.\n\n"
                f"**Resumo das respostas atualizadas no documento:**\n"
                + "\n".join(f"- **{PERGUNTAS_GERAIS_MODELO[k]}:** {v[:300]}" for k, v in respostas_gerais_int.items() if k in PERGUNTAS_GERAIS_MODELO)
                + "\n\nVocê já pode baixar o arquivo `.docx` abaixo ou acessá-lo no menu de PEIs."
            )
            anexo_pei = AnexoItem(
                name=arq_nome,
                type=DOCX_MEDIA_TYPE,
                size=len(docx_bytes),
                dataUrl=para_data_url_docx(docx_bytes),
            )
            if not payload.persistido_pelo_gateway:
                try:
                    await registrar_turno_conversa_db(
                        id_aluno=id_aluno, conversa_id=conversa_id,
                        mensagem_usuario=msg_segura, resposta_ia=resp_ok,
                        titulo=f"Novo PEI - {componente_rev}",
                        anexos_ia=[anexo_pei.model_dump()],
                        token=token_jwt,
                    )
                except Exception:
                    pass
            return ChatResponse(
                resposta=resp_ok,
                conversa_id=conversa_id,
                perfil_atualizado=perfil_sint,
                indicadores_desenvolvimento=[IndicadorDesenvolvimentoItem(**i) for i in inds_raw],
                metas_bimestre=[MetaBimestreItem(**m) for m in metas_raw],
                anexos=[anexo_pei],
                arquivo_nome=arq_nome,
                documento_docx_base64=docx_b64,
                download_url=f"/alunos/{id_aluno}/pei/{novo_pei_id}/docx",
            )

    # Fluxo 2: Pedido para alterar/trocar algo no PEI (ou ajuste da proposta pendente / modo_revisao_pei)
    if (
        not anexos_recebidos
        and not _eh_comando_documento_pei(msg_segura)
        and not _eh_cancelamento_revisao_pei(msg_segura)
        and (
            _detectar_pedido_revisao_pei(msg_segura)
            or (
                payload.modo_revisao_pei
                and _parece_ajuste_proposta_pei(msg_segura)
                # Escolha de opção de uma atividade pendente pertence ao fluxo de atividade.
                and not (pedido_pendente and _eh_selecao_de_opcao(msg_segura))
            )
            or (
                isinstance(revisao_pei_pendente, dict)
                and _classificar_confirmacao_revisao_pei(msg_segura) == "ajuste"
            )
        )
    ):
        if not _pedido_revisao_especifica(msg_segura):
            resp_clar = (
                "Claro! Eu posso ajustar o PEI. Me diga o que você quer mudar "
                "(por exemplo: conteúdo/habilidade, estratégia, avaliação, recurso ou uma seção específica) "
                "e eu preparo a proposta antes de gerar o documento."
            )
            if not payload.persistido_pelo_gateway:
                try:
                    await registrar_turno_conversa_db(
                        id_aluno=id_aluno, conversa_id=conversa_id,
                        mensagem_usuario=msg_segura, resposta_ia=resp_clar,
                        titulo="Revisão de PEI", token=token_jwt,
                    )
                except Exception:
                    pass
            return ChatResponse(resposta=resp_clar, conversa_id=conversa_id)

        pei_anterior_txt = ""
        componente_pei = ""
        componente_pendente = ""
        periodo_revisao = 1
        if isinstance(revisao_pei_pendente, dict):
            periodo_revisao = revisao_pei_pendente.get("bimestre") or 1
            pei_anterior_txt = revisao_pei_pendente.get("pei_anterior") or ""
            componente_pendente = str(revisao_pei_pendente.get("componente") or "")
        else:
            try:
                peis_lista = await listar_peis_aluno_db(id_aluno, token=token_jwt)
                if peis_lista:
                    periodo_revisao = peis_lista[0].get("bimestre") or 1
                    componente_pei = peis_lista[0].get("disciplina") or ""
                    det = await obter_pei_detalhe_db(id_aluno, peis_lista[0]["pei_id"], token=token_jwt)
                    pei_anterior_txt = str(det.get("documento_gerado") or "")
                    componente_pei = str(det.get("componente_curricular") or componente_pei)
            except Exception:
                pei_anterior_txt = ""

        ano_turma = serie_ano_aluno or getattr(turma_chat, "nome_turma", None) or "Ensino Fundamental"

        componente_rev = _resolver_componente_revisao(
            tags=list(usuario_autenticado.get("tags") or []),
            mensagem=msg_segura,
            texto_busca=f"{historico_conversa}\n{pei_anterior_txt[:1000]}",
            componente_pei=componente_pei,
            componente_pendente=componente_pendente,
        )

        pedido_opcoes = any(
            termo in msg_segura.lower()
            for termo in ("opç", "opc", "alternativa", "sugest", "possibilidade")
        )
        proposta_pendente_txt = (
            str(revisao_pei_pendente.get("proposta") or "")
            if isinstance(revisao_pei_pendente, dict)
            else ""
        )
        bloco_opcoes_pendentes = ""
        if proposta_pendente_txt:
            bloco_opcoes_pendentes = (
                "Proposta/opções apresentadas anteriormente ao professor:\n"
                f"{proposta_pendente_txt[:2500]}\n\n"
                "Se a solicitação atual for uma escolha (ex.: 'opção 2', 'a 2'), "
                "aplique exatamente a alternativa escolhida da proposta anterior, "
                "sem pedir esclarecimento e sem trocar o componente curricular.\n\n"
            )

        if pedido_opcoes and not proposta_pendente_txt:
            instrucao_formato = (
                "O professor pediu opções/alternativas para este campo do PEI. "
                "Apresente de 4 a 6 alternativas numeradas, com uma explicação curta de cada uma, "
                "sem alterar o PEI ainda. Ao final, peça que ele responda com o número escolhido."
            )
        else:
            instrucao_formato = (
                "Apresente de forma clara e objetiva (sem tabelas Markdown, usando tópicos simples):\n"
                "1. O que será alterado no PEI.\n"
                "2. A nova proposta de redação/estratégia para essa parte do PEI.\n"
                "Ao final, oriente o professor a digitar \"documento\" quando quiser gerar o novo PEI em .docx, ou enviar mais ajustes."
            )

        prompt_revisao = (
            f"O professor deseja alterar o PEI de {nome_aluno_limpo} ({aluno.neurodiv_aluno}, {ano_turma}) — Componente: {componente_rev}.\n"
            f"O componente curricular do PEI é '{componente_rev}'. NÃO proponha mudar de componente e NÃO invente alterações que o professor não pediu. "
            f"Se a solicitação não indicar o que deve ser mudado, peça esclarecimento em vez de propor alterações.\n"
            f"{instrucao_continuidade}\n\n"
            f"{historico_conversa}"
            f"Perfil/Memória atual do aluno:\n{perfil_contexto[:1500]}\n\n"
            f"PEI atual (trecho):\n{pei_anterior_txt[:2000] or 'Não disponível'}\n\n"
            f"{bloco_opcoes_pendentes}"
            f"Solicitação do professor: {msg_segura}\n\n"
            f"{instrucao_formato}"
        )
        proposta_ia = await gerar_resposta_async(
            prompt=prompt_revisao.replace(nome_aluno_limpo, "estudante") if nome_aluno_limpo else prompt_revisao,
            fontes_referencia=[],
            aplicar_guardrails=False,
        )
        if auditar_resposta_ia(proposta_ia) != proposta_ia:
            return ChatResponse(resposta=auditar_resposta_ia(proposta_ia), conversa_id=conversa_id)
        proposta_ia = _formatar_resposta_chat(proposta_ia)
        if eh_conversa_em_andamento:
            proposta_ia = _remover_saudacao_inicial(proposta_ia)
        if not pedido_opcoes and "documento" not in proposta_ia.lower():
            proposta_ia = (
                f"{proposta_ia}\n\n"
                "Se quiser ajustar mais alguma coisa antes, é só me dizer. "
                "Quando estiver pronto, digite **\"documento\"** para eu gerar e enviar o novo PEI!"
            )
        _PEDIDOS_REVISAO_PEI_PENDENTES[chave_pendente] = {
            "solicitacao": (
                f"{revisao_pei_pendente.get('solicitacao', '')}\nAjuste adicional: {msg_segura}".strip()
                if isinstance(revisao_pei_pendente, dict)
                else msg_segura
            ),
            "proposta": proposta_ia,
            "pei_anterior": pei_anterior_txt,
            "componente": componente_rev,
            "ano_escolar": ano_turma,
            "bimestre": periodo_revisao,
        }
        if not payload.persistido_pelo_gateway:
            try:
                await registrar_turno_conversa_db(
                    id_aluno=id_aluno, conversa_id=conversa_id,
                    mensagem_usuario=msg_segura, resposta_ia=proposta_ia,
                    titulo="Revisão de PEI", token=token_jwt,
                )
            except Exception:
                pass
        return ChatResponse(resposta=proposta_ia, conversa_id=conversa_id)

    # Recusa explícita sem proposta pendente em memória (ex.: modo_revisao_pei do frontend).
    if (
        not anexos_recebidos
        and not _eh_comando_documento_pei(msg_segura)
        and _eh_cancelamento_revisao_pei(msg_segura)
        and payload.modo_revisao_pei
    ):
        _PEDIDOS_REVISAO_PEI_PENDENTES.pop(chave_pendente, None)
        resp_cancel = "Tudo bem! Mantive o PEI atual sem alterações. Se quiser ajustar outro ponto depois, é só me avisar."
        if not payload.persistido_pelo_gateway:
            try:
                await registrar_turno_conversa_db(
                    id_aluno=id_aluno, conversa_id=conversa_id,
                    mensagem_usuario=msg_segura, resposta_ia=resp_cancel,
                    titulo="Revisão de PEI", token=token_jwt,
                )
            except Exception:
                pass
        return ChatResponse(resposta=resp_cancel, conversa_id=conversa_id)

    opcoes_pendentes_ids = (
        [o["id"] for o in pedido_pendente.get("opcoes", [])]
        if isinstance(pedido_pendente, dict)
        else None
    )

    template_escolhido = obter_template_por_id(payload.template_id)
    if not template_escolhido and not anexos_recebidos:
        if pedido_pendente or payload.modo_adaptacao == "template":
            template_escolhido = identificar_template_na_mensagem(
                msg_segura, opcoes_pendentes_ids
            )

    # O catálogo é opcional. O pedido comum segue direto para a resposta contextual.
    if payload.modo_adaptacao == "template" and not anexos_recebidos and not template_escolhido:
        opcoes_recomendadas = recomendar_templates_para_perfil(
            neurodivergencia=aluno.neurodiv_aluno,
            desc_aluno=perfil_contexto or desc_aluno_limpa,
            limite=3,
        )
        linhas_opcoes = "\n".join(
            f"**{op['opcao']}. {op['nome']}** — {op['descricao']}"
            for op in opcoes_recomendadas
        )
        resposta_escolha = f"Você pode usar estas abordagens na atividade:\n\n{linhas_opcoes}"
        _PEDIDOS_ATIVIDADE_PENDENTES[chave_pendente] = {
            "tema": msg_segura,
            "opcoes": opcoes_recomendadas,
        }
        if not payload.persistido_pelo_gateway:
            titulo_resumo, _ = sanitizar_dados_sensiveis(msg_segura[:40])
            try:
                await registrar_turno_conversa_db(
                    id_aluno=id_aluno,
                    conversa_id=conversa_id,
                    mensagem_usuario=msg_segura,
                    resposta_ia=resposta_escolha,
                    titulo=titulo_resumo,
                    token=token_jwt,
                )
            except Exception:
                pass
        return ChatResponse(
            resposta=resposta_escolha,
            conversa_id=conversa_id,
            opcoes_adaptacao=opcoes_recomendadas,
        )

    modo_adaptacao_usado: str | None = None
    template_usado_id: str | None = None
    tema_pendente = ""
    if isinstance(pedido_pendente, dict):
        tema_pendente = pedido_pendente.get("tema", "")

    bloco_arquivos_prompt = ""
    if textos_anexos:
        modo_adaptacao_usado = "ideias"
        bloco_arquivos_prompt = (
            "CONTEÚDO DO(S) ARQUIVO(S) ENVIADO(S) PELO PROFESSOR:\n"
            + "\n\n".join(textos_anexos)
            + "\n\n"
            "IMPORTANTE: Leia o material enviado pelo professor e forneça APENAS ideias e sugestões práticas "
            "de como adaptar essa atividade para o perfil do estudante (linguagem, fracionamento dos enunciados, "
            "apoios visuais/concretos, acessibilidade e estratégias em sala). "
            "NÃO crie, não reescreva a atividade inteira e NÃO gere arquivo para download.\n\n"
        )
    elif template_escolhido:
        modo_adaptacao_usado = "ideias"
        template_usado_id = template_escolhido["id"]
        _PEDIDOS_ATIVIDADE_PENDENTES.pop(chave_pendente, None)
        contexto_tema = (
            f"Tema solicitado anteriormente pelo professor: {tema_pendente}\n"
            if tema_pendente
            else ""
        )
        bloco_arquivos_prompt = (
            f"ORIENTAÇÃO PEDAGÓGICA BASEADA EM ESTRATÉGIA INCLUSIVA:\n"
            f"Referência selecionada: {template_escolhido['nome']} ({template_escolhido['id']})\n"
            f"{contexto_tema}"
            "IMPORTANTE: Forneça apenas ideias e sugestões práticas de adaptação pedagógica para o professor aplicar com o estudante. "
            "NÃO crie atividades completas prontas nem gere arquivos para download.\n\n"
        )

    bloco_instrucoes_prof = ""
    if payload.instrucoes_ia and payload.instrucoes_ia.strip():
        inst_limpa, _ = sanitizar_dados_sensiveis(payload.instrucoes_ia.strip())
        bloco_instrucoes_prof = (
            f"INSTRUÇÕES PERSONALIZADAS DO PROFESSOR:\n{inst_limpa[:2000]}\n\n"
        )

    prompt = (
        f"Contexto da turma e do estudante:\n"
        f"- Idade: {aluno.idade_aluno or 'Não informada'}\n"
        f"- Série/Ano Escolar: {serie_ano_aluno or 'Não informada'}\n"
        f"- Diagnóstico / Condição: {aluno.neurodiv_aluno}\n"
        f"- Observações em sala: {desc_aluno_limpa or 'Consulte o Perfil Consolidado'}\n\n"
        f"{bloco_instrucoes_prof}"
        f"{historico_conversa}"
        f"{bloco_arquivos_prompt}"
        f"Diretrizes para a resposta:\n{instrucao_continuidade}\n"
        "Não peça ao professor que escolha um modelo. Quando já houver contexto, proponha uma ação que ele possa experimentar agora. "
        "Só faça uma pergunta curta se faltar uma informação indispensável. Não termine automaticamente com uma pergunta.\n"
        "Ao analisar uma dificuldade, diferencie a observação da hipótese pedagógica. "
        "Proponha um sinal observável ligado à habilidade, explicando o que testar conforme o resultado. "
        "Não conclua que a criança dominou o conteúdo por um único acerto. Ao adaptar uma aula, "
        "mostre uma ação concreta. Respeite os materiais disponíveis e a forma de comunicação. "
        "Use poucos destaques em negrito e separe ideias por parágrafos. Só use tabela se solicitada.\n"
        "Preserve a autonomia. Não proponha conduzir a mão, segurar ou tocar o estudante. Demonstre com seus próprios materiais. "
        "Não use contato visual, direção do olhar ou quietude como medida de atenção ou aprendizagem. "
        "Observe o desempenho diretamente ligado ao objetivo da aula, sem exigir fala ou visão para demonstrá-lo.\n"
        "Mantenha a habilidade em foco também nas continuações. Não substitua compreensão de texto por "
        "classificação de figuras nem introduza personagens ou objetos preferidos que não aparecem na história. "
        "Use exemplos do trecho lido. Evite siglas e linguagem de relatório.\n"
        "O PEI orienta o professor, não é uma folha de exercícios para a criança. Use o perfil e o PEI como contexto. Mencione apenas fontes realmente usadas e presentes nos documentos.\n"
        f"Nunca gere ou entregue atividades completas prontas para impressão/download; ao receber um arquivo ou pedido de adaptação, leia o conteúdo e apresente apenas ideias, recomendações e estratégias práticas de adaptação.\n"
        "Respeite a série e o objetivo pedagógico da turma.\n"
        f"Mensagem atual do professor:\n{msg_segura}"
    )

    pediu_documento_pei = _eh_comando_documento_pei(msg_segura)
    # A IA nao gera mais arquivos de atividade; apenas le e sugere ideias de adaptacao.
    deve_gerar_arquivo_atividade = False

    formato_escolhido = (payload.formato_saida or "docx").strip().lower()
    if formato_escolhido not in ("docx", "pdf"):
        formato_escolhido = "docx"
    if "em pdf" in msg_segura.lower() or "formato pdf" in msg_segura.lower():
        formato_escolhido = "pdf"

    anexos_resposta: list[AnexoItem] = []
    atividade_id_gerada: str | None = None
    arquivo_nome_gerado: str | None = None
    docx_b64_gerado: str | None = None
    pdf_b64_gerado: str | None = None
    download_url_gerado: str | None = None
    formato_arquivo_gerado: str | None = None

    # Bloqueia conversa livre / adaptação de atividades enquanto houver PEIs pendentes do professor
    if not getattr(aluno, "todos_peis_concluidos", True) and not pediu_documento_pei:
        from api.routes.dashboard_aluno import calcular_status_multi_pei_usuario

        status_multi = calcular_status_multi_pei_usuario(
            aluno=aluno,
            tags_usuario=usuario_autenticado.get("tags") or [],
        )
        if not status_multi["todos_concluidos"]:
            faltantes = ", ".join(status_multi["pendentes"])
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "No momento você pode apenas revisar ou ajustar as respostas do PEI já concluído "
                    "(ou digitar 'Documento' para baixar o .docx). "
                    f"Para conversar ou adaptar atividades para o estudante, conclua antes os PEIs pendentes: {faltantes}."
                ),
            )

    if pediu_documento_pei:
        from api.routes.pei import montar_docx_pei

        peis_existentes = await listar_peis_aluno_db(id_aluno, token=token_jwt)
        docx_pei_bytes: bytes | None = None
        pei_id_alvo = str(uuid.uuid4())
        if peis_existentes:
            pei_id_alvo = peis_existentes[0]["pei_id"]
            try:
                docx_pei_bytes, _ = await baixar_pei_docx_db(
                    id_aluno, pei_id_alvo, token=token_jwt
                )
            except Exception:
                docx_pei_bytes = None

        if not docx_pei_bytes:
            return ChatResponse(
                conversa_id=conversa_id,
                resposta="Não foi possível recuperar o PEI salvo. Confira o documento no painel do aluno antes de exportar.",
            )

        nome_seguro = "".join(c if c.isalnum() else "_" for c in nome_aluno_limpo).strip("_") or f"aluno_{id_aluno}"
        data_pei = str(peis_existentes[0].get("data") or "")
        sufixo = "_" + data_pei[:4] if data_pei[:4].isdigit() else ""
        arquivo_nome_gerado = f"PEI_{nome_seguro}{sufixo}.docx"
        docx_b64_gerado = base64.b64encode(docx_pei_bytes).decode("ascii")
        download_url_gerado = f"/alunos/{id_aluno}/pei/{pei_id_alvo}/docx"
        anexos_resposta.append(
            AnexoItem(
                name=arquivo_nome_gerado,
                type=DOCX_MEDIA_TYPE,
                size=len(docx_pei_bytes),
                dataUrl=para_data_url_docx(docx_pei_bytes),
            )
        )
        resposta_ia = (
            f"Aqui está o documento oficial do **PEI de {nome_aluno_limpo}** em formato `.docx` pronto para download.\n\n"
            f"Você pode clicar no arquivo anexado nesta mensagem para baixar e editar o que desejar."
        )
    else:
        # Um relato breve não identifica a tarefa nem permite atribuir o resultado a um apoio.
        relato = relato_curto_autonomia(msg_segura) and not anexos_recebidos and not template_escolhido
        if relato:
            prompt = msg_segura
            sistema_chat = (
                "Você conversa com um docente. Apenas acolha o relato em português brasileiro, com a "
                "proximidade tranquila de um colega em uma frase curta, sem linguagem de relatório. Reconheça a tentativa "
                "específica e preserve o grau de ajuda: com uma pista é diferente de sem ajuda. "
                "Evite superlativos, exclamações, elogios grandiosos e perguntas de rotina. "
                "Não infira causas, emoções, domínio da habilidade ou progresso permanente. "
                "Não invente detalhes da tarefa ou comparações com o passado. Use os pronomes do relato."
            )
        else:
            sistema_chat = PROMPT_SISTEMA_METAMORPHIA + _orientar_conversa(
                mensagem_base, eh_conversa_em_andamento, bool(fontes_docs)
            )
            sistema_chat += (
                "\nConsidere primeiro o relato atual do docente. A data do registro não prova quando "
                "ocorreu a observação. Em caso de divergência, distinga os contextos, não deduza "
                "regressão ou progresso. Uma meta do PEI não é uma habilidade observada. "
                "Não repita uma estratégia relatada como ineficaz. Explique o ajuste e o sinal "
                "que o docente pode observar. Respeite o tempo, a turma e os materiais disponíveis."
            )
        async def responder(instrucoes: str) -> str:
            return await gerar_resposta_async(
                system_prompt=instrucoes,
                prompt=prompt.replace(nome_aluno_limpo, "estudante") if nome_aluno_limpo else prompt,
                contexto_rag=None if relato else contexto_combinado,
                fontes_referencia=[] if relato else fontes_docs,
                formato_referencias="discreto",
            )

        resposta_ia = await responder(sistema_chat)
        if not relato:
            detalhado = re.search(r"\b(detalh\w*|aprofund\w*|passo a passo|completo|completa)\b", msg_segura, re.I)
            extensa = not detalhado and len(resposta_ia.split()) > 210
            fragil = _inferencia_fragil(resposta_ia)
            if extensa or fragil:
                try:
                    revisada = await responder(sistema_chat + (
                        "\nREVISÃO DE QUALIDADE: formule uma resposta nova em até 100 palavras. "
                        "Retire explicações especulativas. Não avalie pela expressão facial ou pelo olhar. "
                        "Mostre uma ação verificável da própria criança ligada ao objetivo e uma forma de variar a tentativa."
                    ))
                    if revisada.strip() and not _inferencia_fragil(revisada) and (fragil or len(revisada.split()) < len(resposta_ia.split())):
                        resposta_ia = revisada
                except Exception:
                    logging.getLogger(__name__).warning("Revisão da resposta indisponível.")
                if _inferencia_fragil(resposta_ia):
                    resposta_ia = (
                        "Uma reação isolada não permite concluir se a criança aprendeu. "
                        "Repita a tarefa em outro momento e observe o que ela faz com e sem apoio."
                    )
        if relato:
            resposta_ia = _moderar_relato(msg_segura, resposta_ia)
        resposta_ia = _formatar_resposta_chat(auditar_resposta_ia(resposta_ia))
        if not resposta_ia:
            resposta_ia = "Não consegui formular a orientação. Pode reformular a pergunta?"

    if deve_gerar_arquivo_atividade and not pediu_documento_pei:
        atividade_id_gerada = str(uuid.uuid4())
        if nomes_anexos:
            titulo_ativ = nomes_anexos[0].rsplit(".", 1)[0]
        elif tema_pendente:
            titulo_ativ = tema_pendente[:50]
        else:
            titulo_ativ = msg_segura[:50]

        docx_ativ_bytes = montar_docx_atividade_adaptada(
            titulo=titulo_ativ,
            nome_aluno=nome_aluno_limpo,
            neurodivergencia=aluno.neurodiv_aluno,
            conteudo_adaptado=resposta_ia,
        )
        pdf_ativ_bytes = montar_pdf_atividade_adaptada(
            titulo=titulo_ativ,
            nome_aluno=nome_aluno_limpo,
            neurodivergencia=aluno.neurodiv_aluno,
            conteudo_adaptado=resposta_ia,
        )
        nome_seguro = "".join(c if c.isalnum() else "_" for c in nome_aluno_limpo).strip("_") or f"aluno_{id_aluno}"
        nome_docx = f"Atividade_Adaptada_{nome_seguro}.docx"
        nome_pdf = f"Atividade_Adaptada_{nome_seguro}.pdf"
        _ATIVIDADES_DOCX_MEMORIA[atividade_id_gerada] = (id_prof_token, nome_docx, docx_ativ_bytes)
        _ATIVIDADES_PDF_MEMORIA[atividade_id_gerada] = (id_prof_token, nome_pdf, pdf_ativ_bytes)
        docx_b64_gerado = base64.b64encode(docx_ativ_bytes).decode("ascii")
        pdf_b64_gerado = base64.b64encode(pdf_ativ_bytes).decode("ascii")
        formato_arquivo_gerado = formato_escolhido

        if formato_escolhido == "pdf":
            arquivo_nome_gerado = nome_pdf
            download_url_gerado = f"/alunos/{id_aluno}/atividades/{atividade_id_gerada}/pdf"
            anexos_resposta.append(
                AnexoItem(
                    name=nome_pdf,
                    type=PDF_MEDIA_TYPE,
                    size=len(pdf_ativ_bytes),
                    dataUrl=para_data_url_pdf(pdf_ativ_bytes),
                )
            )
        else:
            arquivo_nome_gerado = nome_docx
            download_url_gerado = f"/alunos/{id_aluno}/atividades/{atividade_id_gerada}/docx"
            anexos_resposta.append(
                AnexoItem(
                    name=nome_docx,
                    type=DOCX_MEDIA_TYPE,
                    size=len(docx_ativ_bytes),
                    dataUrl=para_data_url_docx(docx_ativ_bytes),
                )
            )

    if mensagens_anteriores:
        primeira_msg_user = next((m for m in mensagens_anteriores if m.get("role") == "user"), None)
        titulo_bruto = primeira_msg_user.get("conteudo") if primeira_msg_user else msg_segura
    else:
        titulo_bruto = msg_segura
    titulo_resumo, _ = sanitizar_dados_sensiveis((titulo_bruto or "")[:40])

    from api.routes.dashboard_aluno import deve_atualizar_memoria_conversa

    deve_mem = not pediu_documento_pei and deve_atualizar_memoria_conversa(
        mensagem_usuario=msg_segura,
        resposta_ia=resposta_ia,
        gerou_atividade_adaptada=deve_gerar_arquivo_atividade,
    )
    background_tasks.add_task(
        _executar_pos_processamento_chat_bg,
        id_aluno=id_aluno,
        conversa_id=conversa_id,
        aluno=aluno,
        msg_segura=msg_segura,
        resposta_ia=resposta_ia,
        titulo_resumo=titulo_resumo,
        historico_conversa=historico_conversa,
        anexos_recebidos=anexos_recebidos,
        anexos_resposta=anexos_resposta,
        persistido_pelo_gateway=bool(payload.persistido_pelo_gateway),
        deve_atualizar_memoria=deve_mem,
        indexar_relato_vetor=not pediu_documento_pei,
        token_jwt=token_jwt,
    )

    return ChatResponse(
        resposta=resposta_ia,
        conversa_id=conversa_id,
        anexos=anexos_resposta or None,
        atividade_id=atividade_id_gerada,
        arquivo_nome=arquivo_nome_gerado,
        documento_docx_base64=docx_b64_gerado,
        documento_pdf_base64=pdf_b64_gerado,
        download_url=download_url_gerado,
        modo_adaptacao_usado=modo_adaptacao_usado,
        template_usado=template_usado_id,
        formato_arquivo=formato_arquivo_gerado,
        analise_entrada=analise_teste_resp,
    )


@router.post("/alunos/{id_aluno}/chat/testar-analisador", response_model=ChatResponse)
async def testar_analisador_chat(
    id_aluno: int,
    payload: ChatRequest,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> ChatResponse:
    """Modo Teste: executa a 1ª IA Analisadora contra o pgvector do aluno sem persistir mensagens."""
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        aluno = await obter_aluno(id_aluno, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado=f"Aluno {id_aluno} não encontrado na base de dados.")

    msg_limpa, _ = sanitizar_dados_sensiveis((payload.mensagem or "").strip())
    busca_vetorial = await buscar_contexto_vetorial_aluno(
        id_aluno=id_aluno, query=msg_limpa, top_k=6, token=token_jwt
    )
    trechos_vetoriais = list(busca_vetorial.get("trechos") or [])
    disciplinas_pei = list(busca_vetorial.get("disciplinas_pei") or [])
    melhor_sim = max((float(t.get("similaridade", 0.0)) for t in trechos_vetoriais), default=0.0)

    res = await analisar_entrada_com_ia(
        mensagem=msg_limpa,
        nome_aluno=aluno.nome_aluno,
        neurodivergencia=aluno.neurodiv_aluno,
        trechos_vetoriais=trechos_vetoriais,
        disciplinas_pei=disciplinas_pei or list(getattr(aluno, "disciplinas_concluidas", []) or []),
        limiar=payload.limiar_analisador,
    )
    analise = AnaliseEntradaTeste(
        porcentagem=res.porcentagem,
        limiar=res.limiar,
        aprovado=res.aprovado,
        motivo=res.motivo,
        relacionado_ao_aluno_ou_pei=res.relacionado_ao_aluno_ou_pei,
        pede_resposta_pronta_ou_codigo=res.pede_resposta_pronta_ou_codigo,
        disciplina_identificada=res.disciplina_identificada,
        similaridade_pgvector=round(melhor_sim, 4),
        chunks_utilizados=len(trechos_vetoriais),
        latencia_analisador_ms=res.latencia_ms,
    )
    return ChatResponse(
        resposta=(
            f"[MODO TESTE] Aprovado ({res.porcentagem:.0f}% >= {res.limiar:.0f}%): {res.motivo}"
            if res.aprovado
            else f"[MODO TESTE] Bloqueado ({res.porcentagem:.0f}% < {res.limiar:.0f}%): {res.motivo}"
        ),
        conversa_id=payload.conversa_id or str(uuid.uuid4()),
        analise_entrada=analise,
    )


@router.post("/alunos/{id_aluno}/adaptar-atividade", response_model=ChatResponse)
async def adaptar_atividade_aluno_endpoint(
    id_aluno: int,
    background_tasks: BackgroundTasks,
    payload: ChatRequest,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> ChatResponse:
    """Rota dedicada para criação de atividade adaptada de um aluno com envio e retorno de arquivo."""
    payload.gerar_arquivo_atividade = True
    return await post_chat(
        background_tasks=background_tasks,
        id_aluno=id_aluno,
        payload=payload,
        usuario_autenticado=usuario_autenticado,
    )


@router.get("/alunos/{id_aluno}/atividades/{atividade_id}/docx")
async def baixar_atividade_adaptada_docx(
    id_aluno: int,
    atividade_id: str,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> Response:
    """Baixa o arquivo .docx de uma atividade adaptada gerada pela IA."""
    validar_permissao_chat_usuario(usuario_autenticado)
    item = _ATIVIDADES_DOCX_MEMORIA.get(atividade_id)
    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arquivo de atividade adaptada não encontrado.",
        )
    dono_id, nome_arq, docx_bytes = item
    id_prof_token = int(usuario_autenticado.get("id_prof") or usuario_autenticado.get("sub") or 1)
    if dono_id != id_prof_token and usuario_autenticado.get("tipo_usuario") != "adm_sistema":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Você não tem permissão para baixar esta atividade.",
        )
    return Response(
        content=docx_bytes,
        media_type=DOCX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{nome_arq}"',
            "X-Atividade-Id": atividade_id,
        },
    )


@router.get("/alunos/{id_aluno}/atividades/{atividade_id}/pdf")
async def baixar_atividade_adaptada_pdf(
    id_aluno: int,
    atividade_id: str,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> Response:
    """Baixa o arquivo .pdf de uma atividade adaptada gerada pela IA."""
    validar_permissao_chat_usuario(usuario_autenticado)
    item = _ATIVIDADES_PDF_MEMORIA.get(atividade_id)
    if not item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arquivo PDF de atividade adaptada não encontrado.",
        )
    dono_id, nome_arq, pdf_bytes = item
    id_prof_token = int(usuario_autenticado.get("id_prof") or usuario_autenticado.get("sub") or 1)
    if dono_id != id_prof_token and usuario_autenticado.get("tipo_usuario") != "adm_sistema":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Você não tem permissão para baixar esta atividade.",
        )
    return Response(
        content=pdf_bytes,
        media_type=PDF_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{nome_arq}"',
            "X-Atividade-Id": atividade_id,
        },
    )


@router.get("/conversas", response_model=dict[str, list[ConversaResumo]])
async def get_conversas_lote(
    aluno_ids: Optional[str] = None,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> dict[str, list[ConversaResumo]]:
    """Retorna conversas agrupadas por id_aluno em uma única requisição."""
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        agrupado = await listar_conversas_lote_db(aluno_ids=aluno_ids, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Alunos não encontrados.")
    return {
        str(k): [ConversaResumo(**c) for c in (v or [])]
        for k, v in (agrupado or {}).items()
    }


@router.get("/conversas/recentes", response_model=list[ConversaRecenteItem])
async def get_conversas_recentes(
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    busca: Optional[str] = Query(default=None, max_length=120),
    ordenar_por: Literal["data", "aluno", "titulo"] = "data",
    ordem: Literal["desc", "asc"] = "desc",
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> list[ConversaRecenteItem]:
    """Retorna conversas recentes do professor em lista única ordenada, com dados do aluno e turma."""
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        lista = await listar_conversas_recentes_db(
            limit=limit,
            offset=offset,
            busca=busca,
            ordenar_por=ordenar_por,
            ordem=ordem,
            token=token_jwt,
        )
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversas não encontradas.")
    return [ConversaRecenteItem(**c) for c in (lista or [])]


@router.get("/conversas/{conversa_id}", response_model=ConversaCompleta)
async def get_conversa_por_id(
    conversa_id: str,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> ConversaCompleta:
    """Retorna os metadados da conversa e suas mensagens diretamente pelo conversa_id."""
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        dados = await obter_conversa_por_id_db(conversa_id, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversa não encontrada.")
    return ConversaCompleta(
        conversa_id=str(dados.get("conversa_id") or conversa_id),
        titulo=str(dados.get("titulo") or ""),
        data=str(dados.get("data") or ""),
        id_aluno=int(dados["id_aluno"]),
        nome_aluno=str(dados.get("nome_aluno") or ""),
        neuro_aluno=str(dados.get("neuro_aluno") or ""),
        id_turma=dados.get("id_turma"),
        nome_turma=dados.get("nome_turma"),
        pei_ativo=bool(dados.get("pei_ativo", False)),
        mensagens=[MensagemItem(**m) for m in (dados.get("mensagens") or [])],
    )


@router.get("/alunos/{id_aluno}/conversas", response_model=list[ConversaResumo])
async def get_conversas(
    id_aluno: int,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> list[ConversaResumo]:
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        lista = await listar_conversas_aluno_db(
            id_aluno, incluir_metricas=False, token=token_jwt
        )
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado=f"Aluno {id_aluno} não encontrado.")
    return [ConversaResumo(**c) for c in (lista or [])]


@router.get("/alunos/{id_aluno}/conversas/{conversa_id}", response_model=ConversaDetalhe)
async def get_mensagens_conversa_endpoint(
    id_aluno: int,
    conversa_id: str,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> ConversaDetalhe:
    validar_permissao_chat_usuario(usuario_autenticado)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        msgs = await obter_mensagens_conversa_db(id_aluno, conversa_id, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversa não encontrada.")
    return ConversaDetalhe(
        conversa_id=conversa_id,
        mensagens=[MensagemItem(**m) for m in msgs],
    )


@router.delete("/alunos/{id_aluno}/conversas/{conversa_id}")
async def delete_conversa_endpoint(
    id_aluno: int,
    conversa_id: str,
    usuario_autenticado: dict[str, Any] = Depends(verificar_token_jwt),
) -> dict[str, Any]:
    """Remove uma conversa do professor no PostgreSQL via API-DB."""
    validar_permissao_chat_usuario(usuario_autenticado)
    id_prof_token = int(usuario_autenticado.get("id_prof") or usuario_autenticado.get("sub") or 1)
    _PEDIDOS_ATIVIDADE_PENDENTES.pop((id_prof_token, id_aluno, conversa_id), None)
    token_jwt = usuario_autenticado.get("_raw_token")
    try:
        return await excluir_conversa_aluno_db(id_aluno, conversa_id, token=token_jwt)
    except Exception as exc:
        levantar_http_de_erro_db(exc, msg_nao_encontrado="Conversa não encontrada.")
