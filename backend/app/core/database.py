"""
Acesso ao PostgreSQL: pool de conexões e criação/migração das tabelas.

Uso (sempre via context manager — a conexão volta ao pool ao sair):

    with get_cursor(dict_rows=True) as cur:   # transação: commit ao sair, rollback em exceção
        cur.execute(...)
"""

import threading
from contextlib import contextmanager

import psycopg2
import psycopg2.extensions
import psycopg2.pool
from psycopg2.extras import RealDictCursor

from .config import DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASS, DB_POOL_MIN, DB_POOL_MAX

_CONN_KWARGS = dict(host=DB_HOST, port=DB_PORT, dbname=DB_NAME, user=DB_USER, password=DB_PASS)

_pool: psycopg2.pool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    """Cria o pool na primeira utilização (o import do módulo não conecta no banco)."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(DB_POOL_MIN, DB_POOL_MAX, **_CONN_KWARGS)
    return _pool


def _is_alive(conn) -> bool:
    """Detecta conexões derrubadas pelo servidor (ex.: restart do Postgres) antes de usá-las."""
    if conn.closed:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return True
    except psycopg2.Error:
        return False


def _acquire():
    """Retorna (conexão, veio_do_pool). Erros de conexão sobem como psycopg2.OperationalError."""
    pool = _get_pool()
    for _ in range(DB_POOL_MAX + 1):
        try:
            conn = pool.getconn()
        except psycopg2.pool.PoolError:
            # Pool esgotado: conexão avulsa (mesmo comportamento de antes do pool)
            return psycopg2.connect(**_CONN_KWARGS), False
        if _is_alive(conn):
            return conn, True
        pool.putconn(conn, close=True)
    return psycopg2.connect(**_CONN_KWARGS), False


def _release(conn, pooled: bool):
    if not pooled:
        conn.close()
        return
    broken = bool(conn.closed) or conn.info.transaction_status == psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN
    try:
        _get_pool().putconn(conn, close=broken)
    except psycopg2.pool.PoolError:  # pool já fechado (shutdown)
        conn.close()


@contextmanager
def get_connection():
    """Conexão do pool dentro de uma transação (commit ao sair, rollback em exceção)."""
    conn, pooled = _acquire()
    try:
        with conn:
            yield conn
    finally:
        _release(conn, pooled)


@contextmanager
def get_cursor(dict_rows: bool = False):
    """Cursor dentro de uma transação. dict_rows=True retorna linhas como dict (RealDictCursor)."""
    with get_connection() as conn:
        with conn.cursor(cursor_factory=RealDictCursor if dict_rows else None) as cur:
            yield cur


def close_pool():
    """Fecha todas as conexões do pool (shutdown da aplicação)."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None


