"""Catálogo ao vivo para a tela de de-para: o que existe no Jira e no Odoo.

Monta, em uma chamada, os projetos do Jira (com categoria, modos permitidos
pela regra da empresa e componentes), as opções do "Departamento Dexterity",
os projetos e os funcionários do Odoo — para a tela mostrar, antes de
salvar, o que existe e o que falta. Somente leitura, e tolerante a falhas:
cada bloco que falha vira um texto em "errors" e uma lista vazia, nunca
derruba a tela.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from .routing import allowed_modes, category_prefix, suggested_mode

log = logging.getLogger("sync_jira_odoo")

DEFAULT_DEPARTMENT_FIELD = "Departamento Dexterity"
COMPONENT_WORKERS = 8


def empty_catalog(ok: bool = False, errors: list[str] | None = None) -> dict:
    return {
        "ok": ok,
        "updated_utc": datetime.now(timezone.utc).isoformat(),
        "jira_projects": [],
        "departments": [],
        "odoo_projects": [],
        "odoo_employees": [],
        # quais listas vieram de fato (lista vazia ≠ lista indisponível)
        "sources": {"jira_projects": False, "odoo_projects": False, "odoo_employees": False},
        "errors": list(errors or []),
    }


def _jira_projects(jira, errors: list[str], sources: dict) -> list[dict]:
    try:
        projects = jira.list_projects()
    except Exception as exc:
        errors.append(f"Jira (lista de projetos): {exc}")
        return []
    sources["jira_projects"] = True

    def components(key: str) -> list[str]:
        try:
            return sorted(jira.project_components(key), key=str.lower)
        except Exception as exc:
            errors.append(f"Jira (componentes de {key}): {exc}")
            return []

    keys = [str(p.get("key", "")) for p in projects]
    with ThreadPoolExecutor(max_workers=COMPONENT_WORKERS) as pool:
        all_components = list(pool.map(components, keys))

    rows: list[dict] = []
    for project, comps in zip(projects, all_components):
        name = str(project.get("name", ""))
        category = str(project.get("category", ""))
        prefix = category_prefix(name, category)
        rows.append({
            "key": str(project.get("key", "")).upper(),
            "name": name,
            "category": category,
            "prefix": prefix,
            "allowed_modes": list(allowed_modes(prefix)),
            "suggested_mode": suggested_mode(prefix),
            "components": comps,
        })
    rows.sort(key=lambda r: (r["name"].lower(), r["key"]))
    return rows


def _departments(jira, mapping, jira_projects: list[dict], errors: list[str]) -> list[str]:
    """Opções do campo de departamento, lidas do createmeta do primeiro
    projeto que as tiver: primeiro os já roteados por departamento, depois
    os de prefixo ITPR."""
    field_name = mapping.department_field() or DEFAULT_DEPARTMENT_FIELD
    try:
        field_id = jira.find_field_id(field_name)
    except Exception as exc:
        errors.append(f"Jira (campo '{field_name}'): {exc}")
        return []
    if not field_id:
        errors.append(f"Jira: campo '{field_name}' não encontrado")
        return []
    candidates: list[str] = []
    for key in mapping.department_projects() + [
        p["key"] for p in jira_projects if p["prefix"] == "ITPR"
    ]:
        if key not in candidates:
            candidates.append(key)
    for key in candidates:
        try:
            options = jira.field_options(field_id, key)
        except Exception as exc:
            errors.append(f"Jira (opções de '{field_name}' em {key}): {exc}")
            continue
        if options:
            return sorted(options, key=str.lower)
    return []


def _odoo_lists(odoo, errors: list[str], sources: dict) -> tuple[list[dict], list[dict]]:
    projects: list[dict] = []
    employees: list[dict] = []
    try:
        for row in odoo.search_read(
            "project.project", [], ["name", "active"], include_archived=True
        ):
            projects.append({"name": str(row.get("name", "")), "active": bool(row.get("active", True))})
        sources["odoo_projects"] = True
    except Exception as exc:
        errors.append(f"Odoo (projetos): {exc}")
    try:
        for row in odoo.search_read(
            "hr.employee", [], ["name", "work_email", "active"], include_archived=True
        ):
            employees.append({
                "name": str(row.get("name", "")),
                "email": str(row.get("work_email") or ""),
                "active": bool(row.get("active", True)),
            })
        sources["odoo_employees"] = True
    except Exception as exc:
        errors.append(f"Odoo (funcionários): {exc}")
    projects.sort(key=lambda r: r["name"].lower())
    employees.sort(key=lambda r: r["name"].lower())
    return projects, employees


def build_catalog(jira, odoo, mapping) -> dict:
    """Monta o catálogo com os clientes informados (reais ou dublês)."""
    catalog = empty_catalog(ok=True)
    errors: list[str] = catalog["errors"]
    sources: dict = catalog["sources"]
    catalog["jira_projects"] = _jira_projects(jira, errors, sources)
    catalog["departments"] = _departments(jira, mapping, catalog["jira_projects"], errors)
    catalog["odoo_projects"], catalog["odoo_employees"] = _odoo_lists(odoo, errors, sources)
    catalog["updated_utc"] = datetime.now(timezone.utc).isoformat()
    log.info(
        "catálogo do de-para: %d projeto(s) do Jira, %d do Odoo, %d funcionário(s), %d falha(s)",
        len(catalog["jira_projects"]), len(catalog["odoo_projects"]),
        len(catalog["odoo_employees"]), len(errors),
    )
    return catalog


def create_odoo_projects(odoo, names: list[str]) -> dict:
    """Cria no Odoo os projetos que ainda não existem (igualdade exata,
    incluindo arquivados). Devolve {"created": [...], "existing": [...]}.
    Erros do Odoo sobem para quem chamou."""
    created: list[str] = []
    existing: list[str] = []
    for name in names:
        rows = odoo.search_read(
            "project.project", [("name", "=", name)], ["name"], limit=1, include_archived=True
        )
        if rows:
            existing.append(name)
            continue
        odoo.create("project.project", {"name": name, "allow_timesheets": True})
        created.append(name)
    return {"created": created, "existing": existing}
