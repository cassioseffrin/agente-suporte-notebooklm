"""Geração de FAQ a partir de conversas auditadas e sincronização como source no NotebookLM."""

import asyncio
import json
import re
import tempfile
from pathlib import Path

from ..core.clients import llm_client
from ..core.config import LITELLM_MODEL
from .notebooklm import get_notebooklm_cmd

FAQ_GENERATION_PROMPT = """
Você é um especialista em criar FAQs para suporte técnico.

Sua tarefa é analisar a conversa abaixo entre um USUÁRIO, um ASSISTENTE (IA) e um AUDITOR (suporte humano que corrigiu a IA).

REGRAS CRÍTICAS:
1. Gere FAQ APENAS com base nas CORREÇÕES DO AUDITOR. O auditor é a ÚNICA fonte de verdade.
2. Se o AUDITOR corrigiu a IA, a RESPOSTA da FAQ deve ser baseada EXCLUSIVAMENTE no que o AUDITOR disse, IGNORANDO a resposta original da IA.
3. A PERGUNTA deve ser a dúvida original do usuário, reescrita de forma clara e genérica.
4. NÃO gere FAQ para tópicos onde o auditor NÃO interveio. Se a IA respondeu sozinha sem correção do auditor, IGNORE esse trecho.
5. NÃO gere respostas genéricas como "consulte o suporte" ou "entre em contato". Se a única informação é essa, NÃO inclua na FAQ.
6. Respostas devem ser OBJETIVAS, DIRETAS e com conteúdo ÚTIL e ACIONÁVEL.
7. Se a conversa cobre múltiplos tópicos corrigidos pelo auditor, gere múltiplos pares Pergunta/Resposta.
8. NÃO inclua informações pessoais do usuário (nome, email, etc).
9. Se o auditor apenas confirmou a resposta da IA sem adicionar informação nova, use a resposta combinada.
10. NÃO gere perguntas META sobre o próprio suporte ou processos internos. Exemplos de perguntas IRRELEVANTES que devem ser IGNORADAS:
    - "A documentação está sendo atualizada?"
    - "O suporte vai melhorar?"
    - "A IA vai ser corrigida?"
    - "Vocês estão revisando a documentação?"
    Foque APENAS em perguntas técnicas sobre o PRODUTO/SISTEMA que ajudem outros usuários.
11. EVITAR DUPLICATAS: Se a [FAQ ATUAL] já tiver a MESMA correção/informação que o auditor deu (mesmo sentido/resposta analóga), NÃO gere um novo par. Simplesmente IGNORE. Só gere a FAQ se for algo novo, ou uma informação complementar não coberta.

FORMATO OBRIGATÓRIO (Resposta SEMPRE em nova linha, 2 linhas em branco entre pares):

Pergunta: [pergunta clara e genérica]
Resposta: [resposta baseada EXCLUSIVAMENTE na correção do auditor]


Pergunta: [outra pergunta, se aplicável]
Resposta: [resposta correspondente]
"""


async def generate_faq_from_messages(messages_data: list[dict], existing_faq: str = "") -> str:
    """
    Usa OpenAI para transformar mensagens de um chat em pares FAQ.
    Prioriza correções do auditor sobre respostas da IA.
    Evita duplicar informações caso existing_faq seja passado.
    """
    # Formatar conversa para o prompt
    conversation_lines = []
    for m in messages_data:
        if m["role"] == "user":
            conversation_lines.append(f"USUÁRIO: {m['content']}")
        elif m["role"] == "assistant":
            conversation_lines.append(f"ASSISTENTE (IA): {m['content']}")
        elif m["role"] == "auditor":
            conversation_lines.append(f"AUDITOR (CORREÇÃO HUMANA): {m['content']}")

    conversation_text = "\n\n".join(conversation_lines)
    
    user_content = ""
    if existing_faq.strip():
        user_content += f"[FAQ ATUAL]\n{existing_faq}\n\n"
        
    user_content += f"[CONVERSA]\n{conversation_text}\n\n"
    user_content += f"Gere os pares Pergunta/Resposta para a FAQ se não for duplicado:"

    try:
        result = await llm_client.chat.completions.create(
            model=LITELLM_MODEL,
            max_tokens=4096,
            temperature=0.2,
            timeout=120.0,
            messages=[
                {"role": "system", "content": FAQ_GENERATION_PROMPT},
                {
                    "role": "user",
                    "content": user_content
                }
            ]
        )
        raw_content = result.choices[0].message.content
        return raw_content.strip() if raw_content else ""
    except Exception as e:
        print(f"[faq] Erro ao gerar FAQ com GPT-OSS: {e}")
        raise


