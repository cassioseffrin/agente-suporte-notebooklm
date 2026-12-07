"""
Pipeline de resposta do chat: roteamento para a API de dados, persistência da resposta
e processamento do /chat/stream desacoplado da conexão SSE.
"""

import asyncio
from typing import Optional

from ..core.state import active_generations, sessions
from ..core.utils import run_in_thread
from .chat_store import save_agent_message_sync
from .llm import generate_and_update_subject, rewrite_query_with_context
from .notebooklm import query_notebooklm_streaming
from .realtime import notify_auditor_new_message, notify_user_new_message
from .rota_dados import decidir_rota, responder_dados
from .roteador import rotear

# Mensagem padrão quando o NotebookLM não encontra informações nos manuais
NOTEBOOKLM_EMPTY_RESPONSE = (
    "Para que eu possa te ajudar corretamente, por favor, descreva sua dúvida com mais detalhes. "
    "Informe qual operação, tela ou módulo do Sistema Control você deseja acessar ou utilizar "
    "(ex: cadastro de produtos, emissão de nota, lançamento de compras, etc.)."
)

# Mensagem retornada quando o usuário envia mensagem enquanto outra ainda está sendo processada
DUPLICATE_WAIT_RESPONSE = (
    "⏳ Sua pergunta anterior ainda está sendo processada! "
    "Por favor, aguarde enquanto procuro a melhor resposta para você. "
    "Nossa base de conhecimento é bastante completa e detalhada, "
    "por isso as respostas podem levar em média **1 minuto**. "
    "Fique tranquilo(a), assim que a resposta estiver pronta ela aparecerá aqui automaticamente. 😊"
)


async def tentar_rota_dados(thread_id: str, user_message: str, user_token: Optional[str], push_fn=None) -> Optional[str]:
    """
    Quando o widget envia o token do usuário logado, decide via LLM (tool calling) se a
    pergunta vai para a API de dados do Vimbo. Retorna o texto da resposta quando a rota
    é 'dados', ou None para seguir o fluxo normal do RAG.
    """
    if not user_token:
        return None
    if push_fn:
        push_fn("status", {"stage": "routing", "detail": "Analisando sua pergunta..."})
    rota = await decidir_rota(thread_id, user_message, sessions.get(thread_id, []))
    if rota["rota"] != "dados":
        return None
    if push_fn:
        push_fn("status", {"stage": "data", "detail": "Consultando os dados da sua empresa..."})
    return await responder_dados(thread_id, rota["pergunta_reescrita"], user_token, rota.get("confirmado", False))


async def persistir_resposta(thread_id: str, user_message: str, assistant_text: str, is_first_message: bool):
    """Salva a troca na sessão e no banco, notifica auditor/usuário e gera o assunto na primeira mensagem."""
    sessions[thread_id].append({"role": "user",      "content": user_message})
    sessions[thread_id].append({"role": "assistant", "content": assistant_text})

    assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, assistant_text)
    if assistant_chat_id:
        notify_auditor_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')
        notify_user_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')

    if is_first_message:
        asyncio.create_task(generate_and_update_subject(thread_id, user_message, assistant_text))
    return assistant_chat_id


