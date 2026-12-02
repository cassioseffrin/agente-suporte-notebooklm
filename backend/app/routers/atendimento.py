"""
Atendimento humano: dados para abrir o Canal Aberto do Bitrix24 identificado.

Quando o usuário responde "Não" ao "Resolveu sua dúvida?", o widget pede aqui o hash
(identidade da conversa no Bitrix) e a assinatura (lida pelo assistente do Bitrix).
Contrato e fórmulas em manuais/guia-widget-arpa.md:

    base       = cnpj | usuario | sistema
    hash       = md5(base | SEGREDO_HASH_<sistema>)
    assinatura = hmac_sha256(CHAVE_ASSINATURA, base)

O usuário do contrato é o e-mail (o widget não recebe o ID interno do sistema).
"""

import hashlib
import hmac
import re

from fastapi import APIRouter, HTTPException

from ..core.config import BITRIX_LOADER_URL, CHAVE_ASSINATURA, SEGREDO_HASH_POR_SISTEMA
from ..core.security import require_api_key
from ..schemas import AtendimentoHumanoRequest

router = APIRouter()

# agentName do widget → valor exato de "sistema" no contrato (case-sensitive)
SISTEMA_POR_AGENTE = {
    "VIMBO": "Vimbo",
    "CONTROL": "Control",
}


def calcular_identidade(cnpj: str, usuario: str, sistema: str, segredo_hash: str, chave: str) -> tuple[str, str]:
    base = f"{cnpj}|{usuario}|{sistema}"
    hash_ = hashlib.md5(f"{base}|{segredo_hash}".encode("utf-8")).hexdigest()
    assinatura = hmac.new(chave.encode("utf-8"), base.encode("utf-8"), hashlib.sha256).hexdigest()
    return hash_, assinatura


@router.post("/atendimento-humano", dependencies=[require_api_key])
async def atendimento_humano(req: AtendimentoHumanoRequest):
    sistema = SISTEMA_POR_AGENTE.get((req.agentName or "").strip().upper())
    if not sistema:
        raise HTTPException(status_code=400, detail="Sistema não suportado para atendimento humano")

    cnpj = re.sub(r"\D", "", req.cnpj or "")
    if len(cnpj) != 14:
        raise HTTPException(status_code=400, detail="CNPJ inválido")

    usuario = (req.email or "").strip().lower()
    if not usuario:
        raise HTTPException(status_code=400, detail="Usuário não identificado")

    segredo_hash = SEGREDO_HASH_POR_SISTEMA.get(sistema, "")
    if not segredo_hash or not CHAVE_ASSINATURA:
        raise HTTPException(status_code=503, detail="Atendimento humano não configurado")

    hash_, assinatura = calcular_identidade(cnpj, usuario, sistema, segredo_hash, CHAVE_ASSINATURA)
    nome = (req.nome or "").strip() or usuario

    return {
        "sistema": sistema,
        "cnpj": cnpj,
        "usuario": usuario,
        "nome": nome,
        "email": usuario,
        "hash": hash_,
        "assinatura": assinatura,
        "loaderUrl": BITRIX_LOADER_URL,
    }
