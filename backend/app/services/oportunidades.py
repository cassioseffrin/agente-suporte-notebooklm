"""
Detecção de oportunidades comerciais nas conversas (não bloqueante).

A cada mensagem do usuário, `agendar_analise(thread_id)` agenda em background a leitura das
últimas mensagens da conversa pelo LLM do roteador (ROTEADOR_LLM_MODEL, ex.: qwen3-8b),
comparando com o portfólio de produtos (manuais/portfolio_produtos.md). Oportunidades novas
são gravadas na tabela `oportunidade` e transmitidas aos dashboards pelo SSE /admin/events
(evento `new_opportunity`), consumido pela página Comercial.

Por conversa roda no máximo uma análise a cada OPORTUNIDADE_INTERVALO_SEG segundos; mensagens
que chegam durante o intervalo são incluídas na próxima análise (debounce com execução final).
"""

import asyncio
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..core.config import PROJECT_ROOT
from ..core.utils import run_in_thread
from ..repositories import oportunidades as repo
from .realtime import broadcast_admin_event
from .rota_dados import ROTEADOR_LLM_MODEL, roteador_client

OPORTUNIDADE_ATIVA          = os.environ.get("OPORTUNIDADE_ATIVA", "true").lower() in ("1", "true", "sim", "yes")
OPORTUNIDADE_INTERVALO_SEG  = float(os.environ.get("OPORTUNIDADE_INTERVALO_SEG", "30"))
OPORTUNIDADE_HISTORICO      = int(os.environ.get("OPORTUNIDADE_HISTORICO", "10"))
OPORTUNIDADE_CONFIANCA_MIN  = float(os.environ.get("OPORTUNIDADE_CONFIANCA_MIN", "0.6"))
OPORTUNIDADE_MAX_CONCORRENCIA = int(os.environ.get("OPORTUNIDADE_MAX_CONCORRENCIA", "2"))
OPORTUNIDADE_LLM_MODEL      = os.environ.get("OPORTUNIDADE_LLM_MODEL", ROTEADOR_LLM_MODEL)
PORTFOLIO_MD_PATH           = Path(os.environ.get("PORTFOLIO_MD_PATH", PROJECT_ROOT / "manuais" / "portfolio_produtos.md"))

ROTULOS = {"usuario": "CLIENTE", "agente": "ASSISTENTE IA", "auditor": "ATENDENTE HUMANO"}

# ---------------------------------------------------------------------------
# Catálogo compacto extraído do portfólio em Markdown
# ---------------------------------------------------------------------------

_catalogo_cache: dict[str, Any] = {"mtime": None, "produtos": [], "texto": ""}


def carregar_catalogo() -> tuple[list[dict], str]:
    """Lê o portfólio (recarrega se o arquivo mudar) e devolve (produtos, texto compacto para o prompt)."""
    try:
        mtime = PORTFOLIO_MD_PATH.stat().st_mtime
    except OSError:
        print(f"[OPORTUNIDADE] Portfólio não encontrado em {PORTFOLIO_MD_PATH}")
        return [], ""
    if _catalogo_cache["mtime"] == mtime:
        return _catalogo_cache["produtos"], _catalogo_cache["texto"]

    md = PORTFOLIO_MD_PATH.read_text(encoding="utf-8")
    produtos = []
    for bloco in re.split(r"^## Produto: ", md, flags=re.M)[1:]:
        nome = bloco.split("\n", 1)[0].strip()
        pid = re.search(r"\*\*ID:\*\* `([^`]+)`", bloco)
        url = re.search(r"\*\*URL:\*\* (\S+)", bloco)
        if not pid:
            continue
        titulos = [t.strip() for t in re.findall(r"^#{3,4} (.+)$", bloco, flags=re.M)]
        paragrafos = [p.strip() for p in re.split(r"\n\s*\n", bloco)
                      if p.strip() and not p.lstrip().startswith(("#", "-", "**"))]
        resumo = " ".join(paragrafos[:2])[:400]
        produtos.append({
            "id": pid.group(1),
            "nome": nome,
            "url": url.group(1) if url else "",
            "descricao": f"{titulos[0] if titulos else nome}. {resumo}",
            "recursos": [t for t in titulos[1:] if len(t) < 80][:8],
        })

    linhas = []
    for p in produtos:
        linhas.append(f"- id={p['id']} | {p['nome']} | {p['url']}\n  {p['descricao']}\n"
                      f"  Recursos: {'; '.join(p['recursos'])}")
    texto = "\n".join(linhas)
    _catalogo_cache.update(mtime=mtime, produtos=produtos, texto=texto)
    print(f"[OPORTUNIDADE] Portfólio carregado: {len(produtos)} produtos ({len(texto)} chars no prompt)")
    return produtos, texto


