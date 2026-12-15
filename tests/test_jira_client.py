from __future__ import annotations

import unittest

from sync_jira_odoo.jira_client import JiraClient, JiraError


class ScriptedJira(JiraClient):
    """JiraClient com _request respondido por um roteiro {caminho: resposta}."""

    def __init__(self, responses):
        super().__init__("https://jira.test", "u", "t")
        self.responses = responses
        self.calls = []

    def _request(self, method, path, params=None, body=None):
        self.calls.append((path, dict(params or {})))
        answer = self.responses[path]
        if callable(answer):
            answer = answer(params or {})
        if isinstance(answer, Exception):
            raise answer
        return answer


class CatalogCallsTest(unittest.TestCase):
    def test_list_projects_paginates(self):
        pages = {
            0: {"values": [{"key": "JI", "name": "IMI | Desenvolvimentos Claude",
                            "projectCategory": {"name": "IPA | Interno"}}], "isLast": False},
            1: {"values": [{"key": "TAD", "name": "ITPR | Tarefas Avulsas"}], "isLast": True},
        }
        jira = ScriptedJira({"/rest/api/3/project/search": lambda p: pages[p["startAt"]]})
        self.assertEqual(jira.list_projects(), [
            {"key": "JI", "name": "IMI | Desenvolvimentos Claude", "category": "IPA | Interno"},
            {"key": "TAD", "name": "ITPR | Tarefas Avulsas", "category": ""},
        ])
        self.assertEqual([c[1]["maxResults"] for c in jira.calls], [50, 50])

    def test_project_components_and_404(self):
        jira = ScriptedJira({
            "/rest/api/3/project/JI/components": [{"name": "Dexterity Hub"}, {"name": " "}],
            "/rest/api/3/project/XX/components": JiraError("GET x -> HTTP 404: não existe"),
        })
        self.assertEqual(jira.project_components("JI"), ["Dexterity Hub"])
        self.assertEqual(jira.project_components("XX"), [])

    def test_project_components_other_errors_propagate(self):
        jira = ScriptedJira({"/rest/api/3/project/JI/components": JiraError("HTTP 500")})
        with self.assertRaises(JiraError):
            jira.project_components("JI")

    def test_field_options_from_createmeta(self):
        base = "/rest/api/3/issue/createmeta/TAD/issuetypes"
        jira = ScriptedJira({
            base: {"issueTypes": [{"id": "5", "subtask": True}, {"id": "10", "subtask": False}]},
            base + "/10": {"fields": [
                {"fieldId": "summary"},
                {"fieldId": "customfield_10924",
                 "allowedValues": [{"value": "FI - Financeiro"}, {"value": "TI - Tecnologia"}]},
            ]},
        })
        self.assertEqual(jira.field_options("customfield_10924", "TAD"),
                         ["FI - Financeiro", "TI - Tecnologia"])
        # a subtarefa não foi consultada
        self.assertNotIn(base + "/5", [c[0] for c in jira.calls])

    def test_field_options_empty_when_absent(self):
        base = "/rest/api/3/issue/createmeta/TAD/issuetypes"
        jira = ScriptedJira({
            base: {"values": [{"id": "10"}]},
            base + "/10": {"fields": [{"fieldId": "summary"}]},
        })
        self.assertEqual(jira.field_options("customfield_10924", "TAD"), [])
        self.assertEqual(jira.field_options("", "TAD"), [])
        missing = ScriptedJira({base: JiraError("HTTP 404")})
        self.assertEqual(missing.field_options("customfield_10924", "TAD"), [])


if __name__ == "__main__":
    unittest.main()