async def run_stream_processing(
    event_queue: asyncio.Queue,
    thread_id: str,
    user_message: str,
    assistant_name: str,
    agent_notebook_id: str,
    agent_profile: str,
    is_first_message: bool,
    user_token: Optional[str] = None,
):
    """
    Runs the full chat processing pipeline: query rewrite → NotebookLM streaming direto.

    DECOUPLED from the SSE connection — this task always runs to completion and
    persists results to the database and session, even if the client disconnects
    mid-stream. Events are pushed to event_queue for the SSE generator to consume.

    Fixes the bug where a client disconnect during NotebookLM processing caused
    the response to be silently lost (never saved to DB or session).
    """
    def _push(event_type: str, data: dict):
        """Push an event to the SSE queue. Non-blocking, safe to call even if
        the generator has been abandoned (queue is unbounded)."""
        try:
            event_queue.put_nowait({"type": event_type, "data": data})
        except Exception:
            pass

    try:
        # active_generations.add() é feito no handler do /chat/stream ANTES de criar esta task,
        # para evitar race condition com requests duplicados.
        # --- Roteador LLM (só com token do usuário): pedidos de dados da empresa vão para a API de dados ---
        resposta_dados = await tentar_rota_dados(thread_id, user_message, user_token, push_fn=_push)
        if resposta_dados is not None:
            _push("token", {"text": resposta_dados})
            _push("status", {"stage": "saving", "detail": "Salvando..."})
            assistant_chat_id = await persistir_resposta(thread_id, user_message, resposta_dados, is_first_message)
            _push("done", {
                "chat_id": assistant_chat_id,
                "content": resposta_dados,
                "was_fallback": False,
            })
            return

        # --- Pré-roteador por regras: desvia saudações, dados de negócio e perguntas vagas sem RAG ---
        # Com token do usuário o roteador LLM já tratou os dados de negócio, então não responde "sem acesso".
        decisao_rota = rotear(user_message, assistant_name=assistant_name)
        if decisao_rota["destino"] == "direto" and not (user_token and decisao_rota.get("motivo") == "dado do negocio"):
            assistant_text = decisao_rota.get("resposta_direta") or NOTEBOOKLM_EMPTY_RESPONSE
            motivo = decisao_rota.get("motivo", "direto")
            print(f"[STREAM-ROTEADOR-DIRETO] Thread {thread_id} classificada como '{motivo}'. Respondendo direto: {user_message!r}")

            # Envia a resposta diretamente como token SSE
            _push("token", {"text": assistant_text})

            # Pula para persistência diretamente
            _push("status", {"stage": "saving", "detail": "Salvando..."})
            sessions[thread_id].append({"role": "user",      "content": user_message})
            sessions[thread_id].append({"role": "assistant", "content": assistant_text})

            assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, assistant_text)
            if assistant_chat_id:
                notify_auditor_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')
                notify_user_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')

            if is_first_message:
                asyncio.create_task(generate_and_update_subject(thread_id, user_message, assistant_text))

            _push("done", {
                "chat_id": assistant_chat_id,
                "content": assistant_text,
                "was_fallback": False,
            })
            return

        # --- Etapa 1: Query Rewriting (OpenAI reescreve apenas a PERGUNTA) ---
        _push("status", {"stage": "rewriting", "detail": "Preparando sua consulta..."})
        search_query = await rewrite_query_with_context(thread_id, user_message)

        print(f"\n{'='*50}")
        print(f"[STREAM] Thread: {thread_id}")
        print(f"[STREAM] Assistant: {assistant_name}")
        print(f"[STREAM] Profile: {agent_profile!r}")
        print(f"[STREAM] Original : {user_message!r}")
        print(f"[STREAM] Rewritten: {search_query!r}")

        # --- Etapa 2: NotebookLM — busca + resposta direta com streaming real ---
        _push("status", {"stage": "searching", "detail": "Buscando nos manuais..."})

        assistant_text = await query_notebooklm_streaming(
            search_query, agent_notebook_id, profile=agent_profile, push_fn=_push
        )

        answer_preview = assistant_text[:200].replace('\n', ' ') + "..." if assistant_text else "VAZIO"
        print(f"[STREAM] Resposta NotebookLM: {answer_preview}")
        print(f"{'='*50}\n")

        # Se NotebookLM não retornou nada, emite mensagem padrão
        if not assistant_text or not assistant_text.strip():
            assistant_text = NOTEBOOKLM_EMPTY_RESPONSE
            _push("token", {"text": assistant_text})

        # --- Etapa 3: Persistência (SEMPRE roda, mesmo se cliente desconectou) ---
        _push("status", {"stage": "saving", "detail": "Salvando..."})

        sessions[thread_id].append({"role": "user",      "content": user_message})
        sessions[thread_id].append({"role": "assistant", "content": assistant_text})

        assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, assistant_text)

        # Notificar auditores e usuário sobre a resposta
        if assistant_chat_id:
            notify_auditor_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')
            notify_user_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')

        if is_first_message:
            asyncio.create_task(generate_and_update_subject(thread_id, user_message, assistant_text))

        # --- Final done event ---
        _push("done", {
            "chat_id": assistant_chat_id,
            "content": assistant_text,
            "was_fallback": False,
        })

    except Exception as e:
        print(f"[STREAM] Erro inesperado no processamento — thread={thread_id}: {e}")
        _push("error", {"detail": "Erro interno ao processar. Tente novamente."})

    finally:
        active_generations.discard(thread_id)
        # Sentinel: signal generator that processing is complete
        try:
            event_queue.put_nowait(None)
        except Exception:
            pass
