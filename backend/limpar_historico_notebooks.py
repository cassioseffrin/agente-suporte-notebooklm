#!/usr/bin/env python3
"""
Limpa o histórico de chat de TODOS os notebooks do NotebookLM, em todos os perfis (contas Google).

Equivale ao botão "Excluir histórico" da interface web: usa client.chat.delete_conversation()
da biblioteca notebooklm-py. Fontes, notas e instruções (custom prompt) NÃO são afetadas.

Perfis: cada pasta em ~/.notebooklm/profiles/<perfil>/storage_state.json (e o legado
~/.notebooklm/storage_state.json como perfil 'default', se existir).

Como o backend faz cada pergunta com `ask --new`, cada pergunta abre uma conversa nova. O
NotebookLM só expõe a conversa MAIS RECENTE de um notebook, então o script apaga a última,
pergunta de novo qual é a última e repete, até não sobrar nenhuma (ou até --max-por-notebook).

Script ISOLADO: não importa nada de app/ — só precisa da biblioteca notebooklm-py.

Uso:
  python limpar_historico_notebooks.py                    # limpa tudo e mostra o resumo
  python limpar_historico_notebooks.py --quiet            # só imprime erros (cron)
  python limpar_historico_notebooks.py --dry-run          # só mostra o que seria apagado
  python limpar_historico_notebooks.py --profile arpadrive   # só um perfil

Cron (todo dia às 23:45):
  45 23 * * * cd /home/arpa/agente-suporte-notebooklm/backend && /home/arpa/agente-suporte-notebooklm/venv/bin/python /home/arpa/agente-suporte-notebooklm/backend/limpar_historico_notebooks.py --quiet > /dev/null 2>> /var/log/notebooklm_limpeza_historico.log

Código de saída: 0 = ok, 1 = nenhum perfil/erro geral, 2 = parte dos notebooks/perfis falhou.
"""

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

from notebooklm import NotebookLMClient

NOTEBOOKLM_DIR = Path.home() / ".notebooklm"


def log(msg: str, quiet: bool) -> None:
    if not quiet:
        print(msg, flush=True)


def err(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [limpar_historico] {msg}", file=sys.stderr, flush=True)


def descobrir_perfis(somente: str | None) -> list[tuple[str, Path]]:
    perfis: list[tuple[str, Path]] = []
    pasta = NOTEBOOKLM_DIR / "profiles"
    if pasta.is_dir():
        for d in sorted(pasta.iterdir()):
            arq = d / "storage_state.json"
            if d.is_dir() and arq.exists():
                perfis.append((d.name, arq))
    legado = NOTEBOOKLM_DIR / "storage_state.json"
    if legado.exists() and not any(nome == "default" for nome, _ in perfis):
        perfis.append(("default", legado))
    if somente:
        perfis = [p for p in perfis if p[0] == somente]
    return perfis


async def limpar_notebook(client, nb_id: str, max_conv: int, dry_run: bool) -> int:
    """Apaga as conversas do notebook. Retorna quantas foram apagadas."""
    apagadas = 0
    vistas: set[str] = set()
    while apagadas < max_conv:
        conv_id = await client.chat.get_conversation_id(nb_id)
        if not conv_id or conv_id in vistas:
            break
        vistas.add(conv_id)
        if dry_run:
            return 1  # no dry-run só dá para ver a mais recente
        await client.chat.delete_conversation(nb_id, conv_id)
        apagadas += 1
    return apagadas


async def limpar_perfil(nome: str, arq: Path, args) -> tuple[int, int, int]:
    """Retorna (notebooks, conversas_apagadas, falhas)."""
    total_nb = total_conv = falhas = 0
    async with NotebookLMClient.from_storage(str(arq)) as client:
        notebooks = await client.notebooks.list()
        log(f"[{nome}] {len(notebooks)} notebook(s)", args.quiet)
        for nb in notebooks:
            total_nb += 1
            try:
                n = await limpar_notebook(client, nb.id, args.max_por_notebook, args.dry_run)
                total_conv += n
                if n:
                    acao = "tem histórico" if args.dry_run else f"{n} conversa(s) apagada(s)"
                    log(f"  - {nb.title or nb.id}: {acao}", args.quiet)
            except Exception as e:
                falhas += 1
                err(f"perfil={nome} notebook={nb.id} ({nb.title!r}): {e}")
    return total_nb, total_conv, falhas


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quiet", action="store_true", help="só imprime erros (stderr)")
    ap.add_argument("--dry-run", action="store_true", help="não apaga nada, só mostra")
    ap.add_argument("--profile", help="limpa só este perfil")
    ap.add_argument("--max-por-notebook", type=int, default=500,
                    help="limite de conversas apagadas por notebook em uma execução (padrão 500)")
    args = ap.parse_args()

    perfis = descobrir_perfis(args.profile)
    if not perfis:
        err("nenhum perfil com storage_state.json encontrado em ~/.notebooklm")
        return 1

    tot_nb = tot_conv = tot_falhas = 0
    for nome, arq in perfis:
        try:
            nb, conv, falhas = await limpar_perfil(nome, arq, args)
            tot_nb += nb
            tot_conv += conv
            tot_falhas += falhas
        except Exception as e:
            tot_falhas += 1
            err(f"perfil={nome}: falha ao abrir sessão/listar notebooks: {e}")

    verbo = "com histórico" if args.dry_run else "conversa(s) apagada(s)"
    log(f"\nResumo: {len(perfis)} perfil(is), {tot_nb} notebook(s), {tot_conv} {verbo}, {tot_falhas} falha(s)",
        args.quiet)
    return 2 if tot_falhas else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
