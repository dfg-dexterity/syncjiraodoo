"""Roadmap do Sincronizador de Horas: a lista mestre (`roadmap.json`).

O arquivo `roadmap.json` (ao lado deste módulo) é a fonte da verdade do que
vem por aí no app. Ele alimenta três lugares que não podem divergir:

* a tela 🚀 Roadmap do app (`GET /api/roadmap`);
* a base "🗂 Roadmap da solução — Sincronizador de Horas" no Notion;
* as Histórias do épico de roadmap no Jira.

Quem leva o arquivo para o Notion e o Jira é `roadmap_sync.py` (processo
TI-14-032). Aqui ficam só a leitura e a validação — sem rede.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_ROADMAP_FILE = Path(__file__).with_name("roadmap.json")

# estágio no arquivo → nome exibido (igual à opção "Estágio" da base do Notion)
STAGES = {
    "fazendo": "Em desenvolvimento",
    "planejado": "Planejado",
    "avaliacao": "Em avaliação",
    "entregue": "Entregue",
    "fora": "Fora do roadmap",
}
ACTIVE_STAGES = ("fazendo", "planejado", "avaliacao")
ID_RE = re.compile(r"^S\d{3}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_TITLE = 200


class RoadmapError(ValueError):
    """Arquivo de roadmap ausente ou inválido (a mensagem lista os problemas)."""


@dataclass(frozen=True)
class Item:
    id: str
    estagio: str
    titulo: str
    descricao: str
    ordem: int
    entregue_em: str = ""  # AAAA-MM-DD, só para estágio "entregue"
    pr: str = ""  # link do PR da entrega
    motivo: str = ""  # por que saiu do roadmap (estágio "fora")

    @property
    def estagio_nome(self) -> str:
        return STAGES[self.estagio]

    @property
    def ativo(self) -> bool:
        return self.estagio in ACTIVE_STAGES


@dataclass
class Roadmap:
    produto: str = "Sincronizador de Horas"
    notion: dict = field(default_factory=dict)
    jira: dict = field(default_factory=dict)
    itens: list[Item] = field(default_factory=list)

    def por_id(self) -> dict[str, Item]:
        return {item.id: item for item in self.itens}

    def proximo_id(self) -> str:
        """Próximo `S###` livre — ids nunca são reaproveitados."""
        maior = max((int(item.id[1:]) for item in self.itens), default=0)
        return f"S{maior + 1:03d}"

    def para_tela(self) -> dict:
        """O que a tela 🚀 Roadmap precisa (nada de configuração do Jira)."""

        def resumo(item: Item) -> dict:
            dados = {
                "id": item.id,
                "estagio": item.estagio,
                "estagio_nome": item.estagio_nome,
                "titulo": item.titulo,
                "descricao": item.descricao,
            }
            if item.entregue_em:
                dados["entregue_em"] = item.entregue_em
            return dados

        return {
            "produto": self.produto,
            "notion_url": str(self.notion.get("pagina") or self.notion.get("base") or ""),
            "itens": [resumo(i) for i in self.itens if i.ativo],
            "entregues": [resumo(i) for i in self.itens if i.estagio == "entregue"],
        }


def roadmap_path() -> Path:
    """Caminho do arquivo (a variável ROADMAP_FILE troca, para testes)."""
    return Path(os.environ.get("ROADMAP_FILE") or DEFAULT_ROADMAP_FILE)


def parse(data: object) -> Roadmap:
    """Valida o conteúdo já lido do JSON; levanta RoadmapError com todos os
    problemas de uma vez (id ausente/repetido, estágio desconhecido…)."""
    if not isinstance(data, dict):
        raise RoadmapError("o roadmap deve ser um objeto JSON com a lista 'itens'")
    brutos = data.get("itens")
    if not isinstance(brutos, list) or not brutos:
        raise RoadmapError("o roadmap precisa de uma lista 'itens' com pelo menos um item")

    erros: list[str] = []
    vistos: set[str] = set()
    itens: list[Item] = []
    for posicao, bruto in enumerate(brutos, start=1):
        onde = f"item {posicao}"
        if not isinstance(bruto, dict):
            erros.append(f"{onde}: deve ser um objeto")
            continue
        item_id = str(bruto.get("id") or "").strip()
        if item_id:
            onde = item_id
        if not ID_RE.match(item_id):
            erros.append(f"{onde}: id ausente ou fora do formato S### (ex.: S027)")
        elif item_id in vistos:
            erros.append(f"{onde}: id repetido (ids nunca são reaproveitados)")
        vistos.add(item_id)

        estagio = str(bruto.get("estagio") or "").strip()
        if estagio not in STAGES:
            erros.append(f"{onde}: estágio '{estagio}' desconhecido (use {', '.join(STAGES)})")
        titulo = str(bruto.get("titulo") or "").strip()
        if not titulo:
            erros.append(f"{onde}: título vazio")
        elif len(titulo) > MAX_TITLE:
            erros.append(f"{onde}: título com mais de {MAX_TITLE} caracteres")
        descricao = str(bruto.get("descricao") or "").strip()
        if not descricao:
            erros.append(f"{onde}: descrição vazia")
        entregue_em = str(bruto.get("entregue_em") or "").strip()
        if entregue_em and not DATE_RE.match(entregue_em):
            erros.append(f"{onde}: entregue_em deve ser AAAA-MM-DD")
        itens.append(
            Item(
                id=item_id,
                estagio=estagio if estagio in STAGES else "planejado",
                titulo=titulo,
                descricao=descricao,
                ordem=posicao,
                entregue_em=entregue_em,
                pr=str(bruto.get("pr") or "").strip(),
                motivo=str(bruto.get("motivo") or "").strip(),
            )
        )
    for bloco in ("notion", "jira"):
        if bloco in data and not isinstance(data[bloco], dict):
            erros.append(f"'{bloco}' deve ser um objeto")
    if erros:
        raise RoadmapError("roadmap inválido:\n- " + "\n- ".join(erros))
    return Roadmap(
        produto=str(data.get("produto") or "Sincronizador de Horas"),
        notion=dict(data.get("notion") or {}),
        jira=dict(data.get("jira") or {}),
        itens=itens,
    )


def load(path: str | Path | None = None) -> Roadmap:
    arquivo = Path(path) if path else roadmap_path()
    try:
        data = json.loads(arquivo.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise RoadmapError(f"arquivo de roadmap não encontrado: {arquivo}") from exc
    except json.JSONDecodeError as exc:
        raise RoadmapError(f"{arquivo} não é um JSON válido: {exc}") from exc
    return parse(data)
