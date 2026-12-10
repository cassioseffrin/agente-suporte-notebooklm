"""Oportunidades comerciais detectadas pela IA nas conversas (menu Comercial do dashboard)."""

from ..core.database import get_cursor

STATUS_VALIDOS = ("nova", "em_atendimento", "convertida", "descartada")

_SELECT = """
    SELECT o.id, o.thread_id, o.produto_id, o.produto_nome, o.produto_url, o.motivo, o.trecho, o.confianca, o.sinal,
           o.status, o.auditor_id, o.created_at, o.updated_at,
           o.notas, o.notas_updated_at, o.notas_auditor_id,
           t.subject,
           aud.name AS auditor_name, aud.nickname AS auditor_nickname,
           COALESCE(naud.nickname, naud.name) AS notas_auditor_name,
           u.name AS user_name, u.email AS user_email, u.company_data->>'razao_social' AS razao_social,
           ag.title AS agent_title
    FROM oportunidade o
    LEFT JOIN thread t    ON t.id = o.thread_id
    LEFT JOIN auditor aud ON aud.id = o.auditor_id
    LEFT JOIN auditor naud ON naud.id = o.notas_auditor_id
    LEFT JOIN LATERAL (
        SELECT c.user_id, c.agent_id FROM chat c
        JOIN chat_thread ct ON ct.chat_id = c.id
        WHERE ct.thread_id = o.thread_id
        ORDER BY c.id ASC LIMIT 1
    ) first_chat ON TRUE
    LEFT JOIN "user" u ON u.id = first_chat.user_id
    LEFT JOIN agent ag ON ag.id = first_chat.agent_id
"""


def produtos_da_thread(thread_id: str) -> set[str]:
    """IDs de produto já registrados como oportunidade nesta conversa."""
    with get_cursor() as cur:
        cur.execute("SELECT produto_id FROM oportunidade WHERE thread_id = %s", (thread_id,))
        return {r[0] for r in cur.fetchall()}


def agente_da_thread(thread_id: str) -> dict | None:
    """Agente (name, title) que atende a conversa — indica o produto que o cliente já usa."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT a.name, a.title FROM chat c
            JOIN chat_thread ct ON ct.chat_id = c.id
            JOIN agent a ON a.id = c.agent_id
            WHERE ct.thread_id = %s
            ORDER BY c.id ASC LIMIT 1;
        """, (thread_id,))
        return cur.fetchone()


def mensagens_recentes(thread_id: str, limite: int) -> list[dict]:
    """Últimas mensagens da conversa (ordem cronológica) para a análise comercial."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT * FROM (
                SELECT c.id, c.message, c.origem
                FROM chat c JOIN chat_thread ct ON ct.chat_id = c.id
                WHERE ct.thread_id = %s
                ORDER BY c.id DESC LIMIT %s
            ) x ORDER BY id ASC;
        """, (thread_id, limite))
        return cur.fetchall()


def inserir(thread_id: str, produto_id: str, produto_nome: str, produto_url: str,
            motivo: str, trecho: str, confianca: float, sinal: str | None = None):
    """Registra a oportunidade; devolve a linha completa ou None se já existia para (thread, produto)."""
    with get_cursor() as cur:
        cur.execute("""
            INSERT INTO oportunidade (thread_id, produto_id, produto_nome, produto_url, motivo, trecho, confianca, sinal)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (thread_id, produto_id) DO NOTHING
            RETURNING id;
        """, (thread_id, produto_id, produto_nome, produto_url, motivo, trecho, confianca, sinal))
        row = cur.fetchone()
    return obter(row[0]) if row else None


def obter(oportunidade_id: int):
    with get_cursor(dict_rows=True) as cur:
        cur.execute(_SELECT + " WHERE o.id = %s", (oportunidade_id,))
        return cur.fetchone()


def listar(status: str | None, search: str, limit: int, offset: int):
    """Oportunidades mais recentes primeiro, paginadas. Retorna (rows, total)."""
    conds, params = [], []
    if status:
        conds.append("o.status = %s")
        params.append(status)
    if search.strip():
        like = f"%{search.strip()}%"
        conds.append("(o.produto_nome ILIKE %s OR o.motivo ILIKE %s OR o.thread_id ILIKE %s "
                     "OR t.subject ILIKE %s OR u.name ILIKE %s OR u.email ILIKE %s OR o.notas ILIKE %s)")
        params += [like] * 7
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM ({_SELECT}{where}) q", params)
        total = cur.fetchone()["n"]
        cur.execute(f"{_SELECT}{where} ORDER BY o.created_at DESC, o.id DESC LIMIT %s OFFSET %s",
                    params + [limit, offset])
        return cur.fetchall(), total


def contagem_por_status() -> dict[str, int]:
    with get_cursor() as cur:
        cur.execute("SELECT status, COUNT(*) FROM oportunidade GROUP BY status")
        return {s: n for s, n in cur.fetchall()}


def atualizar_status(oportunidade_id: int, status: str, auditor_id: int | None):
    """Muda o status; ao assumir (em_atendimento) grava o auditor responsável."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE oportunidade
               SET status = %s,
                   auditor_id = COALESCE(%s, auditor_id),
                   updated_at = NOW()
             WHERE id = %s
         RETURNING id;
        """, (status, auditor_id, oportunidade_id))
        row = cur.fetchone()
    return obter(row[0]) if row else None


def atualizar_notas(oportunidade_id: int, notas: str, auditor_id: int | None):
    """Grava as notas (Markdown) do vendedor; texto vazio limpa as notas."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE oportunidade
               SET notas = NULLIF(%s, ''),
                   notas_auditor_id = %s,
                   notas_updated_at = NOW()
             WHERE id = %s
         RETURNING id;
        """, (notas, auditor_id, oportunidade_id))
        row = cur.fetchone()
    return obter(row[0]) if row else None
