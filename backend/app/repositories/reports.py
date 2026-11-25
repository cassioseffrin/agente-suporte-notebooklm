"""Consultas de leitura para dashboard, feedbacks e auditoria de threads."""

from ..core.database import get_cursor

# Resposta padrão dos agentes quando o NotebookLM não acha o assunto nos manuais
# (definida no system_prompt de cada agente).
UNANSWERED_PATTERN = "%não encontrei informações%"

# Usuários de teste ignorados nas métricas
_EXCLUDED_EMAILS_SQL = "('admin@test.com')"


def list_feedbacks(search: str, thumb: int | None, limit: int, offset: int):
    """Mensagens com feedback (texto ou thumb), paginadas. Retorna (rows, total)."""
    # Condição base: ou tem texto, ou tem thumb (feedback acionado)
    conditions = ["(c.feedback_text IS NOT NULL AND c.feedback_text <> '' OR c.feedback_thumb IS NOT NULL)"]
    params: list = []

    if search.strip():
        conditions.append("(c.feedback_text ILIKE %s OR c.message ILIKE %s OR u.email ILIKE %s OR u.name ILIKE %s)")
        like = f"%{search.strip()}%"
        params += [like, like, like, like]

    if thumb is not None:
        conditions.append("c.feedback_thumb = %s")
        params.append(int(thumb))

    where = " AND ".join(conditions)
    joins = """
        FROM chat c
        LEFT JOIN chat_thread ct ON ct.chat_id = c.id
        LEFT JOIN thread t       ON t.id = ct.thread_id
        LEFT JOIN "user" u       ON u.id = c.user_id
        LEFT JOIN agent a        ON a.id = c.agent_id
    """
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT c.id        AS chat_id,
                   c.message   AS message,
                   c.feedback_thumb,
                   c.feedback_text,
                   c.created_at,
                   ct.feedback_rating,
                   t.id        AS thread_id,
                   t.subject   AS thread_subject,
                   u.name      AS user_name,
                   u.email     AS user_email,
                   a.name      AS agent_name,
                   a.title     AS agent_title
            {joins}
            WHERE {where}
            ORDER BY c.created_at DESC, c.id DESC
            LIMIT %s OFFSET %s;
        """, params + [limit, offset])
        rows = cur.fetchall()

        cur.execute(f"""
            SELECT COUNT(*) AS total
            {joins}
            WHERE {where};
        """, params)
        total = cur.fetchone()["total"]
    return rows, total


def dashboard_totals(days: int) -> dict:
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT
                COUNT(c.id) FILTER (WHERE c.origem = 'usuario') as total_chats,
                COUNT(DISTINCT c.user_id) FILTER (WHERE c.origem = 'usuario') as total_users,
                COUNT(c.id) FILTER (WHERE c.origem = 'agente') as total_responses,
                COUNT(c.id) FILTER (
                    WHERE c.origem = 'agente' AND c.message ILIKE %s
                ) as total_unanswered,
                COUNT(DISTINCT ct.thread_id) FILTER (WHERE c.origem = 'usuario') as total_conversations
            FROM chat c
            JOIN "user" u ON u.id = c.user_id
            LEFT JOIN chat_thread ct ON ct.chat_id = c.id
            WHERE c.created_at >= NOW() - INTERVAL '%s days'
              AND u.email NOT IN {_EXCLUDED_EMAILS_SQL};
        """, (UNANSWERED_PATTERN, days))
        return cur.fetchone()


_CLEANED_USERS_CTE = f"""
    cleaned_users AS (
        SELECT
            id,
            name,
            email,
            company_data,
            COALESCE(NULLIF(REGEXP_REPLACE(TRIM(cnpj), '[^0-9a-zA-Z]', '', 'g'), ''), 'SEM_CNPJ_' || id::text) as clean_cnpj,
            cnpj as raw_cnpj
        FROM "user"
        WHERE email NOT IN {_EXCLUDED_EMAILS_SQL}
    )
"""


