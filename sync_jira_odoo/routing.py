"""Regra de destino dos projetos roteados (por departamento ou componente).

Módulo puro, sem I/O: a sincronização (sync.py), o fechamento (closing.py)
e o catálogo da tela usam as mesmas funções, para que a decisão "em qual
projeto do Odoo cai este apontamento" tenha uma única implementação.

Categorias de projeto do Jira (processo TI-04-016, base "Categorias de
Projeto" do Notion) — o prefixo do nome define como o projeto chega ao Odoo:

  Categoria                       No Jira                   No Odoo
  DAMS, PAMS, DEF, DEA, PEF, PEA  Projeto                   Projeto
  IMI, IPA                        Projeto + Componente      Projeto | Centro de custo
  ITPR                            Projeto + Departamento    Projeto | Centro de custo

- Clientes (DAMS … PEA) e arquivados (ARQ): sempre projeto por projeto.
- ITPR: o centro de custo é o próprio "Departamento Dexterity" da issue.
- IMI / IPA: o centro de custo vem do de-para (projeto, componente) →
  centro de custo; a issue sem componente tem a sua própria linha.

O modo é fixo por categoria; projetos sem prefixo conhecido não têm regra.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MODES = ("projeto", "componente", "departamento")
EMPTY_POLICIES = ("erro", "projeto")

# categoria → modo (um só: a regra da empresa não deixa escolha)
CATEGORY_MODES: dict[str, tuple[str, ...]] = {
    "DAMS": ("projeto",),
    "PAMS": ("projeto",),
    "DEF": ("projeto",),
    "DEA": ("projeto",),
    "PEF": ("projeto",),
    "PEA": ("projeto",),
    "ARQ": ("projeto",),
    "IMI": ("componente",),
    "IPA": ("componente",),
    "ITPR": ("departamento",),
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
    """Modos permitidos pela regra da empresa (um só por categoria); prefixo
    desconhecido não tem regra, então todos os modos valem."""
    return CATEGORY_MODES.get(prefix, MODES)


def suggested_mode(prefix: str) -> str:
    """O modo da categoria; desconhecido → "projeto"."""
    modes = CATEGORY_MODES.get(prefix)
    return modes[-1] if modes else "projeto"


def cost_center_project(project_name: str, cost_center: str) -> str:
    """Nome do projeto Odoo de um centro de custo: "<projeto> | <centro>"."""
    return f"{str(project_name or '').strip()} | {str(cost_center or '').strip()}"


@dataclass(frozen=True)
class RoutingRule:
    """Roteamento de um grupo de projetos Jira por um valor da issue.

    Nos mapas por projeto a chave "" é a issue SEM valor (sem componente).
    """

    mode: str  # "departamento" | "componente"
    projects: frozenset = frozenset()
    # monta "<projeto Jira> | <valor>" — regra do departamento (o valor já é
    # o centro de custo); no componente só vale em arquivos antigos
    concat: bool = False
    empty: str = "erro"  # issue sem valor: "erro" ou "projeto" (projeto padrão da key)
    # exceções {KEY: {valor minúsculo: projeto Odoo}} e globais {valor: projeto}
    map_by_project: dict = field(default_factory=dict)
    map_global: dict = field(default_factory=dict)
    # de-para (projeto, valor) → centro de custo: {KEY: {valor minúsculo: centro}}
    cost_centers: dict = field(default_factory=dict)
    field: str = ""  # nome do campo no Jira (só departamento); fica por último


@dataclass(frozen=True)
class Destination:
    """Resultado da regra para uma issue:

    nome       projeto Odoo decidido (em `name`)
    vazio      a issue não tem valor (sem componente / departamento) e o
               de-para não diz para onde ela vai
    multiplo   a issue tem mais de um valor (ex.: dois componentes)
    sem_regra  há valor, mas o de-para não tem destino para ele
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
    """Única implementação da regra. Precedência: exceção do projeto (nome
    exato) → exceção global → centro de custo do de-para
    ("<projeto Jira> | <centro de custo>") → "<projeto Jira> | <valor>"
    (com concat). A issue sem valor só consulta as linhas do projeto."""
    clean = _clean_values(values)
    if len(clean) > 1:
        return Destination("multiplo", values=clean)
    value = clean[0] if clean else ""
    lookup = value.lower()
    key = str(project_key).strip().upper()
    name = rule.map_by_project.get(key, {}).get(lookup)
    if not name and value:
        name = rule.map_global.get(lookup)
    if not name:
        center = rule.cost_centers.get(key, {}).get(lookup)
        if center:
            name = cost_center_project(project_name, center)
    if not name and value and rule.concat:
        name = cost_center_project(project_name, value)
    if not name:
        return Destination("sem_regra" if value else "vazio", values=clean)
    return Destination("nome", name=name, values=clean)
