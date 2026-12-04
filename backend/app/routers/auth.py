"""Login de auditores."""

from fastapi import APIRouter, HTTPException

from ..repositories import users as users_repo
from ..schemas import LoginRequest

router = APIRouter()


@router.post("/login")
async def login(request: LoginRequest):
    try:
        auditor = users_repo.authenticate_auditor(request.login, request.senha)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro no servidor: {e}")
    if not auditor:
        raise HTTPException(status_code=401, detail="Credenciais incorretas")
    return {
        "status": "ok",
        "user": {
            "id": auditor["id"],
            "login": auditor["login"],
            "name": auditor["name"],
            "nickname": auditor["nickname"],
            "icon_svg": auditor["icon_svg"],
            "email": auditor["email"],
            "perfil": auditor.get("perfil") or "suporte",
        }
    }
