"""Tabela de-para (mapping.json) entre Jira e Odoo.

Formato do arquivo — versionável, sem segredos:

{
  "restrict_to_mapped_projects": false,
  "projects": [
    {"odoo": "Casa dos Ventos", "jira": ["CDV", "CCDV"]}
  ],
  "users": [
    {"jira": "diego@dexterityit.com.br", "odoo": "diego@dexterityit.com.br",
     "nome": "Diego Gozer"}
  ]
}

- Uma linha de projeto aceita VÁRIAS keys Jira apontando para o mesmo
  projeto Odoo (N:1).
- Em "users", a coluna "jira" aceita e-mail ou accountId (necessário quando
  o perfil Atlassian oculta o e-mail).
- "restrict_to_mapped_projects": quando true, só os projetos mapeados são
  sincronizados (a menos que JIRA_PROJECT_KEYS/--projects diga outra coisa).
- "department_routing" / "component_routing": projetos Jira cujo projeto
  Odoo vem de um valor da issue (campo "Departamento Dexterity" ou o
  componente), e não da key. Ver routing.py para a regra.

  "component_routing": {"projects": ["JI", "DD"], "concat": true,
                        "empty": "projeto",
                        "map": [{"componente": "Dexterity Hub",
                                 "odoo": "Jira Insights", "projeto": "JI"}]}

  "empty" (opcional) diz o que fazer com a issue sem valor: "erro" (padrão
  do departamento) ou "projeto" (padrão do componente: usa o projeto Odoo
  da linha de "projects" daquela key). "projeto" (opcional) em cada linha de
  exceção a limita àquele projeto Jira; sem ele, vale para todos.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .routing import EMPTY_POLICIES


@dataclass
class Mapping:
    restrict_to_mapped_projects: bool = False
    projects: list[dict] = field(default_factory=list)
    users: list[dict] = field(default_factory=list)
    # Roteamento por departamento: para os projetos Jira listados, o projeto
    # Odoo é decidido por um campo da issue (ex.: "Departamento Dexterity"),
    # não pela key. Formato:
    #   {"field": "Departamento Dexterity", "projects": ["TAV", "TADM"],
    #    "map": [{"departamento": "Financeiro", "odoo": "Adm | Financeiro"}]}
    department_routing: dict = field(default_factory=dict)
    # Roteamento por componente da issue (categorias IMI/IPA). Formato:
    #   {"projects": ["JI"], "concat": true, "empty": "projeto",
    #    "map": [{"componente": "Dexterity Hub", "odoo": "...", "projeto": "JI"}]}
    component_routing: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Mapping":
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            restrict_to_mapped_projects=bool(data.get("restrict_to_mapped_projects", False)),
            projects=list(data.get("projects", [])),
            users=list(data.get("users", [])),
            department_routing=dict(data.get("department_routing", {})),
            component_routing=dict(data.get("component_routing", {})),
        )

    def save(self, path: Path) -> None:
        data = {
            "restrict_to_mapped_projects": self.restrict_to_mapped_projects,
            "projects": self.projects,
            "users": self.users,
            "department_routing": self.department_routing,
            "component_routing": self.component_routing,
        }
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def project_map(self) -> dict[str, str]:
        """Achata as linhas em {KEY_JIRA: nome do projeto Odoo}."""
        result: dict[str, str] = {}
        for row in self.projects:
            name = str(row.get("odoo", "")).strip()
            for key in row.get("jira", []):
                key = str(key).strip().upper()
                if key and name:
                    result[key] = name
        return result

    def employee_map(self) -> dict[str, str]:
        """Achata as linhas em {e-mail ou accountId Jira: e-mail Odoo}."""
        result: dict[str, str] = {}
        for row in self.users:
            jira = str(row.get("jira", "")).strip()
            odoo = str(row.get("odoo", "")).strip()
            if jira and odoo:
                result[jira] = odoo
                if "@" in jira:
                    result[jira.lower()] = odoo
        return result

    def department_field(self) -> str:
        return str(self.department_routing.get("field", "")).strip()

    def department_projects(self) -> list[str]:
        return _routing_keys(self.department_routing)

    def department_concat(self) -> bool:
        """Com true, o projeto Odoo é montado automaticamente como
        "<nome do projeto Jira> | <valor do campo>" (a tabela vira exceção)."""
        return bool(self.department_routing.get("concat"))

    def department_map(self) -> dict[str, str]:
        """Exceções globais (linhas sem "projeto"), achatadas em
        {valor do campo (minúsculo): projeto Odoo}."""
        return _global_map(self.department_routing, "departamento")

    def department_map_by_project(self) -> dict[str, dict[str, str]]:
        """Exceções por projeto: {KEY: {valor (minúsculo): projeto Odoo}}."""
        return _map_by_project(self.department_routing, "departamento")

    def department_empty(self) -> str:
        """Issue sem departamento: "erro" (padrão) ou "projeto"."""
        return _empty_policy(self.department_routing, "erro")

    def component_projects(self) -> list[str]:
        return _routing_keys(self.component_routing)

    def component_concat(self) -> bool:
        """Com true, o projeto Odoo é "<nome do projeto Jira> | <componente>"."""
        return bool(self.component_routing.get("concat"))

    def component_empty(self) -> str:
        """Issue sem componente: "projeto" (padrão — usa o projeto Odoo
        padrão da key) ou "erro"."""
        return _empty_policy(self.component_routing, "projeto")

    def component_map(self) -> dict[str, str]:
        return _global_map(self.component_routing, "componente")

    def component_map_by_project(self) -> dict[str, dict[str, str]]:
        return _map_by_project(self.component_routing, "componente")

    def validate(self) -> list[str]:
        errors: list[str] = []
        seen_keys: dict[str, str] = {}
        for i, row in enumerate(self.projects, start=1):
            name = str(row.get("odoo", "")).strip()
            keys = [str(k).strip().upper() for k in row.get("jira", []) if str(k).strip()]
            if not name:
                errors.append(f"projetos, linha {i}: nome do projeto Odoo vazio")
            if not keys:
                errors.append(f"projetos, linha {i}: nenhuma key Jira informada")
            for key in keys:
                if key in seen_keys and seen_keys[key] != name:
                    errors.append(
                        f"projetos: key Jira {key} mapeada para dois projetos Odoo "
                        f"diferentes ('{seen_keys[key]}' e '{name}')"
                    )
                seen_keys[key] = name

        seen_users: set[str] = set()
        for i, row in enumerate(self.users, start=1):
            jira = str(row.get("jira", "")).strip()
            odoo = str(row.get("odoo", "")).strip()
            if not jira or not odoo:
                errors.append(f"usuários, linha {i}: preencha os dois lados do de-para")
                continue
            if jira.lower() in seen_users:
                errors.append(f"usuários: '{jira}' aparece em mais de uma linha")
            seen_users.add(jira.lower())

        routing = self.department_routing
        if routing:
            rows = list(routing.get("map", []))
            if self.department_projects() or rows:
                if not self.department_field():
                    errors.append(
                        "roteamento por departamento: informe o nome do campo no Jira"
                    )
                if not self.department_projects():
                    errors.append(
                        "roteamento por departamento: informe as keys dos projetos Jira"
                    )
            errors += _validate_routing(
                routing, "departamento", "roteamento por departamento"
            )

        routing = self.component_routing
        if routing:
            if list(routing.get("map", [])) and not self.component_projects():
                errors.append(
                    "roteamento por componente: informe as keys dos projetos Jira"
                )
            errors += _validate_routing(routing, "componente", "roteamento por componente")

        for key in sorted(set(self.department_projects()) & set(self.component_projects())):
            errors.append(
                f"projeto Jira {key} está no roteamento por departamento e no "
                "roteamento por componente — escolha um só"
            )
        return errors


def _routing_keys(routing: dict) -> list[str]:
    return [str(k).strip().upper() for k in routing.get("projects", []) if str(k).strip()]


def _empty_policy(routing: dict, default: str) -> str:
    value = str(routing.get("empty") or "").strip().lower()
    return value if value in EMPTY_POLICIES else default


def _global_map(routing: dict, value_key: str) -> dict[str, str]:
    """Linhas sem "projeto" em {valor (minúsculo): projeto Odoo}."""
    result: dict[str, str] = {}
    for row in routing.get("map", []):
        if str(row.get("projeto", "")).strip():
            continue
        value = str(row.get(value_key, "")).strip()
        odoo = str(row.get("odoo", "")).strip()
        if value and odoo:
            result[value.lower()] = odoo
    return result


def _map_by_project(routing: dict, value_key: str) -> dict[str, dict[str, str]]:
    """Linhas com "projeto" em {KEY: {valor (minúsculo): projeto Odoo}}."""
    result: dict[str, dict[str, str]] = {}
    for row in routing.get("map", []):
        key = str(row.get("projeto", "")).strip().upper()
        value = str(row.get(value_key, "")).strip()
        odoo = str(row.get("odoo", "")).strip()
        if key and value and odoo:
            result.setdefault(key, {})[value.lower()] = odoo
    return result


def _validate_routing(routing: dict, value_key: str, label: str) -> list[str]:
    """Validações comuns aos roteamentos: linhas de exceção com os dois
    lados, sem repetição por (projeto, valor), e política "empty" válida."""
    errors: list[str] = []
    empty = routing.get("empty")
    if empty not in (None, "") and str(empty).strip().lower() not in EMPTY_POLICIES:
        errors.append(f"{label}: \"empty\" deve ser \"erro\" ou \"projeto\"")
    seen: set[tuple[str, str]] = set()
    for i, row in enumerate(routing.get("map", []), start=1):
        value = str(row.get(value_key, "")).strip()
        odoo = str(row.get("odoo", "")).strip()
        if not value or not odoo:
            errors.append(f"{label}, linha {i}: preencha os dois lados")
            continue
        key = str(row.get("projeto", "")).strip().upper()
        if (key, value.lower()) in seen:
            where = f" (projeto {key})" if key else ""
            errors.append(f"{label}: '{value}'{where} aparece em mais de uma linha")
        seen.add((key, value.lower()))
    return errors
