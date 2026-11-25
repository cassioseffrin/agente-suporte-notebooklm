"""Métricas do dashboard e listagem de feedbacks."""

from collections import defaultdict
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from ..core.security import require_api_key
from ..repositories import reports as reports_repo

router = APIRouter()


def _day_str(day) -> str:
    return day.isoformat() if hasattr(day, "isoformat") else str(day)


def _thumb_percent(up: int, down: int):
    total = up + down
    return round((up / total) * 100) if total > 0 else None


@router.get("/feedbacks", dependencies=[require_api_key])
async def list_feedbacks(
    page: int = 1,
    limit: int = 30,
    search: str = "",
    thumb: Optional[int] = Query(None),
):
    """
    Retorna lista paginada de mensagens que possuem feedback (texto ou thumb).
    """
    offset = (page - 1) * limit
    try:
        rows, total = reports_repo.list_feedbacks(search, thumb, limit, offset)
        feedbacks = [
            {
                "chat_id": r["chat_id"],
                "message": r["message"],
                "feedback_thumb": r["feedback_thumb"],
                "feedback_text": r["feedback_text"],
                "feedback_rating": r["feedback_rating"],
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                "thread_id": r["thread_id"],
                "thread_subject": r["thread_subject"],
                "user_name": r["user_name"],
                "user_email": r["user_email"],
                "agent_name": r["agent_name"],
                "agent_title": r["agent_title"],
            }
            for r in rows
        ]
    except Exception as e:
        print(f"[feedbacks] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar feedbacks.")

    return {
        "feedbacks": feedbacks,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": (total + limit - 1) // limit if limit else 1,
    }


@router.get("/dashboard/totals")
async def dashboard_totals(days: int = 30):
    """
    Retorna o total geral de chats e usuários ativos nos últimos N dias,
    sem limite de paginação.
    """
    try:
        row = reports_repo.dashboard_totals(days)
    except Exception as e:
        print(f"[dashboard-totals] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar totais do dashboard.")
    return {
        "total_chats": row["total_chats"] or 0,
        "total_users": row["total_users"] or 0,
        "total_responses": row["total_responses"] or 0,
        "total_unanswered": row["total_unanswered"] or 0,
        "total_conversations": row["total_conversations"] or 0,
    }


def format_cnpj_or_doc(doc: str) -> str:
    if not doc:
        return ""
    clean = "".join(ch for ch in str(doc) if ch.isalnum())
    if len(clean) == 14 and clean.isdigit():
        return f"{clean[:2]}.{clean[2:5]}.{clean[5:8]}/{clean[8:12]}-{clean[12:]}"
    elif len(clean) == 11 and clean.isdigit():
        return f"{clean[:3]}.{clean[3:6]}.{clean[6:9]}-{clean[9:]}"
    return doc


def _build_chats_per_user(rows, top_cnpjs_data) -> dict:
    top_users = []
    top_items = []
    for r in top_cnpjs_data:
        clean_cnpj = r["clean_cnpj"]
        raw_cnpj = r["raw_cnpj"] or clean_cnpj
        formatted_cnpj = format_cnpj_or_doc(raw_cnpj)
        if formatted_cnpj.startswith("SEM_CNPJ_"):
            formatted_cnpj = "Sem CNPJ"

        company_name = r["display_company"] or (r["user_names"].split(",")[0].strip() if r["user_names"] else "")
        if formatted_cnpj and company_name:
            series_label = f"{formatted_cnpj} - {company_name}"
        elif formatted_cnpj:
            series_label = formatted_cnpj
        else:
            series_label = company_name or "Desconhecido"

        up = r["thumb_up"] or 0
        down = r["thumb_down"] or 0

        top_items.append({"clean_cnpj": clean_cnpj, "label": series_label})
        top_users.append({
            "name": company_name or formatted_cnpj,
            "email": r["user_emails"] or "",
            "total": r["total"],
            "avg_rating": float(r["avg_rating"]) if r["avg_rating"] is not None else None,
            "thumb_avg": _thumb_percent(up, down),
            "thumb_up": up,
            "thumb_down": down,
            "cnpj": formatted_cnpj,
            "razao_social": r["razao_social"],
            "nome_fantasia": r["nome_fantasia"],
            "user_names": r["user_names"],
        })

    # Série diária por CNPJ
    cnpj_daily: dict = defaultdict(lambda: defaultdict(int))
    for row in rows:
        cnpj_daily[row["clean_cnpj"]][_day_str(row["day"])] += row["total"]

    all_days = sorted({_day_str(row["day"]) for row in rows})
    series = [
        {"name": item["label"], "data": [cnpj_daily[item["clean_cnpj"]].get(d, 0) for d in all_days]}
        for item in top_items
    ]
    return {"categories": all_days, "series": series, "top_users": top_users}


