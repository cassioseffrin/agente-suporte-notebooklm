"""Acesso a dados da tabela notebooklm_profile (renovações de autenticação por conta/profile)."""

from datetime import datetime

from ..core.database import get_cursor


def register_renewal(
    profile: str,
    renewed_at: datetime,
    valid: bool,
    cookies_count: int,
    cookies_expire_at: datetime | None,
) -> None:
    """Grava (upsert) a data/hora da última renovação do storage_state.json do profile."""
    with get_cursor() as cur:
        cur.execute(
            """
            INSERT INTO notebooklm_profile
                (profile, renewed_at, renewed_valid, cookies_count, cookies_expire_at, creation, modification)
            VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
            ON CONFLICT (profile) DO UPDATE SET
                renewed_at        = EXCLUDED.renewed_at,
                renewed_valid     = EXCLUDED.renewed_valid,
                cookies_count     = EXCLUDED.cookies_count,
                cookies_expire_at = EXCLUDED.cookies_expire_at,
                modification      = NOW();
            """,
            (profile, renewed_at, valid, cookies_count, cookies_expire_at),
        )


def get_renewals() -> dict[str, dict]:
    """Mapa profile -> {renewed_at, renewed_valid} de todos os profiles registrados."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("SELECT profile, renewed_at, renewed_valid FROM notebooklm_profile;")
        return {row["profile"]: row for row in cur.fetchall()}


def rename_profile(old_profile: str, new_profile: str) -> None:
    """Acompanha o rename do profile (se o novo já existir, mantém o registro mais recente)."""
    with get_cursor() as cur:
        cur.execute(
            """
            DELETE FROM notebooklm_profile n
            USING notebooklm_profile o
            WHERE n.profile = %s AND o.profile = %s
              AND COALESCE(o.renewed_at, 'epoch') >= COALESCE(n.renewed_at, 'epoch');
            """,
            (new_profile, old_profile),
        )
        cur.execute(
            """
            UPDATE notebooklm_profile SET profile = %s, modification = NOW()
            WHERE profile = %s
              AND NOT EXISTS (SELECT 1 FROM notebooklm_profile WHERE profile = %s);
            """,
            (new_profile, old_profile, new_profile),
        )
        cur.execute("DELETE FROM notebooklm_profile WHERE profile = %s;", (old_profile,))


def delete_profile(profile: str) -> bool:
    """Remove o registro de renovações do profile. Retorna se havia registro."""
    with get_cursor() as cur:
        cur.execute("DELETE FROM notebooklm_profile WHERE profile = %s RETURNING profile;", (profile,))
        return cur.fetchone() is not None
