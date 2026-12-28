from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from pathlib import Path

from sync_jira_odoo import auth, storage
from sync_jira_odoo.mapping import Mapping
from sync_jira_odoo.web import App, SyncRunner

ADMIN = "admin@exemplo.com.br"
SENHA = "senha-forte-123"


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.mapping_path = base / "mapping.json"
        Mapping(projects=[{"odoo": "Casa dos Ventos", "jira": ["CDV"]}]).save(self.mapping_path)
        storage.append_history(base / "history.json", {"ok": True, "created": 3})

        self.import_log_path = base / "import_log.jsonl"
        self.env_path = base / ".env"
        self.users_path = base / "users.json"
        auth.add_user(self.users_path, ADMIN, SENHA, admin=True)
        self.runner = SyncRunner(
            self.mapping_path,
            base / "state.json",
            base / "history.json",
            self.import_log_path,
            self.env_path,
        )
        self.runner.schedule_path = base / "schedule.json"
        self.runner.closings_path = base / "closings.json"
        self.server = App(("127.0.0.1", 0), self.runner, self.users_path)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.cookie = self._login(ADMIN, SENHA)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _login(self, email, senha):
        req = urllib.request.Request(
            self.base_url + "/api/login",
            data=json.dumps({"email": email, "senha": senha}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            set_cookie = resp.getheader("Set-Cookie") or ""
        self.cookie_header = set_cookie
        return set_cookie.split(";")[0]

    def _request(self, path, body=None, cookie="use-session"):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if cookie == "use-session":
            headers["Cookie"] = self.cookie
        elif cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read() or b"{}")

    def test_index_serves_app_when_logged_in(self):
        req = urllib.request.Request(self.base_url + "/", headers={"Cookie": self.cookie})
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            html = resp.read().decode()
        self.assertIn("Sincronizador de Horas", html)
        self.assertIn("De-para de projetos", html)
        self.assertIn("Simular (não grava nada)", html)

    def test_index_serves_login_when_anonymous(self):
        with urllib.request.urlopen(self.base_url + "/") as resp:
            html = resp.read().decode()
        self.assertIn("Entrar", html)
        self.assertNotIn("De-para de projetos", html)

    def test_api_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/state", cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_wrong_password_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._login(ADMIN, "senha-errada-999")
        self.assertEqual(ctx.exception.code, 401)

    def test_setup_blocked_when_users_exist(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/setup", {"email": "x@y.com", "senha": "12345678"}, cookie=None)
        self.assertEqual(ctx.exception.code, 403)

    def test_session_cookie_secure_behind_https_proxy(self):
        req = urllib.request.Request(
            self.base_url + "/api/login",
            data=json.dumps({"email": ADMIN, "senha": SENHA}).encode(),
            headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            set_cookie = resp.getheader("Set-Cookie") or ""
        self.assertIn("Secure", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        # sem o proxy HTTPS, o flag Secure não entra (senão o cookie some em HTTP local)
        self.assertNotIn("Secure", self.cookie_header or "")

    def test_non_admin_cannot_manage_users(self):
        status, data = self._request(
            "/api/users", {"email": "membro@exemplo.com.br", "senha": "senha-forte-123"}
        )
        self.assertTrue(data["ok"])
        member_cookie = self._login("membro@exemplo.com.br", "senha-forte-123")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/users", cookie=member_cookie)
        self.assertEqual(ctx.exception.code, 403)
        status, data = self._request("/api/users", cookie="use-session")
        emails = [u["email"] for u in data["users"]]
        self.assertIn("membro@exemplo.com.br", emails)

    def test_bug_report_creates_github_issue(self):
        os.environ["GITHUB_TOKEN"] = "token-teste"
        try:
            with unittest.mock.patch(
                "sync_jira_odoo.web.create_issue",
                return_value="https://github.com/dfg-dexterity/syncjiraodoo/issues/9",
            ) as fake:
                status, data = self._request(
                    "/api/bug", {"titulo": "horas sumiram", "descricao": "detalhe do problema"}
                )
        finally:
            os.environ.pop("GITHUB_TOKEN", None)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIn("/issues/9", data["url"])
        repo, token, title, body = fake.call_args[0]
        self.assertEqual(repo, "dfg-dexterity/syncjiraodoo")
        self.assertEqual(title, "[bug] horas sumiram")
        self.assertIn(ADMIN, body)  # quem reportou vai no corpo
        self.assertIn("detalhe do problema", body)
        self.assertIn("Última execução", body)

    def test_bug_report_requires_fields_and_token(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/bug", {"titulo": "", "descricao": ""})
        self.assertEqual(ctx.exception.code, 400)
        os.environ.pop("GITHUB_TOKEN", None)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/bug", {"titulo": "x", "descricao": "y"})
        self.assertEqual(ctx.exception.code, 400)

    def test_bug_report_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/bug", {"titulo": "x", "descricao": "y"}, cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_config_get_masks_secrets(self):
        os.environ["ODOO_API_KEY"] = "segredo-que-nao-volta"
        try:
            status, data = self._request("/api/config")
        finally:
            os.environ.pop("ODOO_API_KEY", None)
        self.assertEqual(status, 200)
        field = data["fields"]["ODOO_API_KEY"]
        self.assertTrue(field["set"])
        self.assertEqual(field["value"], "")

    def test_config_post_saves_env_file_and_environ(self):
        body = {"ODOO_URL": "https://exemplo.odoo.com", "ODOO_DB": "exemplo"}
        try:
            status, data = self._request("/api/config", body)
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])
            self.assertEqual(os.environ["ODOO_URL"], "https://exemplo.odoo.com")
            text = self.env_path.read_text(encoding="utf-8")
            self.assertIn("ODOO_URL=https://exemplo.odoo.com", text)
            self.assertIn("ODOO_DB=exemplo", text)
        finally:
            os.environ.pop("ODOO_URL", None)
            os.environ.pop("ODOO_DB", None)

    def test_config_post_empty_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/config", {})
        self.assertEqual(ctx.exception.code, 400)

    def test_state_returns_mapping_and_history(self):
        status, state = self._request("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["mapping"]["projects"][0]["jira"], ["CDV"])
        self.assertEqual(state["history"][0]["created"], 3)
        self.assertFalse(state["running"])

    def test_save_mapping_roundtrip(self):
        body = {
            "restrict_to_mapped_projects": True,
            "projects": [{"odoo": "Fiagril", "jira": ["FIAG", "FB"]}],
            "users": [{"jira": "a@b.com", "odoo": "a@b.com", "nome": ""}],
        }
        status, data = self._request("/api/mapping", body)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        saved = Mapping.load(self.mapping_path)
        self.assertTrue(saved.restrict_to_mapped_projects)
        self.assertEqual(saved.project_map(), {"FIAG": "Fiagril", "FB": "Fiagril"})

    def test_invalid_mapping_returns_400_with_errors(self):
        body = {"projects": [{"odoo": "", "jira": ["X"]}], "users": []}
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/mapping", body)
        self.assertEqual(ctx.exception.code, 400)
        errors = json.loads(ctx.exception.read())["errors"]
        self.assertEqual(len(errors), 1)
        saved = Mapping.load(self.mapping_path)  # arquivo não foi sobrescrito
        self.assertEqual(saved.project_map(), {"CDV": "Casa dos Ventos"})

    def test_import_log_endpoint_returns_recent_items_first(self):
        storage.append_import_items(
            self.import_log_path,
            [
                {"acao": "criado", "issue": "CDV-1", "data": "2026-06-01", "horas": 1.0},
                {"acao": "criado", "issue": "CDV-2", "data": "2026-06-02", "horas": 0.5},
            ],
        )
        status, data = self._request("/api/import-log?limit=10")
        self.assertEqual(status, 200)
        issues = [item["issue"] for item in data["items"]]
        self.assertEqual(issues, ["CDV-2", "CDV-1"])  # mais recentes primeiro
        self.assertIn("logged_utc", data["items"][0])

    def test_import_log_empty_when_file_missing(self):
        status, data = self._request("/api/import-log")
        self.assertEqual(status, 200)
        self.assertEqual(data["items"], [])

    def test_index_has_import_log_section(self):
        req = urllib.request.Request(self.base_url + "/", headers={"Cookie": self.cookie})
        with urllib.request.urlopen(req) as resp:
            self.assertIn("Apontamentos importados no Odoo", resp.read().decode())

    def test_sync_rejected_while_running(self):
        executed = threading.Event()
        self.runner._execute = lambda *args: executed.wait(5)
        status, data = self._request("/api/sync", {"dry_run": True})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/sync", {"dry_run": True})
        self.assertEqual(ctx.exception.code, 409)
        executed.set()


if __name__ == "__main__":
    unittest.main()


class AuditEndpointsTest(WebTest):
    def test_audit_requires_since(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/audit", {"since": ""})
        self.assertEqual(ctx.exception.code, 400)

    def test_audit_get_returns_empty_initially(self):
        status, data = self._request("/api/audit")
        self.assertEqual(status, 200)
        self.assertIsNone(data["audit"])
        self.assertFalse(data["running"])

    def test_reimport_validates_ids(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/reimport", {"worklogs": []})
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/reimport", {"worklogs": ["abc"]})
        self.assertEqual(ctx.exception.code, 400)

    def test_audit_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/audit", cookie=None)
        self.assertEqual(ctx.exception.code, 401)


class ScheduleEndpointsTest(WebTest):
    def test_schedule_default_disabled(self):
        status, data = self._request("/api/schedule")
        self.assertEqual(status, 200)
        self.assertFalse(data["schedule"]["enabled"])
        self.assertIsNone(data["next_utc"])

    def test_schedule_roundtrip(self):
        status, data = self._request(
            "/api/schedule", {"enabled": True, "interval_minutes": 60}
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertIsNotNone(data["next_utc"])
        status, data = self._request("/api/schedule")
        self.assertTrue(data["schedule"]["enabled"])
        self.assertEqual(data["schedule"]["interval_minutes"], 60)

    def test_schedule_rejects_invalid(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/schedule", {"enabled": True})
        self.assertEqual(ctx.exception.code, 400)

    def test_schedule_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/schedule", cookie=None)
        self.assertEqual(ctx.exception.code, 401)


class CloseTasksEndpointTest(WebTest):
    def test_close_tasks_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/close-tasks", {}, cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_close_tasks_starts_background_run(self):
        status, data = self._request("/api/close-tasks", {})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])


class CssHiddenElementsTest(unittest.TestCase):
    """Elementos escondidos por regra CSS (display:none na folha de estilo)
    não podem ser exibidos com style.display = "" — isso só apaga o estilo
    inline e devolve o controle ao CSS, que os mantém ocultos. Regressão do
    bug em que o contador dizia "1 aviso" mas a caixa nunca aparecia."""

    CSS_HIDDEN = ("warnBox", "errBox", "confirmWrap")

    def test_css_hidden_elements_are_shown_with_block(self):
        from sync_jira_odoo.web import INDEX_HTML, LOGIN_HTML
        html = INDEX_HTML + LOGIN_HTML
        for element_id in self.CSS_HIDDEN:
            self.assertIn(f"#{element_id} {{", html.replace("#" + element_id + " {", f"#{element_id} {{"))
            self.assertNotIn(f'{element_id}.style.display = ""', html, element_id)
            self.assertNotIn(
                f'getElementById("{element_id}").style.display = ""', html, element_id
            )


class ClosingEndpointsTest(WebTest):
    def test_closings_empty_initially(self):
        status, data = self._request("/api/closings")
        self.assertEqual(status, 200)
        self.assertEqual(data["closings"], [])
        self.assertIsNone(data["detail"])

    def test_closing_validates_input(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/closing", {"kind": "ano", "date": "2026-06-08"})
        self.assertEqual(ctx.exception.code, 400)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/closing", {"kind": "dia", "date": "ontem"})
        self.assertEqual(ctx.exception.code, 400)

    def test_closing_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/closings", cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_closings_detail_by_id(self):
        storage.save_closing(self.runner.closings_path, {
            "kind": "dia", "start": "2026-06-08", "label": "dia 08/06/2026", "ok": True,
            "jira_hours": 1.0, "odoo_hours": 1.0, "diff": 0.0, "items": [],
        })
        storage.save_closing(self.runner.closings_path, {
            "kind": "mes", "start": "2026-06-01", "label": "mês 06/2026", "ok": False,
            "jira_hours": 10.0, "odoo_hours": 9.0, "diff": -1.0, "items": [{"status": "faltando"}],
        })
        status, data = self._request("/api/closings")
        self.assertEqual([c["id"] for c in data["closings"]], ["mes:2026-06-01", "dia:2026-06-08"])
        self.assertEqual(data["detail"]["id"], "mes:2026-06-01")
        status, data = self._request("/api/closings?id=dia:2026-06-08")
        self.assertEqual(data["detail"]["label"], "dia 08/06/2026")


class RoadmapEndpointTest(WebTest):
    def test_roadmap_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/roadmap", cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_roadmap_lists_active_items_without_internal_settings(self):
        roadmap_file = Path(self.tmp.name) / "roadmap.json"
        roadmap_file.write_text(
            json.dumps(
                {
                    "notion": {"pagina": "https://notion.example/roadmap"},
                    "jira": {"projeto": "JI", "responsavel": "conta-interna"},
                    "itens": [
                        {"id": "S001", "estagio": "planejado", "titulo": "🔔 Aviso", "descricao": "A."},
                        {"id": "S002", "estagio": "fazendo", "titulo": "🧹 Lista", "descricao": "B."},
                        {"id": "S003", "estagio": "entregue", "titulo": "📤 Exportar", "descricao": "C.",
                         "entregue_em": "2026-12-28"},
                        {"id": "S004", "estagio": "fora", "titulo": "x", "descricao": "D."},
                    ],
                }
            ),
            encoding="utf-8",
        )
        with unittest.mock.patch.dict(os.environ, {"ROADMAP_FILE": str(roadmap_file)}):
            status, data = self._request("/api/roadmap")
        self.assertEqual(status, 200)
        self.assertEqual([i["id"] for i in data["itens"]], ["S001", "S002"])
        self.assertEqual(data["itens"][1]["estagio_nome"], "Em desenvolvimento")
        self.assertEqual([i["id"] for i in data["entregues"]], ["S003"])
        self.assertEqual(data["notion_url"], "https://notion.example/roadmap")
        self.assertNotIn("conta-interna", json.dumps(data))

    def test_shipped_roadmap_is_served(self):
        status, data = self._request("/api/roadmap")
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(data["itens"]), 1)
        self.assertTrue(data["notion_url"].startswith("https://"))

    def test_broken_roadmap_file_returns_error_not_crash(self):
        roadmap_file = Path(self.tmp.name) / "roadmap.json"
        roadmap_file.write_text("{quebrado", encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"ROADMAP_FILE": str(roadmap_file)}):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("/api/roadmap")
        self.assertEqual(ctx.exception.code, 500)
        self.assertEqual(json.loads(ctx.exception.read())["itens"], [])

    def test_page_has_roadmap_tab(self):
        req = urllib.request.Request(self.base_url + "/", headers={"Cookie": self.cookie})
        with urllib.request.urlopen(req) as resp:
            html = resp.read().decode()
        self.assertIn('data-page="roadmap">🚀 Roadmap</button>', html)
        self.assertIn('<section class="card" data-page="roadmap">', html)
        self.assertIn('"activity", "roadmap", "settings"', html)


class CatalogEndpointsTest(WebTest):
    """Catálogo do de-para e criação de projetos no Odoo, com dublês."""

    def fakes(self):
        from .fakes import FakeJira, FakeOdoo

        jira = FakeJira(
            [], {},
            fields={"Departamento Dexterity": "customfield_10924"},
            projects=[
                {"key": "TAD", "name": "ITPR | Tarefas Avulsas", "category": "ITPR | Interno"},
                {"key": "JI", "name": "IMI | Desenvolvimentos Claude",
                 "category": "IPA | Interno - Produtos"},
                {"key": "CDV", "name": "~ARQ | Casa dos Ventos", "category": "ARQ | Arquivado"},
            ],
            components={"JI": ["Dexterity Hub", "Dexterity Controlling"]},
            options={"customfield_10924": ["TI - Tecnologia", "FI - Financeiro"]},
        )
        odoo = FakeOdoo({
            "project.project": [
                {"id": 1, "name": "Casa dos Ventos"},
                {"id": 2, "name": "Projeto Velho", "active": False},
            ],
            "hr.employee": [
                {"id": 7, "name": "Diego Gozer", "work_email": "diego@dexterityit.com.br"},
            ],
        })
        return jira, odoo

    def patch_clients(self, jira, odoo):
        return unittest.mock.patch.object(
            self.runner, "catalog_clients", return_value=(jira, odoo)
        )

    def test_state_and_mapping_roundtrip_with_component_routing(self):
        status, state = self._request("/api/state")
        self.assertEqual(state["mapping"]["component_routing"], {})
        routing = {"projects": ["JI"], "concat": True, "empty": "projeto",
                   "map": [{"componente": "Dexterity Hub", "odoo": "Jira Insights",
                            "projeto": "JI"}]}
        body = {"projects": [{"odoo": "Casa dos Ventos", "jira": ["CDV"]}], "users": [],
                "component_routing": routing}
        status, data = self._request("/api/mapping", body)
        self.assertTrue(data["ok"])
        self.assertEqual(Mapping.load(self.mapping_path).component_routing, routing)
        status, state = self._request("/api/state")
        self.assertEqual(state["mapping"]["component_routing"], routing)

    def test_mapping_roundtrip_with_cost_centers(self):
        # formato gravado pela tela: (projeto, componente) → centro de custo;
        # componente "" é a issue sem componente
        routing = {"projects": ["DU", "JI"], "concat": False, "empty": "erro", "map": [
            {"projeto": "JI", "componente": "Dexterity Hub", "centro_custo": "TI - Tecnologia"},
            {"projeto": "JI", "componente": "", "centro_custo": "R&D - Inovação & Melhoria"},
            {"projeto": "DU", "componente": "", "odoo": "Dexterity University"},
        ]}
        body = {"projects": [], "users": [], "component_routing": routing}
        status, data = self._request("/api/mapping", body)
        self.assertTrue(data["ok"])
        saved = Mapping.load(self.mapping_path)
        self.assertEqual(saved.component_routing, routing)
        self.assertEqual(saved.component_cost_centers(), {
            "JI": {"dexterity hub": "TI - Tecnologia", "": "R&D - Inovação & Melhoria"},
        })
        status, state = self._request("/api/state")
        self.assertEqual(state["mapping"]["component_routing"], routing)

    def test_mapping_rejects_cost_center_without_project(self):
        body = {"projects": [], "users": [], "component_routing": {
            "projects": ["JI"],
            "map": [{"componente": "Dexterity Hub", "centro_custo": "TI - Tecnologia"}]}}
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/mapping", body)
        self.assertEqual(ctx.exception.code, 400)
        errors = json.loads(ctx.exception.read())["errors"]
        self.assertTrue(any("centro de custo vale por projeto" in e for e in errors), errors)

    def test_page_shows_the_company_rule(self):
        from sync_jira_odoo.web import INDEX_HTML
        for text in (
            "sempre projeto por projeto",
            "Projeto + Componente",
            "Projeto + Departamento Dexterity",
            "Projeto | Centro de custo",
            "o modo é definido pela categoria",
        ):
            self.assertIn(text, INDEX_HTML, text)
        # a regra antiga ("a categoria só sugere" e montar Projeto | Componente) saiu
        self.assertNotIn("sugere o modo", INDEX_HTML)
        self.assertNotIn('id="compConcat"', INDEX_HTML)

    def test_mapping_rejects_invalid_component_routing(self):
        body = {"projects": [], "users": [],
                "component_routing": {"projects": ["JI"], "empty": "talvez", "map": []}}
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/mapping", body)
        self.assertEqual(ctx.exception.code, 400)
        errors = json.loads(ctx.exception.read())["errors"]
        self.assertTrue(any("empty" in e for e in errors), errors)

    def test_catalog_shape(self):
        jira, odoo = self.fakes()
        with self.patch_clients(jira, odoo):
            status, data = self._request("/api/catalog")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["errors"], [])
        by_key = {p["key"]: p for p in data["jira_projects"]}
        self.assertEqual(by_key["JI"]["prefix"], "IMI")
        # regra da empresa: a categoria fixa um único modo
        self.assertEqual(by_key["JI"]["allowed_modes"], ["componente"])
        self.assertEqual(by_key["JI"]["suggested_mode"], "componente")
        self.assertEqual(by_key["TAD"]["allowed_modes"], ["departamento"])
        self.assertEqual(by_key["CDV"]["allowed_modes"], ["projeto"])
        self.assertEqual(by_key["JI"]["components"], ["Dexterity Controlling", "Dexterity Hub"])
        self.assertEqual(by_key["CDV"]["prefix"], "ARQ")
        self.assertEqual(by_key["TAD"]["suggested_mode"], "departamento")
        self.assertEqual(data["departments"], ["FI - Financeiro", "TI - Tecnologia"])
        self.assertEqual(jira.option_calls[0], ("customfield_10924", "TAD"))
        self.assertEqual(data["odoo_projects"], [
            {"name": "Casa dos Ventos", "active": True},
            {"name": "Projeto Velho", "active": False},
        ])
        self.assertEqual(data["odoo_employees"][0]["email"], "diego@dexterityit.com.br")
        self.assertEqual(data["sources"], {
            "jira_projects": True, "odoo_projects": True, "odoo_employees": True,
        })

    def test_catalog_is_cached_until_refresh(self):
        jira, odoo = self.fakes()
        with self.patch_clients(jira, odoo) as fake:
            self._request("/api/catalog")
            self._request("/api/catalog")
            self.assertEqual(fake.call_count, 1)
            self._request("/api/catalog?refresh=1")
            self.assertEqual(fake.call_count, 2)

    def test_catalog_tolerates_jira_and_odoo_failures(self):
        jira, odoo = self.fakes()

        def boom(*args, **kwargs):
            raise RuntimeError("fora do ar")

        jira.list_projects = boom
        jira.find_field_id = boom
        odoo.search_read = boom
        with self.patch_clients(jira, odoo):
            status, data = self._request("/api/catalog?refresh=1")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual((data["jira_projects"], data["departments"]), ([], []))
        self.assertEqual((data["odoo_projects"], data["odoo_employees"]), ([], []))
        self.assertEqual(len(data["errors"]), 4)
        self.assertEqual(set(data["sources"].values()), {False})
        self.assertTrue(all("fora do ar" in e for e in data["errors"]))

    def test_catalog_component_failure_affects_only_that_project(self):
        jira, odoo = self.fakes()
        original = jira.project_components

        def components(key):
            if key == "TAD":
                raise RuntimeError("sem permissão")
            return original(key)

        jira.project_components = components
        with self.patch_clients(jira, odoo):
            status, data = self._request("/api/catalog?refresh=1")
        by_key = {p["key"]: p for p in data["jira_projects"]}
        self.assertEqual(len(by_key["JI"]["components"]), 2)
        self.assertEqual(by_key["TAD"]["components"], [])
        self.assertEqual(len(data["errors"]), 1)
        self.assertIn("TAD", data["errors"][0])

    def test_catalog_without_credentials(self):
        saved = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith(("JIRA_", "ODOO_"))}
        try:
            status, data = self._request("/api/catalog?refresh=1")
        finally:
            os.environ.update(saved)
        self.assertEqual(status, 200)
        self.assertFalse(data["ok"])
        self.assertEqual(data["jira_projects"], [])
        self.assertTrue(data["errors"])

    def test_catalog_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/catalog", cookie=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_create_odoo_projects_creates_only_missing(self):
        jira, odoo = self.fakes()
        names = ["Casa dos Ventos", "Projeto Velho", "IMI | Desenvolvimentos Claude | Dexterity Hub"]
        with self.patch_clients(jira, odoo):
            self._request("/api/catalog")
            status, data = self._request("/api/odoo-projects", {"names": names})
        self.assertEqual(status, 200)
        self.assertEqual(data["created"], ["IMI | Desenvolvimentos Claude | Dexterity Hub"])
        self.assertEqual(data["existing"], ["Casa dos Ventos", "Projeto Velho"])
        new = odoo.data["project.project"][-1]
        self.assertEqual(new["name"], "IMI | Desenvolvimentos Claude | Dexterity Hub")
        self.assertTrue(new["allow_timesheets"])
        self.assertEqual(len(odoo.data["project.project"]), 3)
        self.assertIsNone(self.runner._catalog)  # cache invalidado

    def test_create_odoo_projects_validates_names(self):
        jira, odoo = self.fakes()
        with self.patch_clients(jira, odoo):
            for body in ({"names": []}, {"names": "x"}, {"names": [""]},
                         {"names": ["x" * 201]}, {"names": [f"P{i}" for i in range(51)]}):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    self._request("/api/odoo-projects", body)
                self.assertEqual(ctx.exception.code, 400, body)
        self.assertEqual(len(odoo.data["project.project"]), 2)

    def test_create_odoo_projects_reports_odoo_failure(self):
        from sync_jira_odoo.odoo_client import OdooError

        jira, odoo = self.fakes()

        def fail(model, vals):
            raise OdooError("project.project.create: acesso negado")

        odoo.create = fail
        with self.patch_clients(jira, odoo):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("/api/odoo-projects", {"names": ["Novo"]})
        self.assertEqual(ctx.exception.code, 502)
        self.assertIn("acesso negado", json.loads(ctx.exception.read())["error"])

    def test_create_odoo_projects_admin_only(self):
        self._request("/api/users", {"email": "membro@exemplo.com.br", "senha": "senha-forte-123"})
        member = self._login("membro@exemplo.com.br", "senha-forte-123")
        jira, odoo = self.fakes()
        with self.patch_clients(jira, odoo):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._request("/api/odoo-projects", {"names": ["Novo"]}, cookie=member)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(len(odoo.data["project.project"]), 2)

    def test_create_odoo_projects_requires_login(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._request("/api/odoo-projects", {"names": ["Novo"]}, cookie=None)
        self.assertEqual(ctx.exception.code, 401)
