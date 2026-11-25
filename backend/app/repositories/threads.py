"""Acesso a dados de threads e mensagens (tabelas thread, chat e chat_thread)."""

from ..core.database import get_cursor

# Valores usados quando o /createNewThread não informa os dados do usuário
DEFAULT_EMAIL      = "usuario.generico@arpasistemas.com.br"
DEFAULT_NAME       = "Usuario Generico"
DEFAULT_CNPJ       = "03.600.477/0001-04"
DEFAULT_AGENT_NAME = "SMART"


def _get_thread_participants(cur, thread_id: str):
    """(user_id, agent_id) da thread, a partir da primeira mensagem; None se não houver mensagens."""
    cur.execute("""
        SELECT c.user_id, c.agent_id FROM chat c
        JOIN chat_thread ct ON ct.chat_id = c.id
        WHERE ct.thread_id = %s
        LIMIT 1;
    """, (thread_id,))
    return cur.fetchone()


def _insert_message(cur, thread_id: str, user_id, agent_id, message: str, origem: str, auditor_id=None) -> int:
    if auditor_id is None and origem != "auditor":
        cur.execute("""
            INSERT INTO chat (user_id, agent_id, message, origem)
            VALUES (%s, %s, %s, %s)
            RETURNING id;
        """, (user_id, agent_id, message, origem))
    else:
        cur.execute("""
            INSERT INTO chat (user_id, agent_id, message, origem, auditor_id)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id;
        """, (user_id, agent_id, message, origem, auditor_id))
    chat_id = cur.fetchone()[0]
    cur.execute("""
        INSERT INTO chat_thread (thread_id, chat_id)
        VALUES (%s, %s);
    """, (thread_id, chat_id))
    return chat_id


def _ensure_thread(cur, thread_id: str, meta: dict) -> tuple[int | None, int | None, str | None, bool, bool]:
    """
    Garante que a thread e seu usuário estejam registrados no banco
    no momento em que a primeira mensagem é enviada (lazy creation).
    meta: dados do /createNewThread (email, name, cnpj, agentName).
    Retorna (user_id, agent_id, cnpj, needs_enrichment, meta_consumida).
    """
    # 1. Verifica se a thread já possui alguma mensagem no chat
    row = _get_thread_participants(cur, thread_id)
    if row:
        return row[0], row[1], None, False, False

    # 2. Se não possuir mensagens, verifica se a thread em si existe
    cur.execute("SELECT 1 FROM thread WHERE id = %s;", (thread_id,))
    thread_exists = cur.fetchone() is not None

    email = meta.get("email") or DEFAULT_EMAIL
    name = meta.get("name") or DEFAULT_NAME
    cnpj = meta.get("cnpj") or DEFAULT_CNPJ
    agent_name = meta.get("agentName") or DEFAULT_AGENT_NAME

    # Upsert do usuário
    cur.execute("""
        INSERT INTO "user" (email, name, cnpj)
        VALUES (%s, %s, %s)
        ON CONFLICT (email) DO UPDATE
        SET name = EXCLUDED.name, cnpj = EXCLUDED.cnpj
        RETURNING id, company_data IS NULL AS needs_enrichment;
    """, (email, name, cnpj))
    row = cur.fetchone()
    user_id = row[0]
    needs_enrichment = row[1]  # True se company_data é NULL

    # Localiza o agente pelo agentName (único; o id do notebook é volátil)
    cur.execute("SELECT id, title FROM agent WHERE name = %s;", (agent_name,))
    agent_row = cur.fetchone()

    agent_id = None
    subject_title = "indefinido"
    if agent_row:
        agent_id = agent_row[0]
        subject_title = f"Nova conversa com {agent_row[1]}"

    # Cria a thread no banco de dados se não existir
    if not thread_exists:
        cur.execute("""
            INSERT INTO thread (id, subject)
            VALUES (%s, %s);
        """, (thread_id, subject_title))

    return user_id, agent_id, cnpj, needs_enrichment, True


def save_user_message(thread_id: str, message: str, meta: dict):
    """
    Salva a mensagem do usuário (criando thread/usuário na primeira mensagem).
    Retorna ((chat_id, user_id, cnpj, needs_enrichment, is_first_message) | None, meta_consumida).
    O resultado é None quando o agente da thread não existe.
    """
    with get_cursor() as cur:
        uid, aid, cnpj, needs_enrichment, meta_consumed = _ensure_thread(cur, thread_id, meta)
        if not (uid and aid):
            return None, meta_consumed
        cur.execute("SELECT COUNT(*) FROM chat_thread WHERE thread_id = %s;", (thread_id,))
        is_first_message = cur.fetchone()[0] == 0
        chat_id = _insert_message(cur, thread_id, uid, aid, message, "usuario")
        return (chat_id, uid, cnpj, needs_enrichment, is_first_message), meta_consumed


