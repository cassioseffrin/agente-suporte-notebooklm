"""Presença do usuário e mensagens do auditor em tempo real (SSE)."""

import asyncio
import time

from fastapi import APIRouter, HTTPException, Request

from ..core.security import require_api_key
from ..core.sse import format_sse, sse_response
from ..core.state import auditor_queues, sessions, touch_session, user_presence, user_queues
from ..repositories import threads as threads_repo
from ..repositories import users as users_repo
from ..schemas import AuditorMessageRequest
from ..services.realtime import broadcast_thread_update, is_user_online

router = APIRouter()


@router.put("/thread/{thread_id}/heartbeat")
async def user_heartbeat(thread_id: str):
    """
    Chamado periodicamente pelo chat do usuário para sinalizar que está online.
    Notifica auditores conectados sobre mudança de presença.
    """
    was_online = is_user_online(thread_id)
    user_presence[thread_id] = time.time()

    # Se mudou de offline → online, notificar auditores
    if not was_online:
        event = {"type": "presence", "online": True, "thread_id": thread_id}
        for q in auditor_queues.get(thread_id, []):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    return {"status": "ok"}


@router.get("/thread/{thread_id}/presence")
async def thread_presence_sse(thread_id: str, request: Request):
    """
    SSE stream para o auditor monitorar presença do usuário em tempo real.
    Emite eventos: presence (online/offline), auditor_message_sent (confirmação).
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=50)
    auditor_queues[thread_id].append(queue)

    async def event_stream():
        try:
            # Enviar estado inicial de presença
            yield format_sse("presence", {
                "online": is_user_online(thread_id),
                "thread_id": thread_id
            })

            while True:
                # Verificar se o request foi desconectado
                if await request.is_disconnected():
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield format_sse(event["type"], event)
                except asyncio.TimeoutError:
                    # Enviar ping periódico + atualização de presença
                    yield format_sse("presence", {
                        "online": is_user_online(thread_id),
                        "thread_id": thread_id
                    })
        finally:
            # Limpar a queue do auditor quando desconectar
            if queue in auditor_queues.get(thread_id, []):
                auditor_queues[thread_id].remove(queue)

    return sse_response(event_stream())


@router.get("/thread/{thread_id}/user-events")
async def thread_user_events_sse(thread_id: str, request: Request):
    """
    SSE stream para o chat do USUÁRIO receber mensagens do auditor em tempo real.
    O chat do usuário se conecta aqui quando abre a conversa.
    Emite eventos: auditor_message (mensagem do humano auditor).
    """
    queue: asyncio.Queue = asyncio.Queue(maxsize=50)
    user_queues[thread_id].append(queue)

    # Registrar presença automaticamente quando o SSE conecta
    user_presence[thread_id] = time.time()
    # Notificar auditores que o usuário ficou online
    for q in auditor_queues.get(thread_id, []):
        try:
            q.put_nowait({"type": "presence", "online": True, "thread_id": thread_id})
        except asyncio.QueueFull:
            pass

    async def event_stream():
        try:
            yield format_sse("connected", {"thread_id": thread_id})

            while True:
                if await request.is_disconnected():
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield format_sse(event["type"], event)
                except asyncio.TimeoutError:
                    # Ping para manter conexão viva + atualizar presença
                    user_presence[thread_id] = time.time()
                    yield format_sse("ping", {"ts": time.time()})
        finally:
            # Limpar a queue do usuário
            if queue in user_queues.get(thread_id, []):
                user_queues[thread_id].remove(queue)
            # Marcar como offline e notificar auditores
            user_presence.pop(thread_id, None)
            for q in auditor_queues.get(thread_id, []):
                try:
                    q.put_nowait({"type": "presence", "online": False, "thread_id": thread_id})
                except asyncio.QueueFull:
                    pass

    return sse_response(event_stream())


@router.post("/thread/{thread_id}/auditor-message", dependencies=[require_api_key])
async def send_auditor_message(
    thread_id: str,
    request: AuditorMessageRequest,
):
    """
    Permite ao auditor injetar uma mensagem em uma thread.
    A mensagem é:
    1. Persistida no banco (origem='auditor')
    2. Enviada via SSE para o chat do usuário em tempo real
    """
    message_text = request.message.strip()
    if not message_text:
        raise HTTPException(status_code=400, detail="Mensagem vazia")

    try:
        chat_id = threads_repo.save_auditor_message(thread_id, message_text, request.auditor_id)
    except Exception as e:
        print(f"[auditor-message] Erro ao persistir: {e}")
        raise HTTPException(status_code=500, detail="Erro ao salvar mensagem")
    if chat_id is None:
        raise HTTPException(status_code=404, detail="Thread não encontrada")
    touch_session(thread_id)

    # Enviar via SSE para o chat do usuário
    # Buscar dados do auditor para incluir no evento SSE
    auditor_info = {}
    if request.auditor_id:
        try:
            aud_row = users_repo.get_auditor(request.auditor_id)
            if aud_row:
                auditor_info = {
                    "auditor_id": aud_row["id"],
                    "auditor_name": aud_row["name"] or aud_row["login"],
                    "auditor_nickname": aud_row["nickname"] or aud_row["name"] or aud_row["login"],
                    "auditor_icon_svg": aud_row["icon_svg"],
                }
        except Exception as e:
            print(f"[auditor-message] Erro ao buscar dados do auditor: {e}")

    event = {
        "type": "auditor_message",
        "chat_id": chat_id,
        "message": message_text,
        "thread_id": thread_id,
        **auditor_info,
    }
    sent_count = 0
    for q in user_queues.get(thread_id, []):
        try:
            q.put_nowait(event)
            sent_count += 1
        except asyncio.QueueFull:
            pass

    # Confirmar para o auditor
    for q in auditor_queues.get(thread_id, []):
        try:
            q.put_nowait({
                "type": "auditor_message_sent",
                "chat_id": chat_id,
                "message": message_text,
                "delivered": sent_count > 0,
            })
        except asyncio.QueueFull:
            pass

    # Notifica o painel global
    broadcast_thread_update(thread_id)

    # --- INJETAR NO CONTEXTO DA CONVERSA ---
    # A mensagem do auditor é adicionada ao histórico em memória como uma
    # instrução do tipo 'system' com prefixo especial. Isso faz com que o
    # query_rewrite considere a correção do auditor
    # como fonte de verdade nas próximas interações da conversa.
    if thread_id in sessions:
        sessions[thread_id].append({
            "role": "system",
            "content": f"[CORREÇÃO DO SUPORTE HUMANO]: {message_text}"
        })
        print(f"[auditor] Correção injetada no contexto da thread {thread_id}: {message_text[:80]}...")

    return {
        "status": "ok",
        "chat_id": chat_id,
        "delivered_to_user": sent_count > 0,
        "user_online": is_user_online(thread_id),
    }
