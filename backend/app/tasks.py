"""Tarefas periódicas em background (iniciadas no lifespan da aplicação)."""

import asyncio
import time

from .core.config import SESSION_CLEANUP_INTERVAL, SESSION_TTL, TTS_CACHE_DIR
from .core.state import (
    active_generations,
    auditor_queues,
    pending_threads,
    session_last_activity,
    sessions,
    tts_locks,
    user_presence,
    user_queues,
)
from .services import rota_dados

TTS_CACHE_MAX_AGE = 86400  # 24 horas
TTS_CACHE_SUFFIXES = (".mp3", ".wav")  # OpenAI gera .mp3, Kokoro gera .wav


def cleanup_idle_state(now: float | None = None) -> int:
    """
    Descarta o estado em memória de threads sem atividade há mais de SESSION_TTL.
    Threads em processamento ou com SSE conectado (usuário/auditor) são mantidas.
    Retorna o número de threads removidas.
    """
    now = time.time() if now is None else now

    # Threads sem registro de atividade começam a contar a partir de agora
    for tid in set(sessions) | set(pending_threads):
        session_last_activity.setdefault(tid, now)

    expiradas = [
        tid for tid, last in session_last_activity.items()
        if now - last > SESSION_TTL
        and tid not in active_generations
        and not user_queues.get(tid)
        and not auditor_queues.get(tid)
    ]
    for tid in expiradas:
        sessions.pop(tid, None)
        pending_threads.pop(tid, None)
        session_last_activity.pop(tid, None)
        rota_dados.dados_conversas.pop(tid, None)
        rota_dados.ultima_rota.pop(tid, None)

    # Estruturas auxiliares que também cresciam sem limite
    for tid in [t for t, ts in user_presence.items() if now - ts > SESSION_TTL]:
        user_presence.pop(tid, None)
    for queues in (auditor_queues, user_queues):
        for tid in [t for t, qs in queues.items() if not qs]:
            queues.pop(tid, None)
    for key in [k for k, lock in tts_locks.items() if not lock.locked()]:
        tts_locks.pop(key, None)

    return len(expiradas)


async def session_cleanup_loop():
    while True:
        await asyncio.sleep(SESSION_CLEANUP_INTERVAL)
        try:
            removidas = cleanup_idle_state()
            if removidas:
                print(f"[cleanup] {removidas} sessões removidas")
        except Exception as e:
            print(f"[cleanup] Erro: {e}")


async def tts_cache_cleanup_loop():
    """Remove arquivos de cache TTS mais antigos que 24 horas."""
    while True:
        await asyncio.sleep(3600)  # Verifica a cada hora
        try:
            now = time.time()
            removed = 0
            for f in TTS_CACHE_DIR.iterdir():
                if f.is_file() and f.suffix in TTS_CACHE_SUFFIXES:
                    age = now - f.stat().st_mtime
                    if age > TTS_CACHE_MAX_AGE:
                        f.unlink()
                        removed += 1
            if removed:
                print(f"[tts_cache_cleanup] {removed} arquivos removidos")
        except Exception as e:
            print(f"[tts_cache_cleanup] Erro: {e}")
