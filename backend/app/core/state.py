"""
Estado em memória compartilhado entre rotas e serviços.

As estruturas são apenas mutadas (nunca reatribuídas), então todos os módulos que
as importam enxergam o mesmo objeto. A limpeza periódica fica em app/tasks.py.
"""

import asyncio
import time
from collections import defaultdict

# Histórico da conversa por thread (contexto para reescrita de consulta)
sessions: dict[str, list[dict[str, str]]] = defaultdict(list)
# Metadados do /createNewThread até a primeira mensagem (criação lazy no banco)
pending_threads: dict[str, dict] = {}
# Threads com resposta da IA em processamento
active_generations: set[str] = set()
# thread_id -> timestamp da última atividade (usado para expirar sessões ociosas)
session_last_activity: dict[str, float] = {}

# Presença: mapeia thread_id -> timestamp do último heartbeat do usuário
user_presence: dict[str, float] = {}

# SSE queues: mapeia thread_id -> lista de asyncio.Queue (cada auditor conectado recebe uma)
# Usado para notificar auditores sobre presença e enviar eventos para o chat do usuário
auditor_queues: dict[str, list[asyncio.Queue]] = defaultdict(list)
user_queues: dict[str, list[asyncio.Queue]] = defaultdict(list)

# Global admin broadcast: lista de asyncio.Queue para SSE /admin/events
admin_broadcast_queues: list[asyncio.Queue] = []

# Single-flight lock por chave de cache do TTS (/admin/tts)
tts_locks: dict[str, asyncio.Lock] = {}


def touch_session(thread_id: str) -> None:
    """Registra atividade na thread (adia a expiração da sessão em memória)."""
    session_last_activity[thread_id] = time.time()


def forget_thread(thread_id: str) -> None:
    """Remove todo o estado em memória de uma thread."""
    sessions.pop(thread_id, None)
    pending_threads.pop(thread_id, None)
    session_last_activity.pop(thread_id, None)
