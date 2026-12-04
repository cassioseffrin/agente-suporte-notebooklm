"""Acesso a dados da tabela agent."""

from datetime import datetime
from typing import Any

import psycopg2.errors

from ..core.database import get_cursor

_AGENT_COLUMNS = """
    id, title, name, system_prompt, email, overview,
    sort_order, active, creation, modification,
    COALESCE(notebooklm_profile, 'default') as notebooklm_profile,
    hide, logo_base64
"""


def get_agent_info_by_name(name: str):
    """Busca id (notebook_id), system_prompt e notebooklm_profile pelo nome do agente (name é único)."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("SELECT id, title, system_prompt, COALESCE(notebooklm_profile, 'default') as notebooklm_profile FROM agent WHERE name = %s LIMIT 1", (name,))
        return cur.fetchone()


def list_visible_agents() -> list[dict]:
    """Agentes ativos e não ocultos, para o widget."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("SELECT id, name, title, sort_order, logo_base64 FROM agent WHERE active = TRUE AND hide = FALSE ORDER BY sort_order ASC;")
        return cur.fetchall()


def list_all_agents() -> list[dict]:
    """Todos os agentes (sem faq_content), para edição no dashboard."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT {_AGENT_COLUMNS}
            FROM agent
            ORDER BY sort_order ASC, title ASC;
        """)
        return cur.fetchall()


def get_agent(agent_id: str):
    """Agente pelo id, incluindo faq_content. None se não existir."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            SELECT {_AGENT_COLUMNS}, faq_content
            FROM agent WHERE id = %s;
        """, (agent_id,))
        return cur.fetchone()


def update_agent(agent_id: str, fields: dict[str, Any]):
    """
    Atualiza os campos informados (nomes de coluna vindos do modelo Pydantic) e a data de modificação.
    Retorna a linha atualizada ou None se o agente não existir.
    Levanta psycopg2.errors.UniqueViolation se o name já pertencer a outro agente.
    """
    fields = {**fields, "modification": datetime.utcnow()}
    set_clause = ", ".join(f"{k} = %({k})s" for k in fields)
    params = {**fields, "agent_id": agent_id}
    with get_cursor(dict_rows=True) as cur:
        cur.execute(f"""
            UPDATE agent SET {set_clause}
            WHERE id = %(agent_id)s
            RETURNING {_AGENT_COLUMNS};
        """, params)
        return cur.fetchone()


def get_agent_faq(agent_id: str):
    with get_cursor(dict_rows=True) as cur:
        cur.execute(
            "SELECT id, title, faq_content, COALESCE(notebooklm_profile, 'default') as notebooklm_profile FROM agent WHERE id = %s;",
            (agent_id,)
        )
        return cur.fetchone()


def get_agent_prompt(agent_id: str):
    with get_cursor(dict_rows=True) as cur:
        cur.execute(
            "SELECT id, title, system_prompt, COALESCE(notebooklm_profile, 'default') as notebooklm_profile FROM agent WHERE id = %s;",
            (agent_id,)
        )
        return cur.fetchone()


_UPSERT_NOTEBOOK_SQL = """
    INSERT INTO agent (id, title, name, creation, modification, active, notebooklm_profile)
    VALUES (%(id)s, %(title)s, %(name)s, %(creation)s, %(modification)s, FALSE, %(profile)s)
    ON CONFLICT (id) DO UPDATE
        SET title        = EXCLUDED.title,
            modification = EXCLUDED.modification,
            notebooklm_profile = COALESCE(agent.notebooklm_profile, EXCLUDED.notebooklm_profile)
    RETURNING (xmax = 0) AS inserted;
"""


