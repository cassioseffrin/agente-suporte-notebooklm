"""
Autenticação por API key (header Authorization: Bearer <BACKEND_API_KEY>).

Nas rotas, usar como dependência:  @router.get("/x", dependencies=[require_api_key])
"""

from fastapi import Depends, Header, HTTPException, Query

from .config import BACKEND_API_KEY


def verify_api_key(authorization: str = Header(None)):
    if not authorization or authorization != f"Bearer {BACKEND_API_KEY}":
        raise HTTPException(status_code=401, detail="Unauthorized")


def verify_api_key_or_token(authorization: str = Header(None), token: str = Query(None)):
    """Variante para SSE: o EventSource do browser não envia headers, então aceita ?token=."""
    verify_api_key(authorization or (f"Bearer {token}" if token else None))


require_api_key = Depends(verify_api_key)
require_api_key_or_token = Depends(verify_api_key_or_token)
