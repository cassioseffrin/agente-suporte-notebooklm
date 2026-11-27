"""Admin: TTS de notificações, SSE global de eventos e auditoria de threads."""

import asyncio
import hashlib
import os
import re
from datetime import datetime

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..core.clients import llm_client, openai_client
from ..core.config import KOKORO_TOKEN, KOKORO_URL, LITELLM_MODEL, TTS_CACHE_DIR
from ..core.security import require_api_key, require_api_key_or_token
from ..core.sse import format_sse, sse_response
from ..core.state import admin_broadcast_queues, tts_locks
from ..repositories import reports as reports_repo
from ..schemas import TTSRequest

router = APIRouter()

# Idiomas suportados no TTS de notificações (selecionados no dashboard)
TTS_LANGUAGES = {
    "pt-BR": {
        "name": "português do Brasil",
        "abbreviations": "(ex: 'vc' -> 'você', 'tb' -> 'também')",
        # Vozes Kokoro com prefixo "p" = português
        "voices": {
            "dora": os.environ.get("KOKORO_VOICE_DORA", "pf_dora"),
            "alex": os.environ.get("KOKORO_VOICE_ALEX", "pm_alex"),
            "santa": os.environ.get("KOKORO_VOICE_SANTA", "pm_santa"),
        },
    },
    "en-US": {
        "name": "inglês americano",
        "abbreviations": "(ex: 'u' -> 'you', 'pls' -> 'please')",
        # Vozes Kokoro com prefixo "a" = inglês americano
        "voices": {
            "dora": os.environ.get("KOKORO_VOICE_DORA_EN", "af_heart"),
            "alex": os.environ.get("KOKORO_VOICE_ALEX_EN", "am_michael"),
            "santa": os.environ.get("KOKORO_VOICE_SANTA_EN", "am_santa"),
        },
    },
    "es": {
        "name": "espanhol",
        "abbreviations": "(ex: 'q' -> 'que', 'xq' -> 'porque')",
        # Vozes Kokoro com prefixo "e" = espanhol
        "voices": {
            "dora": os.environ.get("KOKORO_VOICE_DORA_ES", "ef_dora"),
            "alex": os.environ.get("KOKORO_VOICE_ALEX_ES", "em_alex"),
            "santa": os.environ.get("KOKORO_VOICE_SANTA_ES", "em_santa"),
        },
    },
}


