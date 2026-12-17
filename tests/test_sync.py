from __future__ import annotations

import unittest
from datetime import datetime, timezone

from sync_jira_odoo.config import Config
from sync_jira_odoo.jira_client import adf_to_text
from sync_jira_odoo.odoo_client import OdooError
from sync_jira_odoo.sync import SyncEngine

from .fakes import FakeJira, FakeOdoo, make_issue, make_worklog

SINCE = datetime(2026, 6, 1, tzinfo=timezone.utc)


def make_config(**overrides) -> Config:
    values = dict(
        odoo_url="https://odoo.test",
        odoo_db="db",
        odoo_user="u",
        odoo_api_key="k",
        jira_url="https://jira.test",
        jira_user="u",
        jira_api_token="t",
    )
    values.update(overrides)
    return Config(**values)


def make_odoo_with_employee() -> FakeOdoo:
    return FakeOdoo(
        {
            "hr.employee": [
                {
                    "id": 7,
                    "name": "Diego Gozer",
                    "work_email": "diego@dexterityit.com.br",
                    "user_id": False,
                }
            ]
        }
    )


class AdfToTextTest(unittest.TestCase):
    def test_extracts_nested_text(self):
        doc = make_worklog(comment_text="Reunião com cliente")["comment"]
        self.assertEqual(adf_to_text(doc), "Reunião com cliente")

    def test_handles_none_and_empty(self):
        self.assertEqual(adf_to_text(None), "")
        self.assertEqual(adf_to_text({"type": "doc", "content": []}), "")


