"""Chat do usuário: criação de thread, /chat, /chat/stream (SSE), feedback por mensagem e transcrição."""

import asyncio
import uuid
from io import BytesIO
from typing import Optional

import httpx
from fastapi import APIRouter, File, HTTPException, UploadFile

from ..core.clients import openai_client
from ..core.config import STT_TOKEN, STT_URL
from ..core.security import require_api_key
from ..core.sse import format_sse, sse_response
from ..core.state import active_generations, pending_threads, sessions, touch_session
from ..core.utils import run_in_thread
from ..schemas import ChatRequest, MessageFeedbackRequest
from ..services.chat_pipeline import (
    DUPLICATE_WAIT_RESPONSE,
    NOTEBOOKLM_EMPTY_RESPONSE,
    persistir_resposta,
    run_stream_processing,
    tentar_rota_dados,
)
from ..repositories import threads as threads_repo
from ..repositories.agents import get_agent_info_by_name
from ..repositories.threads import DEFAULT_AGENT_NAME, DEFAULT_CNPJ, DEFAULT_EMAIL, DEFAULT_NAME
from ..services.chat_store import (
    get_user_name_for_thread,
    save_agent_message_sync,
    save_user_message_sync,
)
from ..services.company import enrich_company_data_bg
from ..services.llm import generate_and_update_subject, rewrite_query_with_context
from ..services.notebooklm import query_notebooklm
from ..services.oportunidades import agendar_analise
from ..services.realtime import (
    broadcast_admin_event,
    broadcast_thread_update,
    notify_auditor_new_message,
    notify_user_new_message,
)
from ..services.roteador import rotear

router = APIRouter()


@router.get("/createNewThread")
async def create_new_thread(
    email: str | None = None,
    name: str | None = None,
    cnpj: str | None = None,
    agentName: str | None = None
):
    thread_id = str(uuid.uuid4())
    sessions[thread_id] = []
    touch_session(thread_id)

    # Fallbacks para Usuário Genérico
    email = email or DEFAULT_EMAIL
    name = name or DEFAULT_NAME
    cnpj = cnpj or DEFAULT_CNPJ
    agentName = agentName or DEFAULT_AGENT_NAME

    # Store metadata in pending_threads to defer DB creation until first message
    pending_threads[thread_id] = {
        "email": email,
        "name": name,
        "cnpj": cnpj,
        "agentName": agentName
    }

    return {"threadId": thread_id, "userId": None}


