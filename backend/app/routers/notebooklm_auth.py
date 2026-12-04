"""Autenticação/perfis do NotebookLM (storage_state.json por profile)."""

import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile

from ..core.config import BACKEND_DIR
from ..core.security import require_api_key
from ..repositories import agents as agents_repo
from ..repositories import notebooklm_profiles as profiles_repo
from ..schemas import DeleteProfileRequest, RenameProfileRequest
from ..services.notebooklm import get_notebooklm_cmd

router = APIRouter()


def _iso_utc(dt: datetime | None) -> str | None:
    """Timestamp UTC (naive) do banco -> ISO 8601 com 'Z'."""
    return dt.isoformat() + "Z" if dt else None


def _get_renewals() -> dict[str, dict]:
    """Renovações registradas no banco (falha no banco não derruba o status)."""
    try:
        return profiles_repo.get_renewals()
    except Exception as e:
        print(f"[authStatus] Erro ao buscar renovações no banco: {e}")
        return {}


_PROFILE_RE = re.compile(r"[A-Za-z0-9_.-]+")
_MASTER_TOKEN_KEYS = {"master_token", "email", "android_id"}


async def _run_cli(cmd: list[str], timeout: int) -> tuple[bool, str]:
    """Executa o notebooklm e devolve (ok, saída de erro resumida)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False, f"timeout ({timeout}s)"
    except Exception as e:
        return False, str(e)
    return proc.returncode == 0, (stderr.decode().strip() or stdout.decode().strip())[:300]


# Cookies que de fato mantêm a sessão Google. Os demais (ex.: __Secure-STRP, que vive
# minutos) expiram sozinhos sem afetar o login e não devem definir a expiração.
_AUTH_COOKIES = {
    "SID", "HSID", "SSID", "APISID", "SAPISID",
    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PSIDTS", "__Secure-3PSIDTS",
}


def _session_expiry_ts(cookies: list) -> float | None:
    """Expiração (epoch) mais cedo entre os cookies de autenticação; fallback: todos."""
    def _exp(c):
        e = c.get("expires") if isinstance(c, dict) else None
        return e if isinstance(e, (int, float)) and e > 0 else None

    auth = [e for c in cookies if c.get("name") in _AUTH_COOKIES and (e := _exp(c))]
    expires = auth or [e for c in cookies if (e := _exp(c))]
    return min(expires) if expires else None


def _cookies_summary(session_file: Path) -> tuple[int, datetime | None]:
    """(quantidade de cookies, expiração da sessão) do storage_state.json."""
    try:
        cookies = json.loads(session_file.read_text()).get("cookies", [])
    except Exception:
        return 0, None
    exp = _session_expiry_ts(cookies)
    return len(cookies), (datetime.utcfromtimestamp(exp) if exp else None)


async def _upload_master_token(profile: str, content: bytes, data: dict) -> dict:
    """
    Salva o master_token.json do profile (permissão 600) e gera o storage_state.json
    a partir dele. Se a geração falhar, restaura o master_token anterior.
    """
    if not all(isinstance(data[k], str) and data[k] for k in _MASTER_TOKEN_KEYS):
        raise HTTPException(status_code=400, detail="master_token.json inválido: campos vazios.")

    profile_dir = Path.home() / ".notebooklm" / "profiles" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)
    token_file = profile_dir / "master_token.json"
    session_file = profile_dir / "storage_state.json"
    backup = token_file.with_suffix(".json.bak")

    had_previous = token_file.exists()
    if had_previous:
        shutil.copy2(token_file, backup)

    # Grava já com 0600 (o arquivo equivale à senha da conta Google)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
    os.chmod(token_file, 0o600)
    print(f"[uploadAuthState] profile={profile} master_token.json recebido (conta {data['email']})")

    # Gera cookies a partir do master token e confirma que funcionam
    binary = get_notebooklm_cmd(profile)[0]
    ok, err = await _run_cli(
        [binary, "-p", profile, "login", "--master-token-refresh", "--storage", str(session_file)],
        timeout=120,
    )
    if ok:
        ok, err = await _run_cli(get_notebooklm_cmd(profile, "auth", "refresh", "--verify", "--quiet"), timeout=120)

    if not ok:
        print(f"[uploadAuthState] master token rejeitado (profile={profile}): {err}")
        if had_previous:
            shutil.copy2(backup, token_file)
        else:
            token_file.unlink(missing_ok=True)
        raise HTTPException(
            status_code=400,
            detail=f"O master token não conseguiu gerar uma sessão válida; arquivo descartado. Detalhe: {err}",
        )

    renewed_at = datetime.utcnow()
    cookies_count, expires_at = _cookies_summary(session_file)
    try:
        profiles_repo.register_renewal(profile, renewed_at, True, cookies_count, expires_at)
    except Exception as e:
        print(f"[uploadAuthState] erro ao registrar renovação no banco (profile={profile}): {e}")

    return {
        "status": "ok",
        "profile": profile,
        "kind": "master_token",
        "saved": True,
        "valid": True,
        "bytes": len(content),
        "cookies_count": cookies_count,
        "renewed_at": _iso_utc(renewed_at),
        "message": (
            f"✅ Master token salvo e sessão gerada para {data['email']} (profile: {profile}). "
            "O cron passa a renovar esta conta sozinho."
        ),
    }


@router.get("/refreshAuth", dependencies=[require_api_key])
async def refresh_auth(profile: str | None = None):
    """
    Renova a autenticação do NotebookLM via auth_manager (todos os profiles, ou só `profile`).
    Lê as variáveis MAC_HOST e MAC_USER do ambiente (fallback via SCP).
    """

    auth_manager_path = BACKEND_DIR / "auth_manager.py"
    spec = importlib.util.spec_from_file_location("auth_manager", auth_manager_path)
    auth_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(auth_module)

    mac_host = os.environ.get("MAC_HOST")
    mac_user = os.environ.get("MAC_USER")

    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: auth_module.check_and_renew(
                mac_host=mac_host, mac_user=mac_user, profile=(profile or "").strip() or None
            )
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao renovar autenticação: {e}")

    failed = [name for name, ok in result.items() if not ok]
    if not result or failed:
        raise HTTPException(
            status_code=500,
            detail=f"Renovação falhou para: {', '.join(failed) or 'nenhum profile encontrado'}. "
                   "Intervenção manual necessária.",
        )
    return {"status": "ok", "renewed": result}


@router.post("/uploadAuthState", dependencies=[require_api_key])
async def upload_auth_state(
    file: UploadFile = File(...),
    profile: str = "default",
):
    """
    Recebe um arquivo de autenticação do NotebookLM e salva no profile
    (~/.notebooklm/profiles/<profile>/). Aceita dois tipos:
      - storage_state.json (cookies): salva e valida com 'notebooklm list'.
      - master_token.json (login --master-token): salva com permissão 600 e gera
        o storage_state.json a partir dele (o keepalive do cron passa a renovar sozinho).
    """

    # Sanitizar nome do profile (vira nome de diretório)
    profile = profile.strip() or "default"
    if not _PROFILE_RE.fullmatch(profile) or profile in (".", ".."):
        raise HTTPException(status_code=400, detail="Nome de profile inválido.")

    # --- 1. Ler conteúdo ---
    content = await file.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Arquivo vazio.")

    # --- 2. Validar JSON e estrutura mínima ---
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Arquivo JSON inválido: {e}")

    if isinstance(data, dict) and _MASTER_TOKEN_KEYS <= data.keys():
        return await _upload_master_token(profile, content, data)

    if not isinstance(data, dict) or "cookies" not in data:
        raise HTTPException(
            status_code=400,
            detail="Estrutura inválida: envie o storage_state.json (chave 'cookies') "
                   "ou o master_token.json do profile."
        )

    cookies_count = len(data.get("cookies", []))

    # --- 3. Salvar no diretório do profile (com backup do anterior) ---
    profile_dir = Path.home() / ".notebooklm" / "profiles" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    session_file = profile_dir / "storage_state.json"

    if session_file.exists():
        backup = session_file.with_suffix(".json.bak")
        shutil.copy2(session_file, backup)
        print(f"[uploadAuthState] backup salvo em {backup}")

    session_file.write_bytes(content)
    print(f"[uploadAuthState] profile={profile} storage_state.json atualizado ({len(content)} bytes, {cookies_count} cookies)")

    # --- 4. Validar executando notebooklm -p <profile> list ---
    valid = False
    try:
        cmd = get_notebooklm_cmd(profile, "list")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        valid = proc.returncode == 0
        stderr_txt = stderr.decode().strip()
        stdout_txt = stdout.decode().strip()
        err_msg = stderr_txt or stdout_txt
        if not valid:
            print(f"[uploadAuthState] validação falhou (profile={profile}): {err_msg[:300]}")
        else:
            print(f"[uploadAuthState] sessão validada com sucesso (profile={profile}).")
    except asyncio.TimeoutError:
        print(f"[uploadAuthState] timeout na validação (profile={profile})")
    except Exception as e:
        print(f"[uploadAuthState] erro na validação (profile={profile}): {e}")

    # --- 5. Registrar a data/hora da renovação no banco ---
    renewed_at = datetime.utcnow()
    expires = [
        c["expires"] for c in data.get("cookies", [])
        if isinstance(c, dict) and isinstance(c.get("expires"), (int, float)) and c["expires"] > 0
    ]
    try:
        profiles_repo.register_renewal(
            profile,
            renewed_at,
            valid,
            cookies_count,
            datetime.utcfromtimestamp(min(expires)) if expires else None,
        )
    except Exception as e:
        print(f"[uploadAuthState] erro ao registrar renovação no banco (profile={profile}): {e}")

    return {
        "status": "ok",
        "profile": profile,
        "saved": True,
        "valid": valid,
        "bytes": len(content),
        "cookies_count": cookies_count,
        "renewed_at": _iso_utc(renewed_at),
        "message": (
            f"✅ Autenticação renovada e validada com sucesso! (profile: {profile})"
            if valid else
            f"⚠️ Arquivo salvo, mas a validação falhou. O token pode estar expirado - tente gerar um novo no Mac. (profile: {profile})"
        ),
    }


@router.get("/authStatus")
async def auth_status(profile: str = "default"):
    """
    Verifica o status do storage_state.json do NotebookLM no servidor para um profile específico.
    Retorna se o arquivo existe, quantos cookies tem, quais expiram e quando.
    """

    profile = profile.strip() or "default"
    renewal = _get_renewals().get(profile) or {}
    renewed_at = _iso_utc(renewal.get("renewed_at"))

    # Tentar profile-based path primeiro, fallback para legacy path
    profile_file = Path.home() / ".notebooklm" / "profiles" / profile / "storage_state.json"
    legacy_file = Path.home() / ".notebooklm" / "storage_state.json"

    if profile_file.exists():
        session_file = profile_file
    elif profile == "default" and legacy_file.exists():
        session_file = legacy_file
    else:
        return {
            "profile": profile,
            "exists": False,
            "valid": False,
            "cookies_count": 0,
            "expires_at": None,
            "file_age_hours": None,
            "renewed_at": renewed_at,
            "message": f"Arquivo storage_state.json não encontrado para o profile '{profile}'.",
        }

    try:
        raw = session_file.read_bytes()
        data = json.loads(raw)
        cookies = data.get("cookies", [])
        cookies_count = len(cookies)

        # Expiração da sessão (cookies de autenticação Google)
        now_ts = time.time()
        nearest_expiry_ts = _session_expiry_ts(cookies)
        if nearest_expiry_ts:
            nearest_expiry = datetime.utcfromtimestamp(nearest_expiry_ts)
            is_expired = nearest_expiry_ts < now_ts
            expires_at_iso = nearest_expiry.isoformat() + "Z"
        else:
            is_expired = False
            expires_at_iso = None

        # Idade do arquivo em horas
        file_mtime = session_file.stat().st_mtime
        file_age_hours = round((now_ts - file_mtime) / 3600, 1)

        # Validar executando notebooklm -p <profile> list (rápido, timeout curto)
        valid_session = False
        try:
            cmd = get_notebooklm_cmd(profile, "list")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            valid_session = proc.returncode == 0
        except (asyncio.TimeoutError, FileNotFoundError):
            valid_session = not is_expired  # fallback: inferir pelo cookie

        if valid_session:
            message = "✅ Sessão ativa e válida."
        elif is_expired:
            message = "⚠️ Token expirado. Renove a autenticação."
        else:
            message = "⚠️ Sessão pode estar inválida. Recomenda-se renovar."

        return {
            "profile": profile,
            "exists": True,
            "valid": valid_session,
            "cookies_count": cookies_count,
            "expires_at": expires_at_iso,
            "file_age_hours": file_age_hours,
            "renewed_at": renewed_at,
            "message": message,
        }
    except Exception as e:
        return {
            "profile": profile,
            "exists": True,
            "valid": False,
            "cookies_count": 0,
            "expires_at": None,
            "file_age_hours": None,
            "renewed_at": renewed_at,
            "message": f"Erro ao verificar o arquivo: {e}",
        }


@router.get("/authStatus/all")
async def auth_status_all():
    """
    Retorna o status de autenticação de TODOS os profiles distintos usados pelos agentes.
    Inclui quais agentes estão associados a cada profile.
    """

    # 1. Buscar todos os profiles distintos do banco
    profiles_map: dict[str, list[dict]] = {}
    try:
        for row in agents_repo.list_active_agents_with_profile():
            p = row["profile"]
            if p not in profiles_map:
                profiles_map[p] = []
            profiles_map[p].append({
                "id": row["id"],
                "name": row["name"],
                "title": row["title"],
                "logo_base64": row.get("logo_base64"),
            })
    except Exception as e:
        print(f"[authStatus/all] Erro ao buscar profiles: {e}")
        raise HTTPException(status_code=500, detail=f"Erro ao buscar profiles: {e}")

    if not profiles_map:
        profiles_map["default"] = []

    # 1.5. Buscar também os profiles que existem no disco (possuem storage_state.json) mas sem agentes
    profiles_dir = Path.home() / ".notebooklm" / "profiles"
    if profiles_dir.exists() and profiles_dir.is_dir():
        for p_dir in profiles_dir.iterdir():
            if p_dir.is_dir() and (p_dir / "storage_state.json").exists():
                p_name = p_dir.name
                if p_name not in profiles_map:
                    profiles_map[p_name] = []

    # 2. Para cada profile, verificar o status do storage_state.json
    renewals = _get_renewals()
    results = []
    for profile_name, agents_list in sorted(profiles_map.items()):
        renewed_at = _iso_utc((renewals.get(profile_name) or {}).get("renewed_at"))
        profile_file = Path.home() / ".notebooklm" / "profiles" / profile_name / "storage_state.json"
        legacy_file = Path.home() / ".notebooklm" / "storage_state.json"

        if profile_file.exists():
            session_file = profile_file
        elif profile_name == "default" and legacy_file.exists():
            session_file = legacy_file
        else:
            results.append({
                "profile": profile_name,
                "agents": agents_list,
                "exists": False,
                "valid": False,
                "cookies_count": 0,
                "expires_at": None,
                "file_age_hours": None,
                "renewed_at": renewed_at,
                "message": f"Sem autenticação configurada.",
            })
            continue

        try:
            raw = session_file.read_bytes()
            data = json.loads(raw)
            cookies = data.get("cookies", [])
            cookies_count = len(cookies)

            now_ts = time.time()
            nearest_expiry_ts = _session_expiry_ts(cookies)
            if nearest_expiry_ts:
                nearest_expiry = datetime.utcfromtimestamp(nearest_expiry_ts)
                is_expired = nearest_expiry_ts < now_ts
                expires_at_iso = nearest_expiry.isoformat() + "Z"
            else:
                is_expired = False
                expires_at_iso = None

            file_mtime = session_file.stat().st_mtime
            file_age_hours = round((now_ts - file_mtime) / 3600, 1)

            # Quick validation — skip for speed, infer from cookie expiry
            valid_session = not is_expired

            if valid_session:
                message = "✅ Sessão ativa e válida."
            elif is_expired:
                message = "⚠️ Token expirado. Renove a autenticação."
            else:
                message = "⚠️ Sessão pode estar inválida."

            results.append({
                "profile": profile_name,
                "agents": agents_list,
                "exists": True,
                "valid": valid_session,
                "cookies_count": cookies_count,
                "expires_at": expires_at_iso,
                "file_age_hours": file_age_hours,
                "renewed_at": renewed_at,
                "message": message,
            })
        except Exception as e:
            results.append({
                "profile": profile_name,
                "agents": agents_list,
                "exists": True,
                "valid": False,
                "cookies_count": 0,
                "expires_at": None,
                "file_age_hours": None,
                "renewed_at": renewed_at,
                "message": f"Erro: {e}",
            })

    return {"profiles": results}


@router.get("/notebooklm-version")
async def get_notebooklm_version():
    """
    Retorna a versão do NotebookLM CLI instalada no servidor.
    Executa 'notebooklm --version'.
    """
    try:
        env = os.environ.copy()
        venv_bin = os.path.dirname(sys.executable)
        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"

        proc = await asyncio.create_subprocess_exec(
            "notebooklm", "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode == 0:
            version_str = stdout.decode().strip()
            return {"version": version_str}
        else:
            err_msg = stderr.decode().strip()
            print(f"[get_notebooklm_version] Erro ao obter versão ({proc.returncode}): {err_msg}")
            return {"version": "Desconhecido", "error": f"Erro {proc.returncode}: {err_msg}"}
    except Exception as e:
        print(f"[get_notebooklm_version] Exceção ao obter versão: {e}")
        return {"version": "Desconhecido", "error": str(e)}


@router.post("/renameProfile", dependencies=[require_api_key])
async def rename_profile(request: RenameProfileRequest):
    """
    Renomeia um profile de autenticação:
    1. Atualiza todos os agentes que usam o old_profile no banco de dados para new_profile.
    2. Se existir uma pasta de sessão on-disk (~/.notebooklm/profiles/old_profile),
       renomeia a pasta para new_profile.
    """
    
    old_p = re.sub(r'[^a-z0-9-_]', '', request.old_profile.strip().lower())
    new_p = re.sub(r'[^a-z0-9-_]', '', request.new_profile.strip().lower())
    
    if not old_p or not new_p:
        raise HTTPException(status_code=400, detail="Nomes de profile inválidos.")
        
    if old_p == new_p:
        return {"status": "ok", "message": "Nomes iguais, nenhuma alteração necessária."}
        
    disk_renamed = False
    old_dir = Path.home() / ".notebooklm" / "profiles" / old_p
    new_dir = Path.home() / ".notebooklm" / "profiles" / new_p
    
    legacy_file = Path.home() / ".notebooklm" / "storage_state.json"
    if old_p == "default" and not old_dir.exists() and legacy_file.exists():
        try:
            new_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy_file, new_dir / "storage_state.json")
            disk_renamed = True
            print(f"[renameProfile] Sessão legado copiada de default para {new_p}")
        except Exception as e:
            print(f"[renameProfile] Erro ao migrar arquivo legado: {e}")
            
    if old_dir.exists() and old_dir.is_dir():
        try:
            if new_dir.exists():
                for item in old_dir.iterdir():
                    shutil.move(str(item), str(new_dir / item.name))
                old_dir.rmdir()
            else:
                shutil.move(str(old_dir), str(new_dir))
            disk_renamed = True
            print(f"[renameProfile] Pasta renomeada de {old_p} para {new_p}")
        except Exception as e:
            print(f"[renameProfile] Erro ao renomear pasta: {e}")
            raise HTTPException(status_code=500, detail=f"Erro ao renomear arquivos no disco: {e}")
            
    try:
        db_updated = agents_repo.rename_profile(old_p, new_p)
        profiles_repo.rename_profile(old_p, new_p)
        print(f"[renameProfile] {db_updated} agentes atualizados de {old_p} para {new_p}")
    except Exception as e:
        print(f"[renameProfile] Erro no banco de dados: {e}")
        raise HTTPException(status_code=500, detail=f"Erro no banco de dados: {e}")
            
    return {
        "status": "ok",
        "old_profile": old_p,
        "new_profile": new_p,
        "disk_renamed": disk_renamed,
        "agents_updated": db_updated,
        "message": f"Profile renomeado com sucesso! {db_updated} agente(s) e arquivos de sessão atualizados."
    }


@router.post("/deleteProfile", dependencies=[require_api_key])
async def delete_profile(request: DeleteProfileRequest):
    """
    Exclui um profile de autenticação de forma segura:
    1. Exige `confirm` igual ao nome do profile (confirmação digitada).
    2. Recusa (409) se algum agente ativo ainda usa o profile.
    3. Não apaga os arquivos: move ~/.notebooklm/profiles/<profile> para
       ~/.notebooklm/deleted_profiles/<profile>-<timestamp> (recuperável; o cron deixa de vê-lo).
    4. Remove o registro de renovações do banco.
    """
    profile = request.profile.strip()
    if not _PROFILE_RE.fullmatch(profile) or profile in (".", ".."):
        raise HTTPException(status_code=400, detail="Nome de profile inválido.")
    if request.confirm.strip() != profile:
        raise HTTPException(status_code=400, detail="Confirmação não confere com o nome do profile.")

    try:
        agents = agents_repo.list_active_agents_by_profile(profile)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Erro ao verificar agentes do profile: {e}")
    if agents:
        names = ", ".join(a["title"] or a["name"] for a in agents)
        raise HTTPException(
            status_code=409,
            detail=f"O profile '{profile}' ainda é usado por {len(agents)} agente(s) ativo(s): {names}. "
                   "Mova esses agentes para outro profile antes de excluir.",
        )

    profile_dir = Path.home() / ".notebooklm" / "profiles" / profile
    archived_to = None
    if profile_dir.is_dir():
        trash_dir = Path.home() / ".notebooklm" / "deleted_profiles"
        trash_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(trash_dir, 0o700)
        target = trash_dir / f"{profile}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}"
        try:
            shutil.move(str(profile_dir), str(target))
        except Exception as e:
            print(f"[deleteProfile] Erro ao arquivar pasta do profile {profile}: {e}")
            raise HTTPException(status_code=500, detail=f"Erro ao arquivar os arquivos do profile: {e}")
        archived_to = str(target)
        print(f"[deleteProfile] profile={profile} arquivado em {target}")

    try:
        db_deleted = profiles_repo.delete_profile(profile)
    except Exception as e:
        print(f"[deleteProfile] Erro no banco (profile={profile}): {e}")
        raise HTTPException(status_code=500, detail=f"Pasta arquivada, mas houve erro no banco de dados: {e}")

    if not archived_to and not db_deleted:
        raise HTTPException(status_code=404, detail=f"Profile '{profile}' não encontrado.")

    return {
        "status": "ok",
        "profile": profile,
        "archived_to": archived_to,
        "db_deleted": db_deleted,
        "message": f"Profile '{profile}' excluído. Os arquivos de sessão foram arquivados no servidor"
                   + (f" ({archived_to})." if archived_to else "."),
    }