def build_faq_source_title(agent_title: str) -> str:
    """Gera o título padronizado da source FAQ: FAQ_NOME_DO_NOTEBOOK
    Ex: agent_title='Sistema Control' -> 'FAQ_SISTEMA_CONTROL'
    """
    # Remove caracteres especiais, substitui espaços por underscore, uppercase
    clean = re.sub(r'[^a-zA-Z0-9\s]', '', agent_title)
    clean = re.sub(r'\s+', '_', clean.strip()).upper()
    return f"FAQ_{clean}"


async def _delete_faq_sources(notebook_id: str, faq_title: str, profile: str = "default"):
    """
    Deleta TODAS as sources cujo título contenha 'FAQ' ou 'faq' no notebook.
    Isso garante limpeza de sources duplicados criados anteriormente.
    """
    try:
        cmd = get_notebooklm_cmd(profile, "source", "list", "-n", notebook_id, "--json")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
        if proc.returncode != 0:
            return

        sources = json.loads(stdout.decode())
        if isinstance(sources, dict):
            sources = sources.get("sources", [])

        for s in sources:
            s_title = s.get("title", "")
            source_id = s.get("id", "")
            # Deletar qualquer source que tenha FAQ no título OU que seja o arquivo antigo faq_*.txt
            if source_id and ("faq" in s_title.lower() or s_title == faq_title):
                try:
                    cmd_del = get_notebooklm_cmd(profile, "source", "delete", source_id, "-n", notebook_id, "-y")
                    proc_del = await asyncio.create_subprocess_exec(
                        *cmd_del,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(proc_del.communicate(), timeout=30)
                    print(f"[faq] Source deletada: '{s_title}' ({source_id[:8]}...)")
                except Exception as e:
                    print(f"[faq] Erro ao deletar source {source_id[:8]}: {e}")
    except Exception as e:
        print(f"[faq] Erro ao listar/deletar sources: {e}")


async def add_faq_source_to_notebook(notebook_id: str, faq_title: str, full_faq_content: str, profile: str = "default") -> dict:
    """
    Deleta todas as sources FAQ antigas e adiciona UMA ÚNICA source com o conteúdo
    completo da FAQ acumulada. O arquivo temporário recebe o nome do título para
    que o NotebookLM mostre o nome correto.
    """

    # 1. Deletar qualquer source FAQ existente
    await _delete_faq_sources(notebook_id, faq_title, profile=profile)

    # 2. Criar arquivo temporário com o NOME CORRETO (NotebookLM usa o filename como título)
    tmp_dir = Path(tempfile.gettempdir()) / "notebooklm_faq"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    faq_file = tmp_dir / f"{faq_title}.md"
    faq_file.write_text(full_faq_content, encoding="utf-8")

    # 3. Adicionar source
    try:
        cmd = get_notebooklm_cmd(profile, "source", "add", str(faq_file), "-n", notebook_id, "--json")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)

        if proc.returncode == 0:
            result = json.loads(stdout.decode()) if stdout else {}
            print(f"[faq] Source '{faq_title}' adicionado ao notebook {notebook_id} (profile={profile})")
            return {"success": True, "result": result}
        else:
            err = stderr.decode()[:500]
            print(f"[faq] Erro ao adicionar source: {err}")
            return {"success": False, "error": err}
    except asyncio.TimeoutError:
        return {"success": False, "error": "Timeout ao adicionar source"}
    except Exception as e:
        return {"success": False, "error": str(e)}
    finally:
        try:
            faq_file.unlink(missing_ok=True)
        except:
            pass
