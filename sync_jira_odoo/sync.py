"""Motor de sincronização: worklogs do Jira → account.analytic.line no Odoo.

Estratégia de idempotência sem estado no servidor: cada registro criado no
Odoo carrega um marcador textual no nome —

  projeto   "[RDF] Interno | Rotinas e Procedimentos ADM"
  tarefa    "[RDF-123] Resumo da issue"
  timesheet "Comentário do worklog [jira-worklog:27279]"

— que permite localizar o registro correspondente em execuções futuras e
criar/atualizar/remover sem duplicar.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from .config import Config
from .jira_client import JiraClient, adf_to_text
from .odoo_client import OdooClient, OdooError
from .routing import Destination, RoutingRule, resolve_destination

log = logging.getLogger("sync_jira_odoo")

WORKLOG_MARKER_RE = re.compile(r"\[jira-worklog:(\d+)\]")
ISSUE_KEY_RE = re.compile(r"\[([A-Z][A-Z0-9]*-\d+)\]")


def worklog_marker(worklog_id: str | int) -> str:
    return f"[jira-worklog:{worklog_id}]"


def parse_started(started: str) -> datetime:
    """Converte '2026-06-08T17:00:00.000-0300' em datetime com fuso."""
    return datetime.strptime(started, "%Y-%m-%dT%H:%M:%S.%f%z")


def connection_report(config: Config) -> str:
    """Valida as credenciais do Odoo e do Jira e devolve um resumo legível."""
    odoo = OdooClient(config.odoo_url, config.odoo_db, config.odoo_user, config.odoo_api_key)
    version = odoo.version()
    lines = [
        f"Odoo: {version.get('server_version')} (série {version.get('server_serie')})",
        f"Odoo authenticate(): OK, uid={odoo.uid}",
    ]
    jira = JiraClient(config.jira_url, config.jira_user, config.jira_api_token)
    me = jira.myself()
    lines.append(f"Jira: autenticado como {me.get('displayName')} ({me.get('emailAddress')})")
    return "\n".join(lines)


def _m2o_id(value) -> int | None:
    """Normaliza um many2one do Odoo (False, int ou [id, label]) para id."""
    if isinstance(value, (list, tuple)):
        return value[0]
    return value or None


def _component_names(value) -> list[str]:
    """Nomes dos componentes de uma issue (campo "components": lista de
    objetos {"name": ...})."""
    if not isinstance(value, list):
        return []
    return [_field_text(item) for item in value if _field_text(item)]


def _field_text(value) -> str:
    """Extrai o texto de um campo do Jira: select ({'value': ...}), texto puro
    ou lista (multi-select — usa o primeiro valor)."""
    if isinstance(value, dict):
        return str(value.get("value") or value.get("name") or "").strip()
    if isinstance(value, list):
        return _field_text(value[0]) if value else ""
    if value is None:
        return ""
    return str(value).strip()


@dataclass
class SyncResult:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    deleted: int = 0
    warnings: list[str] = field(default_factory=list)
    # problemas que exigem ação de alguém (ex.: campo obrigatório vazio na
    # issue) — exibidos em vermelho na interface, separados dos avisos
    errors: list[str] = field(default_factory=list)
    # um registro por timesheet criado/atualizado/removido, para auditoria
    items: list[dict] = field(default_factory=list)

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        log.warning(message)

    def error(self, message: str) -> None:
        self.errors.append(message)
        log.error(message)


class SyncEngine:
    def __init__(self, jira: JiraClient, odoo: OdooClient, config: Config):
        self.jira = jira
        self.odoo = odoo
        self.cfg = config
        self._project_cache: dict[str, int | None] = {}
        self._task_cache: dict[str, int] = {}
        self._employee_cache: dict[str, int | None] = {}
        # projetos roteados: KEY → regra (departamento ou componente); o
        # de-para não deixa uma key em dois roteamentos, a primeira vence
        self._rules: dict[str, RoutingRule] = {}
        for rule in config.routing_rules():
            for key in rule.projects:
                self._rules.setdefault(key, rule)
        self._routing_projects = {
            key for key, rule in self._rules.items() if rule.mode == "departamento"
        }
        self._dept_field_id: str | None = None
        self._issue_fields: tuple[str, ...] = ("summary", "project", "components")
        self._warned_departments: set[str] = set()
        self._warned_values: set[str] = set()
        self._error_issues: set[str] = set()

    # ------------------------------------------------------------------ run

    def run(
        self,
        since: datetime,
        dry_run: bool = False,
        delete: bool = False,
    ) -> SyncResult:
        result = SyncResult()
        since_ms = int(since.timestamp() * 1000)

        self._prepare_department_field(result)

        ids = self.jira.updated_worklog_ids(since_ms)
        log.info("worklogs alterados desde %s: %d", since.isoformat(), len(ids))
        consecutive_errors = 0
        for worklog in self.jira.get_worklogs(ids):
            try:
                self._sync_worklog(worklog, result, dry_run)
                consecutive_errors = 0
            except OdooError as exc:
                # um worklog problemático não pode derrubar a carga inteira;
                # só aborta se o Odoo falhar repetidamente (problema sistêmico)
                consecutive_errors += 1
                result.warn(f"worklog {worklog.get('id')} pulado por erro do Odoo: {exc}")
                result.skipped += 1
                if consecutive_errors >= 20:
                    raise

        deleted_ids = self.jira.deleted_worklog_ids(since_ms)
        if deleted_ids:
            if delete:
                self._delete_worklogs(deleted_ids, result, dry_run)
            else:
                log.info(
                    "%d worklogs removidos no Jira; use --delete para remover "
                    "os timesheets correspondentes no Odoo",
                    len(deleted_ids),
                )
        return result

    def _prepare_department_field(self, result: SyncResult) -> None:
        if not self._routing_projects:
            return
        self._dept_field_id = self.jira.find_field_id(self.cfg.department_field)
        if self._dept_field_id:
            self._issue_fields = ("summary", "project", "components", self._dept_field_id)
        else:
            result.warn(
                f"campo '{self.cfg.department_field}' não encontrado no Jira; "
                f"worklogs de {', '.join(sorted(self._routing_projects))} serão pulados"
            )

    def prepare_routing(self, result: SyncResult) -> None:
        """Localiza no Jira o campo do roteamento por departamento (se houver);
        precisa rodar antes de expected_destination/_sync_worklog."""
        self._prepare_department_field(result)

    @property
    def issue_fields(self) -> tuple[str, ...]:
        """Campos da issue que o motor precisa (summary, project, components e,
        com roteamento por departamento, o id do campo)."""
        return self._issue_fields

    def resync(self, worklog_ids: list, dry_run: bool = False) -> SyncResult:
        """Reimporta worklogs específicos (pela lista de ids), regravando o
        timesheet correspondente no Odoo a partir do que está no Jira hoje.
        Não mexe no estado incremental."""
        result = SyncResult()
        self._prepare_department_field(result)
        ids = [int(i) for i in worklog_ids]
        log.info("reimportando %d worklog(s): %s", len(ids), ids)
        for worklog in self.jira.get_worklogs(ids):
            try:
                self._sync_worklog(worklog, result, dry_run)
            except OdooError as exc:
                result.warn(f"worklog {worklog.get('id')} pulado por erro do Odoo: {exc}")
                result.skipped += 1
        return result

    def audit(self, since: datetime) -> list[dict]:
        """Compara, item a item, os worklogs do Jira com os timesheets do
        Odoo — sem alterar nada. Devolve um registro por worklog com a
        situação: ok, divergente (e o que difere), faltando ou duplicado."""
        items: list[dict] = []
        ids = self.jira.updated_worklog_ids(int(since.timestamp() * 1000))
        log.info("conferência: comparando %d worklog(s) do Jira com o Odoo", len(ids))
        for worklog in self.jira.get_worklogs(ids):
            issue = self.jira.get_issue(worklog["issueId"])
            project_key = issue["fields"]["project"]["key"].upper()
            if self.cfg.jira_project_keys and project_key not in self.cfg.jira_project_keys:
                continue
            w_id = worklog["id"]
            started = parse_started(worklog["started"])
            comment = adf_to_text(worklog.get("comment")).strip()
            description = comment or issue["fields"].get("summary", "") or issue["key"]
            expected = {
                "date": started.date().isoformat(),
                "unit_amount": round(worklog["timeSpentSeconds"] / 3600, 2),
                "name": f"{description} {worklog_marker(w_id)}",
            }
            item = {
                "worklog": w_id,
                "issue": issue["key"],
                "autor": worklog["author"].get("displayName", ""),
                "data_jira": expected["date"],
                "horas_jira": expected["unit_amount"],
                "descricao_jira": description[:120],
            }
            lines = self.odoo.search_read(
                "account.analytic.line",
                [("name", "like", worklog_marker(w_id))],
                ["name", "date", "unit_amount"],
                limit=2,
            )
            if not lines:
                item.update(status="faltando", diferencas=[])
            elif len(lines) > 1:
                item.update(status="duplicado", diferencas=[])
            else:
                line = lines[0]
                diffs = []
                if str(line["date"]) != expected["date"]:
                    diffs.append("data")
                if line["unit_amount"] != expected["unit_amount"]:
                    diffs.append("horas")
                if str(line["name"]) != expected["name"]:
                    diffs.append("descricao")
                item.update(
                    status="divergente" if diffs else "ok",
                    diferencas=diffs,
                    data_odoo=str(line["date"]),
                    horas_odoo=line["unit_amount"],
                    descricao_odoo=str(line["name"])[:120],
                )
            items.append(item)
        return items

    def close_done_tasks(self, dry_run: bool = False) -> SyncResult:
        """Marca como concluídas no Odoo (state '1_done') as tarefas cujas
        issues já foram finalizadas no Jira (statusCategory = done). Só toca
        tarefas criadas pelo sync (com marcador [KEY-N]) e ainda abertas;
        tarefas manuais do Odoo nunca são alteradas."""
        result = SyncResult()
        try:
            tasks = self.odoo.search_read(
                "project.task",
                [("name", "like", "["), ("state", "not in", ["1_done", "1_canceled"])],
                ["name", "state"],
            )
        except OdooError as exc:
            result.warn(f"não foi possível listar as tarefas abertas no Odoo: {exc}")
            return result
        log.info("conclusão de tarefas: verificando %d tarefa(s) aberta(s)", len(tasks))
        to_close: list[dict] = []
        for task in tasks:
            match = ISSUE_KEY_RE.search(str(task.get("name", "")))
            if not match:
                continue
            key = match.group(1)
            status = self.jira.get_issue_status(key)
            if status is None:
                result.warn(
                    f"tarefa '{task['name']}': issue {key} não existe mais no Jira; ignorada"
                )
                continue
            if status["done"]:
                to_close.append(task)
        if to_close and not dry_run:
            try:
                self.odoo.write(
                    "project.task", [task["id"] for task in to_close], {"state": "1_done"}
                )
            except OdooError as exc:
                result.warn(f"falha ao concluir tarefas no Odoo: {exc}")
                return result
        for task in to_close:
            log.info("tarefa concluída no Odoo: %s", task["name"])
            result.updated += 1
            result.items.append({
                "acao": "tarefa concluída",
                "issue": ISSUE_KEY_RE.search(str(task["name"])).group(1),
                "descricao": str(task["name"])[:120],
            })
        log.info(
            "conclusão de tarefas: %d marcada(s) como concluída(s)%s",
            result.updated,
            " (dry-run, nada gravado)" if dry_run else "",
        )
        return result

    # ------------------------------------------------------------- worklogs

    def _sync_worklog(self, worklog: dict, result: SyncResult, dry_run: bool) -> None:
        w_id = worklog["id"]
        issue = self.jira.get_issue(worklog["issueId"], self._issue_fields)
        issue_key = issue["key"]
        project = issue["fields"]["project"]
        project_key = project["key"].upper()

        if self.cfg.jira_project_keys and project_key not in self.cfg.jira_project_keys:
            result.skipped += 1
            return

        employee_id = self._resolve_employee(worklog["author"], result)
        if employee_id is None:
            result.skipped += 1
            return

        rule = self._rules.get(project_key)
        if rule is not None:
            project_id = self._resolve_routed_project(rule, issue, issue_key, result, dry_run)
        else:
            project_id = self._ensure_project(project_key, project["name"], result, dry_run)
        if project_id is None:
            result.skipped += 1
            return
        task_id = self._ensure_task(
            project_id, issue_key, issue["fields"].get("summary", ""), dry_run
        )

        started = parse_started(worklog["started"])
        comment = adf_to_text(worklog.get("comment")).strip()
        description = comment or issue["fields"].get("summary", "") or issue_key
        vals = {
            "project_id": project_id,
            "task_id": task_id,
            "employee_id": employee_id,
            "date": started.date().isoformat(),
            "unit_amount": round(worklog["timeSpentSeconds"] / 3600, 2),
            "name": f"{description} {worklog_marker(w_id)}",
        }

        existing = self.odoo.search_read(
            "account.analytic.line",
            [("name", "like", worklog_marker(w_id))],
            ["name", "date", "unit_amount", "project_id", "task_id", "employee_id"],
            limit=2,
        )
        if len(existing) > 1:
            result.warn(
                f"worklog {w_id} ({issue_key}): {len(existing)}+ timesheets com o "
                "mesmo marcador no Odoo; pulando para não corromper dados"
            )
            result.skipped += 1
            return

        autor = worklog["author"].get("displayName", "")
        if not existing:
            log.info("criando timesheet: %s %s (%sh)", issue_key, vals["date"], vals["unit_amount"])
            if not dry_run:
                self.odoo.create("account.analytic.line", vals)
            result.created += 1
            result.items.append({
                "acao": "criado",
                "worklog": w_id,
                "issue": issue_key,
                "data": vals["date"],
                "horas": vals["unit_amount"],
                "autor": autor,
                "descricao": description[:120],
            })
            return

        line = existing[0]
        changed = {
            key: value
            for key, value in vals.items()
            if value != (_m2o_id(line[key]) if key.endswith("_id") else line[key])
        }
        if changed:
            log.info("atualizando timesheet do worklog %s (%s): %s", w_id, issue_key, sorted(changed))
            if not dry_run:
                self.odoo.write("account.analytic.line", [line["id"]], changed)
            result.updated += 1
            result.items.append({
                "acao": "atualizado",
                "worklog": w_id,
                "issue": issue_key,
                "data": vals["date"],
                "horas": vals["unit_amount"],
                "autor": autor,
                "descricao": description[:120],
                "campos": sorted(changed),
            })
        else:
            result.skipped += 1

    def _delete_worklogs(self, worklog_ids: list[int], result: SyncResult, dry_run: bool) -> None:
        for w_id in worklog_ids:
            lines = self.odoo.search_read(
                "account.analytic.line",
                [("name", "like", worklog_marker(w_id))],
                ["name"],
            )
            if not lines:
                continue
            ids = [line["id"] for line in lines]
            log.info("removendo %d timesheet(s) do worklog %s", len(ids), w_id)
            if not dry_run:
                self.odoo.unlink("account.analytic.line", ids)
            result.deleted += len(ids)
            for line in lines:
                result.items.append({
                    "acao": "removido",
                    "worklog": w_id,
                    "descricao": str(line.get("name", ""))[:120],
                })

    # ------------------------------------------------------ projeto / tarefa

    def _search_active_first(self, model: str, domain: list, fields: list[str]) -> list[dict]:
        """Busca registros ativos e, se nada for encontrado, inclui os
        arquivados — o histórico de projetos/funcionários arquivados no Odoo
        continua válido para receber timesheets."""
        rows = self.odoo.search_read(model, domain, fields, limit=1)
        if not rows:
            rows = self.odoo.search_read(model, domain, fields, limit=1, include_archived=True)
        return rows

    def _ensure_project(
        self, key: str, jira_name: str, result: SyncResult, dry_run: bool
    ) -> int | None:
        if key in self._project_cache:
            return self._project_cache[key]

        mapped_name = self.cfg.project_map.get(key)
        if mapped_name:
            rows = self._search_active_first(
                "project.project", [("name", "=", mapped_name)], ["name"]
            )
            project_id = rows[0]["id"] if rows else None
            if project_id is None:
                result.warn(
                    f"projeto Jira {key} mapeado para '{mapped_name}', mas esse "
                    "projeto não existe no Odoo (nem arquivado); worklogs serão pulados"
                )
        else:
            marker = f"[{key}]"
            rows = self._search_active_first(
                "project.project", [("name", "like", marker)], ["name"]
            )
            if rows:
                project_id = rows[0]["id"]
            else:
                name = f"{marker} {jira_name}"
                log.info("criando projeto no Odoo: %s", name)
                if dry_run:
                    project_id = -1  # placeholder para o restante do dry-run
                else:
                    project_id = self.odoo.create(
                        "project.project", {"name": name, "allow_timesheets": True}
                    )

        self._project_cache[key] = project_id
        return project_id

    # ---------------------------------------------- projetos roteados

    def _routed_destination(self, rule: RoutingRule, issue: dict) -> Destination | None:
        """Aplica a regra (routing.resolve_destination) à issue. None quando o
        campo de departamento não existe no Jira (aviso já emitido)."""
        fields = issue["fields"]
        project = fields["project"]
        if rule.mode == "departamento":
            if self._dept_field_id is None:
                return None
            dept = _field_text(fields.get(self._dept_field_id))
            values = [dept] if dept else []
        else:
            values = _component_names(fields.get("components"))
        return resolve_destination(
            rule, str(project.get("key", "")), str(project.get("name", "")), values
        )

    def expected_destination(self, issue: dict) -> dict:
        """Onde os apontamentos desta issue devem estar no Odoo, segundo o
        de-para — sem consultar o Odoo: {"name": nome exato} ou
        {"marker": "[KEY]"} ou {"error": motivo}. Usado pelo fechamento."""
        project = issue["fields"]["project"]
        key = str(project.get("key", "")).upper()
        expected = {"name": None, "marker": None, "error": None}
        rule = self._rules.get(key)
        if rule is None:
            mapped = self.cfg.project_map.get(key)
            if mapped:
                expected["name"] = mapped
            else:
                expected["marker"] = f"[{key}]"
            return expected

        dest = self._routed_destination(rule, issue)
        if dest is None:
            expected["error"] = f"campo '{self.cfg.department_field}' não encontrado no Jira"
        elif dest.kind == "nome":
            expected["name"] = dest.name
        elif dest.kind == "vazio" and rule.empty == "projeto":
            default = self.cfg.project_map.get(key)
            if default:
                expected["name"] = default
            else:
                expected["error"] = (
                    f"issue sem {rule.mode} e sem projeto Odoo padrão no de-para"
                )
        elif dest.kind == "vazio":
            if rule.mode == "departamento":
                expected["error"] = f"campo '{self.cfg.department_field}' vazio na issue"
            else:
                expected["error"] = (
                    "issue sem componente no Jira e sem centro de custo padrão no de-para"
                )
        elif dest.kind == "multiplo":
            expected["error"] = (
                f"issue com mais de um componente ({', '.join(dest.values)})"
            )
        elif rule.mode == "departamento":  # sem_regra
            expected["error"] = (
                f"departamento '{dest.values[0]}' sem projeto Odoo no de-para"
            )
        else:
            expected["error"] = (
                f"componente '{dest.values[0]}' sem centro de custo no de-para"
            )
        return expected

    def _issue_error(self, issue_key: str, message: str, result: SyncResult) -> None:
        """Erro que exige correção na issue — reportado uma vez por issue."""
        if issue_key not in self._error_issues:
            self._error_issues.add(issue_key)
            result.error(message)

    def _resolve_routed_project(
        self,
        rule: RoutingRule,
        issue: dict,
        issue_key: str,
        result: SyncResult,
        dry_run: bool,
    ) -> int | None:
        """Nos projetos roteados, o projeto Odoo ("Projeto | Centro de custo")
        vem do valor da issue: o departamento, ou o centro de custo que o
        de-para dá ao componente. Nada é criado automaticamente: o projeto
        Odoo precisa existir."""
        dest = self._routed_destination(rule, issue)
        if dest is None:
            return None  # aviso único já emitido no início da execução
        project = issue["fields"]["project"]
        key = str(project.get("key", "")).upper()
        dept = rule.mode == "departamento"
        retry = (
            "Os apontamentos dela foram pulados e entrarão na próxima "
            "sincronização após a correção."
        )

        if dest.kind == "vazio" and rule.empty == "projeto":
            # padrão do componente: issue sem valor cai no projeto Odoo da key
            if key not in self.cfg.project_map:
                warned = f"padrao::{key}"
                if warned not in self._warned_values:
                    self._warned_values.add(warned)
                    result.warn(
                        f"projeto Jira {key}: issue sem "
                        f"{'departamento' if dept else 'componente'} e sem projeto "
                        "Odoo padrão no de-para — worklogs pulados"
                    )
                return None
            return self._ensure_project(key, str(project.get("name", "")), result, dry_run)

        if dest.kind == "vazio":
            if dept:
                self._issue_error(
                    issue_key,
                    f"ERRO {issue_key}: o campo '{self.cfg.department_field}' está "
                    "vazio no Jira — preencha o Departamento Dexterity na issue. "
                    "Os apontamentos dela foram pulados e entrarão na próxima "
                    "sincronização após a correção.",
                    result,
                )
            else:
                self._issue_error(
                    issue_key,
                    f"ERRO {issue_key}: a issue não tem componente no Jira — "
                    "preencha o componente na issue ou defina no de-para o centro "
                    f"de custo das issues sem componente de {key}. {retry}",
                    result,
                )
            return None

        if dest.kind == "multiplo":
            self._issue_error(
                issue_key,
                f"ERRO {issue_key}: a issue tem mais de um componente "
                f"({', '.join(dest.values)}) — deixe apenas um para definir o "
                f"projeto Odoo. {retry}",
                result,
            )
            return None

        # com destino decidido, a issue pode não ter valor: é a linha
        # "sem componente" do de-para
        value = dest.values[0] if dest.values else ""
        if dest.kind == "sem_regra":
            if dept:
                if value.lower() not in self._warned_departments:
                    self._warned_departments.add(value.lower())
                    result.warn(
                        f"departamento '{value}' sem projeto Odoo no de-para "
                        "(seção roteamento por departamento) — worklogs pulados"
                    )
            else:
                warned = f"componente::{key}::{value.lower()}"
                if warned not in self._warned_values:
                    self._warned_values.add(warned)
                    result.warn(
                        f"componente '{value}' ({key}) sem centro de custo no de-para "
                        "— worklogs pulados"
                    )
            return None

        odoo_name = dest.name
        cache_key = f"dept::{odoo_name}"
        if cache_key in self._project_cache:
            return self._project_cache[cache_key]
        rows = self._search_active_first("project.project", [("name", "=", odoo_name)], ["name"])
        project_id = rows[0]["id"] if rows else None
        if project_id is None:
            if dept:
                result.warn(
                    f"departamento '{value}' aponta para o projeto '{odoo_name}', mas ele "
                    "não existe no Odoo (nem arquivado); worklogs serão pulados"
                )
            else:
                origin = f"componente '{value}'" if value else "issue sem componente"
                result.warn(
                    f"{origin} ({key}) aponta para o projeto '{odoo_name}', mas ele "
                    "não existe no Odoo (nem arquivado); worklogs serão pulados"
                )
        self._project_cache[cache_key] = project_id
        return project_id

    def _ensure_task(self, project_id: int, issue_key: str, summary: str, dry_run: bool) -> int:
        if issue_key in self._task_cache:
            return self._task_cache[issue_key]

        marker = f"[{issue_key}]"
        rows = self._search_active_first(
            "project.task",
            [("project_id", "=", project_id), ("name", "like", marker)],
            ["name"],
        )
        if rows:
            task_id = rows[0]["id"]
        else:
            name = f"{marker} {summary}".strip()
            log.info("criando tarefa no Odoo: %s", name)
            if dry_run:
                task_id = -1
            else:
                task_id = self.odoo.create(
                    "project.task", {"name": name, "project_id": project_id}
                )
        self._task_cache[issue_key] = task_id
        return task_id

    # ------------------------------------------------------------ funcionário

    def _resolve_employee(self, author: dict, result: SyncResult) -> int | None:
        account_id = author.get("accountId", "")
        if account_id in self._employee_cache:
            return self._employee_cache[account_id]

        jira_email = author.get("emailAddress", "")
        email = (
            self.cfg.employee_map.get(account_id)
            or (jira_email and self.cfg.employee_map.get(jira_email))
            or jira_email
        )

        employee = self._find_employee(email) if email else None
        if employee is None and self.cfg.default_employee_email:
            employee = self._find_employee(self.cfg.default_employee_email)

        if employee is None:
            employee_id = None
            result.warn(
                f"autor Jira sem funcionário correspondente no Odoo: "
                f"{author.get('displayName', '?')} (accountId={account_id}, "
                f"email={jira_email or 'oculto'}); mapeie em JIRA_ODOO_EMPLOYEE_MAP"
            )
        elif not employee.get("active", True):
            # o Odoo proíbe criar timesheet para funcionário arquivado
            employee_id = None
            result.warn(
                f"funcionário '{employee['name']}' ({email}) está arquivado no Odoo "
                "e o Odoo não permite criar timesheets para arquivados; para importar "
                "o histórico, reative-o temporariamente, rode o sync e arquive de novo "
                "— worklogs pulados por enquanto"
            )
        else:
            employee_id = employee["id"]

        self._employee_cache[account_id] = employee_id
        return employee_id

    def _find_employee(self, email: str) -> dict | None:
        """Prefere funcionários ativos; um arquivado ainda é devolvido (com
        active=False) para o chamador avisar com nome e sobrenome."""
        rows = self._search_active_first(
            "hr.employee", [("work_email", "=ilike", email)], ["name", "active"]
        )
        if rows:
            return rows[0]
        users = self._search_active_first("res.users", [("login", "=ilike", email)], ["name"])
        if users:
            rows = self._search_active_first(
                "hr.employee", [("user_id", "=", users[0]["id"])], ["name", "active"]
            )
            if rows:
                return rows[0]
        return None