class SyncEngineTest(unittest.TestCase):
    def setUp(self):
        self.odoo = make_odoo_with_employee()
        self.jira = FakeJira([make_worklog()], {"35772": make_issue()})
        self.engine = SyncEngine(self.jira, self.odoo, make_config())

    def line_names(self):
        return [r["name"] for r in self.odoo.data.get("account.analytic.line", [])]

    def test_first_run_creates_project_task_and_line(self):
        result = self.engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.warnings, [])

        projects = self.odoo.data["project.project"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["name"], "[CDV] Greenfield | Casa dos Ventos")
        self.assertTrue(projects[0]["allow_timesheets"])

        tasks = self.odoo.data["project.task"]
        self.assertEqual(tasks[0]["name"], "[CDV-331] Reunião de preparação")

        lines = self.odoo.data["account.analytic.line"]
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line["name"], "Feito [jira-worklog:27279]")
        self.assertEqual(line["date"], "2026-06-08")  # data local do fuso -03:00
        self.assertEqual(line["unit_amount"], 0.33)  # 1200s
        self.assertEqual(line["employee_id"], 7)
        self.assertEqual(line["project_id"], projects[0]["id"])
        self.assertEqual(line["task_id"], tasks[0]["id"])

    def test_second_run_is_idempotent(self):
        self.engine.run(SINCE)
        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE)
        self.assertEqual((result.created, result.updated, result.skipped), (0, 0, 1))
        self.assertEqual(len(self.line_names()), 1)
        self.assertEqual(len(self.odoo.data["project.project"]), 1)
        self.assertEqual(len(self.odoo.data["project.task"]), 1)

    def test_changed_worklog_updates_line(self):
        self.engine.run(SINCE)
        self.jira.worklogs["27279"]["timeSpentSeconds"] = 3600
        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE)
        self.assertEqual((result.created, result.updated), (0, 1))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["unit_amount"], 1.0)

    def test_dry_run_writes_nothing(self):
        result = self.engine.run(SINCE, dry_run=True)
        self.assertEqual(result.created, 1)
        self.assertNotIn("account.analytic.line", self.odoo.data)
        self.assertNotIn("project.project", self.odoo.data)

    def test_project_filter_skips_other_projects(self):
        engine = SyncEngine(self.jira, self.odoo, make_config(jira_project_keys=["RDF"]))
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))

    def test_project_map_uses_existing_project(self):
        self.odoo.data["project.project"] = [{"id": 55, "name": "Casa dos Ventos"}]
        engine = SyncEngine(
            self.jira, self.odoo, make_config(project_map={"CDV": "Casa dos Ventos"})
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(len(self.odoo.data["project.project"]), 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 55)

    def test_project_map_missing_project_warns_and_skips(self):
        engine = SyncEngine(
            self.jira, self.odoo, make_config(project_map={"CDV": "Não Existe"})
        )
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(len(result.warnings), 1)
        self.assertNotIn("account.analytic.line", self.odoo.data)

    def test_author_without_email_uses_account_id_map(self):
        self.jira.worklogs["27279"] = make_worklog(author_email=None)
        engine = SyncEngine(
            self.jira,
            self.odoo,
            make_config(employee_map={"712020:3a98a142": "diego@dexterityit.com.br"}),
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["employee_id"], 7)

    def test_unresolved_author_skips_with_warning(self):
        self.jira.worklogs["27279"] = make_worklog(author_email="ninguem@exemplo.com")
        result = self.engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("ninguem@exemplo.com", result.warnings[0])

    def test_archived_employee_warns_and_skips_without_aborting(self):
        # o Odoo proíbe timesheet de funcionário arquivado: avisa (com o nome)
        # e pula, em vez de deixar o servidor abortar a carga inteira
        self.odoo.data["hr.employee"] = [
            {
                "id": 12,
                "name": "Ana Luiza de Souza",
                "work_email": "ana@dexterityit.com.br",
                "user_id": False,
                "active": False,
            }
        ]
        self.jira.worklogs["27279"] = make_worklog(author_email="ana@dexterityit.com.br")
        result = self.engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("Ana Luiza de Souza", result.warnings[0])
        self.assertIn("arquivado", result.warnings[0])
        self.assertNotIn("account.analytic.line", self.odoo.data)

    def test_odoo_error_in_one_worklog_does_not_abort_run(self):
        # simula a recusa do servidor (ex.: "funcionário ativo exigido") em um
        # worklog: o run continua e o problema vira aviso + pulado
        original_create = self.odoo.create

        def flaky_create(model, vals):
            if model == "account.analytic.line":
                raise OdooError("Planilhas devem ser criadas com um funcionário ativo")
            return original_create(model, vals)

        self.odoo.create = flaky_create
        result = self.engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("funcionário ativo", result.warnings[0])

    def test_active_employee_preferred_over_archived_with_same_email(self):
        self.odoo.data["hr.employee"] = [
            {"id": 12, "name": "Antiga", "work_email": "diego@dexterityit.com.br",
             "user_id": False, "active": False},
            {"id": 13, "name": "Atual", "work_email": "diego@dexterityit.com.br",
             "user_id": False, "active": True},
        ]
        result = self.engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["employee_id"], 13)

    def test_project_map_finds_archived_project(self):
        self.odoo.data["project.project"] = [
            {"id": 55, "name": "Casa dos Ventos", "active": False}
        ]
        engine = SyncEngine(
            self.jira, self.odoo, make_config(project_map={"CDV": "Casa dos Ventos"})
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.warnings, [])
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 55)
        # continua arquivado: histórico preservado sem reativar o projeto
        self.assertFalse(self.odoo.data["project.project"][0]["active"])

    def test_employee_found_via_user_login(self):
        self.odoo.data["hr.employee"] = [
            {"id": 9, "name": "Julian", "work_email": False, "user_id": 31}
        ]
        self.odoo.data["res.users"] = [{"id": 31, "login": "julian@dexterityit.com.br"}]
        self.jira.worklogs["27279"] = make_worklog(author_email="julian@dexterityit.com.br")
        result = self.engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["employee_id"], 9)

    def test_worklog_without_comment_uses_issue_summary(self):
        self.jira.worklogs["27279"] = make_worklog(comment_text=None)
        self.engine.run(SINCE)
        self.assertEqual(
            self.line_names(), ["Reunião de preparação [jira-worklog:27279]"]
        )

    def test_result_items_describe_each_import(self):
        result = self.engine.run(SINCE)
        self.assertEqual(len(result.items), 1)
        item = result.items[0]
        self.assertEqual(item["acao"], "criado")
        self.assertEqual(item["issue"], "CDV-331")
        self.assertEqual(item["data"], "2026-06-08")
        self.assertEqual(item["horas"], 0.33)
        self.assertEqual(item["autor"], "Diego Gozer")

        self.jira.worklogs["27279"]["timeSpentSeconds"] = 3600
        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE)
        self.assertEqual(result.items[0]["acao"], "atualizado")
        self.assertIn("unit_amount", result.items[0]["campos"])

        self.jira.worklogs = {}
        self.jira.deleted = [27279]
        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE, delete=True)
        self.assertEqual(result.items[0]["acao"], "removido")
        self.assertEqual(result.items[0]["worklog"], 27279)

    def test_deleted_worklog_removed_only_with_delete_flag(self):
        self.engine.run(SINCE)
        self.jira.worklogs = {}
        self.jira.deleted = [27279]

        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE)
        self.assertEqual(result.deleted, 0)
        self.assertEqual(len(self.line_names()), 1)

        result = SyncEngine(self.jira, self.odoo, make_config()).run(SINCE, delete=True)
        self.assertEqual(result.deleted, 1)
        self.assertEqual(self.line_names(), [])


