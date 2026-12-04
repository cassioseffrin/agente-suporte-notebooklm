#!/usr/bin/env python3
"""
Atualiza o portfólio de produtos da Arpa no Postgres (tabela portfolio_produto) a partir do site.

Faz scraping de https://arpasistemas.net.br/soluções e de cada página /produtos/* listada nela,
converte para Markdown e grava um registro por produto (+ um registro '_visao_geral').
A análise comercial do backend (app/services/oportunidades.py) lê essa tabela.

Script ISOLADO: não importa nada de app/ — só precisa do .env (DB_*) e de psycopg2/python-dotenv.

Regras de segurança:
  - Se /soluções não puder ser lida ou trouxer menos de --min-produtos, nada é gravado.
  - Produto cuja página falhar mantém o conteúdo anterior (não é desativado).
  - Produto que sumiu da página /soluções é marcado ativo = FALSE (não é apagado).

Uso:
  python atualizar_portfolio.py                 # atualiza e mostra o resumo
  python atualizar_portfolio.py --quiet         # só imprime erros (cron)
  python atualizar_portfolio.py --dry-run       # faz o scraping e mostra o que mudaria, sem gravar
  python atualizar_portfolio.py --md ../manuais/portfolio_produtos.md   # também exporta o Markdown

Cron (a cada 6 horas):
  0 */6 * * * cd /home/arpa/agente-suporte-notebooklm/backend && /home/arpa/agente-suporte-notebooklm/venv/bin/python /home/arpa/agente-suporte-notebooklm/backend/atualizar_portfolio.py --quiet > /dev/null 2>> /var/log/portfolio_scraping.log

Código de saída: 0 = ok, 1 = erro (nada gravado), 2 = gravado, mas alguma página de produto falhou.
"""

import argparse
import hashlib
import html
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

SITE_BASE = "https://arpasistemas.net.br"
PAGINA_SOLUCOES = "/soluções"
VISAO_GERAL_ID = "_visao_geral"
UA = {"User-Agent": "Mozilla/5.0 (arpa-portfolio-bot)"}

# Nomes de exibição (o card do site traz o nome em minúsculas/caixa alta). Produto novo sem
# entrada aqui usa o nome do card do site em "Title Case" — basta acrescentar aqui se quiser outro.
NOMES = {
    "sistemacontrol": "Sistema Control", "pratto": "Pratto Control", "TEF": "TEF", "arpag": "Arpag",
    "SMART": "APP Smart Força de Vendas", "prevenda": "APP Pré-Venda", "checkstock": "APP Check Stock",
    "scanntech": "Clube de Promoções Scanntech", "pdvoffline": "PDV Offline", "controledelote": "Controle de Lote",
    "goc": "GOC", "integracaocontabil": "Integração Contábil", "ordemdeservico": "Ordem de Serviço",
    "agendadecobrança": "Agenda de Cobrança", "boletosautomaticos": "Boletos Automáticos Sicoob",
    "mdfe": "MDF-e", "admleite": "ADM Leite", "receituarioagronomico": "Receituário Agronômico",
    "backupemnuvem": "Backup em Nuvem", "arpabi": "Business Intelligence (Arpa BI)",
    "dashboardarpa": "Dashboard", "cte": "CT-e",
}

DDL = """
CREATE TABLE IF NOT EXISTS portfolio_produto (
    produto_id    VARCHAR(100) PRIMARY KEY,
    tipo          VARCHAR(20)  NOT NULL DEFAULT 'produto',
    nome          VARCHAR(255) NOT NULL,
    url           TEXT,
    titulo        TEXT,
    chamada       TEXT,
    conteudo_md   TEXT         NOT NULL,
    ordem         INTEGER,
    ativo         BOOLEAN      NOT NULL DEFAULT TRUE,
    hash          VARCHAR(64),
    criado_em     TIMESTAMP    NOT NULL DEFAULT NOW(),
    atualizado_em TIMESTAMP    NOT NULL DEFAULT NOW(),
    verificado_em TIMESTAMP    NOT NULL DEFAULT NOW()
);
"""

