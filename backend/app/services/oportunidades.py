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
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..core.config import PROJECT_ROOT
from ..core.utils import run_in_thread
from ..repositories import oportunidades as repo
from ..repositories import portfolio as portfolio_repo
from .realtime import broadcast_admin_event
from .rota_dados import ROTEADOR_LLM_MODEL, roteador_client

OPORTUNIDADE_ATIVA          = os.environ.get("OPORTUNIDADE_ATIVA", "true").lower() in ("1", "true", "sim", "yes")
OPORTUNIDADE_INTERVALO_SEG  = float(os.environ.get("OPORTUNIDADE_INTERVALO_SEG", "30"))
OPORTUNIDADE_HISTORICO      = int(os.environ.get("OPORTUNIDADE_HISTORICO", "10"))
# Limiar aplicado à pontuação final = confiança do LLM × peso do tipo de sinal (SINAL_PESOS)
OPORTUNIDADE_CONFIANCA_MIN  = float(os.environ.get("OPORTUNIDADE_CONFIANCA_MIN", "0.7"))
OPORTUNIDADE_MAX_CONCORRENCIA = int(os.environ.get("OPORTUNIDADE_MAX_CONCORRENCIA", "2"))
OPORTUNIDADE_LLM_MODEL      = os.environ.get("OPORTUNIDADE_LLM_MODEL", ROTEADOR_LLM_MODEL)
PORTFOLIO_MD_PATH           = Path(os.environ.get("PORTFOLIO_MD_PATH", PROJECT_ROOT / "manuais" / "portfolio_produtos.md"))

# Produtos que o cliente JÁ USA, deduzidos do agente da conversa (nome + título do agente).
# Nunca viram oportunidade. Regex sobre o texto normalizado (minúsculo, sem acento).
# "control" cobre CONTROL, CONTROLOLD, Interno - Control / PDV, Pratto Control...
PRODUTOS_POR_AGENTE_REGRAS: list[tuple[str, list[str]]] = [
    (r"\bcontrol\b",            ["sistemacontrol"]),
    (r"\bpdv\b",                ["sistemacontrol"]),   # PDV Varejo / Control PDV fazem parte do Control
    (r"\bpratto\b",             ["pratto"]),
    (r"\barpag\b",              ["arpag"]),
    (r"\bsmart\b",              ["SMART"]),
    (r"\b(os|ordem de servico)\b", ["ordemdeservico"]),
]
# Override/complemento por agente (name exato), ex.: {"DIBEM": ["sistemacontrol", "TEF"]}
try:
    PRODUTOS_POR_AGENTE_EXTRA: dict[str, list[str]] = json.loads(os.environ.get("OPORTUNIDADE_PRODUTOS_POR_AGENTE", "{}") or "{}")
except ValueError:
    print("[OPORTUNIDADE] OPORTUNIDADE_PRODUTOS_POR_AGENTE inválido (JSON); ignorado")
    PRODUTOS_POR_AGENTE_EXTRA = {}