def ensure_tables():
    """Cria as tabelas agent, user, auditor, thread, chat e chat_thread se não existirem, mantendo apenas a última versão."""
    conn, pooled = _acquire()  # erro de conexão sobe para o lifespan (que só registra o aviso)
    try:
        with conn:
            with conn.cursor() as cur:
                # 1. Tabela agent
                cur.execute("""
                CREATE TABLE IF NOT EXISTS agent (
                    id            VARCHAR(36) PRIMARY KEY,
                    title         TEXT        NOT NULL,
                    name          TEXT,
                    system_prompt TEXT,
                    email         TEXT,
                    overview      TEXT,
                    creation      TIMESTAMP   NOT NULL DEFAULT NOW(),
                    modification  TIMESTAMP   NOT NULL DEFAULT NOW(),
                    sort_order    INTEGER     DEFAULT 0,
                    active        BOOLEAN     DEFAULT TRUE,
                    faq_content   TEXT        DEFAULT '',
                    notebooklm_profile VARCHAR(100) DEFAULT 'default',
                    hide          BOOLEAN     DEFAULT FALSE
                );
                """)

                # Migration: add notebooklm_profile column if missing (existing DBs)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE agent ADD COLUMN notebooklm_profile VARCHAR(100) DEFAULT 'default';
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # Migration: add hide column if missing (existing DBs)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE agent ADD COLUMN hide BOOLEAN DEFAULT FALSE;
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # Migration: add logo_base64 column if missing (existing DBs)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE agent ADD COLUMN logo_base64 TEXT;
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # Migration: agent.name único (o widget localiza o agente pelo name; o id do notebook é volátil).
                # Antes de criar o índice, renomeia duplicados mantendo o registro ativo/mais recente com o name original.
                cur.execute("""
                UPDATE agent a
                SET name = a.name || '_OLD_' || LEFT(a.id, 8), modification = NOW()
                FROM (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY name ORDER BY active DESC, modification DESC NULLS LAST, creation DESC
                    ) AS rn
                    FROM agent
                    WHERE name IS NOT NULL
                ) d
                WHERE a.id = d.id AND d.rn > 1;
                """)
                cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_name_key ON agent (name);")

                # 2. Tabela auditor
                cur.execute("""
                CREATE TABLE IF NOT EXISTS auditor (
                    id       SERIAL       PRIMARY KEY,
                    login    VARCHAR(255) UNIQUE NOT NULL,
                    senha    VARCHAR(255) NOT NULL,
                    name     VARCHAR(255),
                    nickname VARCHAR(100),
                    icon_svg TEXT,
                    email    VARCHAR(255)
                );
                """)

                # 3. Tabela thread
                cur.execute("""
                CREATE TABLE IF NOT EXISTS thread (
                    id        VARCHAR(36) PRIMARY KEY,
                    subject   TEXT,
                    faq_added BOOLEAN     DEFAULT FALSE
                );
                """)

                # 4. Tabela user
                cur.execute("""
                CREATE TABLE IF NOT EXISTS "user" (
                    id    SERIAL       PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    name  VARCHAR(255),
                    cnpj  VARCHAR(255),
                    company_data JSONB
                );
                """)

                # Migration: add company_data column if missing (existing DBs)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE "user" ADD COLUMN company_data JSONB;
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # 5. Tabela chat
                cur.execute("""
                CREATE TABLE IF NOT EXISTS chat (
                    id             SERIAL      PRIMARY KEY,
                    user_id        INTEGER     REFERENCES "user"(id) ON DELETE CASCADE,
                    agent_id       VARCHAR(36) REFERENCES agent(id) ON DELETE CASCADE,
                    message        TEXT,
                    created_at     TIMESTAMP   NOT NULL DEFAULT NOW(),
                    origem         VARCHAR(10) DEFAULT 'sistema',
                    feedback_thumb INTEGER,
                    feedback_text  TEXT,
                    auditor_id     INTEGER     REFERENCES auditor(id) ON DELETE SET NULL
                );
                """)

                # Migration: recibos de entrega/leitura (estilo WhatsApp) nas mensagens enviadas ao usuário
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE chat ADD COLUMN delivered_at TIMESTAMP;
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE chat ADD COLUMN read_at TIMESTAMP;
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # 6. Tabela chat_thread
                cur.execute("""
                CREATE TABLE IF NOT EXISTS chat_thread (
                    id              SERIAL      PRIMARY KEY,
                    thread_id       VARCHAR(36) REFERENCES thread(id) ON DELETE CASCADE,
                    chat_id         INTEGER     REFERENCES chat(id) ON DELETE CASCADE,
                    feedback_rating INTEGER     CHECK (feedback_rating >= 1 AND feedback_rating <= 5)
                );
                """)
                # 7. Tabela notebooklm_profile (conta Google por profile: registro das renovações de autenticação)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS notebooklm_profile (
                    profile          VARCHAR(100) PRIMARY KEY,
                    renewed_at       TIMESTAMP,
                    renewed_valid    BOOLEAN,
                    cookies_count    INTEGER,
                    cookies_expire_at TIMESTAMP,
                    creation         TIMESTAMP    NOT NULL DEFAULT NOW(),
                    modification     TIMESTAMP    NOT NULL DEFAULT NOW()
                );
                """)

                # Migration: perfil do auditor (suporte | comercial | admin) — controla o menu Comercial
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE auditor ADD COLUMN perfil VARCHAR(20) NOT NULL DEFAULT 'suporte';
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)

                # 8. Tabela oportunidade (oportunidades comerciais detectadas pela IA nos chats)
                cur.execute("""
                CREATE TABLE IF NOT EXISTS oportunidade (
                    id           SERIAL       PRIMARY KEY,
                    thread_id    VARCHAR(36)  NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                    produto_id   VARCHAR(100) NOT NULL,
                    produto_nome VARCHAR(255),
                    produto_url  TEXT,
                    motivo       TEXT,
                    trecho       TEXT,
                    confianca    REAL,
                    status       VARCHAR(20)  NOT NULL DEFAULT 'nova',
                    auditor_id   INTEGER      REFERENCES auditor(id) ON DELETE SET NULL,
                    created_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
                    updated_at   TIMESTAMP    NOT NULL DEFAULT NOW(),
                    UNIQUE (thread_id, produto_id)
                );
                """)
                # Migration: tipo de sinal que gerou a oportunidade (dor_relatada | interesse_compra | pedido_recurso_ausente)
                cur.execute("""
                DO $$ BEGIN
                    ALTER TABLE oportunidade ADD COLUMN sinal VARCHAR(30);
                EXCEPTION
                    WHEN duplicate_column THEN NULL;
                END $$;
                """)
                # Migration: notas do vendedor (Markdown) sobre a oportunidade
                cur.execute("""
                ALTER TABLE oportunidade
                    ADD COLUMN IF NOT EXISTS notas TEXT,
                    ADD COLUMN IF NOT EXISTS notas_updated_at TIMESTAMP,
                    ADD COLUMN IF NOT EXISTS notas_auditor_id INTEGER REFERENCES auditor(id) ON DELETE SET NULL;
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS oportunidade_status_idx ON oportunidade (status, created_at DESC);")

                # 9. Tabela portfolio_produto (preenchida pelo script atualizar_portfolio.py via cron)
                from ..repositories.portfolio import DDL as PORTFOLIO_DDL  # import local: evita ciclo
                cur.execute(PORTFOLIO_DDL)
        print("[DB] Tabelas agent, user, auditor, chat, thread, chat_thread, notebooklm_profile, oportunidade e portfolio_produto verificadas/criadas com sucesso.")
    except Exception as e:
        print("[DB] Erro ao criar tabelas:", e)
    finally:
        _release(conn, pooled)