_quiet = False


def log(msg: str, erro: bool = False):
    if erro or not _quiet:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [portfolio] {msg}", file=sys.stderr if erro else sys.stdout)


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------

def baixar(path: str, timeout: int = 30) -> str:
    url = SITE_BASE + urllib.parse.quote(urllib.parse.unquote(path), safe="/")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


class _MD(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "header", "footer", "nav", "head"}
    BLOCK = {"p", "div", "section", "article", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "ul", "ol"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.lines: list[str] = []
        self.cur = ""
        self.prefix = ""

    def flush(self):
        t = re.sub(r"\s+", " ", self.cur).strip()
        if t:
            self.lines.append(self.prefix + t)
        self.cur, self.prefix = "", ""

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in self.BLOCK:
            self.flush()
            if tag in ("h1", "h2"):
                self.prefix = "### "
            elif tag in ("h3", "h4", "h5", "h6"):
                self.prefix = "#### "
            elif tag == "li":
                self.prefix = "- "

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if not self.skip and tag in self.BLOCK:
            self.flush()

    def handle_data(self, data):
        if not self.skip:
            self.cur += " " + data


_NOISE = re.compile(
    r"^(-\s*)?(conheça|saiba mais!?|fale com (uma consultora|a gente)|área revenda|suporte técnico|"
    r"whatsapp comercial|início|quem somos|planos|segmentos e soluções|conteúdos|seja uma revenda)$", re.I)
_CTA = re.compile(r"^(falar com consultora|clique e conheça|quero contratar|saiba mais)", re.I)


def html_para_md(page: str) -> tuple[str, str]:
    """(título da página, corpo em Markdown) sem menus, rodapés e linhas repetidas."""
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    titulo = html.unescape(m.group(1)).split("—")[0].strip() if m else ""
    p = _MD()
    p.feed(page)
    p.flush()
    out, vistos = [], set()
    for line in p.lines:
        bare = line.lstrip("#- ").strip()
        if _NOISE.match(bare) or len(bare) < 2 or bare.lower() in vistos:
            continue
        vistos.add(bare.lower())
        out.append(line)
    merged: list[str] = []  # junta títulos quebrados ("### Para" + "### confecções")
    for line in out:
        if merged and line.startswith("#") and merged[-1].startswith("#") and len(merged[-1]) < 20:
            merged[-1] = merged[-1] + " " + line.lstrip("# ")
        else:
            merged.append(line)
    return titulo, "\n\n".join(merged)


def limpar_produto(body: str) -> str:
    """Corta o rodapé de chamada comercial e as linhas de botão da página do produto."""
    body = re.split(r"\n\n### (Fale com a gente|Interessado nas soluções)", body)[0]
    return "\n\n".join(l for l in body.split("\n\n") if not _CTA.match(l.lstrip("#- ").strip()))


def _texto(fragmento: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragmento))).strip()


def cards_do_site(sol_html: str) -> list[dict]:
    """Cards do portfólio na ordem do site: path, nome do card e chamada."""
    cards, vistos = [], set()
    for art in re.findall(r'<article class="arpa-solutions-product">(.*?)</article>', sol_html, re.S):
        href = re.search(r'href="(/produtos/[^"#?]+)"', art)
        if not href or href.group(1) in vistos:
            continue
        vistos.add(href.group(1))
        h3 = re.search(r"<h3>(.*?)</h3>", art, re.S)
        p = re.search(r"<p>(.*?)</p>", art, re.S)
        cards.append({"path": href.group(1), "card_nome": _texto(h3.group(1)) if h3 else "",
                      "chamada": _texto(p.group(1)) if p else ""})
    # Fallback se o layout dos cards mudar: qualquer link /produtos/* da página
    for path in re.findall(r'href="(/produtos/[^"#?]+)"', sol_html):
        if path not in vistos:
            vistos.add(path)
            cards.append({"path": path, "card_nome": "", "chamada": ""})
    return cards