@router.post("/chat", dependencies=[require_api_key])
async def chat(request: ChatRequest):
    user_token   = request.userToken
    thread_id    = request.threadId
    user_message = request.message.strip()
    assistant_name = request.assistantName or "SMART"

    if not user_message:
        raise HTTPException(status_code=400, detail="Mensagem vazia")

    # --- Proteção contra mensagens duplicadas / enviadas enquanto IA processa ---
    if thread_id in active_generations:
        print(f"[DUPLICATE] Thread {thread_id} já está em processamento. Requisição duplicada ignorada: {user_message!r}")
        return {
            "content": [DUPLICATE_WAIT_RESPONSE],
            "images":  [],
            "chat_id": None
        }

    # Busca o agente no banco de dados para pegar notebook ID, system prompt e profile.
    agent_info = get_agent_info_by_name(assistant_name)
    if not agent_info:
        raise HTTPException(status_code=404, detail=f"Agent '{assistant_name}' não encontrado.")
    
    agent_notebook_id = agent_info["id"]
    agent_profile = agent_info.get("notebooklm_profile", "default")

    if thread_id not in sessions:
        sessions[thread_id] = []
    touch_session(thread_id)

    # 0. Persiste no banco a mensagem do usuário e verifica se é a primeira mensagem da thread
    save_result = await run_in_thread(save_user_message_sync, thread_id, user_message)
    user_chat_id, saved_user_id, saved_cnpj, needs_enrichment, is_first_message = save_result

    # Dispara enriquecimento de dados da empresa em background (fire-and-forget)
    if needs_enrichment and saved_user_id and saved_cnpj:
        asyncio.create_task(enrich_company_data_bg(saved_user_id, saved_cnpj))

    # Notifica o auditor assim que a mensagem chega (antes da IA pensar)
    notify_auditor_new_message(thread_id, user_chat_id or 0, user_message, 'usuario')

    # Análise comercial em background (não bloqueia a resposta): detecta oportunidades de negócio
    agendar_analise(thread_id)

    # Broadcast para dashboards se for primeira mensagem da conversa
    if is_first_message:
        agent_title = agent_info.get("title", assistant_name)
        user_name = get_user_name_for_thread(thread_id)
        broadcast_admin_event({
            "type": "new_chat",
            "thread_id": thread_id,
            "user_name": user_name,
            "agent_name": agent_title,
            "first_message": user_message[:300],
        })

    # --- Cache de Sessão: Se a pergunta for idêntica à última feita nesta thread, reutiliza a resposta sem reprocessar no NotebookLM ---
    # Desligado no widget com dados: os valores mudam e um "sim" repetido precisa chegar à API de dados.
    history = sessions.get(thread_id, [])
    if history and len(history) >= 2 and not user_token:
        last_user_msg = history[-2]
        last_assistant_msg = history[-1]
        if (
            last_user_msg.get("role") == "user"
            and last_user_msg.get("content") == user_message
            and last_assistant_msg.get("role") == "assistant"
        ):
            cached_answer = last_assistant_msg.get("content")
            if cached_answer:
                print(f"[CACHE-HIT] Thread {thread_id} repetiu a pergunta {user_message!r}. Retornando resposta em cache sem reprocessar no NotebookLM.")
                assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, cached_answer)
                if assistant_chat_id:
                    notify_auditor_new_message(thread_id, assistant_chat_id, cached_answer, 'agente')
                return {
                    "content": [cached_answer],
                    "images": [],
                    "chat_id": assistant_chat_id
                }

    # --- Roteador LLM (só com token do usuário): pedidos de dados da empresa vão para a API de dados ---
    if user_token:
        active_generations.add(thread_id)
        try:
            resposta_dados = await tentar_rota_dados(thread_id, user_message, user_token)
            if resposta_dados is not None:
                assistant_chat_id = await persistir_resposta(thread_id, user_message, resposta_dados, is_first_message)
                return {
                    "content": [resposta_dados],
                    "images": [],
                    "chat_id": assistant_chat_id
                }
        finally:
            active_generations.discard(thread_id)

    # --- Pré-roteador por regras: desvia saudações, dados de negócio e perguntas vagas sem RAG ---
    # Com token do usuário o roteador LLM já tratou os dados de negócio, então não responde "sem acesso".
    decisao_rota = rotear(user_message, assistant_name=assistant_name)
    if decisao_rota["destino"] == "direto" and not (user_token and decisao_rota.get("motivo") == "dado do negocio"):
        resposta_direta = decisao_rota.get("resposta_direta") or NOTEBOOKLM_EMPTY_RESPONSE
        motivo = decisao_rota.get("motivo", "direto")
        print(f"[ROTEADOR-DIRETO] Thread {thread_id} classificada como '{motivo}'. Respondendo direto sem RAG: {user_message!r}")

        sessions[thread_id].append({"role": "user",      "content": user_message})
        sessions[thread_id].append({"role": "assistant", "content": resposta_direta})

        assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, resposta_direta)
        if assistant_chat_id:
            notify_auditor_new_message(thread_id, assistant_chat_id, resposta_direta, 'agente')
            notify_user_new_message(thread_id, assistant_chat_id, resposta_direta, 'agente')

        if is_first_message:
            asyncio.create_task(generate_and_update_subject(thread_id, user_message, resposta_direta))

        return {
            "content": [resposta_direta],
            "images": [],
            "chat_id": assistant_chat_id
        }

    # 1. Query Rewriting - expande perguntas vagas usando histórico da thread
    try:
        active_generations.add(thread_id)

        search_query = await rewrite_query_with_context(thread_id, user_message)

        print(f"\n{'='*50}")
        print(f"[DEBUG Chat] Thread: {thread_id}")
        print(f"[DEBUG Chat] Assistant: {assistant_name}")
        print(f"[DEBUG Chat] Original : {user_message!r}")
        print(f"[DEBUG Chat] Rewritten: {search_query!r}")

        # 2. NotebookLM - busca resposta direta nos manuais (sem reescrita por OpenAI)
        notebooklm_answer = await query_notebooklm(search_query, agent_notebook_id, profile=agent_profile)

        answer_preview = notebooklm_answer[:200].replace('\n', ' ') + "..." if notebooklm_answer else "VAZIO"
        print(f"[DEBUG Chat] Resposta : {answer_preview}")
        print(f"{'='*50}\n")

        # 3. Resposta direta do NotebookLM (sem reescrita OpenAI para evitar alucinações)
        assistant_text = notebooklm_answer.strip() if notebooklm_answer else NOTEBOOKLM_EMPTY_RESPONSE

        # 4. Histórico - salva mensagem original do usuário (não a query reescrita)
        sessions[thread_id].append({"role": "user",      "content": user_message})
        sessions[thread_id].append({"role": "assistant", "content": assistant_text})

        # 4b. Persiste no banco a mensagem do agente
        assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, assistant_text)

        # 4c. Notificar auditores sobre a resposta da IA
        if assistant_chat_id:
            notify_auditor_new_message(thread_id, assistant_chat_id, assistant_text, 'agente')

        # 4d. Atualiza subject automaticamente caso seja a primeira mensagem
        if is_first_message:
            asyncio.create_task(generate_and_update_subject(thread_id, user_message, assistant_text))

        # 5. Retorna no formato que o Flutter já espera
        return {
            "content": [assistant_text],
            "images":  [],
            "chat_id": assistant_chat_id
        }
    finally:
        active_generations.discard(thread_id)