def chats_per_cnpj(days: int, limit: int):
    """
    Perguntas dos usuários agrupadas por CNPJ (normalizado).
    Retorna (linhas diárias [clean_cnpj, day, total], top N CNPJs com totais e feedbacks).
    """
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            WITH {_CLEANED_USERS_CTE}
            SELECT
                u.clean_cnpj,
                DATE(c.created_at) as day,
                COUNT(*) as total
            FROM chat c
            JOIN cleaned_users u ON u.id = c.user_id
            WHERE c.origem = 'usuario'
              AND c.created_at >= NOW() - INTERVAL '%s days'
            GROUP BY u.clean_cnpj, DATE(c.created_at)
            ORDER BY day ASC, total DESC;
        """, (days,))
        daily_rows = cur.fetchall()

        cur.execute(f"""
            WITH {_CLEANED_USERS_CTE},
            cnpj_totals AS (
                SELECT
                    u.clean_cnpj,
                    COUNT(DISTINCT c.id) as total,
                    MAX(COALESCE(NULLIF(TRIM(u.company_data->>'nome_fantasia'), ''), NULLIF(TRIM(u.company_data->>'razao_social'), ''))) as display_company,
                    MAX(u.company_data->>'razao_social') as razao_social,
                    MAX(u.company_data->>'nome_fantasia') as nome_fantasia,
                    MAX(u.raw_cnpj) as raw_cnpj,
                    STRING_AGG(DISTINCT NULLIF(TRIM(u.name), ''), ', ') as user_names,
                    STRING_AGG(DISTINCT NULLIF(TRIM(u.email), ''), ', ') as user_emails
                FROM chat c
                JOIN cleaned_users u ON u.id = c.user_id
                WHERE c.origem = 'usuario'
                  AND c.created_at >= NOW() - INTERVAL '%s days'
                GROUP BY u.clean_cnpj
            ),
            cnpj_feedbacks AS (
                SELECT
                    u.clean_cnpj,
                    AVG(ct.feedback_rating) as avg_rating,
                    SUM(CASE WHEN c.feedback_thumb = 1 THEN 1 ELSE 0 END) as thumb_up,
                    SUM(CASE WHEN c.feedback_thumb = -1 THEN 1 ELSE 0 END) as thumb_down
                FROM chat_thread ct
                JOIN chat c ON c.id = ct.chat_id
                JOIN cleaned_users u ON u.id = c.user_id
                WHERE c.created_at >= NOW() - INTERVAL '%s days'
                GROUP BY u.clean_cnpj
            )
            SELECT
                t.clean_cnpj,
                t.raw_cnpj,
                t.total,
                t.display_company,
                t.razao_social,
                t.nome_fantasia,
                t.user_names,
                t.user_emails,
                ROUND(f.avg_rating, 1) as avg_rating,
                f.thumb_up,
                f.thumb_down
            FROM cnpj_totals t
            LEFT JOIN cnpj_feedbacks f ON f.clean_cnpj = t.clean_cnpj
            ORDER BY t.total DESC
            LIMIT %s;
        """, (days, days, limit))
        top_rows = cur.fetchall()
    return daily_rows, top_rows


# Expressões de contagem permitidas em daily_per_agent (interpoladas no SQL)
COUNT_MESSAGES      = "COUNT(*)"
COUNT_CONVERSATIONS = "COUNT(DISTINCT ct.thread_id)"


def daily_per_agent(days: int, count_expr: str, origem: str):
    """
    Contagem diária e total por agente.
    count_expr: COUNT_MESSAGES ou COUNT_CONVERSATIONS. origem: 'usuario' ou 'agente'.
    Retorna (linhas [name, day, total], totais [name, total] em ordem decrescente).
    """
    if count_expr not in (COUNT_MESSAGES, COUNT_CONVERSATIONS):
        raise ValueError(f"count_expr inválida: {count_expr!r}")
    base = f"""
        FROM chat c
        JOIN chat_thread ct ON ct.chat_id = c.id
        JOIN agent a ON a.id = c.agent_id
        JOIN "user" u ON u.id = c.user_id
        WHERE c.origem = %s
          AND c.created_at >= NOW() - INTERVAL '%s days'
          AND u.email NOT IN {_EXCLUDED_EMAILS_SQL}
    """
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT a.title as name, DATE(c.created_at) as day, {count_expr} as total
            {base}
            GROUP BY a.title, DATE(c.created_at)
            ORDER BY day ASC;
        """, (origem, days))
        rows = cur.fetchall()

        cur.execute(f"""
            SELECT a.title as name, {count_expr} as total
            {base}
            GROUP BY a.title
            ORDER BY total DESC;
        """, (origem, days))
        totals = [{"name": r["name"], "total": r["total"]} for r in cur.fetchall()]
    return rows, totals