if __name__ == "__main__":
    unittest.main()


class DepartmentRoutingTest(unittest.TestCase):
    """Projetos como Tarefas Avulsas/Administrativas: o projeto Odoo vem do
    campo 'Departamento Dexterity' da issue, não da key do Jira."""

    FIELD_ID = "customfield_10052"

    def make_engine(self, dept_value, odoo_projects=None, department_map=None):
        issue = make_issue(
            key="TAV-12",
            summary="Compra de monitores",
            project_key="TAV",
            project_name="Tarefas Avulsas",
            extra_fields={self.FIELD_ID: dept_value},
        )
        self.odoo = make_odoo_with_employee()
        if odoo_projects:
            self.odoo.data["project.project"] = odoo_projects
        self.jira = FakeJira(
            [make_worklog(issue_id="900")],
            {"900": issue},
            fields={"Departamento Dexterity": self.FIELD_ID},
        )
        cfg = make_config(
            department_field="Departamento Dexterity",
            department_projects=["TAV", "TADM"],
            department_map=department_map
            or {"financeiro": "Administrativo | Financeiro"},
        )
        return SyncEngine(self.jira, self.odoo, cfg)

    def test_routes_by_department_field(self):
        engine = self.make_engine(
            {"value": "Financeiro"},
            odoo_projects=[{"id": 88, "name": "Administrativo | Financeiro"}],
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.warnings, [])
        line = self.odoo.data["account.analytic.line"][0]
        self.assertEqual(line["project_id"], 88)
        # nenhum projeto "[TAV] ..." foi criado pela key
        names = [p["name"] for p in self.odoo.data["project.project"]]
        self.assertEqual(names, ["Administrativo | Financeiro"])

    def test_empty_department_is_an_error(self):
        engine = self.make_engine(None,
            odoo_projects=[{"id": 88, "name": "Administrativo | Financeiro"}])
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(result.warnings, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("ERRO TAV-12", result.errors[0])
        self.assertIn("vazio", result.errors[0])

    def test_empty_department_error_reported_once_per_issue(self):
        engine = self.make_engine(None,
            odoo_projects=[{"id": 88, "name": "Administrativo | Financeiro"}])
        # dois worklogs na mesma issue sem departamento
        segundo = make_worklog(wid="27300", issue_id="900")
        engine.jira.worklogs["27300"] = segundo
        result = engine.run(SINCE)
        self.assertEqual(result.skipped, 2)
        self.assertEqual(len(result.errors), 1)

    def test_unmapped_department_skips_with_warning(self):
        engine = self.make_engine({"value": "Comercial"},
            odoo_projects=[{"id": 88, "name": "Administrativo | Financeiro"}])
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertIn("Comercial", " ".join(result.warnings))

    def test_missing_field_in_jira_warns_once(self):
        engine = self.make_engine({"value": "Financeiro"})
        engine.jira.fields = {}  # campo não existe no Jira
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertIn("não encontrado", " ".join(result.warnings))

    def test_text_field_and_case_insensitive_value(self):
        engine = self.make_engine(
            "FINANCEIRO",  # campo texto puro, caixa diferente
            odoo_projects=[{"id": 88, "name": "Administrativo | Financeiro"}],
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)


class AuditAndResyncTest(unittest.TestCase):
    """Conferência Jira × Odoo (audit) e reimportação seletiva (resync)."""

    def setUp(self):
        self.odoo = make_odoo_with_employee()
        self.jira = FakeJira([make_worklog()], {"35772": make_issue()})
        self.engine = SyncEngine(self.jira, self.odoo, make_config())

    def test_audit_reports_ok_after_sync(self):
        self.engine.run(SINCE)
        items = SyncEngine(self.jira, self.odoo, make_config()).audit(SINCE)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["issue"], "CDV-331")
        self.assertEqual(item["data_jira"], "2026-06-08")
        self.assertEqual(item["horas_jira"], 0.33)
        self.assertEqual(item["horas_odoo"], 0.33)

    def test_audit_detects_divergence_and_missing(self):
        self.engine.run(SINCE)
        # alguém mexeu no Odoo: horas diferentes do Jira
        self.odoo.data["account.analytic.line"][0]["unit_amount"] = 8.0
        items = SyncEngine(self.jira, self.odoo, make_config()).audit(SINCE)
        self.assertEqual(items[0]["status"], "divergente")
        self.assertEqual(items[0]["diferencas"], ["horas"])
        # linha removida do Odoo → faltando
        self.odoo.data["account.analytic.line"] = []
        items = SyncEngine(self.jira, self.odoo, make_config()).audit(SINCE)
        self.assertEqual(items[0]["status"], "faltando")

    def test_audit_writes_nothing(self):
        self.engine.audit(SINCE)
        self.assertNotIn("account.analytic.line", self.odoo.data)
        self.assertNotIn("project.project", self.odoo.data)

    def test_resync_fixes_divergent_line(self):
        self.engine.run(SINCE)
        self.odoo.data["account.analytic.line"][0]["unit_amount"] = 8.0
        result = SyncEngine(self.jira, self.odoo, make_config()).resync(["27279"])
        self.assertEqual(result.updated, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["unit_amount"], 0.33)
        self.assertEqual(result.items[0]["worklog"], "27279")

    def test_resync_recreates_missing_line(self):
        self.engine.run(SINCE)
        self.odoo.data["account.analytic.line"] = []
        result = SyncEngine(self.jira, self.odoo, make_config()).resync([27279])
        self.assertEqual(result.created, 1)
        self.assertEqual(len(self.odoo.data["account.analytic.line"]), 1)


