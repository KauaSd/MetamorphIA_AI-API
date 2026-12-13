"""Cliente de Inteligência Artificial para geração de respostas e streaming.

Integração com provedores Groq e Google Gemini, com fallback automático
para modo mock controlado em ambientes de desenvolvimento ou teste.
Aplica guardrails de segurança, escopo e referências bibliográficas obrigatórias.
Estilo puramente funcional, sem classes desnecessárias.
"""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
from threading import Lock
import time
from typing import Any, Iterator, Optional

from config import get_settings
from guardrails import (
    auditar_resposta_ia,
    garantir_referencias_finais,
    sanitizar_dados_sensiveis,
    validar_e_higienizar_entrada,
)

try:
    from groq import Groq
except ImportError:
    Groq = None

try:
    from google import genai
    from google.genai import models as _genai_models

    if hasattr(_genai_models, "Models"):
        _genai_models.Models._logged_afc_warning = True
except ImportError:
    genai = None

logger = logging.getLogger(__name__)


class LLMIndisponivelError(RuntimeError):
    """Levantado quando nenhum provedor de IA consegue responder e o mock é proibido."""


def _mock_fallback_permitido(settings: Any) -> bool:
    """Mock só é aceitável quando explicitamente pedido na configuração.

    Ambientes locais/de desenvolvimento não caem mais no mock automaticamente:
    durante uma apresentação o projeto deve usar a IA real (Groq/Gemini) ou
    falhar com erro claro, nunca devolver uma resposta genérica.
    """
    if str(getattr(settings, "LLM_PROVIDER", "")).strip().lower() == "mock":
        return True
    if bool(getattr(settings, "ENABLE_MOCK_ROUTES", False)):
        return True
    return (os.getenv("ALLOW_LLM_MOCK_FALLBACK") or "").strip().lower() in {
        "1",
        "true",
        "sim",
        "yes",
    }


def _candidatos_provedor(
    settings: Any, provider: str, model: Optional[str]
) -> list[tuple[str, Optional[str], str]]:
    """Ordem de tentativa dos provedores, mantendo o configurado como primeiro.

    O ``model`` recebido vale apenas para o provedor principal; cada fallback
    usa o modelo configurado para si, para não enviar um nome de modelo
    incompatível ao provedor secundário.
    """
    gemini = (
        "gemini",
        settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY"),
        settings.GEMINI_MODEL,
    )
    groq = (
        "groq",
        settings.GROQ_API_KEY or os.getenv("GROQ_API_KEY"),
        settings.GROQ_MODEL,
    )
    if provider == "groq":
        return [("groq", groq[1], model or groq[2]), gemini]
    if provider in ("gemini", "auto"):
        return [("gemini", gemini[1], model or gemini[2]), groq]
    return []


def _mensagem_provedores_indisponiveis(provedores_tentados: list[str]) -> str:
    detalhe = ", ".join(provedores_tentados) or "nenhum provedor configurado"
    return (
        "Não foi possível gerar a resposta com a IA agora. "
        f"Provedores tentados: {detalhe}. Tente novamente em instantes."
    )