def save_agent_message(thread_id: str, message: str) -> int | None:
    """Salva a resposta do agente. None se a thread ainda não tiver mensagens."""
    with get_cursor() as cur:
        row = _get_thread_participants(cur, thread_id)
        if not row:
            return None
        return _insert_message(cur, thread_id, row[0], row[1], message, "agente")


def save_auditor_message(thread_id: str, message: str, auditor_id: int | None) -> int | None:
    """Salva a mensagem do auditor. None se a thread não existir (sem mensagens)."""
    with get_cursor() as cur:
        row = _get_thread_participants(cur, thread_id)
        if not row:
            return None
        return _insert_message(cur, thread_id, row[0], row[1], message, "auditor", auditor_id)


def set_feedback_rating(thread_id: str, rating: int) -> bool:
    """Atualiza a nota (1-5) da thread. False se a thread não existir."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE chat_thread SET feedback_rating = %s WHERE thread_id = %s RETURNING id;
        """, (rating, thread_id))
        return cur.fetchone() is not None


def set_subject(thread_id: str, subject: str) -> bool:
    """Atualiza o assunto da thread. False se a thread não existir."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE thread SET subject = %s WHERE id = %s RETURNING id;
        """, (subject, thread_id))
        return cur.fetchone() is not None


def set_message_feedback(chat_id: int, thumb: int, text: str | None) -> tuple[bool, str | None]:
    """Atualiza o feedback de uma mensagem. Retorna (encontrada, thread_id)."""
    with get_cursor() as cur:
        cur.execute("""
            UPDATE chat SET feedback_thumb = %s, feedback_text = %s WHERE id = %s RETURNING id;
        """, (thumb, text, chat_id))
        if not cur.fetchone():
            return False, None
        cur.execute("""
            SELECT thread_id FROM chat_thread WHERE chat_id = %s LIMIT 1;
        """, (chat_id,))
        t_row = cur.fetchone()
        return True, (t_row[0] if t_row else None)