@router.post("/admin/tts", dependencies=[require_api_key])
async def admin_tts(request: TTSRequest):
    """Gera áudio TTS usando Kokoro ou OpenAI conforme selecionado pelo frontend."""
    text = request.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Texto vazio")

    selected_voice = (request.voice or "kokoro").lower().strip()
    language = request.language if request.language in TTS_LANGUAGES else "pt-BR"
    lang_cfg = TTS_LANGUAGES[language]

    # Cache key isolada por voz, idioma e texto: hash MD5
    # (pt-BR mantém a chave antiga para reaproveitar o cache existente)
    cache_prefix = selected_voice if language == "pt-BR" else f"{selected_voice}:{language}"
    cache_key = hashlib.md5(f"{cache_prefix}:{text}".encode("utf-8")).hexdigest()
    cache_path_wav = TTS_CACHE_DIR / f"{cache_key}.wav"
    cache_path_mp3 = TTS_CACHE_DIR / f"{cache_key}.mp3"

    # 1. Checagem de Cache (WAV ou MP3)
    if cache_path_wav.exists():
        print(f"[admin/tts] Cache HIT (WAV - {selected_voice}): {cache_key[:8]}")
        return StreamingResponse(
            iter([cache_path_wav.read_bytes()]),
            media_type="audio/wav",
            headers={"Content-Disposition": "inline; filename=notification.wav"},
        )

    if cache_path_mp3.exists():
        print(f"[admin/tts] Cache HIT (MP3 - {selected_voice}): {cache_key[:8]}")
        return StreamingResponse(
            iter([cache_path_mp3.read_bytes()]),
            media_type="audio/mpeg",
            headers={"Content-Disposition": "inline; filename=notification.mp3"},
        )

    # 2. Single-flight Lock: Garante que apenas 1 requisição gere o áudio por vez
    if cache_key not in tts_locks:
        tts_locks[cache_key] = asyncio.Lock()

    async with tts_locks[cache_key]:
        # Re-checagem pós-lock
        if cache_path_wav.exists():
            return StreamingResponse(
                iter([cache_path_wav.read_bytes()]),
                media_type="audio/wav",
                headers={"Content-Disposition": "inline; filename=notification.wav"},
            )
        if cache_path_mp3.exists():
            return StreamingResponse(
                iter([cache_path_mp3.read_bytes()]),
                media_type="audio/mpeg",
                headers={"Content-Disposition": "inline; filename=notification.mp3"},
            )

        # Mapeamento de vozes para Kokoro TTS (OpenAI-compatible)
        voice_profiles = {
            "kokoro": os.environ.get("KOKORO_VOICE_DEFAULT", "af_heart"),  # Kokoro default
            "voicebox": os.environ.get("KOKORO_VOICE_DEFAULT", "af_heart"),# Alias
            **lang_cfg["voices"],  # dora (feminina), alex e santa (masculinas) no idioma escolhido
        }

        if selected_voice != "openai" and KOKORO_URL:
            kokoro_voice = voice_profiles.get(selected_voice, selected_voice)

            # Corrigir ortografia, pontuação e acentuação via GPT-OSS antes de enviar ao Kokoro TTS
            text_to_speak = text
            try:
                corr_resp = await llm_client.chat.completions.create(
                    model=LITELLM_MODEL,
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Você é um normalizador de texto para síntese de voz (TTS). "
                                f"Corrija a ortografia, acentuação, pontuação e expanda abreviações {lang_cfg['abbreviations']} do texto em {lang_cfg['name']}. "
                                "NÃO altere a intenção nem adicione saudações ou explicações. Retorne APENAS o texto corrigido."
                            ),
                        },
                        {"role": "user", "content": text},
                    ],
                    temperature=0,
                    max_tokens=1024,
                    timeout=30.0,
                )
                raw_content = corr_resp.choices[0].message.content or ""
                raw_content = re.sub(r'<think>.*?</think>', '', raw_content, flags=re.DOTALL)
                corrected_text = raw_content.strip()
                if corrected_text:
                    print(f"[admin/tts] Texto normalizado via GPT-OSS: {text!r} -> {corrected_text!r}")
                    text_to_speak = corrected_text
            except Exception as e:
                print(f"[admin/tts] Erro ao normalizar texto com GPT-OSS (usando original): {e}")

            # Construir URL do endpoint Kokoro (/v1/audio/speech)
            clean_base = KOKORO_URL.rstrip("/")
            if clean_base.endswith("/v1/audio/speech"):
                speech_url = clean_base
            elif clean_base.endswith("/v1"):
                speech_url = f"{clean_base}/audio/speech"
            else:
                speech_url = f"{clean_base}/v1/audio/speech"

            print(f"[admin/tts] Gerando via Kokoro TTS (voz: {kokoro_voice!r}) em {speech_url} para: {text_to_speak[:40]!r}...")
            try:
                headers = {}
                if KOKORO_TOKEN:
                    headers["Authorization"] = f"Bearer {KOKORO_TOKEN}"

                async with httpx.AsyncClient(timeout=120.0) as client:
                    payload = {
                        "model": "kokoro",
                        "input": text_to_speak,
                        "voice": kokoro_voice,
                        "response_format": "wav",
                    }
                    response = await client.post(speech_url, json=payload, headers=headers)

                    # Fallback para "af_heart" caso a voz especificada não esteja disponível
                    if response.status_code != 200 and kokoro_voice != "af_heart":
                        print(f"[admin/tts] Kokoro erro {response.status_code} para voz {kokoro_voice!r}. Tentando fallback 'af_heart'...")
                        payload["voice"] = "af_heart"
                        response = await client.post(speech_url, json=payload, headers=headers)

                    if response.status_code == 200:
                        audio_bytes = response.content
                        try:
                            cache_path_wav.write_bytes(audio_bytes)
                        except Exception as e:
                            print(f"[admin/tts] Erro ao salvar cache WAV: {e}")

                        return StreamingResponse(
                            iter([audio_bytes]),
                            media_type="audio/wav",
                            headers={"Content-Disposition": "inline; filename=notification.wav"},
                        )
                    else:
                        print(f"[admin/tts] Kokoro erro {response.status_code}: {response.text}")
            except Exception as e:
                print(f"[admin/tts] Falha ao conectar ao Kokoro ({KOKORO_URL}): {e}")

        # SE A VOZ FOR OPENAI (DEFAULT) OU SE VOICEBOX FALHAR
        print(f"[admin/tts] Gerando via OpenAI TTS (Coral) para: {text[:40]!r}...")
        try:
            response = await openai_client.audio.speech.create(
                model="gpt-4o-mini-tts",
                voice="coral",
                input=text,
                instructions=f"Fale em {lang_cfg['name']} com tom profissional.",
                response_format="mp3",
                speed=1.0,
            )
            audio_bytes = response.content
            try:
                cache_path_mp3.write_bytes(audio_bytes)
            except Exception as e:
                print(f"[admin/tts] Erro ao salvar cache MP3: {e}")

            return StreamingResponse(
                iter([audio_bytes]),
                media_type="audio/mpeg",
                headers={"Content-Disposition": "inline; filename=notification.mp3"},
            )
        except Exception as e:
            print(f"[admin/tts] Erro na geração OpenAI TTS: {e}")
            raise HTTPException(status_code=500, detail=f"Erro ao gerar áudio TTS: {e}")


# ---------------------------------------------------------------------------
# Admin - SSE Global Events (notificações em tempo real para dashboards)
# ---------------------------------------------------------------------------

@router.get("/admin/events", dependencies=[require_api_key_or_token])
async def admin_events_sse(request: Request):
    """SSE stream global para dashboards. Emite new_chat quando chega nova conversa."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    admin_broadcast_queues.append(queue)

    async def event_stream():
        try:
            yield format_sse("connected", {"status": "ok"})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield format_sse(event.get("type", "message"), event)
                except asyncio.TimeoutError:
                    yield format_sse("ping", {"ts": datetime.utcnow().isoformat()})
        finally:
            if queue in admin_broadcast_queues:
                admin_broadcast_queues.remove(queue)

    return sse_response(event_stream())


# ---------------------------------------------------------------------------
# Admin - Auditoria de conversas (todas as threads de todos os usuários)
# ---------------------------------------------------------------------------

@router.get("/admin/threads", dependencies=[require_api_key])
async def admin_list_threads(
    page: int = 1,
    limit: int = 20,
    search: str = "",
    auditor_only: bool = False,
):
    """
    Retorna lista paginada de TODAS as threads (admin audit).
    Suporta busca por subject, email ou thread_id.
    """
    offset = (page - 1) * limit
    try:
        threads, total = reports_repo.list_threads_for_audit(search, auditor_only, limit, offset)
    except Exception as e:
        print(f"[admin/threads] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar threads para auditoria.")

    return {
        "threads": threads,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": (total + limit - 1) // limit if limit else 1,
    }
