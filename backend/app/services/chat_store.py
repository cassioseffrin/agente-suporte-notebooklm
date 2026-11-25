"""
Persistência das mensagens do chat, combinando o repositório com o estado em memória
(metadados pendentes do /createNewThread). As funções *_sync rodam em thread (run_in_thread).
"""

from ..core.state import pending_threads
from ..repositories import threads as threads_repo
from ..repositories import users as users_repo


def get_user_name_for_thread(thread_id: str) -> str:
    """Nome do usuário da thread (razão social, se houver); 'Desconhecido' em caso de erro."""
    try:
        return users_repo.get_user_name_for_thread(thread_id)
    except Exception:
        return "Desconhecido"


def save_user_message_sync(thread_id: str, user_message: str) -> tuple[int | None, int | None, str | None, bool, bool]:
    """Salva mensagem do usuário e retorna (chat_id, user_id, cnpj, needs_enrichment, is_first_message)."""
    try:
        result, meta_consumed = threads_repo.save_user_message(
            thread_id, user_message, pending_threads.get(thread_id, {})
        )
        if meta_consumed:
            pending_threads.pop(thread_id, None)
        if result:
            return result
    except Exception as e:
        print(f"[DB-save-user] Erro: {e}")
    return None, None, None, False, False


def save_agent_message_sync(thread_id: str, assistant_text: str) -> int | None:
    try:
        return threads_repo.save_agent_message(thread_id, assistant_text)
    except Exception as e:
        print(f"[DB-save-agent] Erro: {e}")
    return None
