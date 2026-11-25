"""FAQ por thread/agente: gerar a partir de conversas auditadas, status e reset."""

import re
from typing import Optional

from fastapi import APIRouter, HTTPException

from ..core.security import require_api_key
from ..repositories import agents as agents_repo
from ..repositories import threads as threads_repo
from ..schemas import FAQRequest
from ..services.faq import add_faq_source_to_notebook, build_faq_source_title, generate_faq_from_messages

router = APIRouter()


@router.post("/thread/{thread_id}/add-to-faq", dependencies=[require_api_key])
async def add_thread_to_faq(
    thread_id: str,
    request: Optional[FAQRequest] = None,
):
    """
    Gera FAQ a partir das mensagens de uma thread (priorizando correções do auditor)
    e adiciona como source de texto no NotebookLM do agente correspondente.
    O conteúdo FAQ é acumulado na coluna agent.faq_content e a source inteira
    é recriada no NotebookLM a cada adição.
    """
    try:
        data = threads_repo.load_for_faq(thread_id)
    except Exception as e:
        print(f"[add-to-faq] Erro ao buscar dados: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar dados da thread")

    if not data["thread"]:
        raise HTTPException(status_code=404, detail="Thread não encontrada")
    if data["thread"]["faq_added"]:
        raise HTTPException(status_code=409, detail="Esta thread já foi adicionada à FAQ")
    agent_row = data["agent"]
    if not agent_row:
        raise HTTPException(status_code=404, detail="Agente não encontrado para esta thread")
    if not data["has_auditor"]:
        raise HTTPException(
            status_code=400,
            detail="Esta thread não possui interação do auditor. Apenas threads com correções do auditor podem ser adicionadas à FAQ."
        )
    raw_messages = data["messages"]

    # Formatar mensagens para o gerador de FAQ
    messages_for_faq = []
    for m in raw_messages:
        if m["message"].startswith("Thread iniciada:"):
            continue
        if m["origem"] == "usuario":
            role = "user"
        elif m["origem"] == "auditor":
            role = "auditor"
        else:
            role = "assistant"
        messages_for_faq.append({"role": role, "content": m["message"]})

    if not messages_for_faq:
        raise HTTPException(status_code=400, detail="Nenhuma mensagem encontrada na thread")

    # Acumular FAQ no banco de dados (agent.faq_content)
    existing_faq = agent_row["faq_content"] or ""

    # Limpar títulos antigos acumulados
    existing_clean = re.sub(r'#?\s*FAQ\s*-?\s*Perguntas\s*Frequentes\s*', '', existing_faq).strip()

    # Gerar FAQ usando OpenAI (se não for passado texto pronto pelo auditor)
    faq_text = request.faq_text if request and request.faq_text else None
    
    if not faq_text:
        try:
            faq_text = await generate_faq_from_messages(messages_for_faq, existing_clean)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Erro ao gerar FAQ: {e}")

    if not faq_text.strip():
        # Se retornou vazio (ex: era uma dúvida idêntica à que já tem), dizemos que não teve FAQ nova (ou retornamos sucesso com arquivo inalterado)
        print("[add-to-faq] FAQ ignorada pela IA (possível duplicata).")
        # Vamos apenas marcar como true a thread sem falhar.
        faq_text = ""

    if existing_clean:
        raw_full_faq = existing_clean + ("\n\n" + faq_text if faq_text else "")
    else:
        raw_full_faq = faq_text

    # --- Pós-processamento: garantir formatação correta ---
    # Passo 1: Separar "Resposta:" para nova linha quando colado com texto
    # Substitui qualquer "Resposta:" precedido por texto na mesma linha
    formatted = re.sub(r'(\S)\s+Resposta:', r'\1\nResposta:', raw_full_faq)

    # Passo 2: Processar linha a linha e limpar separadores antigos
    clean_lines = []
    for line in formatted.split('\n'):
        stripped = line.strip()
        if not stripped or stripped == "---":
            continue
        # Ignorar títulos residuais
        if re.match(r'^#?\s*FAQ', stripped, re.IGNORECASE):
            continue

        # Se a linha ainda contém AMBOS Pergunta: e Resposta:, dividir
        if 'Pergunta:' in stripped and 'Resposta:' in stripped:
            idx = stripped.index('Resposta:')
            pergunta_part = stripped[:idx].strip()
            resposta_part = stripped[idx:].strip()
            if clean_lines:
                clean_lines.append("")
                clean_lines.append("")
            clean_lines.append(pergunta_part)
            clean_lines.append(resposta_part)
        elif stripped.lower().startswith("pergunta:") or stripped.startswith("## "):
            if clean_lines:
                clean_lines.append("")
                clean_lines.append("")
            clean_lines.append(stripped)
        else:
            clean_lines.append(stripped)

    full_faq = "\n".join(clean_lines)

    # Salvar FAQ acumulada no banco
    try:
        agents_repo.save_faq(agent_row["agent_id"], full_faq, thread_id)
    except Exception as e:
        print(f"[add-to-faq] Erro ao salvar FAQ no banco: {e}")
        raise HTTPException(status_code=500, detail="Erro ao salvar FAQ")

    # Recriar source no NotebookLM (deleta antigas + cria única nova)
    agent_notebook_id = agent_row["agent_id"]
    agent_profile = agent_row.get("notebooklm_profile", "default")
    faq_title = build_faq_source_title(agent_row["agent_title"])

    add_result = await add_faq_source_to_notebook(agent_notebook_id, faq_title, full_faq, profile=agent_profile)

    if not add_result["success"]:
        print(f"[add-to-faq] Falha ao adicionar source ao NotebookLM: {add_result.get('error')}")

    return {
        "status": "ok",
        "thread_id": thread_id,
        "agent_name": agent_row["agent_name"],
        "agent_title": agent_row["agent_title"],
        "faq_source_title": faq_title,
        "faq_generated": faq_text,
        "notebook_result": add_result,
    }


@router.get("/thread/{thread_id}/faq-status", dependencies=[require_api_key])
async def get_faq_status(thread_id: str):
    """Retorna se uma thread já foi adicionada à FAQ e se tem interação do auditor."""
    try:
        row = threads_repo.get_faq_status(thread_id)
    except Exception as e:
        print(f"[faq-status] Erro: {e}")
        raise HTTPException(status_code=500, detail="Erro ao buscar status")
    if not row:
        raise HTTPException(status_code=404, detail="Thread não encontrada")
    return {
        "thread_id": thread_id,
        "faq_added": row["faq_added"] or False,
        "has_auditor": row["has_auditor"],
    }


@router.post("/agent/{agent_id}/reset-faq", dependencies=[require_api_key])
async def reset_agent_faq(agent_id: str):
    """Limpa a FAQ acumulada de um agente e reseta o flag faq_added em todas as threads."""
    try:
        agents_repo.reset_faq(agent_id)
    except Exception as e:
        print(f"[reset-faq] Erro: {e}")
        raise HTTPException(status_code=500, detail=f"Erro ao resetar FAQ: {e}")
    return {"status": "ok", "agent_id": agent_id, "message": "FAQ resetada com sucesso"}