class CloseDoneTasksTest(unittest.TestCase):
    """Issues concluídas no Jira → tarefas concluídas no Odoo."""

    def make_engine(self, statuses, tasks):
        self.odoo = make_odoo_with_employee()
        self.odoo.data["project.task"] = tasks
        self.jira = FakeJira([], {}, statuses=statuses)
        return SyncEngine(self.jira, self.odoo, make_config())

    def task(self, tid, name, state="01_in_progress"):
        return {"id": tid, "name": name, "state": state}

    def test_closes_tasks_whose_issues_are_done(self):
        engine = self.make_engine(
            {"CDV-331": True, "CDV-400": False},
            [self.task(1, "[CDV-331] Reunião"), self.task(2, "[CDV-400] Em aberto")],
        )
        result = engine.close_done_tasks()
        self.assertEqual(result.updated, 1)
        self.assertEqual(result.warnings, [])
        states = {t["id"]: t["state"] for t in self.odoo.data["project.task"]}
        self.assertEqual(states[1], "1_done")
        self.assertEqual(states[2], "01_in_progress")
        self.assertEqual(result.items[0]["acao"], "tarefa concluída")
        self.assertEqual(result.items[0]["issue"], "CDV-331")

    def test_already_done_and_manual_tasks_untouched(self):
        engine = self.make_engine(
            {"CDV-331": True},
            [
                self.task(1, "[CDV-331] Já fechada", state="1_done"),
                self.task(2, "Tarefa manual sem marcador"),
            ],
        )
        result = engine.close_done_tasks()
        self.assertEqual(result.updated, 0)
        self.assertEqual(self.odoo.data["project.task"][1]["state"], "01_in_progress")

    def test_missing_issue_warns_and_skips(self):
        engine = self.make_engine({}, [self.task(1, "[CDV-999] Issue apagada")])
        result = engine.close_done_tasks()
        self.assertEqual(result.updated, 0)
        self.assertIn("não existe mais", " ".join(result.warnings))

    def test_dry_run_changes_nothing(self):
        engine = self.make_engine({"CDV-331": True}, [self.task(1, "[CDV-331] Reunião")])
        result = engine.close_done_tasks(dry_run=True)
        self.assertEqual(result.updated, 1)
        self.assertEqual(self.odoo.data["project.task"][0]["state"], "01_in_progress")