def get_user_threads(email: str, agent_name: str | None, limit: int, offset: int):
    """Threads de um usuário (paginado). Retorna (threads, total) ou None se o email não existir."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute('SELECT id FROM "user" WHERE email = %s', (email,))
        user_row = cur.fetchone()
        if not user_row:
            return None
        user_id = user_row["id"]

        agent_filter = ""
        params = [user_id]
        count_params = [user_id]
        if agent_name:
            agent_filter = " AND (a.name = %s) "
            params.append(agent_name)
            count_params.append(agent_name)

        params.extend([limit, offset])

        # Dados das threads, incluindo a data da primeira mensagem e feedback_rating
        cur.execute(f"""
            SELECT t.id as thread_id, t.subject, a.name as agent_name, a.title as agent_title,
                   MIN(c.created_at) as created_at,
                   MAX(ct.feedback_rating) as feedback_rating,
                   (
                       SELECT c2.message
                       FROM chat c2
                       JOIN chat_thread ct2 ON ct2.chat_id = c2.id
                       WHERE ct2.thread_id = t.id AND c2.message NOT LIKE 'Thread iniciada:%%'
                       ORDER BY c2.created_at DESC, c2.id DESC
                       LIMIT 1
                   ) as last_message
            FROM thread t
            JOIN chat_thread ct ON ct.thread_id = t.id
            JOIN chat c ON ct.chat_id = c.id
            JOIN agent a ON c.agent_id = a.id
            WHERE c.user_id = %s {agent_filter}
            GROUP BY t.id, t.subject, a.name, a.title
            ORDER BY created_at DESC
            LIMIT %s OFFSET %s;
        """, tuple(params))
        threads = cur.fetchall()

        # Total para a paginação
        cur.execute(f"""
            SELECT COUNT(DISTINCT t.id) as total
            FROM thread t
            JOIN chat_thread ct ON ct.thread_id = t.id
            JOIN chat c ON ct.chat_id = c.id
            JOIN agent a ON c.agent_id = a.id
            WHERE c.user_id = %s {agent_filter};
        """, tuple(count_params))
        total = cur.fetchone()["total"]
    return threads, total


def get_messages(thread_id: str) -> list[dict]:
    """Mensagens da thread em ordem cronológica, com dados do auditor."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT c.id, c.message, c.origem, c.created_at, c.feedback_thumb, c.feedback_text,
                   ct.feedback_rating, c.auditor_id, c.delivered_at, c.read_at,
                   aud.name AS auditor_name, aud.nickname AS auditor_nickname,
                   aud.icon_svg AS auditor_icon_svg
            FROM chat c
            JOIN chat_thread ct ON ct.chat_id = c.id
            LEFT JOIN auditor aud ON aud.id = c.auditor_id
            WHERE ct.thread_id = %s
            ORDER BY c.created_at ASC, c.id ASC;
        """, (thread_id,))
        return cur.fetchall()


def delete_thread(thread_id: str) -> None:
    """Exclui a thread e todos os seus chats."""
    with get_cursor() as cur:
        cur.execute(
            "SELECT chat_id FROM chat_thread WHERE thread_id = %s",
            (thread_id,)
        )
        chat_ids = [row[0] for row in cur.fetchall()]

        if chat_ids:
            cur.execute(
                "DELETE FROM chat_thread WHERE thread_id = %s",
                (thread_id,)
            )
            cur.execute(
                "DELETE FROM chat WHERE id = ANY(%s)",
                (chat_ids,)
            )

        cur.execute("DELETE FROM thread WHERE id = %s", (thread_id,))


def mark_receipts(thread_id: str, read_ids: list[int], delivered_ids: list[int]) -> list[dict]:
    """
    Grava recibos de leitura/entrega nas mensagens de agente/auditor da thread, sem
    sobrescrever recibos existentes. Retorna as linhas atualizadas (id, delivered_at, read_at).
    """
    updated = []
    with get_cursor(dict_rows=True) as cur:
        if read_ids:
            cur.execute("""
                UPDATE chat c
                SET read_at = NOW(), delivered_at = COALESCE(c.delivered_at, NOW())
                FROM chat_thread ct
                WHERE ct.chat_id = c.id AND ct.thread_id = %s
                  AND c.id = ANY(%s) AND c.origem IN ('agente', 'auditor')
                  AND c.read_at IS NULL
                RETURNING c.id, c.delivered_at, c.read_at;
            """, (thread_id, read_ids))
            updated.extend(cur.fetchall())
        if delivered_ids:
            cur.execute("""
                UPDATE chat c
                SET delivered_at = NOW()
                FROM chat_thread ct
                WHERE ct.chat_id = c.id AND ct.thread_id = %s
                  AND c.id = ANY(%s) AND c.origem IN ('agente', 'auditor')
                  AND c.delivered_at IS NULL
                RETURNING c.id, c.delivered_at, c.read_at;
            """, (thread_id, delivered_ids))
            updated.extend(cur.fetchall())
    return updated


def get_faq_status(thread_id: str):
    """(faq_added, has_auditor) da thread, ou None se não existir."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT t.faq_added,
                   EXISTS(
                       SELECT 1 FROM chat_thread ct
                       JOIN chat c ON ct.chat_id = c.id
                       WHERE ct.thread_id = t.id AND c.origem = 'auditor'
                   ) AS has_auditor
            FROM thread t
            WHERE t.id = %s;
        """, (thread_id,))
        return cur.fetchone()


def load_for_faq(thread_id: str) -> dict:
    """
    Dados necessários para gerar a FAQ de uma thread, carregados em etapas.
    Para na primeira etapa que falhar; o chamador decide o erro pela chave ausente/None:
      thread (None = não existe) → agent (None = sem agente) → has_auditor → messages
    """
    data = {"thread": None, "agent": None, "has_auditor": False, "messages": []}
    with get_cursor(dict_rows=True) as cur:
        cur.execute("SELECT faq_added FROM thread WHERE id = %s;", (thread_id,))
        data["thread"] = cur.fetchone()
        if not data["thread"] or data["thread"]["faq_added"]:
            return data

        cur.execute("""
            SELECT DISTINCT a.id AS agent_id, a.name AS agent_name, a.title AS agent_title,
                   COALESCE(a.faq_content, '') AS faq_content,
                   COALESCE(a.notebooklm_profile, 'default') AS notebooklm_profile
            FROM chat c
            JOIN chat_thread ct ON ct.chat_id = c.id
            JOIN agent a ON c.agent_id = a.id
            WHERE ct.thread_id = %s
            LIMIT 1;
        """, (thread_id,))
        data["agent"] = cur.fetchone()
        if not data["agent"]:
            return data

        cur.execute("""
            SELECT EXISTS(
                SELECT 1 FROM chat c
                JOIN chat_thread ct ON ct.chat_id = c.id
                WHERE ct.thread_id = %s AND c.origem = 'auditor'
            ) AS has_auditor;
        """, (thread_id,))
        data["has_auditor"] = cur.fetchone()["has_auditor"]
        if not data["has_auditor"]:
            return data

        cur.execute("""
            SELECT c.message, c.origem
            FROM chat c
            JOIN chat_thread ct ON ct.chat_id = c.id
            WHERE ct.thread_id = %s
            ORDER BY c.created_at ASC, c.id ASC;
        """, (thread_id,))
        data["messages"] = cur.fetchall()
    return data