# ---------------------------------------------------------------------------
# POST /chat/stream - SSE streaming version for the dashboard
# ---------------------------------------------------------------------------

@router.post("/chat/stream", dependencies=[require_api_key])
async def chat_stream(request: ChatRequest):
    """
    SSE streaming version of /chat.
    Emits events: status, token, done, fallback, error.
    Falls back to raw NotebookLM response if OpenAI generation fails.
    """
    user_token     = request.userToken
    thread_id      = request.threadId
    user_message   = request.message.strip()
    assistant_name = request.assistantName or "SMART"

    if not user_message:
        raise HTTPException(status_code=400, detail="Mensagem vazia")

    # --- Proteção contra mensagens duplicadas / enviadas enquanto IA processa ---
    if thread_id in active_generations:
        print(f"[DUPLICATE-STREAM] Thread {thread_id} já está em processamento. Requisição duplicada ignorada: {user_message!r}")

        # Retorna SSE imediato com a mensagem de aguarde
        def _sse_duplicate():
            yield format_sse("token", {"text": DUPLICATE_WAIT_RESPONSE})
            yield format_sse("done", {
                "chat_id": None,
                "content": DUPLICATE_WAIT_RESPONSE,
                "was_fallback": False,
            })

        return sse_response(_sse_duplicate())

    agent_info = get_agent_info_by_name(assistant_name)
    if not agent_info:
        raise HTTPException(status_code=404, detail=f"Agent '{assistant_name}' não encontrado.")

    agent_notebook_id    = agent_info["id"]
    agent_profile        = agent_info.get("notebooklm_profile", "default")

    if thread_id not in sessions:
        sessions[thread_id] = []
    touch_session(thread_id)

    # 0. Persiste no banco a mensagem do usuário e verifica se é a primeira mensagem da thread
    save_result = await run_in_thread(save_user_message_sync, thread_id, user_message)
    user_chat_id, saved_user_id, saved_cnpj, needs_enrichment, is_first_message = save_result

    # Dispara enriquecimento de dados da empresa em background (fire-and-forget)
    if needs_enrichment and saved_user_id and saved_cnpj:
        print(f"[CNPJ-enrich] Rota /chat/stream detectou novo chat/usuario. Disparando task async para user_id={saved_user_id}, cnpj={saved_cnpj}")
        asyncio.create_task(enrich_company_data_bg(saved_user_id, saved_cnpj))
    else:
        print(f"[CNPJ-enrich] Rota /chat/stream pulando enriquecimento: needs_enrichment={needs_enrichment}, user_id={saved_user_id}, cnpj={saved_cnpj}")

    # Notifica o auditor assim que a mensagem chega (antes da IA pensar)
    notify_auditor_new_message(thread_id, user_chat_id or 0, user_message, 'usuario')

    # Análise comercial em background (não bloqueia a resposta): detecta oportunidades de negócio
    agendar_analise(thread_id)

    # Broadcast para dashboards se for primeira mensagem da conversa
    if is_first_message:
        agent_title = agent_info.get("title", assistant_name)
        user_name = get_user_name_for_thread(thread_id)
        broadcast_admin_event({
            "type": "new_chat",
            "thread_id": thread_id,
            "user_name": user_name,
            "agent_name": agent_title,
            "first_message": user_message[:300],
        })

    # --- Cache de Sessão: Se a pergunta for idêntica à última feita nesta thread, reutiliza a resposta sem reprocessar no NotebookLM ---
    # Desligado no widget com dados: os valores mudam e um "sim" repetido precisa chegar à API de dados.
    history = sessions.get(thread_id, [])
    if history and len(history) >= 2 and not user_token:
        last_user_msg = history[-2]
        last_assistant_msg = history[-1]
        if (
            last_user_msg.get("role") == "user"
            and last_user_msg.get("content") == user_message
            and last_assistant_msg.get("role") == "assistant"
        ):
            cached_answer = last_assistant_msg.get("content")
            if cached_answer:
                print(f"[CACHE-HIT-STREAM] Thread {thread_id} repetiu a pergunta {user_message!r}. Retornando resposta em cache sem reprocessar no NotebookLM.")
                assistant_chat_id = await run_in_thread(save_agent_message_sync, thread_id, cached_answer)
                if assistant_chat_id:
                    notify_auditor_new_message(thread_id, assistant_chat_id, cached_answer, 'agente')
                    notify_user_new_message(thread_id, assistant_chat_id, cached_answer, 'agente')

                def _sse_cached():
                    yield format_sse("token", {"text": cached_answer})
                    yield format_sse("done", {
                        "chat_id": assistant_chat_id,
                        "content": cached_answer,
                        "was_fallback": False,
                    })

                return sse_response(_sse_cached())

    # Queue for communication between processing task and SSE generator.
    # Processing runs as a background task decoupled from the SSE connection,
    # ensuring responses are ALWAYS persisted to DB and session even if the
    # client disconnects mid-stream.
    event_queue: asyncio.Queue = asyncio.Queue()

    # Marca IMEDIATAMENTE como em processamento — ANTES de criar a task async.
    # Isso elimina a race condition onde uma segunda requisição chegava antes
    # da task iniciar e passava pela verificação de active_generations.
    active_generations.add(thread_id)

    asyncio.create_task(
        run_stream_processing(
            event_queue=event_queue,
            thread_id=thread_id,
            user_message=user_message,
            assistant_name=assistant_name,
            agent_notebook_id=agent_notebook_id,
            agent_profile=agent_profile,
            is_first_message=is_first_message,
            user_token=user_token,
        )
    )

    async def event_generator():
        """Reads events from the processing queue and streams as SSE to the client.
        If the client disconnects, the processing task continues in background,
        ensuring the response is always persisted."""
        try:
            while True:
                event = await event_queue.get()
                if event is None:  # Sentinel: processing complete
                    break
                yield format_sse(event["type"], event["data"])
        except (asyncio.CancelledError, GeneratorExit):
            print(f"[STREAM] Cliente desconectou — thread={thread_id} (processamento continua em background)")

    return sse_response(event_generator())