def _normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFD", texto or "")
    t = "".join(c for c in t if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def produtos_do_agente(agente: Optional[dict], produtos: list[dict]) -> set[str]:
    """IDs de produto que o cliente já possui, a partir do agente que o atende."""
    if not agente:
        return set()
    name, title = agente.get("name") or "", agente.get("title") or ""
    texto = _normalizar(f"{name} {title}")
    ids = {p["id"] for p in produtos}
    ja = set(PRODUTOS_POR_AGENTE_EXTRA.get(name, []))
    for padrao, pids in PRODUTOS_POR_AGENTE_REGRAS:
        if re.search(padrao, texto):
            ja.update(pids)
    # Genérico: produto cujo nome ou id aparece no nome/título do agente (cobre produtos novos)
    for p in produtos:
        for chave in (_normalizar(p["nome"]), _normalizar(p["id"])):
            if len(chave) >= 4 and re.search(rf"\b{re.escape(chave)}\b", texto):
                ja.add(p["id"])
    return ja & ids


ROTULOS = {"usuario": "CLIENTE", "agente": "ASSISTENTE IA", "auditor": "ATENDENTE HUMANO"}

# ---------------------------------------------------------------------------
# Catálogo compacto do portfólio
# Fonte principal: tabela portfolio_produto (atualizada pelo cron atualizar_portfolio.py).
# Fallback: manuais/portfolio_produtos.md (tabela vazia ou banco indisponível).
# ---------------------------------------------------------------------------

PORTFOLIO_CHECK_SEG = 60  # de quanto em quanto tempo confere se o portfólio mudou no banco
_catalogo_cache: dict[str, Any] = {"versao": None, "checado": 0.0, "produtos": [], "texto": ""}


def _resumir(pid: str, nome: str, url: str, conteudo_md: str) -> dict:
    """Resumo de um produto para o prompt: descrição curta + títulos das seções (recursos)."""
    titulos = [t.strip() for t in re.findall(r"^#{3,4} (.+)$", conteudo_md, flags=re.M)]
    paragrafos = [p.strip() for p in re.split(r"\n\s*\n", conteudo_md)
                  if p.strip() and not p.lstrip().startswith(("#", "-", "**"))]
    resumo = " ".join(paragrafos[:2])[:400]
    return {
        "id": pid,
        "nome": nome,
        "url": url or "",
        "descricao": f"{titulos[0] if titulos else nome}. {resumo}",
        "recursos": [t for t in titulos[1:] if len(t) < 80][:8],
    }


def _produtos_do_banco() -> tuple[str, list[dict]]:
    versao = portfolio_repo.versao()
    if _catalogo_cache["versao"] == versao:
        return versao, _catalogo_cache["produtos"]
    rows = [r for r in portfolio_repo.listar_ativos() if r["tipo"] == "produto"]
    return versao, [_resumir(r["produto_id"], r["nome"], r["url"], r["conteudo_md"]) for r in rows]


def _produtos_do_md() -> tuple[str, list[dict]]:
    mtime = PORTFOLIO_MD_PATH.stat().st_mtime
    versao = f"md:{mtime}"
    if _catalogo_cache["versao"] == versao:
        return versao, _catalogo_cache["produtos"]
    md = PORTFOLIO_MD_PATH.read_text(encoding="utf-8")
    produtos = []
    for bloco in re.split(r"^## Produto: ", md, flags=re.M)[1:]:
        pid = re.search(r"\*\*ID:\*\* `([^`]+)`", bloco)
        url = re.search(r"\*\*URL:\*\* (\S+)", bloco)
        if pid:
            produtos.append(_resumir(pid.group(1), bloco.split("\n", 1)[0].strip(), url.group(1) if url else "", bloco))
    return versao, produtos


def carregar_catalogo() -> tuple[list[dict], str]:
    """(produtos, texto compacto para o prompt). Síncrono (consulta o banco): chame via run_in_thread."""
    agora = time.time()
    if _catalogo_cache["produtos"] and agora - _catalogo_cache["checado"] < PORTFOLIO_CHECK_SEG:
        return _catalogo_cache["produtos"], _catalogo_cache["texto"]
    _catalogo_cache["checado"] = agora

    versao, produtos = None, []
    try:
        versao, produtos = _produtos_do_banco()
    except Exception as e:
        print(f"[OPORTUNIDADE] Falha ao ler portfolio_produto ({e}); usando o Markdown")
    if not produtos:
        try:
            versao, produtos = _produtos_do_md()
        except OSError:
            print(f"[OPORTUNIDADE] Portfólio vazio no banco e {PORTFOLIO_MD_PATH} não encontrado")
            return _catalogo_cache["produtos"], _catalogo_cache["texto"]

    if versao == _catalogo_cache["versao"]:
        return _catalogo_cache["produtos"], _catalogo_cache["texto"]

    texto = "\n".join(
        f"- id={p['id']} | {p['nome']} | {p['url']}\n  {p['descricao']}\n  Recursos: {'; '.join(p['recursos'])}"
        for p in produtos
    )
    _catalogo_cache.update(versao=versao, produtos=produtos, texto=texto)
    origem = "Markdown" if str(versao).startswith("md:") else "banco"
    print(f"[OPORTUNIDADE] Portfólio carregado do {origem}: {len(produtos)} produtos ({len(texto)} chars no prompt)")
    return produtos, texto


# ---------------------------------------------------------------------------
# Prompt e tool calling
# ---------------------------------------------------------------------------

# Peso de cada tipo de sinal na pontuação final. O foco é a DOR do cliente: dúvida de uso e pergunta
# informativa nunca viram oportunidade, por mais que o assunto toque em um produto do portfólio.
SINAL_PESOS = {
    "dor_relatada":           1.0,   # problema/prejuízo/limitação concreta no negócio do cliente
    "interesse_compra":       1.0,   # quer contratar, preço, demonstração, nova filial/segmento
    "pedido_recurso_ausente": 0.8,   # pede algo que o sistema dele NÃO faz e um produto do portfólio faz
    "duvida_de_uso":          0.0,   # "como/onde faço X" — suporte
    "pergunta_informativa":   0.0,   # "o sistema faz/emite X?", curiosidade, sem necessidade expressa
}

SYSTEM_PROMPT = """Você é um analista comercial da Arpa Sistemas (software de gestão para pequenas empresas).
Você lê o final de uma conversa de SUPORTE e decide se o CLIENTE expressou uma DOR ou necessidade que justifique
um vendedor entrar em contato oferecendo um produto do PORTFÓLIO. Na dúvida, NÃO registre: um falso positivo
faz o vendedor perder tempo e incomoda o cliente.

Para cada possível oportunidade, classifique PRIMEIRO o `tipo_sinal` pela FALA DO CLIENTE (nunca pela resposta
do assistente — o assistente citar um produto ou recurso NÃO é sinal):
- dor_relatada: o cliente relata problema, prejuízo, retrabalho ou limitação no negócio dele.
    "toda vez que a internet cai fico sem vender" -> PDV Offline
    "o pessoal erra o valor na maquininha" -> TEF / Arpag
    "tenho muito cliente devendo e não consigo cobrar" -> Agenda de Cobrança
    "perdi os dados quando o computador queimou" -> Backup em Nuvem
- interesse_compra: quer contratar, saber preço, ver demonstração, abrir filial, atender novo segmento.
    "quanto custa o aplicativo para vendedor externo?" -> APP Smart
- pedido_recurso_ausente: pede algo que o sistema dele claramente NÃO tem e que um produto adicional resolve.
    "vocês têm algo para o garçom lançar pedido no celular?" -> Pratto Control
- duvida_de_uso: pergunta COMO/ONDE fazer algo ou pede ajuda com uma tela/relatório/configuração. NÃO é oportunidade.
    "como visualizo o boleto emitido", "onde incluo a tabela de preço", "preciso de um relatório de produtos com NCM"
- pergunta_informativa: pergunta O QUE o sistema faz/emite/suporta, sem expressar necessidade. NÃO é oportunidade.
    "quais documentos fiscais o sistema emite?", "o sistema faz CT-e?"

Regras:
- Só registre itens dos tipos dor_relatada, interesse_compra ou pedido_recurso_ausente.
- NUNCA sugira o produto que o cliente JÁ USA (lista "CLIENTE JÁ USA") nem os da lista "JÁ REGISTRADAS".
- `trecho`: citação LITERAL e curta da fala do CLIENTE que prova a dor/interesse (copie as palavras dele).
- `confianca` (0 a 1): quão claro é o sinal. 0.9+ só quando a dor/interesse é explícita; 0.5 se é uma suposição.
- `motivo`: 1-2 frases, em português, dizendo ao vendedor qual a dor do cliente e como o produto resolve.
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
                                "tipo_sinal": {"type": "string", "enum": list(SINAL_PESOS)},
                                "trecho":     {"type": "string"},
                                "produto_id": {"type": "string", "enum": ids},
                                "motivo":     {"type": "string"},
                                "confianca":  {"type": "number"},
                            },
                            "required": ["tipo_sinal", "trecho", "produto_id", "motivo", "confianca"],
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


def _trecho_do_cliente(trecho: str, fala_cliente: str) -> bool:
    """O trecho citado precisa vir da fala do CLIENTE (≥ 60% das palavras), não da resposta da IA."""
    palavras = [w for w in _normalizar(trecho).split() if len(w) > 2]
    if not palavras:
        return False
    fala = set(_normalizar(fala_cliente).split())
    return sum(w in fala for w in palavras) / len(palavras) >= 0.6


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
    produtos, catalogo = await run_in_thread(carregar_catalogo)
    if not produtos:
        return []
    por_id = {p["id"]: p for p in produtos}

    msgs = await run_in_thread(repo.mensagens_recentes, thread_id, OPORTUNIDADE_HISTORICO)
    if not any(m["origem"] == "usuario" for m in msgs):
        return []
    ja = await run_in_thread(repo.produtos_da_thread, thread_id)
    agente = await run_in_thread(repo.agente_da_thread, thread_id)
    ja_usa = produtos_do_agente(agente, produtos)
    if len(ja | ja_usa) >= len(por_id):
        return []

    conversa = "\n".join(
        f"{ROTULOS.get(m['origem'], m['origem'].upper())}: {(m['message'] or '')[:600]}" for m in msgs
    )
    ja_txt = ", ".join(sorted(ja)) or "nenhuma"
    agente_txt = (agente or {}).get("title") or (agente or {}).get("name") or "desconhecido"
    usa_txt = ", ".join(f"{por_id[i]['nome']} (id={i})" for i in sorted(ja_usa)) or "não identificado"
    user_prompt = (f"PORTFÓLIO:\n{catalogo}\n\nAGENTE QUE ATENDE O CLIENTE: {agente_txt}\n"
                   f"CLIENTE JÁ USA (nunca sugerir): {usa_txt}\n"
                   f"JÁ REGISTRADAS nesta conversa: {ja_txt}\n\n"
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
    fala_cliente = " ".join(m["message"] or "" for m in msgs if m["origem"] == "usuario")

    gravadas = []
    for c in candidatas:
        pid = str(c.get("produto_id") or "").strip()
        sinal = str(c.get("tipo_sinal") or "").strip()
        trecho = str(c.get("trecho") or "").strip()
        try:
            conf = max(0.0, min(1.0, float(c.get("confianca") or 0)))
        except (TypeError, ValueError):
            conf = 0.0
        score = round(conf * SINAL_PESOS.get(sinal, 0.0), 2)
        motivo_descarte = (
            "cliente já usa" if pid in ja_usa else
            "produto inválido ou já registrado" if pid not in por_id or pid in ja else
            f"sinal '{sinal or '?'}' não é dor/interesse" if SINAL_PESOS.get(sinal, 0.0) == 0 else
            "trecho não está na fala do cliente" if not _trecho_do_cliente(trecho, fala_cliente) else
            f"pontuação {score} < {OPORTUNIDADE_CONFIANCA_MIN}" if score < OPORTUNIDADE_CONFIANCA_MIN else
            None
        )
        if motivo_descarte:
            print(f"[OPORTUNIDADE] Thread {thread_id}: descartada '{pid}' ({motivo_descarte}) trecho={trecho[:80]!r}")
            continue
        p = por_id[pid]
        row = await run_in_thread(
            repo.inserir, thread_id, pid, p["nome"], p["url"],
            str(c.get("motivo") or "")[:1000], trecho[:500], score, sinal,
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
