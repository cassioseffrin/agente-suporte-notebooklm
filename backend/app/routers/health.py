"""Healthcheck."""

from fastapi import APIRouter

from ..core.state import sessions

router = APIRouter()


@router.get("/health")
async def health():
    return {"status": "ok", "sessions_ativas": len(sessions)}
