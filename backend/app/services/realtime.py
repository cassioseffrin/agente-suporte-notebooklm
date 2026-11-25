"""Eventos em tempo real (SSE): broadcast para dashboards, notificações e presença."""

import asyncio
import time
from datetime import datetime

from ..core.config import PRESENCE_TIMEOUT
from ..core.state import admin_broadcast_queues, auditor_queues, user_presence, user_queues


def broadcast_admin_event(event: dict):
    """Envia evento para todos os dashboards conectados via SSE /admin/events."""
    print(f"[SSE Broadcast] Transmitindo evento '{event.get('type')}' para {len(admin_broadcast_queues)} cliente(s) conectado(s): {event}")
    for q in list(admin_broadcast_queues):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            print("[SSE Broadcast] Fila cheia para um cliente SSE dashboard, ignorando...")


def broadcast_thread_update(thread_id: str):
    """Envia evento de atualização de thread para todos os dashboards conectados."""
    broadcast_admin_event({
        "type": "thread_updated",
        "thread_id": thread_id,
    })


def is_user_online(thread_id: str) -> bool:
    """Verifica se o usuário de uma thread está online (heartbeat recente)."""
    last_hb = user_presence.get(thread_id)
    if last_hb is None:
        return False
    return (time.time() - last_hb) < PRESENCE_TIMEOUT


def notify_auditor_new_message(thread_id: str, chat_id: int, message: str, origem: str):
    """Notifica auditores conectados sobre nova mensagem na thread."""
    event = {
        "type": "new_message",
        "thread_id": thread_id,
        "chat_id": chat_id,
        "message": message,
        "role": "user" if origem == "usuario" else "assistant" if origem == "agente" else "auditor",
    }
    for q in auditor_queues.get(thread_id, []):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass

    # Notifica também o painel global
    broadcast_thread_update(thread_id)


def notify_user_new_message(thread_id: str, chat_id: int, message: str, origem: str):
    """Notifica o usuário conectado via SSE sobre nova mensagem (ex: resposta da IA ou mensagem do auditor)."""
    event = {
        "type": "agent_message" if origem == "agente" else "auditor_message" if origem == "auditor" else "user_message",
        "thread_id": thread_id,
        "chat_id": chat_id,
        "message": message,
        "created_at": datetime.now().isoformat(),
    }
    for q in user_queues.get(thread_id, []):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass
