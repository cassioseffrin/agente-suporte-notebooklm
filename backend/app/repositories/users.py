"""Acesso a dados das tabelas "user" e auditor."""

import json

from psycopg2.extras import Json

from ..core.database import get_cursor


def update_company_data(user_id: int, company: dict) -> None:
    with get_cursor() as cur:
        cur.execute(
            'UPDATE "user" SET company_data = %s WHERE id = %s;',
            (Json(company), user_id)
        )


def get_user_name_for_thread(thread_id: str) -> str:
    """Nome do usuário da thread, preferindo a razão social da empresa."""
    with get_cursor() as cur:
        cur.execute("""
            SELECT u.company_data, u.name FROM "user" u
            JOIN chat c ON c.user_id = u.id
            JOIN chat_thread ct ON ct.chat_id = c.id
            WHERE ct.thread_id = %s
            LIMIT 1;
        """, (thread_id,))
        row = cur.fetchone()
    if not row:
        return "Desconhecido"
    company_data, u_name = row
    if isinstance(company_data, str):
        try:
            company_data = json.loads(company_data)
        except Exception:
            pass
    if isinstance(company_data, dict):
        razao = company_data.get("razao_social")
        if razao:
            return razao
    return u_name


def authenticate_auditor(login: str, senha: str):
    """Auditor com login/senha informados, ou None."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute(
            "SELECT id, login, name, nickname, icon_svg, email, perfil FROM auditor WHERE login = %s AND senha = %s",
            (login, senha)
        )
        return cur.fetchone()


def get_auditor(auditor_id: int):
    with get_cursor(dict_rows=True) as cur:
        cur.execute(
            "SELECT id, login, name, nickname, icon_svg FROM auditor WHERE id = %s",
            (auditor_id,)
        )
        return cur.fetchone()
