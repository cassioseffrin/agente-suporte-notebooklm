"""
Backend FastAPI - substitui OpenAI Assistants API
Mantém contrato com o app Flutter existente:
  GET  /createNewThread  → { threadId: str }
  POST /chat             → { content: [str], images: [] }
  GET  /updateNotebooks  → sincroniza notebooks do NotebookLM com tabela agent no Postgres

LLM: GPT-OSS gptoss-reasoning via LiteLLM (query rewrite, subject, FAQ, TTS normalization)
Áudio: OpenAI Whisper (transcrição) + gpt-4o-mini-tts (síntese de voz) como fallback
RAG: notebooklm ask (CLI subprocess / streaming direto)
Resposta: entregue diretamente do NotebookLM sem reescrita
Sessões: isoladas por threadId, histórico em memória

Estrutura:
  application.py  criação do FastAPI (CORS, docs, routers, lifespan)
  core/           config, banco, segurança, clientes LLM, estado em memória, docs
  schemas.py      modelos Pydantic de request
  services/       regras de negócio e integrações (NotebookLM, LLM, FAQ, SSE, CNPJ...)
  routers/        endpoints HTTP agrupados por domínio
  tasks.py        tarefas periódicas em background
"""