# ---------------------------------------------------------------------------
# Prompt e tool calling
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """Você é um analista comercial da Arpa Sistemas (software de gestão para pequenas empresas).
Você recebe o trecho final de uma conversa de SUPORTE entre um CLIENTE e o assistente de IA (às vezes um atendente humano)
e o PORTFÓLIO de produtos da Arpa. Sua tarefa é identificar OPORTUNIDADES DE NEGÓCIO: momentos em que o cliente
demonstra uma necessidade, dor, limitação ou interesse que um produto do portfólio resolve.

Registre uma oportunidade somente quando houver sinal concreto na fala do CLIENTE, por exemplo:
- pede ou pergunta por um recurso que é um produto/módulo adicional do portfólio;
- relata um problema que um produto resolve (ex.: venda perdida quando a internet cai -> PDV Offline;
  erro de digitação na maquininha -> Arpag/TEF; inadimplência -> Agenda de Cobrança; perda de dados -> Backup em Nuvem);
- demonstra interesse em contratar, ampliar, preço, demonstração, novo segmento ou nova filial.

NÃO registre:
- dúvidas de uso de um recurso que o cliente claramente já possui;
- saudações, agradecimentos, reclamações genéricas sem relação com um produto;
- produtos que já estão na lista "JÁ REGISTRADAS".

Use apenas ids do portfólio. `confianca` vai de 0 a 1 (>= 0.8 só com sinal explícito).
`trecho` deve ser uma citação curta e literal da fala do cliente. `motivo` explica em 1-2 frases, em português,
para o vendedor, por que o produto atende o cliente.
Se não houver oportunidade, chame a ferramenta com a lista vazia. /no_think"""


def _tools(ids: list[str]) -> list[dict]:
    return [{
        "type": "function",
        "function": {
            "name": "registrar_oportunidades",
            "description": "Registra as oportunidades comerciais encontradas na conversa (lista vazia se nenhuma).",
            "parameters": {
                "type": "object",
                "properties": {
                    "oportunidades": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "produto_id": {"type": "string", "enum": ids},
                                "motivo":     {"type": "string"},
                                "trecho":     {"type": "string"},
                                "confianca":  {"type": "number"},
                            },
                            "required": ["produto_id", "trecho", "motivo", "confianca"],
                        },
                    },
                },
                "required": ["oportunidades"],
            },
        },
    }]


def _parse(message) -> list[dict]:
    """Lista de oportunidades do tool call (ou de um JSON solto no content)."""
    raw = None
    if getattr(message, "tool_calls", None):
        raw = message.tool_calls[0].function.arguments
    elif message.content:
        content = re.sub(r"<think>.*?</think>", "", message.content, flags=re.DOTALL)
        m = re.search(r"\{.*\}", content, re.DOTALL)
        raw = m.group(0) if m else None
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    itens = data.get("oportunidades") if isinstance(data, dict) else None
    return [i for i in itens if isinstance(i, dict)] if isinstance(itens, list) else []


def serializar(row: Optional[dict]) -> Optional[dict]:
    """Converte datetimes para ISO (o SSE e o JSON da API não serializam datetime)."""
    if not row:
        return row
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(row).items()}


# ---------------------------------------------------------------------------
# Análise
# ---------------------------------------------------------------------------

_semaforo: Optional[asyncio.Semaphore] = None


def _sem() -> asyncio.Semaphore:
    global _semaforo
    if _semaforo is None:
        _semaforo = asyncio.Semaphore(OPORTUNIDADE_MAX_CONCORRENCIA)
    return _semaforo


