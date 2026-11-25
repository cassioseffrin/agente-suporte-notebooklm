"""Clientes de LLM compartilhados."""

from openai import AsyncOpenAI

from .config import LITELLM_API_KEY, LITELLM_API_BASE, OPENAI_API_KEY

# Cliente LLM principal (GPT-OSS via LiteLLM - compatível com OpenAI API)
llm_client = AsyncOpenAI(
    api_key=LITELLM_API_KEY,
    base_url=LITELLM_API_BASE,
)

# Cliente OpenAI original - mantido APENAS para áudio (Whisper + TTS)
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
