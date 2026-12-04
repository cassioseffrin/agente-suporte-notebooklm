"""Criação da aplicação FastAPI: middlewares, documentação, routers e ciclo de vida."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .core import config  # noqa: F401  (carrega o .env antes dos demais módulos)
from .core.database import close_pool, ensure_tables
from .core.docs import setup_docs
from .routers import admin, agents, atendimento, auth, chat, comercial, dashboard, faq, health, notebooklm_auth, presence, threads
from .tasks import session_cleanup_loop, tts_cache_cleanup_loop

# Ordem de registro das rotas (afeta a ordem no Swagger)
ROUTERS = (
    auth.router,
    chat.router,
    threads.router,
    agents.router,
    health.router,
    dashboard.router,
    comercial.router,
    notebooklm_auth.router,
    admin.router,
    presence.router,
    faq.router,
    atendimento.router,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Garante que as tabelas existem no banco
    try:
        ensure_tables()
    except Exception as e:
        print(f"[startup] Aviso: não foi possível verificar as tabelas: {e}")

    # Mantém referência às tasks para não serem coletadas pelo GC e para cancelá-las no shutdown
    background_tasks = [
        asyncio.create_task(session_cleanup_loop()),
        asyncio.create_task(tts_cache_cleanup_loop()),
    ]
    try:
        yield
    finally:
        for task in background_tasks:
            task.cancel()
        close_pool()


def create_app() -> FastAPI:
    app = FastAPI(
        title="ERP Assistant Backend",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    setup_docs(app)  # /docs, /redoc e /openapi.json protegidos por Basic Auth (DOCS_USER / DOCS_PASSWORD)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for router in ROUTERS:
        app.include_router(router)

    return app


app = create_app()
