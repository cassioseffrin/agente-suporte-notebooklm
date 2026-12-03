#!/usr/bin/env python3
"""
Gerenciador de autenticação do NotebookLM (keepalive por profile).

Para cada profile em ~/.notebooklm/profiles/<profile>/storage_state.json:
  1. Roda `notebooklm auth refresh --verify`: renova os cookies e confirma que
     funcionam. Se o profile tiver master_token.json (login --master-token),
     a própria biblioteca re-gera os cookies quando eles expiram.
  2. Se falhar e MAC_HOST/MAC_USER estiverem configurados, copia o
     storage_state.json do mesmo profile no Mac via SCP e valida de novo.
  3. Registra o resultado na tabela notebooklm_profile (aparece no dashboard).

Feito para rodar no cron a cada 15-20 min (intervalo recomendado pela notebooklm-py):

    */20 * * * * cd /opt/erp-agent/backend && /opt/erp-agent/venv/bin/python auth_manager.py --quiet

Uso:
    python auth_manager.py                      # todos os profiles
    python auth_manager.py --profile arpadrive  # um profile
    python auth_manager.py --mac-host 192.168.1.50 --mac-user seunome
"""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# Permite rodar como script (cron) a partir de backend/: torna o pacote `app` importável.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services.notebooklm import get_notebooklm_cmd  # noqa: E402  (carrega o .env via config)

PROFILES_DIR = Path.home() / ".notebooklm" / "profiles"
LOG_FILE = Path(os.environ.get("NOTEBOOKLM_AUTH_LOG", "/var/log/notebooklm_auth.log"))
REFRESH_TIMEOUT = 120

_quiet = False


def log(msg: str, *, always: bool = False):
    line = f"[{datetime.now().isoformat(timespec='seconds')}] {msg}"
    if always or not _quiet:
        print(line)
    try:
        with LOG_FILE.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def storage_file(profile: str) -> Path:
    return PROFILES_DIR / profile / "storage_state.json"


def list_profiles() -> list[str]:
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(p.parent.name for p in PROFILES_DIR.glob("*/storage_state.json"))


def refresh_profile(profile: str) -> tuple[bool, str]:
    """Roda `auth refresh --verify` para o profile. Retorna (ok, mensagem de erro)."""
    cmd = get_notebooklm_cmd(profile, "auth", "refresh", "--verify", "--quiet")
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=REFRESH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timeout ({REFRESH_TIMEOUT}s)"
    except FileNotFoundError as e:
        return False, f"notebooklm não encontrado: {e}"
    if result.returncode == 0:
        return True, ""
    return False, (result.stderr.strip() or result.stdout.strip())[:500]


def renew_via_scp(profile: str, mac_host: str, mac_user: str) -> bool:
    """Copia o storage_state.json do mesmo profile no Mac (guardando backup do atual)."""
    dest = storage_file(profile)
    tmp = dest.with_suffix(".json.scp")
    remote = f"{mac_user}@{mac_host}:.notebooklm/profiles/{profile}/storage_state.json"
    log(f"[{profile}] Transferindo sessão de {remote}...")
    try:
        result = subprocess.run(
            ["scp", "-q", "-o", "BatchMode=yes", remote, str(tmp)],
            capture_output=True, text=True, timeout=30,
        )
    except Exception as e:
        log(f"[{profile}] Erro no SCP: {e}", always=True)
        return False
    if result.returncode != 0:
        log(f"[{profile}] Falha no SCP: {result.stderr.strip()}", always=True)
        tmp.unlink(missing_ok=True)
        return False

    if dest.exists():
        shutil.copy2(dest, dest.with_suffix(".json.bak"))
    tmp.replace(dest)
    ok, err = refresh_profile(profile)
    if not ok:
        log(f"[{profile}] Sessão copiada do Mac também é inválida: {err}", always=True)
    return ok


def register_renewal(profile: str, valid: bool):
    """Grava a renovação no banco (falha no banco não derruba o keepalive)."""
    try:
        from app.repositories import notebooklm_profiles as profiles_repo

        cookies = json.loads(storage_file(profile).read_text()).get("cookies", [])
        expires = [
            c["expires"] for c in cookies
            if isinstance(c, dict) and isinstance(c.get("expires"), (int, float)) and c["expires"] > 0
        ]
        profiles_repo.register_renewal(
            profile,
            datetime.utcnow(),
            valid,
            len(cookies),
            datetime.utcfromtimestamp(min(expires)) if expires else None,
        )
    except Exception as e:
        log(f"[{profile}] Erro ao registrar renovação no banco: {e}", always=True)


def check_and_renew(
    mac_host: str | None = None,
    mac_user: str | None = None,
    profile: str | None = None,
) -> dict[str, bool]:
    """Renova os profiles e devolve {profile: ok}. Não encerra o processo."""
    profiles = [profile] if profile else list_profiles()
    if not profiles:
        log(f"Nenhum profile encontrado em {PROFILES_DIR}.", always=True)
        return {}

    results: dict[str, bool] = {}
    for name in profiles:
        if not storage_file(name).exists():
            log(f"[{name}] storage_state.json não encontrado.", always=True)
            results[name] = False
            continue

        ok, err = refresh_profile(name)
        if ok:
            log(f"[{name}] Sessão renovada e validada.")
        else:
            log(f"[{name}] Refresh falhou: {err}", always=True)
            if mac_host and mac_user:
                ok = renew_via_scp(name, mac_host, mac_user)
            if not ok:
                log(f"[{name}] Intervenção manual necessária: gere um novo storage_state.json "
                    f"no Mac e envie pelo /uploadAuthState.", always=True)

        register_renewal(name, ok)
        results[name] = ok
    return results


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="NotebookLM Auth Manager (keepalive por profile)")
    parser.add_argument("--profile", help="Renovar só este profile (padrão: todos)")
    parser.add_argument("--mac-host", default=os.environ.get("MAC_HOST"), help="IP/hostname do Mac (fallback SCP)")
    parser.add_argument("--mac-user", default=os.environ.get("MAC_USER"), help="Usuário SSH no Mac")
    parser.add_argument("--quiet", action="store_true", help="Só imprime erros (para o cron)")
    args = parser.parse_args()

    _quiet = args.quiet
    results = check_and_renew(mac_host=args.mac_host, mac_user=args.mac_user, profile=args.profile)
    sys.exit(0 if results and all(results.values()) else 1)