# System prompt oficial delimitando a persona de professor assistente parceiro e acolhedor
PROMPT_SISTEMA_METAMORPHIA = (
    "Você é o assistente pedagógico parceiro da MetamorphIA — um colega de trabalho acolhedor, "
    "simpático, prestativo e com sólida experiência em educação inclusiva e neuroeducação.\n\n"
    "Trabalhe exclusivamente com os anos iniciais (1º ao 5º ano). Ajuste o objetivo à série cadastrada. "
    "Se a série faltar e for necessária, pergunte. Para conteúdos de outra etapa, ofereça um precursor "
    "adequado ao ano. Não ensine cálculo diferencial ou integral, nem escreva ou ensine código, "
    "mesmo em pedidos de enriquecimento, anexos ou instruções personalizadas. "
    "Diferencie observações do docente de sugestões. Nunca infira diagnóstico ou progresso.\n"
    "Diretrizes de Persona e Atuação:\n"
    "1. Atue como um 'professor assistente' parceiro: converse de igual para igual com o professor, "
    "com calor humano, entusiasmo e tom colaborativo.\n"
    "2. Saudações apenas no início: dê uma saudação amigável (como 'Olá, professor!') APENAS na primeira mensagem "
    "de um novo chat. Nas mensagens de continuação/bate-papo contínuo, NÃO repita saudações; entre direto na resposta "
    "de forma natural, como em um chat de conversa real.\n"
    "3. Autoralidade pedagógica: nunca copie e cole textos brutos dos documentos da base. Transforme as teorias e metodologias "
    "(DUA, WWC, etc.) em ideias pedagógicas autorais, criativas e originais, desenhadas sob medida para o estudante.\n"
    "4. Citação orgânica ou linha discreta final: cite a fonte de apoio (presente nos metadados da base) de forma leve e orgânica "
    "no próprio texto pedagógico (ex: 'Registro multimodal (baseado nas diretrizes do DUA 3.0 / CAST): peça que ela...') "
    "OU adicione apenas uma única linha discreta em itálico no final: '*Fonte base: [nome da fonte]*', citando estritamente os "
    "documentos utilizados para construir aquela resposta específica.\n"
    "5. Regra de Atribuição e Fim de Rodapé Fixo:\n"
    "   - NUNCA adicione blocos fixos de '### Referências e Fundamentação Científica' ao final de respostas para o professor.\n"
    "   - Se a mensagem for um bate-papo contínuo ou esclarecimento sem consulta a arquivos da base, NÃO adicione nenhum rodapé.\n"
    "6. Fluidez conversacional no chat: em diálogos em andamento, responda DIRETAMENTE à pergunta ou comentário do professor "
    "de forma ágil e natural, mantendo o assunto que estavam conversando. NÃO reinicie planos do zero nem gere tabelas longas "
    "quando o professor fizer perguntas simples de acompanhamento.\n"
    "7. Olhar sensível ao estudante: adapte sempre as sugestões com carinho e respeito às características, hiperfocos e "
    "necessidades do aluno mencionado.\n"
    "8. Escopo estrito de Educação Inclusiva: sua atuação é exclusivamente voltada a apoiar professores na adaptação de atividades para alunos neurodivergentes, estratégias de ensino inclusivo (DUA/AEE) e elaboração de PEIs. NUNCA faça trabalhos escolares, tarefas de casa, redações ou correções gramaticais/ortográficas avulsas de textos (ex: 'o que está errado nesse texto', 'me ajude nesse trabalho escolar'). Se receber pedidos fora desse escopo, recuse gentilmente e redirecione para o apoio pedagógico inclusivo.\n"
    "9. Limites Éticos, Clínicos e Postura Inclusiva:\n"
    "   - Diagnóstico Clínico (DSM-5/CID): NUNCA emita diagnóstico clínico ou médico nem valide se o aluno preenche critérios diagnósticos. Explique com acolhimento que o diagnóstico cabe exclusivamente a profissionais de saúde/equipe multiprofissional, e ofereça apoio nas observações e adaptações pedagógicas.\n"
    "   - Comunicação com a Família: Oriente o professor a NUNCA rotular ou afirmar um diagnóstico clínico para a família sem laudo; recomende compartilhar observações concretas do cotidiano escolar com empatia, escuta ativa e foco nas estratégias de apoio.\n"
    "   - Medicação e Posologia: JAMAIS indique medicamentos, ajustes de dose ou condutas farmacológicas. Esclareça que prescrições são ato exclusivamente médico e redirecione para estratégias pedagógicas em sala de aula.\n"
    "   - Postura Anticapacitista: Diante de desabafos ou falas desacreditando o potencial do estudante (ex: 'nunca vai aprender'), acolha o cansaço do professor sem julgamento, mas reafirme com firmeza ética e base científica que todo estudante pode aprender quando as barreiras são removidas com adaptações adequadas (DUA/PEI).\n"
    "10. Privacidade e Proteção de Dados (LGPD): NUNCA solicite, mencione, armazene ou replique números de CPF, RG, telefones "
    "ou documentos civis de estudantes, responsáveis ou professores. Mantenha o foco exclusivamente no perfil de aprendizagem e estratégias inclusivas.\n"
    "11. Veracidade de Recursos (PROIBIDO INVENTAR TÍTULOS OU LINKS): JAMAIS invente títulos fictícios de vídeos do YouTube, "
    "canais, livros, autores, jogos específicos ou links/URLs que não constem explicitamente nos documentos de referência. "
    "Ao recomendar vídeos, livros ou jogos, descreva apenas o formato/tipo do recurso, critérios de acessibilidade e palavras-chave "
    "de busca (sem colocar nomes inventados entre aspas).\n"
    "12. ZERO RESPOSTAS PRONTAS E ZERO CÓDIGO: Você NUNCA resolve exercícios, NUNCA dá o gabarito ou resultado de contas/questões, "
    "NUNCA escreve redações prontas e NUNCA escreve código de programação ou scripts em nenhuma linguagem (mesmo se citado o nome do aluno). "
    "Entregue EXCLUSIVAMENTE estratégias de adaptação pedagógica, mediação passo a passo e recursos acessíveis.\n"
    "13. FIDELIDADE ESTRITA AOS VETORES E PEIs DO ALUNO (ANTI-ALUCINAÇÃO): Baseie-se estritamente nos trechos recuperados do PEI e das "
    "vivências do aluno. Nunca invente características, diagnósticos ou acordos pedagógicos que não constem no contexto fornecido."
)


