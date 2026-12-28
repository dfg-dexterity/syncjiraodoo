"""Cliente REST do Jira Cloud usando apenas a stdlib (urllib).

O Clockwork Pro grava os apontamentos como worklogs nativos do Jira, então a
API nativa de worklogs (/rest/api/3/worklog/*) cobre tudo que é registrado
pelo Clockwork — inclusive ajustes manuais e timers.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator


class JiraError(RuntimeError):
    pass


def adf_to_text(node: Any) -> str:
    """Extrai texto puro de um documento ADF (Atlassian Document Format)."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(filter(None, (adf_to_text(n) for n in node)))
    if isinstance(node, dict):
        if node.get("type") == "text":
            return node.get("text", "")
        return adf_to_text(node.get("content"))
    return ""


class JiraClient:
    WORKLOG_LIST_CHUNK = 1000  # limite da API /worklog/list

    def __init__(self, base_url: str, user: str, api_token: str, timeout: int = 60):
        self._base_url = base_url.rstrip("/")
        token = base64.b64encode(f"{user}:{api_token}".encode()).decode()
        self._headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self._timeout = timeout
        self._issue_cache: dict[str, dict] = {}

    def _request(self, method: str, path: str, params: dict | None = None, body: Any = None) -> Any:
        url = f"{self._base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:500]
            raise JiraError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise JiraError(f"{method} {path} -> erro de rede: {exc.reason}") from exc
        return json.loads(payload) if payload else None

    def myself(self) -> dict:
        return self._request("GET", "/rest/api/3/myself")

    def find_field_id(self, name: str) -> str | None:
        """Localiza o id de um campo (ex.: 'customfield_10052') pelo nome
        visível (ex.: 'Departamento Dexterity'), sem diferenciar maiúsculas."""
        target = name.strip().lower()
        if not target:
            return None
        for field in self._request("GET", "/rest/api/3/field") or []:
            if str(field.get("name", "")).strip().lower() == target:
                return field.get("id")
        return None

    def _changed_worklog_ids(self, endpoint: str, since_ms: int) -> Iterator[int]:
        """Pagina /worklog/updated ou /worklog/deleted a partir de since_ms."""
        since = since_ms
        while True:
            page = self._request("GET", endpoint, params={"since": since})
            for value in page.get("values", []):
                yield value["worklogId"]
            if page.get("lastPage", True):
                return
            since = page["until"]

    def updated_worklog_ids(self, since_ms: int) -> list[int]:
        return list(self._changed_worklog_ids("/rest/api/3/worklog/updated", since_ms))

    def deleted_worklog_ids(self, since_ms: int) -> list[int]:
        return list(self._changed_worklog_ids("/rest/api/3/worklog/deleted", since_ms))

    def get_worklogs(self, ids: list[int]) -> list[dict]:
        worklogs: list[dict] = []
        for start in range(0, len(ids), self.WORKLOG_LIST_CHUNK):
            chunk = ids[start : start + self.WORKLOG_LIST_CHUNK]
            worklogs.extend(self._request("POST", "/rest/api/3/worklog/list", body={"ids": chunk}))
        return worklogs

    def get_issue_status(self, key: str) -> dict | None:
        """Status atual de uma issue: {"name": ..., "done": bool}. Devolve
        None se a issue não existe mais no Jira."""
        try:
            data = self._request(
                "GET", f"/rest/api/3/issue/{key}", params={"fields": "status"}
            )
        except JiraError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise
        status = (data.get("fields") or {}).get("status") or {}
        category = (status.get("statusCategory") or {}).get("key", "")
        return {"name": status.get("name", ""), "done": category == "done"}

    def get_issue(self, issue_id: str, fields: tuple[str, ...] = ("summary", "project")) -> dict:
        key = str(issue_id)
        if key not in self._issue_cache:
            self._issue_cache[key] = self._request(
                "GET", f"/rest/api/3/issue/{key}", params={"fields": ",".join(fields)}
            )
        return self._issue_cache[key]

    def search_issues(self, jql: str, fields: tuple[str, ...] = ("summary", "project")) -> list[dict]:
        """Todas as issues de uma JQL (POST /rest/api/3/search/jql, paginado
        por nextPageToken)."""
        issues: list[dict] = []
        token: str | None = None
        while True:
            body: dict = {"jql": jql, "fields": list(fields), "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            page = self._request("POST", "/rest/api/3/search/jql", body=body) or {}
            issues.extend(page.get("issues", []))
            token = page.get("nextPageToken")
            if not token or page.get("isLast"):
                return issues

    def issue_worklogs(self, issue_key: str) -> list[dict]:
        """Todos os worklogs de uma issue (GET /issue/{key}/worklog, paginado)."""
        worklogs: list[dict] = []
        start = 0
        while True:
            page = self._request(
                "GET",
                f"/rest/api/3/issue/{issue_key}/worklog",
                params={"startAt": start, "maxResults": 1000},
            ) or {}
            values = page.get("worklogs", [])
            worklogs.extend(values)
            start += len(values)
            if not values or start >= int(page.get("total", 0)):
                return worklogs

    # ------------------------------------------------ catálogo (tela de-para)
    # Usadas só para montar as listas da tela; quem chama trata as falhas,
    # mas cada método já devolve lista vazia quando o recurso não existe.

    def list_projects(self) -> list[dict]:
        """Todos os projetos visíveis: [{"key", "name", "category"}]
        (GET /rest/api/3/project/search, paginado)."""
        projects: list[dict] = []
        start = 0
        while True:
            page = self._request(
                "GET",
                "/rest/api/3/project/search",
                params={"startAt": start, "maxResults": 50},
            ) or {}
            values = page.get("values") or []
            for value in values:
                category = value.get("projectCategory") or {}
                projects.append({
                    "key": str(value.get("key", "")),
                    "name": str(value.get("name", "")),
                    "category": str(category.get("name", "") if isinstance(category, dict) else ""),
                })
            start += len(values)
            if not values or page.get("isLast", True):
                return projects

    def project_components(self, key: str) -> list[str]:
        """Nomes dos componentes de um projeto; [] se o projeto não existe."""
        try:
            data = self._request(
                "GET", f"/rest/api/3/project/{urllib.parse.quote(key)}/components"
            )
        except JiraError as exc:
            if "HTTP 404" in str(exc):
                return []
            raise
        return [
            str(item.get("name", "")).strip()
            for item in data or []
            if isinstance(item, dict) and str(item.get("name", "")).strip()
        ]

    def field_options(self, field_id: str, project_key: str) -> list[str]:
        """Opções de um campo de seleção (ex.: "Departamento Dexterity") pelos
        metadados de criação de issue do projeto (createmeta). Usa o primeiro
        tipo de issue que não é subtarefa e tem o campo; [] se nada."""
        if not field_id or not project_key:
            return []
        base = f"/rest/api/3/issue/createmeta/{urllib.parse.quote(project_key)}/issuetypes"
        try:
            meta = self._request("GET", base) or {}
        except JiraError as exc:
            if "HTTP 404" in str(exc):
                return []
            raise
        types = meta.get("issueTypes") or meta.get("values") or []
        for issue_type in types:
            if issue_type.get("subtask") or not issue_type.get("id"):
                continue
            try:
                detail = self._request(
                    "GET", f"{base}/{issue_type['id']}", params={"maxResults": 200}
                ) or {}
            except JiraError as exc:
                if "HTTP 404" in str(exc):
                    continue
                raise
            for field in detail.get("fields") or detail.get("values") or []:
                if field.get("fieldId") != field_id:
                    continue
                options = [
                    str(option.get("value", "")).strip()
                    for option in field.get("allowedValues") or []
                    if isinstance(option, dict) and str(option.get("value", "")).strip()
                ]
                if options:
                    return options
        return []

    # ---- escrita de issues (usada pela sincronização do roadmap) ----

    def create_issue(self, fields: dict) -> str:
        """Cria a issue e devolve a chave (POST /rest/api/3/issue; a descrição
        vai em ADF)."""
        created = self._request("POST", "/rest/api/3/issue", body={"fields": fields}) or {}
        key = str(created.get("key") or "")
        if not key:
            raise JiraError("o Jira não devolveu a chave da issue criada")
        return key

    def update_issue(self, key: str, fields: dict) -> None:
        self._request("PUT", f"/rest/api/3/issue/{urllib.parse.quote(key)}", body={"fields": fields})

    def issue_transitions(self, key: str) -> list[dict]:
        """Transições disponíveis agora, com os campos da tela de cada uma."""
        data = self._request(
            "GET",
            f"/rest/api/3/issue/{urllib.parse.quote(key)}/transitions",
            params={"expand": "transitions.fields"},
        ) or {}
        return list(data.get("transitions") or [])

    def transition_issue(self, key: str, transition_id: str, fields: dict | None = None) -> None:
        """Aplica a transição. Usa a API v2 de propósito: nela os campos de
        texto longo da tela (ex.: motivo do cancelamento) são texto puro."""
        body: dict = {"transition": {"id": str(transition_id)}}
        if fields:
            body["fields"] = fields
        self._request("POST", f"/rest/api/2/issue/{urllib.parse.quote(key)}/transitions", body=body)
