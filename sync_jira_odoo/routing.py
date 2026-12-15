"""Regra de destino dos projetos roteados (por departamento ou componente).

Módulo puro, sem I/O: a sincronização (sync.py), o fechamento (closing.py)
e o catálogo da tela usam as mesmas funções, para que a decisão "em qual
projeto do Odoo cai este apontamento" tenha uma única implementação.

Categorias de projeto do Jira (processo TI-04-016, base "Categorias de
Projeto" do Notion) — o prefixo do nome diz como o projeto chega ao Odoo:

  DAMS, PAMS, DEF, DEA, PEF, PEA, ARQ  Projeto              1 projeto Jira → 1 projeto Odoo
  IMI, IPA                             Projeto, Componente  projeto + componente da issue
  ITPR                                 Projeto, Departamento projeto + "Departamento Dexterity"

A categoria só SUGERE o modo; quem decide é o de-para salvo (mapping.json).
"""

from __future__ import annotations

from dataclasses import dataclass, field

MODES = ("projeto", "componente", "departamento")
EMPTY_POLICIES = ("erro", "projeto")

CATEGORY_MODES: dict[str, tuple[str, ...]] = {
    "DAMS": ("projeto",),
    "PAMS": ("projeto",),
    "DEF": ("projeto",),
    "DEA": ("projeto",),
    "PEF": ("projeto",),
    "PEA": ("projeto",),
    "ARQ": ("projeto",),
    "IMI": ("projeto", "componente"),
    "IPA": ("projeto", "componente"),
    "ITPR": ("projeto", "departamento"),
}


def _prefix_of(text: str) -> str:
    """'~ARQ | Casa dos Ventos' → 'ARQ' (texto antes do primeiro '|', sem
    símbolos no início, em maiúsculas)."""
    text = str(text or "")
    start = 0
    while start < len(text) and not text[start].isalnum():
        start += 1
    return text[start:].split("|", 1)[0].strip().upper()


def category_prefix(project_name: str, category_name: str = "") -> str:
    """Prefixo de categoria de um projeto Jira: o do nome primeiro (ex.: JI
    chama "IMI | Desenvolvimentos Claude" mas está na categoria IPA); se o
    nome não tem um prefixo conhecido, o da categoria; senão ""."""
    for text in (project_name, category_name):
        prefix = _prefix_of(text)
        if prefix in CATEGORY_MODES:
            return prefix
    return ""


def allowed_modes(prefix: str) -> tuple[str, ...]:
    """Modos permitidos pela regra da empresa; prefixo desconhecido não tem
    regra, então todos os modos valem."""
    return CATEGORY_MODES.get(prefix, MODES)


def suggested_mode(prefix: str) -> str:
    """O modo mais específico permitido (último da tupla); desconhecido →
    "projeto"."""
    modes = CATEGORY_MODES.get(prefix)
    return modes[-1] if modes else "projeto"


@dataclass(frozen=True)
class RoutingRule:
    """Roteamento de um grupo de projetos Jira por um valor da issue."""

    mode: str  # "departamento" | "componente"
    projects: frozenset = frozenset()
    concat: bool = False
    empty: str = "erro"  # issue sem valor: "erro" ou "projeto" (projeto padrão da key)
    # exceções {KEY: {valor minúsculo: projeto Odoo}} e globais {valor: projeto}
    map_by_project: dict = field(default_factory=dict)
    map_global: dict = field(default_factory=dict)
    field: str = ""  # nome do campo no Jira (só departamento)


@dataclass(frozen=True)
class Destination:
    """Resultado da regra para uma issue:

    nome       projeto Odoo decidido (em `name`)
    vazio      a issue não tem valor (sem componente / departamento)
    multiplo   a issue tem mais de um valor (ex.: dois componentes)
    sem_regra  há valor, mas nenhuma exceção e sem montagem automática
    """

    kind: str
    name: str = ""
    values: tuple = ()


def _clean_values(values) -> tuple[str, ...]:
    """Tira espaços e vazios e remove repetidos (sem diferenciar caixa)."""
    seen: set[str] = set()
    result: list[str] = []
    for value in values or ():
        text = str(value or "").strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            result.append(text)
    return tuple(result)


def resolve_destination(
    rule: RoutingRule, project_key: str, project_name: str, values
) -> Destination:
    """Única implementação da regra. Precedência: exceção do projeto →
    exceção global → "<nome do projeto Jira> | <valor>" (com concat)."""
    clean = _clean_values(values)
    if not clean:
        return Destination("vazio", values=clean)
    if len(clean) > 1:
        return Destination("multiplo", values=clean)
    value = clean[0]
    lookup = value.lower()
    by_project = rule.map_by_project.get(str(project_key).strip().upper(), {})
    name = by_project.get(lookup) or rule.map_global.get(lookup)
    if not name and rule.concat:
        name = f"{str(project_name or '').strip()} | {value}"
    if not name:
        return Destination("sem_regra", values=clean)
    return Destination("nome", name=name, values=clean)
