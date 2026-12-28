"""Mantém o roadmap igual no app, no Notion e no Jira (processo TI-14-032).

    python3 -m sync_jira_odoo.roadmap_sync --dry    # mostra o que mudaria
    python3 -m sync_jira_odoo.roadmap_sync          # grava

Quem manda em quê:

* **app → Notion e Jira** (`roadmap.json`): id, título, descrição, estágio e
  ordem. Item novo vira linha na base e História no épico do roadmap.
* **Notion → Jira**: a Onda e a Categoria escolhidas na base viram os rótulos
  `onda-N` e `cat-*` da História.
* **Jira → Notion**: o status e o link da História vão para as colunas
  "Status no Jira" e "Ticket Jira".

O resto da base (tamanho, impacto, pré-requisitos, decisão pendente…) é das
pessoas: a sincronização nunca toca. Nada é apagado: item que saiu do roadmap
fica no arquivo com o estágio `fora`; linha ou História sem par no arquivo só
gera aviso. Um freio recusa a rodada inteira se ela fosse criar ou cancelar
coisas demais de uma vez (sinal de busca vazia ou arquivo errado).

Credenciais (variáveis de ambiente ou `.env`): NOTION_TOKEN, JIRA_USER e
JIRA_API_TOKEN; JIRA_URL e NOTION_ROADMAP_DB são opcionais (o padrão vem do
`roadmap.json`). Só stdlib.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable

from .envfile import DEFAULT_ENV_FILE, load_env_file
from .jira_client import JiraClient, JiraError
from .roadmap import Item, Roadmap, RoadmapError, load

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
RICH_TEXT_CHUNK = 2000  # limite do Notion por bloco de texto
MAX_CREATE = 5  # freio: criações por rodada (Jira ou Notion)
MAX_CANCEL = 3  # freio: cancelamentos por rodada

# nome de cada coluna na base do Notion — renomear lá = mudar aqui
P = {
    "nome": "Nome",
    "id": "ID no app",
    "estagio": "Estágio",
    "descricao": "Descrição",
    "ordem": "Ordem no app",
    "status_jira": "Status no Jira",
    "ticket": "Ticket Jira",
    "onda": "Onda",
    "categoria": "Categoria",
    "entrou": "Entrou em",
    "entregue": "Entregue em",
    "saiu": "Saiu do app em",
    "pr": "PR",
    "sincronizado": "Última sincronização",
}
P_TYPES = {
    "nome": "title",
    "id": "rich_text",
    "estagio": "select",
    "descricao": "rich_text",
    "ordem": "number",
    "status_jira": "select",
    "ticket": "url",
    "onda": "select",
    "categoria": "select",
    "entrou": "date",
    "entregue": "date",
    "saiu": "date",
    "pr": "url",
    "sincronizado": "date",
}

BASE_LABELS = ("sincronizador-horas", "roadmap-sincronizador")
ITEM_LABEL_RE = re.compile(r"^roadmap-(S\d{3})$")
EVALUATION_LABEL = "em-avaliacao"
CATEGORY_LABELS = {
    "Funcionalidade": "cat-funcionalidade",
    "Usabilidade": "cat-usabilidade",
    "Automação": "cat-automacao",
    "Integração": "cat-integracao",
    "Plataforma e dívida técnica": "cat-plataforma",
    "Relatório e análise": "cat-relatorio",
    "Segurança e governança": "cat-seguranca",
    "Processo e adoção": "cat-processo",
}
TARGET_STATUS = {"andamento": "Em andamento", "concluido": "Concluído", "cancelado": "Cancelado"}
DEFAULT_CANCEL_REASON = "Item retirado do roadmap do app."


class NotionError(RuntimeError):
    pass


class SyncAborted(RuntimeError):
    """O freio recusou a rodada: nada foi gravado."""


# ---------------------------------------------------------------- texto


def _nfc(texto: Any) -> str:
    return unicodedata.normalize("NFC", str(texto or "")).strip()


def _compacto(texto: Any) -> str:
    """Texto sem nenhum espaço — compara descrições sem depender de como o
    Jira quebra parágrafos e nós."""
    return re.sub(r"\s+", "", _nfc(texto))


def _slug(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")


def onda_label(onda: str) -> str:
    """'2 · Menos trabalho manual' → 'onda-2' ('' quando não classificado)."""
    achou = re.match(r"\s*(\d+)", onda or "")
    return f"onda-{achou.group(1)}" if achou else ""


def categoria_label(categoria: str) -> str:
    if not (categoria or "").strip():
        return ""
    return CATEGORY_LABELS.get(categoria) or "cat-" + _slug(categoria.split()[0])


def texto_adf(node: Any) -> str:
    """Texto de um documento ADF, incluindo links-cartão e emojis."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(texto_adf(n) for n in node)
    if isinstance(node, dict):
        tipo = node.get("type")
        attrs = node.get("attrs") or {}
        if tipo == "text":
            return str(node.get("text") or "")
        if tipo in ("inlineCard", "blockCard"):
            return str(attrs.get("url") or "")
        if tipo == "emoji":
            return str(attrs.get("text") or attrs.get("shortName") or "")
        return texto_adf(node.get("content"))
    return ""


