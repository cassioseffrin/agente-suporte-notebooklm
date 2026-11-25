"""Threads: feedback, assunto, histórico, mensagens, exclusão, recibos e status."""

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException

from ..core.security import require_api_key
from ..core.state import active_generations, auditor_queues, forget_thread, user_presence
from ..repositories import threads as threads_repo
from ..schemas import FeedbackRequest, ReceiptsRequest, SubjectRequest
from ..services.realtime import broadcast_thread_update, is_user_online

router = APIRouter()


def _iso(value):
    return value.isoformat() if value else None


@router.put("/thread/{thread_id}/feedback", dependencies=[require_api_key])
async def update_thread_feedback(thread_id: str, request: FeedbackRequest):
    """Atualiza o feedback_rating do chat_thread associado à thread (1 a 5)."""
    if request.rating < 1 or request.rating > 5:
        raise HTTPException(status_code=400, detail="Rating deve ser de 1 a 5")

    try:
        found = threads_repo.set_feedback_rating(thread_id, request.rating)
    except Exception as e:
        print(f"Erro ao atualizar feedback: {e}")
        raise HTTPException(status_code=500, detail="Erro ao atualizar feedback")
    if not found:
        raise HTTPException(status_code=404, detail="Thread não encontrada")

    broadcast_thread_update(thread_id)
    return {"status": "ok", "thread_id": thread_id, "feedback_rating": request.rating}


@router.put("/thread/{thread_id}/subject", dependencies=[require_api_key])
async def update_thread_subject(thread_id: str, request: SubjectRequest):
    """Atualiza o assunto de uma thread."""
    subject = request.subject[:200]
    try:
        found = threads_repo.set_subject(thread_id, subject)
    except Exception as e:
        print(f"Erro ao atualizar subject: {e}")
        raise HTTPException(status_code=500, detail="Erro ao atualizar subject")
    if not found:
        raise HTTPException(status_code=404, detail="Thread não encontrada")

    broadcast_thread_update(thread_id)
    return {"status": "ok", "thread_id": thread_id, "subject": subject}


# ---------------------------------------------------------------------------
# Consultas de Histórico
# ---------------------------------------------------------------------------

@router.get("/history", dependencies=[require_api_key])
async def get_history(
    email: str,
    page: int = 1,
    limit: int = 30,
    agentName: Optional[str] = None,
):
    """
    Retorna histórico de threads de um usuário específico via email, com paginação e filtro opcional por agente.
    """
    offset = (page - 1) * limit
    try:
        result = threads_repo.get_user_threads(email, agentName, limit, offset)
    except Exception as e:
        print(f"[history] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar histórico.")
    if result is None:
        return {"threads": [], "total": 0, "page": page, "limit": limit}

    threads, total = result
    for t in threads:
        t["generating"] = t["thread_id"] in active_generations

    return {
        "threads": threads,
        "total": total,
        "page": page,
        "limit": limit
    }


@router.get("/thread/{thread_id}/messages", dependencies=[require_api_key])
async def get_thread_messages(thread_id: str):
    """
    Retorna as mensagens de uma thread específica.
    """
    try:
        messages = threads_repo.get_messages(thread_id)
    except Exception as e:
        print(f"[thread_messages] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar mensagens.")

    # Formatar mensagens para o padrão esperado pelo front: { role: 'user'|'assistant'|'auditor', content: '...' }
    # Pulamos a mensagem interna de "Thread iniciada"
    formatted_messages = []
    for m in messages:
        if m["message"].startswith("Thread iniciada:"):
            continue
        if m["origem"] == "usuario":
            role = "user"
        elif m["origem"] == "auditor":
            role = "auditor"
        else:
            role = "assistant"
        msg_data = {
            "id": m["id"],
            "role": role,
            "content": m["message"],
            "feedback_thumb": m["feedback_thumb"],
            "feedback_text": m["feedback_text"],
            "feedback_rating": m["feedback_rating"],
            "created_at": _iso(m.get("created_at")),
            "delivered_at": _iso(m.get("delivered_at")),
            "read_at": _iso(m.get("read_at")),
        }
        if role == "auditor":
            msg_data["auditor_id"] = m.get("auditor_id")
            msg_data["auditor_name"] = m.get("auditor_name")
            msg_data["auditor_nickname"] = m.get("auditor_nickname") or m.get("auditor_name")
            msg_data["auditor_icon_svg"] = m.get("auditor_icon_svg")
        formatted_messages.append(msg_data)

    return {
        "messages": formatted_messages,
        "generating": thread_id in active_generations
    }


@router.delete("/thread/{thread_id}", dependencies=[require_api_key])
async def delete_thread(thread_id: str):
    """
    Exclui uma thread e todos os seus chats associados.
    """
    try:
        threads_repo.delete_thread(thread_id)
    except Exception as e:
        print(f"[delete_thread] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao excluir thread.")

    # Remove da memória, se existir
    forget_thread(thread_id)
    return {"status": "deleted", "thread_id": thread_id}


@router.post("/thread/{thread_id}/receipts", dependencies=[require_api_key])
async def mark_receipts(thread_id: str, request: ReceiptsRequest):
    """
    Recibos de entrega/leitura (estilo WhatsApp) enviados pelo chat do usuário.
    - delivered: mensagens que chegaram/foram renderizadas no chat do usuário (✓✓ cinza)
    - read: mensagens cujo balão o usuário rolou até ver (✓✓ azul)
    Só afeta mensagens de agente/auditor desta thread e nunca sobrescreve um recibo já gravado.
    Notifica auditores conectados com o evento SSE 'receipts'.
    """
    read_ids = list({i for i in request.read if isinstance(i, int)})
    delivered_ids = list({i for i in request.delivered if isinstance(i, int)} - set(read_ids))
    if not read_ids and not delivered_ids:
        return {"status": "ok", "updated": []}

    try:
        updated = threads_repo.mark_receipts(thread_id, read_ids, delivered_ids)
    except Exception as e:
        print(f"[receipts] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao gravar recibos")

    receipts = [
        {
            "chat_id": r["id"],
            "delivered_at": _iso(r["delivered_at"]),
            "read_at": _iso(r["read_at"]),
        }
        for r in updated
    ]
    if receipts:
        event = {"type": "receipts", "thread_id": thread_id, "receipts": receipts}
        for q in auditor_queues.get(thread_id, []):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    return {"status": "ok", "updated": receipts}


@router.get("/thread/{thread_id}/status", dependencies=[require_api_key])
async def thread_status(thread_id: str):
    """Retorna o status de presença do usuário em uma thread (polling simples)."""
    return {
        "thread_id": thread_id,
        "user_online": is_user_online(thread_id),
        "last_heartbeat": user_presence.get(thread_id),
    }