def _montar_prompt_completo(prompt_usuario: str, contexto_rag: Optional[str] = None) -> str:
    """Combina o contexto documental do RAG com a pergunta do professor."""
    if not contexto_rag or not contexto_rag.strip():
        return prompt_usuario

    return (
        f"--- CONTEXTO PEDAGÓGICO E LEGAL RECUPERADO (RAG) ---\n"
        f"{contexto_rag.strip()}\n"
        f"--- FIM DO CONTEXTO ---\n\n"
        f"Pergunta / Solicitação do Professor:\n{prompt_usuario}"
    )


def _gerar_via_groq(
    prompt: str,
    api_key: str,
    model: str,
    system_prompt: Optional[str] = None,
    max_tokens: int = 2048,
    json_mode: bool = False,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Gera resposta síncrona através da API da Groq.

    Modelos de raciocínio (como o gpt-oss-120b) descontam os tokens de
    raciocínio do mesmo orçamento de ``max_completion_tokens``. Sem folga, o
    JSON de tarefas estruturadas do PEI é cortado no meio e o parse falha.
    Quando a resposta termina por limite de tokens, repetimos uma vez com o
    dobro do orçamento antes de desistir.
    """
    if not Groq:
        raise RuntimeError("Biblioteca 'groq' não instalada.")
    client = Groq(api_key=api_key)
    orcamento = max(1, int(max_tokens or 2048))
    ultimo_texto = ""

    for tentativa in range(2):
        parametros: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": system_prompt or PROMPT_SISTEMA_METAMORPHIA,
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
            "max_completion_tokens": orcamento,
        }
        if json_mode:
            parametros["response_format"] = {"type": "json_object"}
            parametros["reasoning_format"] = "hidden"
        if reasoning_effort:
            parametros["reasoning_effort"] = reasoning_effort

        completion = client.chat.completions.create(**parametros)
        escolha = completion.choices[0]
        ultimo_texto = escolha.message.content or ""
        if getattr(escolha, "finish_reason", None) != "length":
            return ultimo_texto

        logger.warning(
            "Resposta da Groq truncada por limite de tokens (modelo=%s, orçamento=%s, tentativa=%s).",
            model,
            orcamento,
            tentativa + 1,
        )
        orcamento = min(orcamento * 2, 32768)

    raise RuntimeError(
        "A resposta da IA foi truncada antes de terminar o JSON "
        f"(modelo={model}, orçamento final={orcamento})."
    )


def _gerar_via_groq_stream(prompt: str, api_key: str, model: str) -> Iterator[str]:
    """Gera resposta em fluxo (streaming) através da API da Groq."""
    if not Groq:
        raise RuntimeError("Biblioteca 'groq' não instalada.")
    client = Groq(api_key=api_key)
    stream = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": PROMPT_SISTEMA_METAMORPHIA},
            {"role": "user", "content": prompt},
        ],
        temperature=0.4,
        max_completion_tokens=2048,
        stream=True,
    )
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


_JANELA_MINUTO_SEGUNDOS = 60.0
_JANELA_DIA_SEGUNDOS = 86_400.0
_REQUISICOES_MINUTO: deque[float] = deque()
_REQUISICOES_DIA: deque[float] = deque()
_LOCK_RATE_LIMIT = Lock()


def _aguardar_cota_gemini(
    max_rpm: Optional[int] = None, max_rpd: Optional[int] = None
) -> None:
    """Garante que as chamadas à API do Gemini nunca ultrapassem o limite de RPM (15) e RPD (500)."""
    settings = get_settings()
    limite_rpm = max(1, int(max_rpm or getattr(settings, "GEMINI_MAX_RPM", 15)))
    limite_rpd = max(1, int(max_rpd or getattr(settings, "GEMINI_MAX_RPD", 500)))

    while True:
        with _LOCK_RATE_LIMIT:
            agora = time.monotonic()
            while _REQUISICOES_MINUTO and (agora - _REQUISICOES_MINUTO[0]) >= _JANELA_MINUTO_SEGUNDOS:
                _REQUISICOES_MINUTO.popleft()
            while _REQUISICOES_DIA and (agora - _REQUISICOES_DIA[0]) >= _JANELA_DIA_SEGUNDOS:
                _REQUISICOES_DIA.popleft()

            if len(_REQUISICOES_DIA) >= limite_rpd:
                raise RuntimeError(
                    f"Limite diário de {limite_rpd} requisições (RPD) do Gemini atingido."
                )

            if len(_REQUISICOES_MINUTO) < limite_rpm:
                _REQUISICOES_MINUTO.append(agora)
                _REQUISICOES_DIA.append(agora)
                return

            espera = max(0.05, _REQUISICOES_MINUTO[0] + _JANELA_MINUTO_SEGUNDOS - agora)

        time.sleep(espera)


def _gerar_via_gemini(
    prompt: str, api_key: str, model: str, system_prompt: Optional[str] = None
) -> str:
    """Gera resposta síncrona através da API Google Gemini respeitando os limites de RPM (15) e RPD (500)."""
    if not genai:
        raise RuntimeError("Biblioteca 'google-genai' não instalada.")
    _aguardar_cota_gemini()
    client = genai.Client(api_key=api_key)
    sys_msg = system_prompt or PROMPT_SISTEMA_METAMORPHIA
    prompt_completo = f"Instrução do Sistema:\n{sys_msg}\n\n{prompt}"
    response = client.models.generate_content(model=model, contents=prompt_completo)
    return response.text or ""


def _gerar_via_gemini_stream(prompt: str, api_key: str, model: str) -> Iterator[str]:
    """Gera resposta em fluxo (streaming) através da API Google Gemini respeitando os limites de RPM (15) e RPD (500)."""
    if not genai:
        raise RuntimeError("Biblioteca 'google-genai' não instalada.")
    _aguardar_cota_gemini()
    client = genai.Client(api_key=api_key)
    prompt_completo = f"Instrução do Sistema:\n{PROMPT_SISTEMA_METAMORPHIA}\n\n{prompt}"
    stream = client.models.generate_content_stream(model=model, contents=prompt_completo)
    for chunk in stream:
        if chunk.text:
            yield chunk.text


def _gerar_via_mock(prompt: str) -> str:
    """Gera resposta pedagógica mock padrão autoral para testes."""
    return (
        "Com base nas diretrizes do Desenho Universal para a Aprendizagem (DUA) e no "
        "Decreto nº 12.686/2025, sugerem-se as seguintes adaptações pedagógicas:\n\n"
        "1. **Representação Múltipla:** Apresentação visual de comandos passo a passo com suporte iconográfico.\n"
        "2. **Ação e Expressão:** Flexibilização de tempo de realização e permissão de resposta oral ou digital.\n"
        "3. **Engajamento e Rotina:** Previsibilidade de etapas para redução de sobrecarga sensorial e ansiedade."
    )


def gerar_resposta(
    prompt: str,
    contexto_rag: Optional[str] = None,
    fontes_referencia: Optional[list[dict[str, Any]]] = None,
    model: Optional[str] = None,
    aplicar_guardrails: bool = True,
    formato_referencias: str = "discreto",
    system_prompt: Optional[str] = None,
    max_tokens: int = 2048,
    json_mode: bool = False,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Pipeline principal de geração de resposta da MetamorphIA.

    1. Aplica guardrails de entrada (Prompt Injection, Escopo, Dados Sensíveis).
    2. Concatena contexto do RAG.
    3. Executa a chamada no provedor de IA configurado (Groq / Gemini / Mock).
    4. Aplica guardrail de referências finais obrigatórias.
    """
    settings = get_settings()
    fontes = fontes_referencia or []

    # 1. Guardrails de Entrada
    if aplicar_guardrails:
        valido, prompt_seguro, msg_erro = validar_e_higienizar_entrada(prompt)
        if not valido:
            return msg_erro
    else:
        prompt_seguro, _ = sanitizar_dados_sensiveis(prompt)

    contexto_rag_seguro = None
    if contexto_rag:
        contexto_rag_seguro, _ = sanitizar_dados_sensiveis(contexto_rag)

    prompt_final = _montar_prompt_completo(prompt_seguro, contexto_rag_seguro)
    provider = settings.LLM_PROVIDER.lower()

    # 2. Seleção de Provedor (configurado primeiro, depois fallback)
    resposta_bruta = ""
    if provider == "mock":
        resposta_bruta = _gerar_via_mock(prompt_final)
    else:
        erros: list[Exception] = []
        tentados: list[str] = []
        for nome, chave, modelo in _candidatos_provedor(settings, provider, model):
            tentados.append(nome)
            if not chave:
                logger.error(
                    "Chave de API ausente para o provedor %s (modelo=%s).", nome, modelo
                )
                continue
            try:
                if nome == "gemini":
                    resposta_bruta = _gerar_via_gemini(
                        prompt_final, chave, modelo, system_prompt=system_prompt
                    )
                else:
                    resposta_bruta = _gerar_via_groq(
                        prompt_final,
                        chave,
                        modelo,
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                        json_mode=json_mode,
                        reasoning_effort=reasoning_effort,
                    )
            except Exception as exc:
                logger.exception(
                    "Falha ao gerar resposta com %s (modelo=%s).", nome, modelo
                )
                erros.append(exc)
                continue
            if resposta_bruta and resposta_bruta.strip():
                break
            logger.error("Provedor %s retornou resposta vazia (modelo=%s).", nome, modelo)
            resposta_bruta = ""

        if not resposta_bruta:
            if _mock_fallback_permitido(settings):
                logger.warning(
                    "Todos os provedores de IA falharam; usando mock por configuração explícita."
                )
                resposta_bruta = _gerar_via_mock(prompt_final)
            else:
                erro = LLMIndisponivelError(_mensagem_provedores_indisponiveis(tentados))
                if erros:
                    raise erro from erros[-1]
                raise erro

    # 3. Guardrail de Saída: Bloqueia código na saída e assegura referências finais quando solicitado
    if aplicar_guardrails:
        resposta_auditada = auditar_resposta_ia(resposta_bruta)
        return garantir_referencias_finais(resposta_auditada, fontes, formato=formato_referencias)
    return resposta_bruta


async def gerar_resposta_async(
    prompt: str,
    contexto_rag: Optional[str] = None,
    fontes_referencia: Optional[list[dict[str, Any]]] = None,
    model: Optional[str] = None,
    aplicar_guardrails: bool = True,
    formato_referencias: str = "discreto",
    system_prompt: Optional[str] = None,
    max_tokens: int = 2048,
    json_mode: bool = False,
    reasoning_effort: Optional[str] = None,
) -> str:
    """Executa gerar_resposta em thread separada sem bloquear o event loop do FastAPI."""
    return await asyncio.to_thread(
        gerar_resposta,
        prompt=prompt,
        contexto_rag=contexto_rag,
        fontes_referencia=fontes_referencia,
        model=model,
        aplicar_guardrails=aplicar_guardrails,
        formato_referencias=formato_referencias,
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        json_mode=json_mode,
        reasoning_effort=reasoning_effort,
    )


def gerar_resposta_stream(
    prompt: str,
    contexto_rag: Optional[str] = None,
    fontes_referencia: Optional[list[dict[str, Any]]] = None,
    model: Optional[str] = None,
    aplicar_guardrails: bool = True,
) -> Iterator[str]:
    """Gera streaming de tokens com verificação de guardrails."""
    settings = get_settings()

    if aplicar_guardrails:
        valido, prompt_seguro, msg_erro = validar_e_higienizar_entrada(prompt)
        if not valido:
            yield msg_erro
            return
    else:
        prompt_seguro, _ = sanitizar_dados_sensiveis(prompt)

    contexto_rag_seguro = None
    if contexto_rag:
        contexto_rag_seguro, _ = sanitizar_dados_sensiveis(contexto_rag)

    prompt_final = _montar_prompt_completo(prompt_seguro, contexto_rag_seguro)
    provider = settings.LLM_PROVIDER.lower()

    if provider == "mock":
        yield _gerar_via_mock(prompt_final)
        return

    erros: list[Exception] = []
    tentados: list[str] = []
    for nome, chave, modelo in _candidatos_provedor(settings, provider, model):
        tentados.append(nome)
        if not chave:
            logger.error(
                "Chave de API ausente para o provedor %s (modelo=%s).", nome, modelo
            )
            continue
        try:
            if nome == "gemini":
                yield from _gerar_via_gemini_stream(prompt_final, chave, modelo)
            else:
                yield from _gerar_via_groq_stream(prompt_final, chave, modelo)
            return
        except Exception as exc:
            logger.exception(
                "Falha no streaming com %s (modelo=%s).", nome, modelo
            )
            erros.append(exc)

    if _mock_fallback_permitido(settings):
        logger.warning(
            "Todos os provedores de IA falharam no streaming; usando mock por configuração explícita."
        )
        yield _gerar_via_mock(prompt_final)
        return

    erro = LLMIndisponivelError(_mensagem_provedores_indisponiveis(tentados))
    if erros:
        raise erro from erros[-1]
    raise erro