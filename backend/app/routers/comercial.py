"""Menu Comercial: oportunidades de negócio detectadas pela IA nas conversas."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..core.security import require_api_key
from ..core.utils import run_in_thread
from ..repositories import oportunidades as repo
from ..services.oportunidades import analisar_conversa, carregar_catalogo, serializar
from ..services.realtime import broadcast_admin_event

router = APIRouter(tags=["comercial"])


class OportunidadeStatusRequest(BaseModel):
    status: str
    auditor_id: Optional[int] = None


class OportunidadeNotasRequest(BaseModel):
    notas: str = Field(default="", max_length=50_000)
    auditor_id: Optional[int] = None


@router.get("/comercial/oportunidades", dependencies=[require_api_key])
async def listar_oportunidades(status: str = "", search: str = "", page: int = 1, limit: int = 20):
    """Lista paginada (mais recentes primeiro) com contagem por status."""
    if status and status not in repo.STATUS_VALIDOS:
        raise HTTPException(status_code=400, detail=f"status inválido: {status}")
    page, limit = max(1, page), max(1, min(limit, 100))
    rows, total = await run_in_thread(repo.listar, status or None, search, limit, (page - 1) * limit)
    contagem = await run_in_thread(repo.contagem_por_status)
    return {
        "oportunidades": [serializar(r) for r in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "pages": (total + limit - 1) // limit if total else 1,
        "contagem": contagem,
    }


@router.patch("/comercial/oportunidades/{oportunidade_id}", dependencies=[require_api_key])
async def atualizar_oportunidade(oportunidade_id: int, body: OportunidadeStatusRequest):
    """Muda o status (nova → em_atendimento → convertida/descartada) e avisa os outros dashboards."""
    if body.status not in repo.STATUS_VALIDOS:
        raise HTTPException(status_code=400, detail=f"status inválido: {body.status}")
    row = await run_in_thread(repo.atualizar_status, oportunidade_id, body.status, body.auditor_id)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidade não encontrada.")
    op = serializar(row)
    broadcast_admin_event({"type": "opportunity_updated", "oportunidade": op})
    return {"status": "ok", "oportunidade": op}


@router.put("/comercial/oportunidades/{oportunidade_id}/notas", dependencies=[require_api_key])
async def salvar_notas(oportunidade_id: int, body: OportunidadeNotasRequest):
    """Salva as notas (Markdown) do vendedor e avisa os outros dashboards."""
    row = await run_in_thread(repo.atualizar_notas, oportunidade_id, body.notas.strip(), body.auditor_id)
    if not row:
        raise HTTPException(status_code=404, detail="Oportunidade não encontrada.")
    op = serializar(row)
    broadcast_admin_event({"type": "opportunity_updated", "oportunidade": op})
    return {"status": "ok", "oportunidade": op}


@router.post("/comercial/analisar/{thread_id}", dependencies=[require_api_key])
async def analisar_agora(thread_id: str):
    """Força a análise comercial de uma conversa (ignora o intervalo mínimo). Útil para testes."""
    try:
        gravadas = await analisar_conversa(thread_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Falha na análise: {e}")
    return {"thread_id": thread_id, "novas": gravadas}


@router.get("/comercial/portfolio", dependencies=[require_api_key])
async def portfolio():
    """Produtos do portfólio usados pela análise (tabela portfolio_produto; fallback no Markdown)."""
    produtos, _ = await run_in_thread(carregar_catalogo)
    return {"produtos": [{"id": p["id"], "nome": p["nome"], "url": p["url"]} for p in produtos]}