def _hash(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def coletar() -> tuple[dict, list[dict], list[str], list[str]]:
    """Retorna (visão geral, produtos, slugs listados no site, paths que falharam)."""
    sol = baixar(PAGINA_SOLUCOES)
    _, sol_md = html_para_md(sol)
    cards = cards_do_site(sol)

    produtos, slugs, falhas = [], [], []
    for ordem, card in enumerate(cards, 1):
        path = card["path"]
        slug = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        slugs.append(slug)
        try:
            titulo, corpo = html_para_md(baixar(path))
        except Exception as e:  # noqa: BLE001 — uma página fora do ar não derruba a atualização
            falhas.append(path)
            log(f"falha ao baixar {path}: {e}", erro=True)
            continue
        url = SITE_BASE + path
        conteudo = f"- **ID:** `{slug}`\n- **URL:** {url}\n\n{limpar_produto(corpo)}"
        produtos.append({
            "produto_id": slug, "tipo": "produto",
            "nome": NOMES.get(slug) or card["card_nome"].title() or titulo or slug,
            "url": url, "titulo": titulo, "chamada": card["chamada"], "conteudo_md": conteudo,
            "ordem": ordem, "hash": _hash(conteudo),
        })
        log(f"ok {path} ({len(conteudo)} chars)")

    visao = {
        "produto_id": VISAO_GERAL_ID, "tipo": "visao_geral", "nome": "Visão geral e segmentos atendidos",
        "url": SITE_BASE + PAGINA_SOLUCOES, "titulo": "Segmentos e soluções", "chamada": "",
        "conteudo_md": sol_md, "ordem": 0, "hash": _hash(sol_md),
    }
    return visao, produtos, slugs, falhas


def montar_markdown(visao: dict, produtos: list[dict]) -> str:
    partes = [
        "# Portfólio de Produtos — Arpa Sistemas",
        f"> Fonte: {SITE_BASE}{PAGINA_SOLUCOES} e páginas /produtos/*. Gerado automaticamente para uso dos "
        "agentes de IA (detecção de oportunidades comerciais).\n>\n"
        "> Nota: Certificado Digital não integra a lista por ter sido descontinuado como produto autônomo.",
        "## Índice",
    ]
    partes += [f"- **{p['nome']}** (`{p['produto_id']}`) — {p['url']} — {p['titulo'] or p['chamada']}" for p in produtos]
    partes.append(f"## {visao['nome']}\n\n{visao['conteudo_md']}")
    partes += [f"## Produto: {p['nome']}\n\n{p['conteudo_md']}" for p in produtos]
    return "\n\n".join(partes) + "\n"


# ---------------------------------------------------------------------------
# Banco
# ---------------------------------------------------------------------------

def conectar():
    if not os.environ.get("DB_PASS"):
        raise RuntimeError("DB_PASS não definido (.env do backend)")
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "192.168.50.21"), port=os.environ.get("DB_PORT", "5432"),
        dbname=os.environ.get("DB_NAME", "agente_suporte"), user=os.environ.get("DB_USER", "postgres"),
        password=os.environ["DB_PASS"], connect_timeout=15,
    )


