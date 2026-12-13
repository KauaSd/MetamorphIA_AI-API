import re
from enum import Enum
from typing import Tuple

class StatusDiagnostico(str, Enum):
    NAO_INFORMADO = "nao_informado"
    INFORMADO = "informado"
    CONFIRMADO = "confirmado"
    SUSPEITA = "suspeita"

def classificar_diagnostico(texto: str) -> Tuple[str, StatusDiagnostico]:
    texto_limpo = (texto or "").strip()
    if texto_limpo.casefold() in {"", "não informado", "não informada", "nao informado", "nao informada"}:
        return ("Não informado", StatusDiagnostico.NAO_INFORMADO)
    if re.search(r"\b(suspeita|investigação|investigacao|avaliação|avaliacao|hipótese|hipotese)\b", texto_limpo, re.IGNORECASE):
        nome = re.sub(r"(?i)\bsuspeita\s*(de|para|:)?", "", texto_limpo)
        nome = re.sub(r"[()]", "", nome).strip()
        if not nome:
            nome = "Em investigação"
        return (nome, StatusDiagnostico.SUSPEITA)

    return (texto_limpo, StatusDiagnostico.INFORMADO)
