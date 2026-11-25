"""Integração com o NotebookLM via CLI (notebooklm-py): consulta, streaming e limpeza da resposta."""

import asyncio
import json
import re
import shutil
import sys
import time
from pathlib import Path

from ..core.config import NOTEBOOKLM_TIMEOUT, PROJECT_ROOT


def get_notebooklm_cmd(profile: str, *args) -> list[str]:
    """
    Retorna a lista de argumentos para executar o notebooklm usando o arquivo de sessão correspondente.
    Usa '--storage <path>' para isolar as contas.
    """
    profile = profile.strip() or "default"
    
    profile_file = Path.home() / ".notebooklm" / "profiles" / profile / "storage_state.json"
    legacy_file = Path.home() / ".notebooklm" / "storage_state.json"
    
    if profile_file.exists():
        session_file = profile_file
    elif profile == "default" and legacy_file.exists():
        session_file = legacy_file
    else:
        session_file = profile_file

    # Buscar executável do notebooklm no venv local ou sys.executable antes do PATH global
    binary = "notebooklm"
    venv_bin = PROJECT_ROOT / "venv" / "bin" / "notebooklm"
    sys_bin = Path(sys.executable).parent / "notebooklm"
    if venv_bin.exists():
        binary = str(venv_bin)
    elif sys_bin.exists():
        binary = str(sys_bin)
    elif shutil.which("notebooklm"):
        binary = shutil.which("notebooklm")
        
    return [binary, "--storage", str(session_file)] + list(args)


def clean_notebooklm_response(text: str) -> str:
    """Limpa citações numéricas de fontes (ex: [1], [1, 2]) e substitui referências
    a 'notebook' por 'manual'/'manuais' na resposta do NotebookLM.
    """
    if not text:
        return text

    # 1. Remover citações entre colchetes:
    #    - numéricas: [1], [1, 2], [1-3], [1][2]
    #    - palavras-chave: [Excerpts from ...], [Trechos de ...], [Fonte: ...], [Sources: ...]
    #    - nomes de arquivos de fontes: [100. Pedido.pdf, FAQ.md], [Manual.pdf]
    #    - numerais circulados: ①-⑩ / ❶-❿
    text = re.sub(r'\s*\[\s*\d+(?:[\s,–-]+\d+)*\s*\](?!\()', '', text)
    text = re.sub(r'\s*\[(?:Excerpts? from|Trechos? de|Fontes?|Sources?)\b[^\]]*\](?!\()', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s*\[[^\]]*\.(?:pdf|txt|md|docx?|xlsx?|csv|rtf|odt|html?)[^\]]*\](?!\()', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s*[①-⑩❶-❿]', '', text)

    # Corrigir espaços em branco extras antes de pontuações ou no meio do texto
    text = re.sub(r'\s+([.,;:!?])', r'\1', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)

    # 2. Substituir variações de "notebook" por "manual" / "manuais"
    replacements = [
        (r'(?i)\bnas fontes do seu notebook\b', 'nas fontes do manual'),
        (r'(?i)\bnas fontes de seu notebook\b', 'nas fontes do manual'),
        (r'(?i)\bnas fontes dos seus notebooks\b', 'nas fontes dos manuais'),
        (r'(?i)\bnas fontes do notebook\b', 'nas fontes do manual'),
        (r'(?i)\bfontes do seu notebook\b', 'fontes do manual'),
        (r'(?i)\bfontes de seu notebook\b', 'fontes do manual'),
        (r'(?i)\bfontes do notebook\b', 'fontes do manual'),
        (r'(?i)\bnos seus notebooks\b', 'nos manuais'),
        (r'(?i)\bnos notebooks\b', 'nos manuais'),
        (r'(?i)\bno seu notebook\b', 'no manual'),
        (r'(?i)\bno notebook\b', 'no manual'),
        (r'(?i)\bdo seu notebook\b', 'do manual'),
        (r'(?i)\bde seu notebook\b', 'do manual'),
        (r'(?i)\bdo notebook\b', 'do manual'),
        (r'(?i)\bseu notebook\b', 'o manual'),
        (r'(?i)\bnotebooks\b', 'manuais'),
        (r'(?i)\bnotebook\b', 'manual'),
    ]

    for pattern, repl in replacements:
        def replace_match(match, r=repl):
            matched_str = match.group(0)
            if matched_str[0].isupper():
                return r[0].upper() + r[1:]
            return r

        text = re.sub(pattern, replace_match, text)

    return text