def salvar(conn, itens: list[dict], slugs_site: list[str], dry_run: bool) -> dict:
    """Upsert em uma transação; `atualizado_em` só muda quando o conteúdo muda."""
    res = {"novos": [], "alterados": [], "inalterados": 0, "desativados": []}
    with conn, conn.cursor() as cur:
        cur.execute(DDL)
        cur.execute("SELECT produto_id, hash, ativo FROM portfolio_produto")
        atuais = {r[0]: (r[1], r[2]) for r in cur.fetchall()}
        for it in itens:
            anterior = atuais.get(it["produto_id"])
            if anterior is None:
                res["novos"].append(it["produto_id"])
            elif anterior[0] != it["hash"] or not anterior[1]:
                res["alterados"].append(it["produto_id"])
            else:
                res["inalterados"] += 1
            cur.execute("""
                INSERT INTO portfolio_produto
                    (produto_id, tipo, nome, url, titulo, chamada, conteudo_md, ordem, ativo, hash)
                VALUES (%(produto_id)s, %(tipo)s, %(nome)s, %(url)s, %(titulo)s, %(chamada)s,
                        %(conteudo_md)s, %(ordem)s, TRUE, %(hash)s)
                ON CONFLICT (produto_id) DO UPDATE SET
                    tipo = EXCLUDED.tipo, nome = EXCLUDED.nome, url = EXCLUDED.url,
                    titulo = EXCLUDED.titulo, chamada = EXCLUDED.chamada,
                    conteudo_md = EXCLUDED.conteudo_md, ordem = EXCLUDED.ordem, ativo = TRUE,
                    hash = EXCLUDED.hash,
                    atualizado_em = CASE WHEN portfolio_produto.hash IS DISTINCT FROM EXCLUDED.hash
                                           OR NOT portfolio_produto.ativo
                                         THEN NOW() ELSE portfolio_produto.atualizado_em END,
                    verificado_em = NOW();
            """, it)
        cur.execute("""
            UPDATE portfolio_produto SET ativo = FALSE, atualizado_em = NOW()
             WHERE tipo = 'produto' AND ativo AND NOT (produto_id = ANY(%s))
         RETURNING produto_id;
        """, (slugs_site,))
        res["desativados"] = [r[0] for r in cur.fetchall()]
        if dry_run:
            conn.rollback()
    return res


def main() -> int:
    global _quiet
    ap = argparse.ArgumentParser(description="Atualiza a tabela portfolio_produto a partir do site da Arpa.")
    ap.add_argument("--quiet", action="store_true", help="Só imprime erros (para o cron)")
    ap.add_argument("--dry-run", action="store_true", help="Não grava no banco; só mostra o que mudaria")
    ap.add_argument("--md", metavar="ARQUIVO", help="Também exporta o portfólio em Markdown nesse arquivo")
    ap.add_argument("--min-produtos", type=int, default=5,
                    help="Aborta sem gravar se o site listar menos produtos que isso (padrão: 5)")
    args = ap.parse_args()
    _quiet = args.quiet

    try:
        visao, produtos, slugs, falhas = coletar()
    except Exception as e:  # noqa: BLE001
        log(f"ERRO ao ler {SITE_BASE}{PAGINA_SOLUCOES}: {e} — nada foi gravado", erro=True)
        return 1

    if len(slugs) < args.min_produtos:
        log(f"ERRO: o site listou só {len(slugs)} produto(s) (mínimo {args.min_produtos}). "
            "Layout mudou? Nada foi gravado.", erro=True)
        return 1

    try:
        conn = conectar()
        try:
            res = salvar(conn, [visao] + produtos, slugs, args.dry_run)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        log(f"ERRO ao gravar no banco: {e}", erro=True)
        return 1

    if args.md:
        Path(args.md).write_text(montar_markdown(visao, produtos), encoding="utf-8")
        log(f"Markdown exportado em {args.md}")

    prefixo = "[DRY-RUN] " if args.dry_run else ""
    resumo = (f"{prefixo}{len(produtos)} produto(s) lidos de {len(slugs)} no site | "
              f"novos={res['novos'] or 0} alterados={res['alterados'] or 0} "
              f"inalterados={res['inalterados']} desativados={res['desativados'] or 0} "
              f"falhas={falhas or 0}")
    if falhas:
        log(resumo, erro=True)
        return 2
    log(resumo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