def sync_notebooks(notebooks: list[dict], profile: str, now: datetime) -> dict:
    """
    Upsert dos notebooks do NotebookLM na tabela agent (novos entram inativos) e
    desativação (soft delete) dos agentes do profile que não vieram na lista.
    Retorna contadores e a lista de erros por notebook.
    """
    inserted_count    = 0
    updated_count     = 0
    deactivated_count = 0
    errors            = []
    valid_ids         = []

    with get_cursor(dict_rows=True) as cur:
        for nb in notebooks:
            nb_id    = nb.get("id") or nb.get("notebook_id")
            nb_title = nb.get("title", "")
            # 'name' pode ser o próprio título até que o usuário defina
            nb_name  = nb.get("name") or nb_title
            # Data de criação vinda da CLI (campo 'created_at')
            raw_date = nb.get("created_at") or nb.get("created") or nb.get("creation")
            try:
                nb_created = datetime.fromisoformat(raw_date) if raw_date else now
            except (ValueError, TypeError):
                nb_created = now

            if not nb_id:
                errors.append({"notebook": nb, "erro": "ID ausente"})
                continue

            valid_ids.append(nb_id)

            params = {
                "id":           nb_id,
                "title":        nb_title,
                "name":         nb_name,
                "creation":     nb_created,
                "modification": now,
                "profile":      profile,
            }
            try:
                # Savepoint: um erro neste notebook não aborta a transação inteira
                cur.execute("SAVEPOINT nb_upsert;")
                try:
                    cur.execute(_UPSERT_NOTEBOOK_SQL, params)
                except psycopg2.errors.UniqueViolation:
                    # name já usado por outro agente (agent.name é único): sufixa com parte do id
                    cur.execute("ROLLBACK TO SAVEPOINT nb_upsert;")
                    params["name"] = f"{nb_name}_{nb_id[:8]}"
                    cur.execute(_UPSERT_NOTEBOOK_SQL, params)
                row = cur.fetchone()
                cur.execute("RELEASE SAVEPOINT nb_upsert;")
                if row and row["inserted"]:
                    inserted_count += 1
                else:
                    updated_count += 1
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT nb_upsert;")
                errors.append({"id": nb_id, "erro": str(e)})

        # Desativar removidos (soft delete). Se valid_ids estiver vazio não desativamos nada (segurança).
        if valid_ids:
            # Marca como inativo os agentes pertencentes a este profile que não vieram na lista atual
            cur.execute(
                "UPDATE agent SET active = FALSE, modification = %s WHERE id != ALL(%s) AND active = TRUE AND COALESCE(notebooklm_profile, 'default') = %s RETURNING id;",
                (now, valid_ids, profile)
            )
            deactivated_count = len(cur.fetchall())

    return {
        "inseridos":   inserted_count,
        "atualizados": updated_count,
        "desativados": deactivated_count,
        "erros":       errors,
    }


def list_active_agents_with_profile() -> list[dict]:
    """Agentes ativos com seu profile do NotebookLM (para /authStatus/all)."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT COALESCE(notebooklm_profile, 'default') as profile,
                   id, name, title, active, logo_base64
            FROM agent
            WHERE active = TRUE
            ORDER BY notebooklm_profile, sort_order ASC;
        """)
        return cur.fetchall()


def list_active_agents_by_profile(profile: str) -> list[dict]:
    """Agentes ativos que usam o profile (bloqueiam a exclusão do profile)."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT id, name, title
            FROM agent
            WHERE active = TRUE
              AND LOWER(TRIM(COALESCE(notebooklm_profile, 'default'))) = LOWER(TRIM(%s))
            ORDER BY sort_order ASC;
        """, (profile,))
        return cur.fetchall()


def rename_profile(old_profile: str, new_profile: str) -> int:
    """Troca o notebooklm_profile dos agentes. Retorna quantos foram atualizados."""
    with get_cursor() as cur:
        if old_profile == "default":
            cur.execute("""
                UPDATE agent
                SET notebooklm_profile = %s, modification = NOW()
                WHERE notebooklm_profile IS NULL OR LOWER(TRIM(notebooklm_profile)) = 'default'
                RETURNING id;
            """, (new_profile,))
        else:
            cur.execute("""
                UPDATE agent
                SET notebooklm_profile = %s, modification = NOW()
                WHERE LOWER(TRIM(notebooklm_profile)) = LOWER(TRIM(%s))
                RETURNING id;
            """, (new_profile, old_profile))
        return len(cur.fetchall())


def save_faq(agent_id: str, faq_content: str, thread_id: str) -> None:
    """Grava a FAQ acumulada do agente e marca a thread como adicionada à FAQ."""
    with get_cursor() as cur:
        cur.execute(
            "UPDATE agent SET faq_content = %s WHERE id = %s;",
            (faq_content, agent_id)
        )
        cur.execute(
            "UPDATE thread SET faq_added = TRUE WHERE id = %s;",
            (thread_id,)
        )


def reset_faq(agent_id: str) -> None:
    """Limpa a FAQ do agente e reseta faq_added em todas as threads dele."""
    with get_cursor() as cur:
        cur.execute("UPDATE agent SET faq_content = '' WHERE id = %s;", (agent_id,))
        cur.execute("""
            UPDATE thread SET faq_added = FALSE
            WHERE id IN (
                SELECT DISTINCT ct.thread_id
                FROM chat_thread ct
                JOIN chat c ON ct.chat_id = c.id
                WHERE c.agent_id = %s
            );
        """, (agent_id,))