class DepartmentConcatTest(unittest.TestCase):
    """Planilha ITPR: projeto Odoo = "Projeto Jira | Departamento Dexterity"."""

    FIELD_ID = "customfield_10052"

    def make_engine(self, dept_value, odoo_projects=None, department_map=None):
        issue = make_issue(
            key="TAD-965",
            summary="Integrar apontamentos",
            project_key="TAD",
            project_name="ITPR | Tarefas Avulsas",
            extra_fields={self.FIELD_ID: dept_value},
        )
        self.odoo = make_odoo_with_employee()
        if odoo_projects:
            self.odoo.data["project.project"] = odoo_projects
        self.jira = FakeJira(
            [make_worklog(issue_id="901")],
            {"901": issue},
            fields={"Departamento Dexterity": self.FIELD_ID},
        )
        cfg = make_config(
            department_field="Departamento Dexterity",
            department_projects=["TAD", "RDF"],
            department_map=department_map or {},
            department_concat=True,
        )
        return SyncEngine(self.jira, self.odoo, cfg)

    def test_concatenates_project_name_and_department(self):
        engine = self.make_engine(
            {"value": "FI - Financeiro"},
            odoo_projects=[{"id": 77, "name": "ITPR | Tarefas Avulsas | FI - Financeiro"}],
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(result.warnings, [])
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 77)

    def test_explicit_map_row_overrides_concat(self):
        engine = self.make_engine(
            {"value": "TI - Tecnologia"},
            odoo_projects=[{"id": 88, "name": "Projeto Especial de TI"}],
            department_map={"ti - tecnologia": "Projeto Especial de TI"},
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 88)

    def test_concat_target_missing_in_odoo_warns(self):
        engine = self.make_engine({"value": "RH - Pessoas & Cultura"})
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertIn("ITPR | Tarefas Avulsas | RH - Pessoas & Cultura",
                      " ".join(result.warnings))


