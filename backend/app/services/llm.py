"""Tarefas de LLM (GPT-OSS via LiteLLM): reescrita de consulta e geração de assunto da thread."""

import re

from ..core.clients import llm_client
from ..core.config import HISTORY_LIMIT, LITELLM_MODEL
from ..core.state import sessions
from ..repositories import threads as threads_repo
from .realtime import broadcast_thread_update

# Prompt exclusivo para reescrita de consulta - NÃO responde ao usuário,
# apenas produz uma pergunta autocontida para ser enviada ao NotebookLM.
QUERY_REWRITE_PROMPT = """
Você é um assistente especializado em preparar consultas para um sistema de busca em manuais.

Sua ÚNICA tarefa é reescrever a última pergunta do usuário em uma consulta AUTOCONTIDA e ESPECÍFICA,
incorporando o contexto necessário do histórico da conversa quando a pergunta for vaga, incompleta
ou fizer referência a algo mencionado antes (ex: "isso", "o passo 2", "aquele campo", "pode detalhar?").

REGRAS OBRIGATÓRIAS:
1. Retorne APENAS a pergunta reescrita - sem explicações, sem prefixos, sem aspas.
2. Se a pergunta já for clara e autocontida, retorne-a exatamente como está.
3. A pergunta reescrita deve ser em português do Brasil.
4. Jamais invente informações - use somente o que está no histórico fornecido.
5. A pergunta deve ser objetiva e adequada para busca em manuais técnicos.
6. Se houver uma [CORREÇÃO DO SUPORTE HUMANO] no histórico, incorpore essa correção como fato verdadeiro na reescrita da consulta.
7. A saída deve SEMPRE ser uma PERGUNTA pedindo informação/orientação (ex: "Como...?", "Qual o passo a passo para...?",
   "O que é...?"). NUNCA escreva uma ordem ou instrução no imperativo (ex: "Realize...", "Faça...", "Cadastre..."),
   pois o sistema de busca apenas consulta manuais e não executa ações no sistema do usuário.
8. Se a mensagem do usuário for uma confirmação curta ("sim", "quero", "pode ser", "ok", "por favor", "manda") em resposta
   a uma oferta ou pergunta do ASSISTANT (ex: "gostaria de ver o passo a passo de X?"), reescreva como a pergunta
   sobre o assunto oferecido, pedindo a explicação/passo a passo de X.

EXEMPLOS:
- Histórico: ASSISTANT: "...Gostaria de ver o passo a passo da rotina de Conferência e Ajuste de Estoque?"
  Pergunta: "Sim"
  Saída: Qual o passo a passo da rotina de Conferência e Ajuste de Estoque para realizar a contagem física e o lançamento de acertos de saldo?
- Histórico: ASSISTANT: "...Deseja saber como configurar a impressora fiscal?"
  Pergunta: "quero"
  Saída: Como configurar a impressora fiscal no sistema?
- Histórico: ASSISTANT: explicou a emissão de nota fiscal em 5 passos.
  Pergunta: "pode detalhar o passo 3?"
  Saída: Como funciona em detalhes o passo 3 da emissão de nota fiscal (<descrição do passo 3 conforme o histórico>)?"""


async def rewrite_query_with_context(thread_id: str, user_message: str) -> str:
    """Usa o OpenAI + histórico da thread para expandir perguntas ambíguas
    em consultas autocontidas antes de enviar ao NotebookLM.
    Retorna a pergunta original se não houver histórico ou se já for clara."""
    history = sessions[thread_id][-HISTORY_LIMIT:]

    # Sem histórico = pergunta já é autocontida, não precisa reescrever
    if not history:
        return user_message

    # Formata o histórico recente como contexto para o rewriter
    history_text = "\n".join(
        f"{msg['role'].upper()}: {msg['content']}"
        for msg in history
    )

    try:
        result = await llm_client.chat.completions.create(
            model=LITELLM_MODEL,
            max_tokens=512,
            temperature=0,
            timeout=60.0,
            messages=[
                {"role": "system", "content": QUERY_REWRITE_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"[HISTÓRICO DA CONVERSA]\n{history_text}\n\n"
                        f"[PERGUNTA ATUAL DO USUÁRIO]\n{user_message}\n\n"
                        f"Reescreva a pergunta atual de forma autocontida:"
                    )
                }
            ]
        )
        raw_content = result.choices[0].message.content or ""
        raw_content = re.sub(r'<think>.*?</think>', '', raw_content, flags=re.DOTALL)
        rewritten = raw_content.strip() if raw_content else user_message
        if rewritten and rewritten != user_message:
            print(f"[query-rewrite] original: {user_message!r}")
            print(f"[query-rewrite] reescrita: {rewritten!r}")
        return rewritten or user_message

    except Exception as e:
        print(f"[query-rewrite] erro (usando original): {e}")
        return user_message


async def generate_and_update_subject(thread_id: str, user_message: str, assistant_message: str):
    """Gera um subject curto baseado na primeira mensagem e salva no banco."""
    user_msg_truncated = user_message[:300]
    assistant_msg_truncated = assistant_message[:300]
    
    prompt = (
        "Gere um título conciso (máximo 60 caracteres) em português do Brasil para a seguinte interação de suporte. "
        "Retorne APENAS o título, sem aspas, sem pontuação final e sem explicações.\n\n"
        f"Usuário: {user_msg_truncated}\n"
        f"Assistente: {assistant_msg_truncated}"
    )
    try:
        response = await llm_client.chat.completions.create(
            model=LITELLM_MODEL,
            max_tokens=512,
            temperature=0.3,
            timeout=30.0,
            messages=[{"role": "user", "content": prompt}]
        )
        msg = response.choices[0].message
        raw_content = msg.content or ""
        
        # Remover tags de raciocínio se presentes (<think>...</think>)
        raw_content = re.sub(r'<think>.*?</think>', '', raw_content, flags=re.DOTALL)
        
        # Limpar aspas e espaços
        new_subject = raw_content.strip().strip('"\'`')
        if not new_subject:
            new_subject = "Nova conversa"
        else:
            new_subject = new_subject[:200]
        
        print(f"[subject thread] Novo assunto gerado para {thread_id}: {new_subject!r}")

        threads_repo.set_subject(thread_id, new_subject)

        broadcast_thread_update(thread_id)
    except Exception as e:
        print(f"[subject thread] Erro ao compor subject automatico: {e}")