async def analisar_conversa(thread_id: str) -> list[dict]:
    """Analisa a conversa, grava as oportunidades novas e as transmite via SSE. Retorna as gravadas."""
    produtos, catalogo = carregar_catalogo()
    if not produtos:
        return []
    por_id = {p["id"]: p for p in produtos}

    msgs = await run_in_thread(repo.mensagens_recentes, thread_id, OPORTUNIDADE_HISTORICO)
    if not any(m["origem"] == "usuario" for m in msgs):
        return []
    ja = await run_in_thread(repo.produtos_da_thread, thread_id)
    if len(ja) >= len(por_id):
        return []

    conversa = "\n".join(
        f"{ROTULOS.get(m['origem'], m['origem'].upper())}: {(m['message'] or '')[:600]}" for m in msgs
    )
    ja_txt = ", ".join(sorted(ja)) or "nenhuma"
    user_prompt = (f"PORTFÓLIO:\n{catalogo}\n\nJÁ REGISTRADAS nesta conversa: {ja_txt}\n\n"
                   f"CONVERSA (mais recente por último):\n{conversa}")

    async with _sem():
        resp = await roteador_client.chat.completions.create(
            model=OPORTUNIDADE_LLM_MODEL,
            temperature=0,
            max_tokens=600,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_prompt}],
            tools=_tools(list(por_id)),
            tool_choice={"type": "function", "function": {"name": "registrar_oportunidades"}},
            timeout=45,
        )
    candidatas = _parse(resp.choices[0].message)

    gravadas = []
    for c in candidatas:
        pid = str(c.get("produto_id") or "").strip()
        try:
            conf = max(0.0, min(1.0, float(c.get("confianca") or 0)))
        except (TypeError, ValueError):
            conf = 0.0
        if pid not in por_id or pid in ja or conf < OPORTUNIDADE_CONFIANCA_MIN:
            continue
        p = por_id[pid]
        row = await run_in_thread(
            repo.inserir, thread_id, pid, p["nome"], p["url"],
            str(c.get("motivo") or "")[:1000], str(c.get("trecho") or "")[:500], conf,
        )
        if row:
            ja.add(pid)
            op = serializar(row)
            gravadas.append(op)
            broadcast_admin_event({"type": "new_opportunity", "oportunidade": op})

    print(f"[OPORTUNIDADE] Thread {thread_id}: {len(candidatas)} candidata(s), {len(gravadas)} nova(s) "
          f"{[g['produto_id'] for g in gravadas]}")
    return gravadas


# ---------------------------------------------------------------------------
# Agendamento não bloqueante (intervalo mínimo por conversa)
# ---------------------------------------------------------------------------

_estado: dict[str, dict] = {}  # thread_id -> {"ultima": ts, "task": Task, "pendente": bool}


def _limpar_estado():
    limite = time.time() - 3600
    for tid in [t for t, s in _estado.items() if s["ultima"] < limite and (not s["task"] or s["task"].done())]:
        _estado.pop(tid, None)


async def _executar(thread_id: str):
    st = _estado[thread_id]
    while True:
        espera = st["ultima"] + OPORTUNIDADE_INTERVALO_SEG - time.time()
        if espera > 0:
            await asyncio.sleep(espera)
        st["pendente"] = False  # mensagens que chegaram até aqui entram nesta análise
        st["ultima"] = time.time()
        try:
            await analisar_conversa(thread_id)
        except Exception as e:  # nunca afeta o chat
            print(f"[OPORTUNIDADE] Thread {thread_id} erro na análise: {e}")
        if not st["pendente"]:
            break


def agendar_analise(thread_id: str) -> None:
    """Fire-and-forget: agenda a análise comercial da conversa. Nunca bloqueia nem lança exceção."""
    if not (OPORTUNIDADE_ATIVA and roteador_client and thread_id):
        return
    try:
        if len(_estado) > 500:
            _limpar_estado()
        st = _estado.setdefault(thread_id, {"ultima": 0.0, "task": None, "pendente": False})
        if st["task"] and not st["task"].done():
            st["pendente"] = True
            return
        st["task"] = asyncio.create_task(_executar(thread_id))
    except Exception as e:
        print(f"[OPORTUNIDADE] Falha ao agendar análise da thread {thread_id}: {e}")