class ComponentRoutingTest(unittest.TestCase):
    """Categorias IMI/IPA: o componente da issue decide o projeto Odoo — pelo
    centro de custo do de-para ("Projeto Jira | Centro de custo") ou, em
    arquivos antigos, pela montagem "Projeto Jira | Componente"."""

    def make_engine(self, components, odoo_projects=None, issues=None, **cfg):
        comps = None if components is None else [{"name": c} for c in components]
        issue = make_issue(
            key="JI-10",
            summary="Painel de horas",
            project_key="JI",
            project_name="IMI | Desenvolvimentos Claude",
            extra_fields={"components": comps},
        )
        self.odoo = make_odoo_with_employee()
        if odoo_projects:
            self.odoo.data["project.project"] = odoo_projects
        self.jira = FakeJira([make_worklog(issue_id="950")], issues or {"950": issue})
        values = dict(
            component_projects=["JI"],
            component_concat=True,
            component_empty="projeto",
        )
        values.update(cfg)
        return SyncEngine(self.jira, self.odoo, make_config(**values))

    def test_concatenates_project_name_and_component(self):
        engine = self.make_engine(
            ["Dexterity Hub"],
            odoo_projects=[{"id": 70, "name": "IMI | Desenvolvimentos Claude | Dexterity Hub"}],
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual((result.warnings, result.errors), ([], []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 70)
        # nada criado pela key
        self.assertEqual(len(self.odoo.data["project.project"]), 1)

    def test_project_exception_wins_over_global(self):
        engine = self.make_engine(
            ["Dexterity Hub"],
            odoo_projects=[{"id": 71, "name": "Jira Insights"}, {"id": 72, "name": "Hub Global"}],
            component_map={"dexterity hub": "Hub Global"},
            component_map_by_project={"JI": {"dexterity hub": "Jira Insights"}},
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 71)

    def test_without_component_uses_default_project(self):
        engine = self.make_engine(
            [],
            odoo_projects=[{"id": 73, "name": "Desenvolvimentos Claude"}],
            project_map={"JI": "Desenvolvimentos Claude"},
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual((result.warnings, result.errors), ([], []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 73)

    def test_missing_components_field_counts_as_empty(self):
        engine = self.make_engine(
            None,
            odoo_projects=[{"id": 73, "name": "Desenvolvimentos Claude"}],
            project_map={"JI": "Desenvolvimentos Claude"},
        )
        self.assertEqual(engine.run(SINCE).created, 1)

    def test_without_component_and_without_default_warns_and_skips(self):
        engine = self.make_engine([])
        engine.jira.worklogs["27300"] = make_worklog(wid="27300", issue_id="950")
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 2))
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, [
            "projeto Jira JI: issue sem componente e sem projeto Odoo padrão no "
            "de-para — worklogs pulados"
        ])
        self.assertNotIn("project.project", self.odoo.data)  # nada criado

    def test_empty_policy_error_reported_once_per_issue(self):
        engine = self.make_engine(
            [], project_map={"JI": "Desenvolvimentos Claude"}, component_empty="erro"
        )
        engine.jira.worklogs["27300"] = make_worklog(wid="27300", issue_id="950")
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 2))
        self.assertEqual(result.errors, [
            "ERRO JI-10: a issue não tem componente no Jira — preencha o "
            "componente na issue ou defina no de-para o centro de custo das "
            "issues sem componente de JI. Os apontamentos dela foram pulados e "
            "entrarão na próxima sincronização após a correção."
        ])

    def test_two_components_is_an_error_once_per_issue(self):
        engine = self.make_engine(
            ["Dexterity Hub", "Dexterity Controlling"],
            odoo_projects=[{"id": 70, "name": "IMI | Desenvolvimentos Claude | Dexterity Hub"}],
            project_map={"JI": "Desenvolvimentos Claude"},
        )
        engine.jira.worklogs["27300"] = make_worklog(wid="27300", issue_id="950")
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 2))
        self.assertEqual(result.errors, [
            "ERRO JI-10: a issue tem mais de um componente (Dexterity Hub, "
            "Dexterity Controlling) — deixe apenas um para definir o projeto "
            "Odoo. Os apontamentos dela foram pulados e entrarão na próxima "
            "sincronização após a correção."
        ])

    def test_target_missing_in_odoo_warns(self):
        engine = self.make_engine(["Outros desenvolvimentos ou Skills"])
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(result.warnings, [
            "componente 'Outros desenvolvimentos ou Skills' (JI) aponta para o projeto "
            "'IMI | Desenvolvimentos Claude | Outros desenvolvimentos ou Skills', "
            "mas ele não existe no Odoo (nem arquivado); worklogs serão pulados"
        ])

    def test_component_without_rule_warns(self):
        engine = self.make_engine(["Dexterity Hub"], component_concat=False)
        result = engine.run(SINCE)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(result.warnings, [
            "componente 'Dexterity Hub' (JI) sem centro de custo no de-para — worklogs pulados"
        ])

    # ---- regra da empresa: (projeto, componente) → centro de custo

    COST_CENTERS = {"JI": {"dexterity hub": "TI - Tecnologia", "": "R&D - Inovação & Melhoria"}}

    def test_component_goes_to_project_and_cost_center(self):
        engine = self.make_engine(
            ["Dexterity Hub"],
            odoo_projects=[
                {"id": 74, "name": "IMI | Desenvolvimentos Claude | TI - Tecnologia"},
                {"id": 75, "name": "IMI | Desenvolvimentos Claude | Dexterity Hub"},
            ],
            component_concat=False, component_empty="erro",
            component_cost_centers=self.COST_CENTERS,
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual((result.warnings, result.errors), ([], []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 74)

    def test_issue_without_component_uses_default_cost_center(self):
        engine = self.make_engine(
            [],
            odoo_projects=[{"id": 76, "name": "IMI | Desenvolvimentos Claude | R&D - Inovação & Melhoria"}],
            component_concat=False, component_empty="erro",
            component_cost_centers=self.COST_CENTERS,
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual((result.warnings, result.errors), ([], []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 76)

    def test_issue_without_component_exact_project_exception(self):
        engine = self.make_engine(
            [],
            odoo_projects=[{"id": 77, "name": "Desenvolvimentos Claude"}],
            component_concat=False, component_empty="erro",
            component_map_by_project={"JI": {"": "Desenvolvimentos Claude"}},
        )
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.errors), (1, []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 77)

    def test_cost_center_project_missing_in_odoo_warns(self):
        engine = self.make_engine(
            [], component_concat=False, component_empty="erro",
            component_cost_centers=self.COST_CENTERS,
        )
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.skipped), (0, 1))
        self.assertEqual(result.warnings, [
            "issue sem componente (JI) aponta para o projeto "
            "'IMI | Desenvolvimentos Claude | R&D - Inovação & Melhoria', "
            "mas ele não existe no Odoo (nem arquivado); worklogs serão pulados"
        ])
        self.assertNotIn("project.project", self.odoo.data)  # nada criado

    def test_mapping_file_feeds_cost_centers(self):
        from sync_jira_odoo.mapping import Mapping

        cfg = make_config()
        cfg.apply_mapping(Mapping(component_routing={
            "projects": ["JI"], "concat": False, "empty": "erro",
            "map": [
                {"projeto": "JI", "componente": "Dexterity Hub", "centro_custo": "TI - Tecnologia"},
                {"projeto": "JI", "componente": "", "centro_custo": "R&D - Inovação & Melhoria"},
                {"projeto": "JI", "componente": "Legado", "odoo": "Projeto Legado"},
            ],
        }))
        self.assertEqual(cfg.component_cost_centers, self.COST_CENTERS)
        self.assertEqual(cfg.component_map_by_project, {"JI": {"legado": "Projeto Legado"}})
        rule = cfg.routing_rules()[0]
        self.assertEqual((rule.mode, rule.concat, rule.empty), ("componente", False, "erro"))
        self.assertEqual(rule.cost_centers, self.COST_CENTERS)

    def test_project_outside_routing_is_untouched(self):
        # issue com componente, mas projeto CDV fora do roteamento: segue a key
        issue = make_issue(extra_fields={"components": [{"name": "Dexterity Hub"}]})
        engine = self.make_engine(
            ["x"], issues={"950": issue},
            odoo_projects=[{"id": 50, "name": "Casa dos Ventos"}],
            project_map={"CDV": "Casa dos Ventos"},
        )
        result = engine.run(SINCE)
        self.assertEqual(result.created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 50)

    def test_engine_requests_components_field(self):
        engine = self.make_engine(["Dexterity Hub"])
        self.assertIn("components", engine.issue_fields)

    def test_restrict_includes_component_keys(self):
        from sync_jira_odoo.mapping import Mapping

        cfg = make_config()
        cfg.apply_mapping(Mapping(
            restrict_to_mapped_projects=True,
            projects=[{"odoo": "X", "jira": ["CDV"]}],
            department_routing={"field": "Departamento Dexterity", "projects": ["TAD"]},
            component_routing={"projects": ["JI", "DD"], "concat": True},
        ))
        self.assertEqual(cfg.jira_project_keys, ["CDV", "DD", "JI", "TAD"])
        self.assertEqual(cfg.component_empty, "projeto")
        self.assertEqual(cfg.department_empty, "erro")
        self.assertEqual([r.mode for r in cfg.routing_rules()], ["departamento", "componente"])


class DepartmentPerProjectExceptionTest(unittest.TestCase):
    """Exceções por projeto e política "empty" também valem no departamento."""

    FIELD_ID = "customfield_10052"

    def make_engine(self, dept_value, **cfg):
        issue = make_issue(
            key="TAD-1", project_key="TAD", project_name="ITPR | Tarefas Avulsas",
            extra_fields={self.FIELD_ID: dept_value},
        )
        self.odoo = make_odoo_with_employee()
        self.odoo.data["project.project"] = [
            {"id": 80, "name": "Financeiro Especial"},
            {"id": 81, "name": "DXT - Tarefas Avulsas"},
        ]
        jira = FakeJira([make_worklog(issue_id="960")], {"960": issue},
                        fields={"Departamento Dexterity": self.FIELD_ID})
        values = dict(department_field="Departamento Dexterity",
                      department_projects=["TAD"], department_concat=True)
        values.update(cfg)
        return SyncEngine(jira, self.odoo, make_config(**values))

    def test_per_project_exception(self):
        engine = self.make_engine(
            {"value": "FI - Financeiro"},
            department_map_by_project={"TAD": {"fi - financeiro": "Financeiro Especial"}},
        )
        self.assertEqual(engine.run(SINCE).created, 1)
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 80)

    def test_empty_department_can_use_default_project(self):
        engine = self.make_engine(
            None, department_empty="projeto", project_map={"TAD": "DXT - Tarefas Avulsas"}
        )
        result = engine.run(SINCE)
        self.assertEqual((result.created, result.errors), (1, []))
        self.assertEqual(self.odoo.data["account.analytic.line"][0]["project_id"], 81)
