"""Configuração via variáveis de ambiente.

Nenhuma credencial é lida de arquivos do repositório: tudo vem do ambiente
(ou de um arquivo .env carregado externamente, fora do controle de versão).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from .routing import RoutingRule


class ConfigError(RuntimeError):
    pass


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"variável de ambiente obrigatória ausente: {name}")
    return value


def _json_map(name: str) -> dict[str, str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{name} não é JSON válido: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{name} deve ser um objeto JSON {{chave: valor}}")
    return {str(k): str(v) for k, v in data.items()}


@dataclass
class Config:
    odoo_url: str
    odoo_db: str
    odoo_user: str
    odoo_api_key: str
    jira_url: str
    jira_user: str
    jira_api_token: str
    # Filtro opcional: só sincroniza worklogs destes projetos Jira (keys).
    jira_project_keys: list[str] = field(default_factory=list)
    # Mapeia key de projeto Jira → nome exato do projeto no Odoo.
    # Projetos não mapeados são criados/localizados pelo marcador "[KEY]".
    project_map: dict[str, str] = field(default_factory=dict)
    # Mapeia accountId (ou e-mail) do autor no Jira → e-mail do funcionário
    # no Odoo, para quando o Jira esconde o e-mail (configuração de
    # privacidade do perfil).
    employee_map: dict[str, str] = field(default_factory=dict)
    # E-mail de funcionário usado quando o autor não pôde ser resolvido.
    default_employee_email: str = ""
    # Roteamento por departamento (ver Mapping.department_routing): nos
    # projetos Jira listados, o projeto Odoo vem do valor deste campo da issue.
    department_field: str = ""
    department_projects: list[str] = field(default_factory=list)
    department_map: dict[str, str] = field(default_factory=dict)
    # monta o nome do projeto Odoo como "<projeto Jira> | <departamento>"
    department_concat: bool = False
    # issue sem departamento: "erro" (padrão) ou "projeto" (projeto padrão da key)
    department_empty: str = "erro"
    # exceções restritas a um projeto Jira: {KEY: {valor minúsculo: projeto Odoo}};
    # department_map acima guarda as globais
    department_map_by_project: dict[str, dict[str, str]] = field(default_factory=dict)
    # Roteamento por componente da issue (categorias IMI/IPA): o de-para
    # (projeto, componente) → centro de custo decide o projeto Odoo
    # "<projeto Jira> | <centro de custo>"; "" é a issue sem componente
    component_projects: list[str] = field(default_factory=list)
    component_map: dict[str, str] = field(default_factory=dict)
    component_map_by_project: dict[str, dict[str, str]] = field(default_factory=dict)
    component_cost_centers: dict[str, dict[str, str]] = field(default_factory=dict)
    component_concat: bool = False
    component_empty: str = "projeto"

    def routing_rules(self) -> list[RoutingRule]:
        """Regras de roteamento (departamento, componente) montadas a partir
        dos campos acima; projetos sem regra seguem o de-para por key."""
        rules: list[RoutingRule] = []
        if self.department_projects:
            rules.append(RoutingRule(
                mode="departamento",
                projects=frozenset(k.strip().upper() for k in self.department_projects),
                concat=self.department_concat,
                empty=self.department_empty,
                map_by_project=dict(self.department_map_by_project),
                map_global=dict(self.department_map),
                field=self.department_field,
            ))
        if self.component_projects:
            rules.append(RoutingRule(
                mode="componente",
                projects=frozenset(k.strip().upper() for k in self.component_projects),
                concat=self.component_concat,
                empty=self.component_empty,
                map_by_project=dict(self.component_map_by_project),
                map_global=dict(self.component_map),
                cost_centers=dict(self.component_cost_centers),
            ))
        return rules

    def apply_mapping(self, mapping) -> None:
        """Mescla uma tabela de-para (mapping.json); o arquivo tem precedência
        sobre os mapas vindos de variáveis de ambiente."""
        self.project_map.update(mapping.project_map())
        self.employee_map.update(mapping.employee_map())
        self.department_field = mapping.department_field()
        self.department_projects = mapping.department_projects()
        self.department_map = mapping.department_map()
        self.department_concat = mapping.department_concat()
        self.department_empty = mapping.department_empty()
        self.department_map_by_project = mapping.department_map_by_project()
        self.component_projects = mapping.component_projects()
        self.component_map = mapping.component_map()
        self.component_map_by_project = mapping.component_map_by_project()
        self.component_cost_centers = mapping.component_cost_centers()
        self.component_concat = mapping.component_concat()
        self.component_empty = mapping.component_empty()
        if mapping.restrict_to_mapped_projects and not self.jira_project_keys:
            self.jira_project_keys = sorted(
                set(mapping.project_map())
                | set(self.department_projects)
                | set(self.component_projects)
            )

    @classmethod
    def from_env(cls) -> "Config":
        keys_raw = os.environ.get("JIRA_PROJECT_KEYS", "")
        keys = [k.strip().upper() for k in keys_raw.split(",") if k.strip()]
        return cls(
            odoo_url=_require("ODOO_URL").rstrip("/"),
            odoo_db=_require("ODOO_DB"),
            odoo_user=_require("ODOO_USER"),
            odoo_api_key=_require("ODOO_API_KEY"),
            jira_url=_require("JIRA_URL").rstrip("/"),
            jira_user=_require("JIRA_USER"),
            jira_api_token=_require("JIRA_API_TOKEN"),
            jira_project_keys=keys,
            project_map={k.upper(): v for k, v in _json_map("JIRA_ODOO_PROJECT_MAP").items()},
            employee_map=_json_map("JIRA_ODOO_EMPLOYEE_MAP"),
            default_employee_email=os.environ.get("DEFAULT_EMPLOYEE_EMAIL", "").strip(),
        )