@router.put("/chat/{chat_id}/feedback", dependencies=[require_api_key])
async def update_message_feedback(chat_id: int, request: MessageFeedbackRequest):
    """Atualiza o feedback da mensagem."""
    try:
        found, thread_id = threads_repo.set_message_feedback(chat_id, request.thumb, request.text)
    except Exception as e:
        print(f"Erro ao atualizar feedback de mensagem: {e}")
        raise HTTPException(status_code=500, detail="Erro ao atualizar feedback")
    if not found:
        raise HTTPException(status_code=404, detail="Chat não encontrado")

    if thread_id:
        broadcast_thread_update(thread_id)

    return {"status": "ok", "chat_id": chat_id, "thumb": request.thumb}


# ---------------------------------------------------------------------------
# Voicebox Audio - Transcrição de Áudio (STT - Speech to Text)
# ---------------------------------------------------------------------------

MAX_AUDIO_BYTES = 25 * 1024 * 1024  # limite do Whisper


@router.post("/transcribe", dependencies=[require_api_key])
async def transcribe_audio(
    file: UploadFile = File(...),
    language: Optional[str] = "pt"
):
    """
    Transcreve o áudio do usuário com o whisper.cpp local (DGX Spark, via STT_URL),
    na rota compatível com a OpenAI. Se falhar, usa a API OpenAI Whisper como reserva.
    """
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Arquivo de áudio vazio")
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Áudio muito grande (máx. 25 MB)")

    filename = file.filename or "audio.wav"
    content_type = file.content_type or "audio/wav"

    # 1. STT local (whisper.cpp)
    if STT_URL:
        stt_endpoint = f"{STT_URL.rstrip('/')}/v1/audio/transcriptions"
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                files = {"file": (filename, audio_bytes, content_type)}
                data = {"response_format": "json", "temperature": "0"}
                if language:
                    data["language"] = language
                headers = {"Authorization": f"Bearer {STT_TOKEN}"} if STT_TOKEN else {}

                print(f"[transcribe] Enviando {len(audio_bytes)} bytes ({content_type}) para STT local em {stt_endpoint}...")
                response = await client.post(stt_endpoint, files=files, data=data, headers=headers)

                if response.status_code == 200:
                    res_json = response.json()
                    if "error" in res_json:
                        print(f"[transcribe] STT local retornou erro: {res_json['error']}")
                    else:
                        transcribed_text = (res_json.get("text") or "").strip()
                        print(f"[transcribe] STT local OK! Texto transcrito ({len(transcribed_text)} chars): {transcribed_text[:80]!r}")
                        return {"text": transcribed_text, "duration": res_json.get("duration")}
                else:
                    print(f"[transcribe] STT local retornou erro {response.status_code}: {response.text[:300]}")
        except Exception as e:
            print(f"[transcribe] Falha ao conectar ao STT local ({stt_endpoint}): {e}")

    # 2. Reserva: OpenAI Whisper, se o STT local falhar ou não estiver configurado
    try:
        print(f"[transcribe] Usando fallback OpenAI Whisper (whisper-1)...")
        audio_file = BytesIO(audio_bytes)
        audio_file.name = filename

        transcription = await openai_client.audio.transcriptions.create(
            model="whisper-1",
            file=audio_file,
            language=language or "pt",
        )
        transcribed_text = transcription.text.strip()
        print(f"[transcribe] OpenAI Whisper OK! Texto transcrito ({len(transcribed_text)} chars): {transcribed_text[:80]!r}")
        return {
            "text": transcribed_text,
            "duration": None,
        }
    except Exception as e:
        print(f"[transcribe] Erro grave no fallback OpenAI Whisper: {e}")
        raise HTTPException(status_code=503, detail="Serviço de transcrição indisponível no momento.")
