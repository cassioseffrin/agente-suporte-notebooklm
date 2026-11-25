"""Enriquecimento assíncrono dos dados da empresa via CNPJ (BrasilAPI / ReceitaWS)."""

import httpx

from ..repositories import users as users_repo


def _normalize_cnpj(cnpj: str) -> str:
    """Remove formatação do CNPJ, mantendo apenas dígitos."""
    return ''.join(c for c in cnpj if c.isdigit())


def _parse_brasilapi(data: dict) -> dict:
    """Parse da resposta da BrasilAPI para formato normalizado."""
    return {
        "cnpj": data.get("cnpj", ""),
        "razao_social": data.get("razao_social", ""),
        "nome_fantasia": data.get("nome_fantasia", ""),
        "situacao_cadastral": data.get("descricao_situacao_cadastral", ""),
        "data_inicio_atividade": data.get("data_inicio_atividade", ""),
        "natureza_juridica": data.get("natureza_juridica", ""),
        "porte": data.get("porte", ""),
        "capital_social": data.get("capital_social", 0),
        "atividade_principal": {
            "codigo": str(data.get("cnae_fiscal", "")),
            "descricao": data.get("cnae_fiscal_descricao", ""),
        },
        "atividades_secundarias": [
            {"codigo": str(a.get("codigo", "")), "descricao": a.get("descricao", "")}
            for a in (data.get("cnaes_secundarios") or [])
        ],
        "endereco": {
            "logradouro": data.get("logradouro", ""),
            "numero": data.get("numero", ""),
            "complemento": data.get("complemento", ""),
            "bairro": data.get("bairro", ""),
            "municipio": data.get("municipio", ""),
            "uf": data.get("uf", ""),
            "cep": data.get("cep", ""),
        },
        "contato": {
            "email": data.get("email"),
            "telefone": data.get("ddd_telefone_1", ""),
        },
        "simples_optante": data.get("opcao_pelo_simples", False),
        "mei_optante": data.get("opcao_pelo_mei", False),
        "source": "brasilapi",
    }


def _parse_receitaws(data: dict) -> dict:
    """Parse da resposta da ReceitaWS para formato normalizado."""
    atividade_principal = {}
    atividades = data.get("atividade_principal") or []
    if atividades:
        atividade_principal = {
            "codigo": atividades[0].get("code", ""),
            "descricao": atividades[0].get("text", ""),
        }

    return {
        "cnpj": _normalize_cnpj(data.get("cnpj", "")),
        "razao_social": data.get("nome", ""),
        "nome_fantasia": data.get("fantasia", ""),
        "situacao_cadastral": data.get("situacao", ""),
        "data_inicio_atividade": data.get("abertura", ""),
        "natureza_juridica": data.get("natureza_juridica", ""),
        "porte": data.get("porte", ""),
        "capital_social": float(data.get("capital_social", 0) or 0),
        "atividade_principal": atividade_principal,
        "atividades_secundarias": [
            {"codigo": a.get("code", ""), "descricao": a.get("text", "")}
            for a in (data.get("atividades_secundarias") or [])
        ],
        "endereco": {
            "logradouro": data.get("logradouro", ""),
            "numero": data.get("numero", ""),
            "complemento": data.get("complemento", ""),
            "bairro": data.get("bairro", ""),
            "municipio": data.get("municipio", ""),
            "uf": data.get("uf", ""),
            "cep": data.get("cep", "").replace(".", "").replace("-", ""),
        },
        "contato": {
            "email": data.get("email") or None,
            "telefone": data.get("telefone", ""),
        },
        "simples_optante": (data.get("simples") or {}).get("optante", False),
        "mei_optante": (data.get("simei") or {}).get("optante", False),
        "source": "receitaws",
    }


async def fetch_company_data(cnpj: str) -> dict | None:
    """Busca dados da empresa via BrasilAPI (primário) ou ReceitaWS (fallback).
    Timeout de 500ms por requisição. Retorna dict normalizado ou None."""
    cnpj_limpo = _normalize_cnpj(cnpj)
    print(f"[CNPJ-enrich] Iniciando busca para CNPJ {cnpj} (limpo: {cnpj_limpo})")
    if len(cnpj_limpo) != 14:
        print(f"[CNPJ-enrich] CNPJ inválido (tamanho {len(cnpj_limpo)} != 14): {cnpj}")
        return None

    timeout = httpx.Timeout(0.5)  # 500ms

    # Tentativa 1: BrasilAPI
    try:
        print(f"[CNPJ-enrich] Tentando BrasilAPI para CNPJ: {cnpj_limpo} com timeout de 500ms...")
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj_limpo}")
            resp.raise_for_status()
            data = resp.json()
            result = _parse_brasilapi(data)
            print(f"[CNPJ-enrich] BrasilAPI retornou com sucesso para {cnpj_limpo}: {result.get('razao_social')}")
            return result
    except Exception as e:
        print(f"[CNPJ-enrich] BrasilAPI falhou/timeout para {cnpj_limpo}: {e}")

    # Tentativa 2: ReceitaWS (fallback)
    try:
        print(f"[CNPJ-enrich] Tentando ReceitaWS (fallback) para CNPJ: {cnpj_limpo} com timeout de 500ms...")
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"https://www.receitaws.com.br/v1/cnpj/{cnpj_limpo}")
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "ERROR":
                print(f"[CNPJ-enrich] ReceitaWS retornou erro de API para {cnpj_limpo}: {data.get('message')}")
                return None
            result = _parse_receitaws(data)
            print(f"[CNPJ-enrich] ReceitaWS retornou com sucesso para {cnpj_limpo}: {result.get('razao_social')}")
            return result
    except Exception as e:
        print(f"[CNPJ-enrich] ReceitaWS falhou/timeout para {cnpj_limpo}: {e}")

    print(f"[CNPJ-enrich] Ambas as APIs falharam/timeout para o CNPJ: {cnpj_limpo}")
    return None


async def enrich_company_data_bg(user_id: int, cnpj: str):
    """Fire-and-forget: busca dados da empresa e salva no banco."""
    print(f"[CNPJ-enrich] Iniciando tarefa em background para user_id={user_id}, cnpj={cnpj}")
    try:
        company = await fetch_company_data(cnpj)
        if not company:
            print(f"[CNPJ-enrich] Tarefa em background não obteve dados para user_id={user_id}, cnpj={cnpj}")
            return

        print(f"[CNPJ-enrich] Salvando dados obtidos no banco para user_id={user_id}...")
        users_repo.update_company_data(user_id, company)
        print(f"[CNPJ-enrich] Sucesso! company_data persistido no banco para user_id={user_id}: {company.get('razao_social')}")
    except Exception as e:
        print(f"[CNPJ-enrich] Erro grave na tarefa em background para user_id={user_id}: {e}")