@router.get("/dashboard/chats-per-user")
async def dashboard_chats_per_user(days: int = 30, limit: int = 10):
    """
    Retorna o número de chats agrupados por CNPJ nos últimos N dias (padrão 30).
    Top N CNPJs com mais chats. Agrupa por CNPJ e por dia.
    """
    try:
        rows, top_cnpjs_data = reports_repo.chats_per_cnpj(days, limit)
        return _build_chats_per_user(rows, top_cnpjs_data)
    except Exception as e:
        print(f"[dashboard] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar dados do dashboard.")


def _daily_per_agent(days: int, count_expr: str, origem: str) -> dict:
    """Série diária por agente para o dashboard."""
    rows, agents = reports_repo.daily_per_agent(days, count_expr, origem)

    agent_daily: dict = defaultdict(lambda: defaultdict(int))
    for row in rows:
        agent_daily[row["name"]][_day_str(row["day"])] += row["total"]

    all_days = sorted({_day_str(row["day"]) for row in rows})
    series = [
        {"name": a["name"], "data": [agent_daily[a["name"]].get(d, 0) for d in all_days]}
        for a in agents
    ]
    return {"categories": all_days, "series": series, "agents": agents}


@router.get("/dashboard/chats-per-agent")
async def dashboard_chats_per_agent(days: int = 30):
    """
    Retorna o número de perguntas dos usuários por agente nos últimos N dias.
    Agrupa por agente e por dia.
    """
    try:
        return _daily_per_agent(days, reports_repo.COUNT_MESSAGES, "usuario")
    except Exception as e:
        print(f"[dashboard] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar dados do dashboard por agente.")


@router.get("/dashboard/responses-per-agent")
async def dashboard_responses_per_agent(days: int = 30):
    """
    Retorna o número de respostas da IA por agente nos últimos N dias.
    Cada mensagem do agente conta, mesmo que na mesma conversa.
    """
    try:
        return _daily_per_agent(days, reports_repo.COUNT_MESSAGES, "agente")
    except Exception as e:
        print(f"[dashboard-responses] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar respostas por agente.")


@router.get("/dashboard/conversations-per-agent")
async def dashboard_conversations_per_agent(days: int = 30):
    """
    Retorna o número de conversas (threads) por agente nos últimos N dias.
    No diário, uma conversa conta em cada dia em que o usuário enviou mensagem nela.
    """
    try:
        return _daily_per_agent(days, reports_repo.COUNT_CONVERSATIONS, "usuario")
    except Exception as e:
        print(f"[dashboard-conversations] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar conversas por agente.")


@router.get("/dashboard/feedback-per-agent")
async def dashboard_feedback_per_agent(days: int = 30):
    """
    Retorna a média de avaliação (feedback_rating) por agente nos últimos N dias.
    """
    try:
        feedbacks = []
        for r in reports_repo.feedback_per_agent(days):
            up = r["thumb_up"] or 0
            down = r["thumb_down"] or 0
            feedbacks.append({
                "name": r["name"],
                "avg_rating": float(r["avg_rating"]) if r["avg_rating"] is not None else None,
                "total_ratings": r["total_ratings"],
                "thumb_avg": _thumb_percent(up, down),
                "thumb_up": up,
                "thumb_down": down
            })
    except Exception as e:
        print(f"[dashboard] Erro feedback: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar avaliação dos agentes.")

    return {
        "categories": [r["name"] for r in feedbacks],
        "series": [{
            "name": "Média de Estrelas",
            "data": [r["avg_rating"] for r in feedbacks]
        }],
        "feedbacks": feedbacks
    }