def _rodape(roadmap: Roadmap, item: Item) -> tuple[str, str, str, str, str]:
    processo = str(roadmap.notion.get("processo") or "Notion")
    base = str(roadmap.notion.get("base") or roadmap.notion.get("pagina") or "")
    return (
        f"Roadmap do {roadmap.produto} · {item.id}",
        " — item do roadmap do app (",
        "roadmap.json",
        f"); as dimensões de planejamento ficam na base do Notion ({processo}): ",
        base,
    )


def descricao_texto(roadmap: Roadmap, item: Item) -> str:
    """A descrição da História em texto puro (o que se compara com o Jira)."""
    return item.descricao + "".join(_rodape(roadmap, item))


def descricao_adf(roadmap: Roadmap, item: Item) -> dict:
    titulo, antes, arquivo, depois, base = _rodape(roadmap, item)
    paragrafos = [p.strip() for p in re.split(r"\n\s*\n", item.descricao) if p.strip()]
    rodape: list[dict] = [
        {"type": "text", "text": titulo, "marks": [{"type": "strong"}]},
        {"type": "text", "text": antes},
        {"type": "text", "text": arquivo, "marks": [{"type": "code"}]},
        {"type": "text", "text": depois},
    ]
    if base:
        rodape.append(
            {"type": "text", "text": base, "marks": [{"type": "link", "attrs": {"href": base}}]}
        )
    return {
        "type": "doc",
        "version": 1,
        "content": [
            *({"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paragrafos),
            {"type": "rule"},
            {"type": "paragraph", "content": rodape},
        ],
    }


# --------------------------------------------------------------- Notion


def _decode(tipo: str, prop: dict) -> Any:
    valor = prop.get(tipo)
    if tipo in ("title", "rich_text"):
        return "".join(
            str(parte.get("plain_text") or (parte.get("text") or {}).get("content") or "")
            for parte in (valor or [])
        )
    if tipo == "select":
        return str((valor or {}).get("name") or "")
    if tipo == "number":
        return valor
    if tipo == "url":
        return str(valor or "")
    if tipo == "date":
        return str((valor or {}).get("start") or "")[:10]
    return valor


def _encode(tipo: str, valor: Any) -> dict:
    if tipo == "title":
        return {"title": [{"text": {"content": str(valor)[:RICH_TEXT_CHUNK]}}]}
    if tipo == "rich_text":
        texto = str(valor or "")
        pedacos = [texto[i : i + RICH_TEXT_CHUNK] for i in range(0, len(texto), RICH_TEXT_CHUNK)]
        return {"rich_text": [{"text": {"content": pedaco}} for pedaco in pedacos]}
    if tipo == "select":
        return {"select": {"name": str(valor)} if valor else None}
    if tipo == "number":
        return {"number": valor}
    if tipo == "url":
        return {"url": str(valor) if valor else None}
    if tipo == "date":
        return {"date": {"start": str(valor)} if valor else None}
    raise ValueError(f"tipo de coluna desconhecido: {tipo}")


def parse_row(page: dict) -> dict:
    """Página do Notion → dicionário com as chaves lógicas de `P`."""
    props = page.get("properties") or {}
    linha: dict[str, Any] = {"page_id": page.get("id", ""), "url": page.get("url", "")}
    for chave, nome in P.items():
        linha[chave] = _decode(P_TYPES[chave], props.get(nome) or {})
    return linha


def encode_values(valores: dict) -> dict:
    return {P[chave]: _encode(P_TYPES[chave], valor) for chave, valor in valores.items()}


class NotionClient:
    """O mínimo da API do Notion para uma base: listar, criar e atualizar."""

    def __init__(
        self,
        token: str,
        database_id: str,
        api_url: str = NOTION_API,
        version: str = NOTION_VERSION,
        timeout: int = 60,
    ):
        self._database_id = database_id
        self._api_url = api_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": version,
            "Content-Type": "application/json",
            "User-Agent": "syncjiraodoo-roadmap",
        }
        self._timeout = timeout

    def _request(self, method: str, path: str, body: Any = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self._api_url + path, data=data, headers=self._headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            detalhe = exc.read().decode(errors="replace")[:400]
            raise NotionError(f"Notion {method} {path} -> HTTP {exc.code}: {detalhe}") from exc
        except urllib.error.URLError as exc:
            raise NotionError(f"Notion {method} {path} -> erro de rede: {exc.reason}") from exc
        return json.loads(payload) if payload else {}

    def rows(self) -> list[dict]:
        linhas: list[dict] = []
        cursor: str | None = None
        while True:
            body: dict = {"page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            pagina = self._request("POST", f"/databases/{self._database_id}/query", body)
            for page in pagina.get("results") or []:
                if not (page.get("archived") or page.get("in_trash")):
                    linhas.append(parse_row(page))
            cursor = pagina.get("next_cursor")
            if not pagina.get("has_more") or not cursor:
                return linhas

    def create(self, valores: dict) -> None:
        self._request(
            "POST",
            "/pages",
            {"parent": {"database_id": self._database_id}, "properties": encode_values(valores)},
        )

    def update(self, page_id: str, valores: dict) -> None:
        self._request("PATCH", f"/pages/{page_id}", {"properties": encode_values(valores)})


# ----------------------------------------------------------------- Jira


def _to(transicao: dict) -> dict:
    return transicao.get("to") or {}


def escolher_transicao(transicoes: list[dict], alvo: str) -> dict | None:
    """A transição que leva ao alvo ('andamento', 'concluido', 'cancelado'),
    preferindo as que não abrem tela."""

    def nome(t: dict) -> str:
        return _slug(str(_to(t).get("name") or ""))

    def categoria(t: dict) -> str:
        return str((_to(t).get("statusCategory") or {}).get("key") or "")

    if alvo == "cancelado":
        candidatas = [t for t in transicoes if nome(t).startswith("cancel")]
    elif alvo == "concluido":
        candidatas = [
            t for t in transicoes if categoria(t) == "done" and not nome(t).startswith("cancel")
        ]
    else:
        candidatas = [t for t in transicoes if categoria(t) == "indeterminate"]
        candidatas = [t for t in candidatas if nome(t) == "em-andamento"] or candidatas
    sem_tela = [t for t in candidatas if not t.get("hasScreen")]
    escolhidas = sem_tela or candidatas
    return escolhidas[0] if escolhidas else None


class JiraRoadmap:
    """As Histórias do roadmap no Jira (uma por item, achada pelo rótulo
    `roadmap-S###`)."""

    FIELDS = ("summary", "status", "labels", "description")

    def __init__(self, client: JiraClient, base_url: str, cfg: dict):
        self._client = client
        self.base_url = base_url.rstrip("/")
        self._cfg = cfg

    def url(self, key: str) -> str:
        return f"{self.base_url}/browse/{key}"

    def issues(self) -> tuple[dict[str, dict], set[str]]:
        """(História por id do item, ids com mais de uma História)."""
        jql = f'project = "{self._cfg["projeto"]}" AND labels = "{BASE_LABELS[1]}"'
        achadas: dict[str, dict] = {}
        duplicadas: set[str] = set()
        for issue in self._client.search_issues(jql, fields=self.FIELDS):
            campos = issue.get("fields") or {}
            rotulos = [str(r) for r in campos.get("labels") or []]
            ids = [m.group(1) for m in map(ITEM_LABEL_RE.match, rotulos) if m]
            if not ids:
                continue  # o épico e o que mais levar só o rótulo do produto
            status = campos.get("status") or {}
            historia = {
                "key": issue.get("key", ""),
                "summary": str(campos.get("summary") or ""),
                "labels": rotulos,
                "status": str(status.get("name") or ""),
                "status_cat": str((status.get("statusCategory") or {}).get("key") or ""),
                "desc": texto_adf(campos.get("description")),
            }
            for item_id in ids:
                if item_id in achadas:
                    duplicadas.add(item_id)
                achadas[item_id] = historia
        return achadas, duplicadas

    def create(self, roadmap: Roadmap, item: Item, rotulos: list[str]) -> str:
        cfg = self._cfg
        campos: dict[str, Any] = {
            "project": {"key": cfg["projeto"]},
            "issuetype": {"name": cfg.get("tipo") or "História"},
            "summary": f"{item.id} {item.titulo}",
            "description": descricao_adf(roadmap, item),
            "labels": rotulos,
        }
        if cfg.get("epico"):
            campos["parent"] = {"key": cfg["epico"]}
        if cfg.get("componente"):
            campos["components"] = [{"name": cfg["componente"]}]
        if cfg.get("departamento") and cfg.get("campo_departamento"):
            campos[cfg["campo_departamento"]] = {"value": cfg["departamento"]}
        if cfg.get("responsavel"):
            campos["assignee"] = {"accountId": cfg["responsavel"]}
        return self._client.create_issue(campos)

    def update(self, key: str, campos: dict) -> None:
        self._client.update_issue(key, campos)

    def status(self, key: str) -> str:
        dados = self._client.get_issue_status(key) or {}
        return str(dados.get("name") or "")

    def move(self, key: str, alvo: str, motivo: str = "") -> str:
        """Leva a História ao alvo e devolve o nome do status final. Para
        concluir a partir de "A fazer", passa antes por "Em andamento"."""
        transicoes = self._client.issue_transitions(key)
        transicao = escolher_transicao(transicoes, alvo)
        if transicao is None and alvo == "concluido":
            inicio = escolher_transicao(transicoes, "andamento")
            if inicio is not None:
                self._client.transition_issue(key, inicio["id"])
                transicao = escolher_transicao(self._client.issue_transitions(key), alvo)
        if transicao is None:
            raise JiraError(
                f"{key}: não há transição disponível para '{TARGET_STATUS[alvo]}' — mova à mão no Jira"
            )
        campos = None
        if alvo == "cancelado":
            for campo_id, campo in (transicao.get("fields") or {}).items():
                if "motivo" in _slug(str(campo.get("name") or "")):
                    campos = {campo_id: motivo or DEFAULT_CANCEL_REASON}
        self._client.transition_issue(key, transicao["id"], campos)
        return str(_to(transicao).get("name") or TARGET_STATUS[alvo])


# -------------------------------------------------------- sincronização


@dataclass
class Report:
    dry: bool = True
    acoes: list[str] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)
    erros: list[str] = field(default_factory=list)
    contagem: dict[str, int] = field(
        default_factory=lambda: {
            "jira_criadas": 0,
            "jira_atualizadas": 0,
            "jira_movidas": 0,
            "notion_criadas": 0,
            "notion_atualizadas": 0,
        }
    )

    def resumo(self) -> str:
        c = self.contagem
        return (
            f"Jira {c['jira_criadas']} criada(s), {c['jira_atualizadas']} atualizada(s), "
            f"{c['jira_movidas']} movida(s) · Notion {c['notion_criadas']} criada(s), "
            f"{c['notion_atualizadas']} atualizada(s) · {len(self.avisos)} aviso(s) · "
            f"{len(self.erros)} erro(s)"
        )


@dataclass
class _Plano:
    item: Item
    linha: dict | None
    historia: dict | None
    rotulos: list[str]
    jira_criar: bool = False
    jira_campos: dict = field(default_factory=dict)
    jira_mover: str = ""
    notion_criar: bool = False


def rotulos_desejados(item: Item, atuais: list[str], linha: dict | None) -> list[str]:
    """Rótulos da História: os da sincronização (produto, item, em-avaliacao,
    onda e categoria vindas do Notion) + os que as pessoas puseram à mão."""
    onda = onda_label((linha or {}).get("onda") or "")
    categoria = categoria_label((linha or {}).get("categoria") or "")
    item_label = f"roadmap-{item.id}"
    manter = []
    for rotulo in atuais:
        if rotulo in BASE_LABELS or rotulo in (item_label, EVALUATION_LABEL):
            continue
        if onda and rotulo.startswith("onda-"):
            continue
        if categoria and rotulo.startswith("cat-"):
            continue
        manter.append(rotulo)
    desejados = set(manter) | set(BASE_LABELS) | {item_label}
    if item.estagio == "avaliacao":
        desejados.add(EVALUATION_LABEL)
    if onda:
        desejados.add(onda)
    if categoria:
        desejados.add(categoria)
    return sorted(desejados)


def _alvo_no_jira(item: Item, historia: dict, avisos: list[str]) -> str:
    """Para onde a História precisa ir por causa do estágio no app ('' = fica).
    O app nunca reabre nada: divergência com História já fechada vira aviso."""
    categoria = historia["status_cat"]
    onde = f"{item.id} ({historia['key']})"
    cancelada = _slug(historia["status"]).startswith("cancel")
    if item.estagio == "fazendo":
        if categoria == "new":
            return "andamento"
        if categoria == "done":
            avisos.append(f"{onde}: {historia['status']} no Jira, mas em desenvolvimento no app")
    elif item.estagio == "entregue":
        if categoria != "done":
            return "concluido"
        if cancelada:
            avisos.append(f"{onde}: Cancelado no Jira, mas entregue no app")
    elif item.estagio == "fora":
        if categoria != "done":
            return "cancelado"
        if not cancelada:
            avisos.append(f"{onde}: {historia['status']} no Jira, mas fora do roadmap no app")
    elif categoria == "done":
        avisos.append(
            f"{onde}: {historia['status']} no Jira, mas {item.estagio_nome.lower()} no app — "
            "atualize o estágio no roadmap.json ou reabra a História"
        )
    elif categoria == "indeterminate":
        avisos.append(
            f"{onde}: {historia['status']} no Jira, mas {item.estagio_nome.lower()} no app — "
            "mude o estágio para 'fazendo' no roadmap.json"
        )
    return ""


def _planejar(roadmap: Roadmap, item: Item, linha: dict | None, historia: dict | None,
              avisos: list[str]) -> _Plano:
    atuais = list((historia or {}).get("labels") or [])
    plano = _Plano(item, linha, historia, rotulos_desejados(item, atuais, linha))
    plano.notion_criar = linha is None
    if historia is None:
        plano.jira_criar = item.ativo  # item já entregue ou fora não ganha História nova
        return plano
    resumo = f"{item.id} {item.titulo}"
    if _nfc(historia["summary"]) != _nfc(resumo):
        plano.jira_campos["summary"] = resumo
    if _compacto(historia["desc"]) != _compacto(descricao_texto(roadmap, item)):
        plano.jira_campos["description"] = descricao_adf(roadmap, item)
    if set(atuais) != set(plano.rotulos):
        plano.jira_campos["labels"] = plano.rotulos
    plano.jira_mover = _alvo_no_jira(item, historia, avisos)
    return plano


def _valores_notion(item: Item, linha: dict | None, ticket: str, status: str, hoje: str) -> dict:
    """Só o que precisa mudar na linha do Notion ({} = nada)."""
    atual = linha or {}
    desejado: dict[str, Any] = {
        "nome": item.titulo,
        "id": item.id,
        "estagio": item.estagio_nome,
        "descricao": item.descricao,
        "ordem": item.ordem,
    }
    if ticket:
        desejado["ticket"] = ticket
    if status:
        desejado["status_jira"] = status
    if linha is None:
        desejado["entrou"] = hoje
    if item.estagio == "entregue":
        desejado["entregue"] = item.entregue_em or atual.get("entregue") or hoje
        if item.pr:
            desejado["pr"] = item.pr
    if item.estagio == "fora":
        desejado["saiu"] = atual.get("saiu") or hoje

    def igual(a: Any, b: Any) -> bool:
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return float(a) == float(b)
        return _nfc(a) == _nfc(b)

    mudou = {k: v for k, v in desejado.items() if linha is None or not igual(atual.get(k), v)}
    if mudou:
        mudou["sincronizado"] = hoje
    return mudou


def sincronizar(
    roadmap: Roadmap,
    notion: Any,
    jira: Any,
    *,
    dry: bool = True,
    hoje: str | None = None,
    permitir_massa: bool = False,
) -> Report:
    """Compara o roadmap com o Notion e o Jira e (sem `dry`) grava as
    diferenças. `notion` e `jira` têm a interface de NotionClient/JiraRoadmap."""
    hoje = hoje or date.today().isoformat()
    rep = Report(dry=dry)
    verbo = (lambda grava, simula: simula) if dry else (lambda grava, simula: grava)

    linhas: dict[str, dict] = {}
    linhas_dup: set[str] = set()
    sem_id = 0
    for linha in notion.rows():
        item_id = _nfc(linha.get("id"))
        if not item_id:
            sem_id += 1
        elif item_id in linhas:
            linhas_dup.add(item_id)
        else:
            linhas[item_id] = linha
    historias, historias_dup = jira.issues()

    conhecidos = roadmap.por_id()
    for item_id in sorted(set(linhas) - set(conhecidos)):
        rep.avisos.append(f"{item_id}: linha no Notion sem item no roadmap.json (nada foi alterado)")
    for item_id in sorted(set(historias) - set(conhecidos)):
        rep.avisos.append(
            f"{item_id} ({historias[item_id]['key']}): História no Jira sem item no roadmap.json "
            "(nada foi alterado)"
        )
    if sem_id:
        rep.avisos.append(
            f"{sem_id} linha(s) no Notion sem 'ID no app' — ideias ainda fora do roadmap.json"
        )

    planos: list[_Plano] = []
    for item in roadmap.itens:
        if item.id in linhas_dup:
            rep.erros.append(f"{item.id}: mais de uma linha no Notion com este id — remova a repetida")
            continue
        if item.id in historias_dup:
            rep.erros.append(f"{item.id}: mais de uma História no Jira com o rótulo roadmap-{item.id}")
            continue
        planos.append(_planejar(roadmap, item, linhas.get(item.id), historias.get(item.id), rep.avisos))

    criar_jira = sum(1 for p in planos if p.jira_criar)
    criar_notion = sum(1 for p in planos if p.notion_criar)
    cancelar = sum(1 for p in planos if p.jira_mover == "cancelado")
    if not permitir_massa and (
        criar_jira > MAX_CREATE or criar_notion > MAX_CREATE or cancelar > MAX_CANCEL
    ):
        raise SyncAborted(
            f"freio: a rodada criaria {criar_jira} História(s) e {criar_notion} linha(s) e "
            f"cancelaria {cancelar} História(s) (limites: {MAX_CREATE} criações, {MAX_CANCEL} "
            "cancelamentos). Nada foi gravado. Confira o token, a base e o rótulo de busca; "
            "se for isso mesmo, rode de novo com --permitir-massa."
        )

    for plano in planos:
        item = plano.item
        try:
            chave = (plano.historia or {}).get("key", "")
            status = (plano.historia or {}).get("status", "")
            if plano.jira_criar:
                rep.contagem["jira_criadas"] += 1
                if dry:
                    rep.acoes.append(f"Jira: {item.id} criaria a História “{item.id} {item.titulo}”")
                else:
                    chave = jira.create(roadmap, item, plano.rotulos)
                    status = jira.status(chave)
                    rep.acoes.append(f"Jira: {item.id} História criada ({chave})")
            elif plano.jira_campos:
                rep.contagem["jira_atualizadas"] += 1
                nomes = ", ".join(
                    {"summary": "título", "description": "descrição", "labels": "rótulos"}[c]
                    for c in plano.jira_campos
                )
                if not dry:
                    jira.update(chave, plano.jira_campos)
                rep.acoes.append(
                    f"Jira: {item.id} ({chave}) {verbo('atualizado', 'atualizaria')}: {nomes}"
                )
            if plano.jira_mover:
                rep.contagem["jira_movidas"] += 1
                destino = TARGET_STATUS[plano.jira_mover]
                if dry:
                    status = destino
                else:
                    status = jira.move(chave, plano.jira_mover, item.motivo)
                rep.acoes.append(
                    f"Jira: {item.id} ({chave}) {verbo('movida', 'moveria')} para {status or destino}"
                )

            ticket = jira.url(chave) if chave else ""
            mudou = _valores_notion(item, plano.linha, ticket, status, hoje)
            if not mudou:
                continue
            colunas = ", ".join(P[c] for c in mudou if c != "sincronizado")
            if plano.linha is None:
                rep.contagem["notion_criadas"] += 1
                if not dry:
                    notion.create(mudou)
                rep.acoes.append(f"Notion: {item.id} {verbo('linha criada', 'criaria a linha')}")
            else:
                rep.contagem["notion_atualizadas"] += 1
                if not dry:
                    notion.update(plano.linha["page_id"], mudou)
                rep.acoes.append(
                    f"Notion: {item.id} {verbo('atualizado', 'atualizaria')}: {colunas}"
                )
        except (JiraError, NotionError) as exc:
            rep.erros.append(f"{item.id}: {exc}")
    return rep


# ------------------------------------------------------------------ CLI


def database_id_from_url(url: str) -> str:
    """O id da base é o último bloco de 32 hexadecimais do link do Notion."""
    achados = re.findall(r"[0-9a-f]{32}", (url or "").split("?")[0].replace("-", ""))
    return achados[-1] if achados else ""


def _imprimir(rep: Report, roadmap: Roadmap, out: Callable[[str], None]) -> None:
    no_ci = bool(os.environ.get("GITHUB_ACTIONS"))
    modo = "SIMULAÇÃO — nada foi gravado" if rep.dry else "gravado"
    out(f"Roadmap do {roadmap.produto}: {len(roadmap.itens)} itens [{modo}]")
    for acao in rep.acoes:
        out(f"  {acao}")
    if not rep.acoes:
        out("  nada a fazer: app, Notion e Jira já estão iguais")
    for aviso in rep.avisos:
        out(f"::warning::{aviso}" if no_ci else f"  aviso: {aviso}")
    for erro in rep.erros:
        out(f"::error::{erro}" if no_ci else f"  ERRO: {erro}")
    out(rep.resumo())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m sync_jira_odoo.roadmap_sync",
        description="Mantém o roadmap igual no app, no Notion e no Jira.",
    )
    parser.add_argument("--dry", action="store_true", help="só mostra o que mudaria; não grava nada")
    parser.add_argument(
        "--permitir-massa",
        action="store_true",
        help=f"aceita mais de {MAX_CREATE} criações ou {MAX_CANCEL} cancelamentos na mesma rodada",
    )
    parser.add_argument(
        "--se-configurado",
        action="store_true",
        help="sem credenciais, só avisa e termina sem erro (uso na CI)",
    )
    parser.add_argument("--arquivo", help="caminho do roadmap.json (padrão: o do pacote)")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="arquivo .env com as credenciais")
    args = parser.parse_args(argv)

    if args.env_file and Path(args.env_file).is_file():
        load_env_file(args.env_file)
    try:
        roadmap = load(args.arquivo)
    except RoadmapError as exc:
        print(f"::error::{exc}" if os.environ.get("GITHUB_ACTIONS") else str(exc), file=sys.stderr)
        return 2

    env = os.environ
    token = env.get("NOTION_TOKEN", "").strip()
    database_id = env.get("NOTION_ROADMAP_DB", "").strip() or database_id_from_url(
        str(roadmap.notion.get("base") or "")
    )
    jira_url = (env.get("JIRA_URL", "").strip() or str(roadmap.jira.get("url") or "")).rstrip("/")
    jira_user = env.get("JIRA_USER", "").strip()
    jira_token = env.get("JIRA_API_TOKEN", "").strip()
    faltando = [
        nome
        for nome, valor in (
            ("NOTION_TOKEN", token),
            ("NOTION_ROADMAP_DB", database_id),
            ("JIRA_URL", jira_url),
            ("JIRA_USER", jira_user),
            ("JIRA_API_TOKEN", jira_token),
        )
        if not valor
    ]
    if not roadmap.jira.get("projeto"):
        faltando.append("jira.projeto (roadmap.json)")
    if faltando:
        mensagem = "sincronização do roadmap não configurada — falta: " + ", ".join(faltando)
        if args.se_configurado:
            print(f"::warning::{mensagem}")
            return 0
        print(mensagem, file=sys.stderr)
        return 2

    notion = NotionClient(
        token,
        database_id,
        api_url=env.get("NOTION_API_URL", "").strip() or NOTION_API,
        version=env.get("NOTION_VERSION", "").strip() or NOTION_VERSION,
    )
    jira = JiraRoadmap(JiraClient(jira_url, jira_user, jira_token), jira_url, roadmap.jira)
    try:
        rep = sincronizar(roadmap, notion, jira, dry=args.dry, permitir_massa=args.permitir_massa)
    except SyncAborted as exc:
        print(f"::error::{exc}" if env.get("GITHUB_ACTIONS") else str(exc), file=sys.stderr)
        return 3
    except (JiraError, NotionError) as exc:
        print(f"::error::{exc}" if env.get("GITHUB_ACTIONS") else str(exc), file=sys.stderr)
        return 1
    _imprimir(rep, roadmap, print)
    return 1 if rep.erros else 0


if __name__ == "__main__":
    sys.exit(main())