async def query_notebooklm(user_message: str, notebook_id: str, profile: str = "default", max_retries: int = 3) -> str:
    """Consulta o NotebookLM CLI com retry para falhas rápidas.
    NÃO faz retry em timeout (300s já consome quase todo o budget).
    Orçamento total: ~500s máx para caber no proxy_read_timeout do nginx (600s)."""
    if not notebook_id:
        return ""

    TIME_BUDGET = 500  # segundos máx para todas as tentativas (nginx=600s, sobra p/ rewrite+openai)
    t0 = time.monotonic()

    cmd = get_notebooklm_cmd(profile, "ask", user_message, "-n", notebook_id, "--new", "-y", "--json")
    print(f"[notebooklm] profile={profile!r} | notebook={notebook_id!r} | cmd={' '.join(cmd[:5])}...")

    for attempt in range(1, max_retries + 1):
        elapsed = time.monotonic() - t0
        if elapsed > TIME_BUDGET:
            print(f"[notebooklm] orçamento de tempo esgotado ({elapsed:.0f}s/{TIME_BUDGET}s) — abortando")
            break

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=NOTEBOOKLM_TIMEOUT,
            )

            if proc.returncode == 0:
                raw = stdout.decode()
                data = json.loads(raw)
                answer = data.get("answer", "")
                if answer.strip():
                    answer = clean_notebooklm_response(answer)
                    if attempt > 1:
                        print(f"[notebooklm] OK na tentativa {attempt}/{max_retries}")
                    return answer
                # answer vazio mesmo com rc=0 → tratar como falha e tentar de novo
                print(f"[notebooklm] tentativa {attempt}/{max_retries}: rc=0 mas answer vazio")
            else:
                stderr_text = stderr.decode()[:300]
                stdout_text = stdout.decode()[:300]
                print(
                    f"[notebooklm] tentativa {attempt}/{max_retries}: "
                    f"rc={proc.returncode} | stderr={stderr_text!r} | stdout={stdout_text!r}"
                )

            # Espera antes de tentar de novo (exceto na última tentativa)
            if attempt < max_retries:
                await asyncio.sleep(2 * attempt)  # backoff: 2s, 4s

        except asyncio.TimeoutError:
            # Timeout = 300s já consumidos → NÃO faz retry (estoura nginx)
            print(f"[notebooklm] TIMEOUT ({NOTEBOOKLM_TIMEOUT}s) — sem retry")
            return ""
        except Exception as e:
            print(f"[notebooklm] tentativa {attempt}/{max_retries}: erro: {e}")
            if attempt < max_retries:
                await asyncio.sleep(2)

    print(f"[notebooklm] FALHOU após {max_retries} tentativas ({time.monotonic() - t0:.0f}s)")
    return ""


async def query_notebooklm_streaming(user_message: str, notebook_id: str, profile: str = "default", push_fn=None):
    """Consulta o NotebookLM CLI e emite a resposta progressivamente via push_fn.
    
    Usa o mesmo CLI do query_notebooklm (com --json e retry), mas em vez de
    retornar tudo de uma vez, emite a resposta em parágrafos via push_fn
    para manter o efeito de streaming no SSE.
    
    push_fn(event_type, data_dict) é chamada para cada evento.
    Retorna a resposta final (string) ou string vazia se falhar.
    """
    if not notebook_id:
        return ""

    TIME_BUDGET = 500
    t0 = time.monotonic()
    max_retries = 3

    cmd = get_notebooklm_cmd(
        profile, "ask", user_message, "-n", notebook_id, "--new", "-y", "--json"
    )
    print(f"[notebooklm-stream] profile={profile!r} | notebook={notebook_id!r}")

    for attempt in range(1, max_retries + 1):
        elapsed = time.monotonic() - t0
        if elapsed > TIME_BUDGET:
            print(f"[notebooklm-stream] orçamento de tempo esgotado ({elapsed:.0f}s/{TIME_BUDGET}s)")
            break

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=NOTEBOOKLM_TIMEOUT,
            )

            if proc.returncode == 0:
                raw = stdout.decode()
                data = json.loads(raw)
                answer = data.get("answer", "")
                if answer.strip():
                    answer = clean_notebooklm_response(answer)
                    if attempt > 1:
                        print(f"[notebooklm-stream] OK na tentativa {attempt}/{max_retries}")

                    # --- Streaming da resposta em parágrafos ---
                    if push_fn:
                        _push_status = push_fn
                        _push_status("status", {"stage": "generating", "detail": "Preparando resposta..."})
                        
                        paragraphs = answer.split("\n")
                        for idx, paragraph in enumerate(paragraphs):
                            if paragraph.strip():
                                token_text = paragraph + ("\n" if idx < len(paragraphs) - 1 else "")
                                push_fn("token", {"text": token_text})
                                await asyncio.sleep(0.03)  # Pequeno delay para efeito visual
                            elif idx < len(paragraphs) - 1:
                                push_fn("token", {"text": "\n"})
                                await asyncio.sleep(0.01)

                    elapsed_final = time.monotonic() - t0
                    print(f"[notebooklm-stream] OK em {elapsed_final:.1f}s | {len(answer)} chars")
                    return answer

                print(f"[notebooklm-stream] tentativa {attempt}/{max_retries}: rc=0 mas answer vazio")
            else:
                stderr_text = stderr.decode()[:300]
                stdout_text = stdout.decode()[:300]
                print(
                    f"[notebooklm-stream] tentativa {attempt}/{max_retries}: "
                    f"rc={proc.returncode} | stderr={stderr_text!r} | stdout={stdout_text!r}"
                )

            if attempt < max_retries:
                await asyncio.sleep(2 * attempt)

        except asyncio.TimeoutError:
            print(f"[notebooklm-stream] TIMEOUT ({NOTEBOOKLM_TIMEOUT}s) — sem retry")
            return ""
        except Exception as e:
            print(f"[notebooklm-stream] tentativa {attempt}/{max_retries}: erro: {e}")
            if attempt < max_retries:
                await asyncio.sleep(2)

    print(f"[notebooklm-stream] FALHOU após {max_retries} tentativas ({time.monotonic() - t0:.0f}s)")
    return ""
