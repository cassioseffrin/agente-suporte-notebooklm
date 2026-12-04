"""Portfólio de produtos (tabela portfolio_produto) — somente leitura.

Quem grava é o script isolado backend/atualizar_portfolio.py (cron), que faz o scraping do site.
"""

from ..core.database import get_cursor

DDL = """
CREATE TABLE IF NOT EXISTS portfolio_produto (
    produto_id    VARCHAR(100) PRIMARY KEY,           -- slug da URL (/produtos/<slug>) ou '_visao_geral'
    tipo          VARCHAR(20)  NOT NULL DEFAULT 'produto',  -- produto | visao_geral
    nome          VARCHAR(255) NOT NULL,
    url           TEXT,                               -- URL absoluta da página do produto
    titulo        TEXT,                               -- <title> da página do produto
    chamada       TEXT,                               -- frase do card em /soluções
    conteudo_md   TEXT         NOT NULL,
    ordem         INTEGER,                            -- ordem do card no site
    ativo         BOOLEAN      NOT NULL DEFAULT TRUE, -- FALSE quando some do site
    hash          VARCHAR(64),
    criado_em     TIMESTAMP    NOT NULL DEFAULT NOW(),
    atualizado_em TIMESTAMP    NOT NULL DEFAULT NOW(),  -- última mudança de conteúdo
    verificado_em TIMESTAMP    NOT NULL DEFAULT NOW()   -- última vez que o scraping confirmou o item
);
"""


def listar_ativos() -> list[dict]:
    """Visão geral + produtos ativos, na ordem do site."""
    with get_cursor(dict_rows=True) as cur:
        cur.execute("""
            SELECT produto_id, tipo, nome, url, titulo, chamada, conteudo_md, ordem, atualizado_em
              FROM portfolio_produto
             WHERE ativo
             ORDER BY ordem NULLS LAST, nome;
        """)
        return cur.fetchall()


def versao() -> str:
    """Muda sempre que o portfólio muda (usado para invalidar o cache do catálogo)."""
    with get_cursor() as cur:
        cur.execute("SELECT COUNT(*), MAX(atualizado_em) FROM portfolio_produto WHERE ativo")
        n, ts = cur.fetchone()
        return f"{n}:{ts.isoformat() if ts else ''}"