def feedback_per_agent(days: int) -> list[dict]:
    """Média de estrelas e contagem de thumbs por agente ativo."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT a.title as name,
                   ROUND(AVG(ct.feedback_rating), 1) as avg_rating,
                   COUNT(ct.feedback_rating) as total_ratings,
                   SUM(CASE WHEN c.feedback_thumb = 1 THEN 1 ELSE 0 END) as thumb_up,
                   SUM(CASE WHEN c.feedback_thumb = -1 THEN 1 ELSE 0 END) as thumb_down
            FROM chat_thread ct
            JOIN chat c ON c.id = ct.chat_id
            JOIN agent a ON a.id = c.agent_id
            JOIN "user" u ON u.id = c.user_id
            WHERE (ct.feedback_rating IS NOT NULL OR c.feedback_thumb IS NOT NULL)
              AND c.created_at >= NOW() - INTERVAL '%s days'
              AND a.active = TRUE
              AND u.email NOT IN {_EXCLUDED_EMAILS_SQL}
            GROUP BY a.title
            ORDER BY avg_rating DESC, total_ratings DESC;
        """, (days,))
        return cur.fetchall()


def list_threads_for_audit(search: str, auditor_only: bool, limit: int, offset: int):
    """Todas as threads com dados agregados (auditoria). Retorna (threads, total)."""
    search_clause = ""
    params: list = []

    if search.strip():
        search_clause = """
            AND (
                t.subject ILIKE %s
                OR u.email ILIKE %s
                OR u.name ILIKE %s
                OR u.cnpj ILIKE %s
                OR t.id::text ILIKE %s
            )
        """
        like = f"%{search.strip()}%"
        params = [like, like, like, like, like]

    auditor_clause = ""
    if auditor_only:
        auditor_clause = """
            AND EXISTS (
                SELECT 1 FROM chat_thread ct2
                JOIN chat c2 ON ct2.chat_id = c2.id
                WHERE ct2.thread_id = t.id AND c2.origem = 'auditor'
            )
        """

    joins = """
        FROM thread t
        JOIN chat_thread ct ON ct.thread_id = t.id
        JOIN chat c         ON ct.chat_id   = c.id
        JOIN agent a        ON c.agent_id   = a.id
        JOIN "user" u       ON c.user_id    = u.id
        WHERE 1=1
    """
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT t.id           AS thread_id,
                   t.subject,
                   a.name         AS agent_name,
                   a.title        AS agent_title,
                   u.name         AS user_name,
                   u.email        AS user_email,
                   u.cnpj         AS cnpj,
                   u.cnpj         AS user_cnpj,
                   u.company_data,
                   MAX(c.created_at) AS created_at,
                   COUNT(DISTINCT c.id) FILTER (WHERE c.message NOT LIKE 'Thread iniciada:%%') AS message_count,
                   MAX(ct.feedback_rating) AS feedback_rating,
                   COUNT(c.id) FILTER (WHERE c.feedback_thumb = 1) AS thumb_up_count,
                   COUNT(c.id) FILTER (WHERE c.feedback_thumb = -1) AS thumb_down_count,
                   EXISTS (
                       SELECT 1 FROM chat_thread ct2
                       JOIN chat c2 ON ct2.chat_id = c2.id
                       WHERE ct2.thread_id = t.id AND c2.origem = 'auditor'
                   ) AS has_auditor,
                   (
                       SELECT COALESCE(aud.nickname, aud.name)
                       FROM chat c3
                       JOIN chat_thread ct3 ON ct3.chat_id = c3.id
                       JOIN auditor aud ON aud.id = c3.auditor_id
                       WHERE ct3.thread_id = t.id AND c3.origem = 'auditor'
                       ORDER BY c3.created_at DESC
                       LIMIT 1
                   ) AS auditor_nickname
            {joins}
            {search_clause}
            {auditor_clause}
            GROUP BY t.id, t.subject, a.name, a.title, u.name, u.email, u.cnpj, u.company_data
            ORDER BY created_at DESC
            LIMIT %s OFFSET %s;
        """, params + [limit, offset])
        threads = cur.fetchall()

        cur.execute(f"""
            SELECT COUNT(DISTINCT t.id) AS total
            {joins}
            {search_clause}
            {auditor_clause};
        """, params)
        total = cur.fetchone()["total"]
    return threads, total
