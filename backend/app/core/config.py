"""
Configuração da aplicação: variáveis de ambiente, caminhos e constantes.

Importar este módulo carrega o .env (load_dotenv), por isso ele deve ser importado
antes de qualquer módulo que leia os.environ no import (ex.: services.rota_dados).
"""

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# backend/ (onde ficam .env, auth_manager.py e roteador_config.json) e raiz do projeto (venv/)
BACKEND_DIR  = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_DIR.parent

# ---------------------------------------------------------------------------
# Config - via variáveis de ambiente
# ---------------------------------------------------------------------------

OPENAI_API_KEY         = os.environ.get("OPENAI_API_KEY", "")
BACKEND_API_KEY        = os.environ.get("BACKEND_API_KEY", "")
VOICEBOX_URL           = os.environ.get("VOICEBOX_URL", "")
KOKORO_URL             = os.environ.get("KOKORO_URL", VOICEBOX_URL or "https://tts.arpasistemas.com.br")
KOKORO_TOKEN           = os.environ.get("KOKORO_TOKEN", "")
# STT local: whisper.cpp no DGX Spark (rota compatível OpenAI /v1/audio/transcriptions).
# Mesmo esquema de API key do nginx do Kokoro; por padrão usa o mesmo token.
STT_URL                = os.environ.get("STT_URL", "https://stt.arpasistemas.com.br")
STT_TOKEN              = os.environ.get("STT_TOKEN", KOKORO_TOKEN)

# Atendimento humano (Canal Aberto Bitrix24) — ver manuais/guia-widget-arpa.md
# CHAVE_ASSINATURA: fornecida pela ARPA, igual para todos os sistemas.
# SEGREDO_HASH_<SISTEMA>: um por sistema (openssl rand -hex 32); trocar zera o histórico do Bitrix.
CHAVE_ASSINATURA       = os.environ.get("CHAVE_ASSINATURA", "")
SEGREDO_HASH_POR_SISTEMA = {
    "Control": os.environ.get("SEGREDO_HASH_CONTROL", ""),
    "Vimbo":   os.environ.get("SEGREDO_HASH_VIMBO", ""),
}
BITRIX_LOADER_URL      = os.environ.get(
    "BITRIX_LOADER_URL",
    "https://cdn.bitrix24.com.br/b19913083/crm/site_button/loader_7_y7l8t9.js",
)

# GPT-OSS via LiteLLM (DGX Spark)
LITELLM_API_BASE       = os.environ.get("LITELLM_API_BASE", "https://apiai.arpasistemas.com.br/v1")
LITELLM_API_KEY        = os.environ.get("LITELLM_API_KEY", "")
LITELLM_MODEL          = os.environ.get("LITELLM_MODEL", "gptoss-reasoning")

HISTORY_LIMIT      = 10   # últimas N mensagens enviadas ao OpenAI (5 turnos)
NOTEBOOKLM_TIMEOUT = 300


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

DB_HOST   = os.environ.get("DB_HOST",   "192.168.50.21")
DB_PORT   = os.environ.get("DB_PORT",   "5432")
DB_NAME   = os.environ.get("DB_NAME",   "agente_suporte")
DB_USER   = os.environ.get("DB_USER",   "postgres")
DB_PASS   = os.environ.get("DB_PASS")   # obrigatório: segredo não fica no código

if DB_PASS is None:
    print("[config] AVISO: DB_PASS não definido no ambiente/.env — a conexão com o banco vai falhar.")
    DB_PASS = ""

# Pool de conexões: DB_POOL_MIN conexões ficam abertas e reaproveitadas; picos até
# DB_POOL_MAX saem do pool e, acima disso, usam conexões avulsas (abre/fecha).
DB_POOL_MIN = int(os.environ.get("DB_POOL_MIN", "5"))
DB_POOL_MAX = int(os.environ.get("DB_POOL_MAX", "20"))


# ---------------------------------------------------------------------------
# Estado em memória
# ---------------------------------------------------------------------------

PRESENCE_TIMEOUT = 30  # segundos sem heartbeat = offline

SESSION_TTL              = 7200  # segundos sem atividade até a sessão em memória ser descartada (2h)
SESSION_CLEANUP_INTERVAL = 3600  # intervalo da limpeza periódica (1h)


# TTS cache directory
TTS_CACHE_DIR = Path("/tmp/tts_cache")
TTS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
