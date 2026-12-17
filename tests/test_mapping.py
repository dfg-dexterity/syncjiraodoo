from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sync_jira_odoo import storage
from sync_jira_odoo.mapping import Mapping

from .test_sync import make_config


class MappingTest(unittest.TestCase):
    def test_many_jira_projects_to_one_odoo_project(self):
        mapping = Mapping(projects=[{"odoo": "Casa dos Ventos", "jira": ["CDV", "ccdv"]}])
        self.assertEqual(
            mapping.project_map(),
            {"CDV": "Casa dos Ventos", "CCDV": "Casa dos Ventos"},
        )
        self.assertEqual(mapping.validate(), [])

    def test_employee_map_accepts_email_and_account_id(self):
        mapping = Mapping(
            users=[
                {"jira": "Diego@Dexterityit.com.br", "odoo": "diego@dexterityit.com.br"},
                {"jira": "712020:abc", "odoo": "julian@dexterityit.com.br"},
            ]
        )
        flat = mapping.employee_map()
        self.assertEqual(flat["diego@dexterityit.com.br"], "diego@dexterityit.com.br")
        self.assertEqual(flat["712020:abc"], "julian@dexterityit.com.br")

    def test_validate_catches_conflicts_and_blanks(self):
        mapping = Mapping(
            projects=[
                {"odoo": "A", "jira": ["CDV"]},
                {"odoo": "B", "jira": ["CDV"]},
                {"odoo": "", "jira": []},
            ],
            users=[{"jira": "x@y.com", "odoo": ""}],
        )
        errors = mapping.validate()
        self.assertEqual(len(errors), 4)
        self.assertTrue(any("dois projetos Odoo diferentes" in e for e in errors))

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mapping.json"
            original = Mapping(
                restrict_to_mapped_projects=True,
                projects=[{"odoo": "Café & Cia", "jira": ["RDF"]}],
                users=[{"jira": "a@b.com", "odoo": "a@b.com", "nome": "Aé"}],
            )
            original.save(path)
            loaded = Mapping.load(path)
            self.assertEqual(loaded, original)

    def test_load_missing_file_is_empty(self):
        mapping = Mapping.load(Path("/tmp/nao-existe-mapping.json"))
        self.assertEqual(mapping.projects, [])
        self.assertFalse(mapping.restrict_to_mapped_projects)


class ApplyMappingTest(unittest.TestCase):
    def test_mapping_file_wins_over_env_maps(self):
        cfg = make_config(
            project_map={"CDV": "Antigo"}, employee_map={"a@b.com": "antigo@b.com"}
        )
        cfg.apply_mapping(
            Mapping(
                projects=[{"odoo": "Novo", "jira": ["CDV"]}],
                users=[{"jira": "a@b.com", "odoo": "novo@b.com"}],
            )
        )
        self.assertEqual(cfg.project_map["CDV"], "Novo")
        self.assertEqual(cfg.employee_map["a@b.com"], "novo@b.com")

    def test_restrict_sets_project_filter_when_empty(self):
        cfg = make_config()
        cfg.apply_mapping(
            Mapping(
                restrict_to_mapped_projects=True,
                projects=[{"odoo": "X", "jira": ["TAD", "RDF"]}],
            )
        )
        self.assertEqual(cfg.jira_project_keys, ["RDF", "TAD"])

    def test_restrict_keeps_explicit_filter(self):
        cfg = make_config(jira_project_keys=["FIAG"])
        cfg.apply_mapping(
            Mapping(restrict_to_mapped_projects=True, projects=[{"odoo": "X", "jira": ["TAD"]}])
        )
        self.assertEqual(cfg.jira_project_keys, ["FIAG"])


class StorageTest(unittest.TestCase):
    def test_history_append_and_trim(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.json"
            for i in range(5):
                storage.append_history(path, {"run": i}, keep=3)
            history = storage.read_history(path)
            self.assertEqual([r["run"] for r in history], [2, 3, 4])


if __name__ == "__main__":
    unittest.main()


class ComponentRoutingMappingTest(unittest.TestCase):
    ROUTING = {
        "projects": ["ji", "DD"],
        "concat": True,
        "empty": "projeto",
        "map": [
            {"componente": "Dexterity Hub", "odoo": "Jira Insights", "projeto": "JI"},
            {"componente": "Outros", "odoo": "Diversos"},
        ],
    }

    def test_roundtrip_and_accessors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mapping.json"
            original = Mapping(component_routing=dict(self.ROUTING))
            original.save(path)
            loaded = Mapping.load(path)
            self.assertEqual(loaded, original)
        self.assertEqual(loaded.component_projects(), ["JI", "DD"])
        self.assertTrue(loaded.component_concat())
        self.assertEqual(loaded.component_empty(), "projeto")
        self.assertEqual(loaded.component_map(), {"outros": "Diversos"})
        self.assertEqual(loaded.component_map_by_project(), {"JI": {"dexterity hub": "Jira Insights"}})
        self.assertEqual(loaded.validate(), [])

    def test_old_file_without_component_routing_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mapping.json"
            path.write_text(
                '{"projects": [{"odoo": "X", "jira": ["TAD"]}], "users": [],'
                ' "department_routing": {"field": "Departamento Dexterity",'
                ' "projects": ["TAD"], "concat": true, "map": []}}',
                encoding="utf-8",
            )
            mapping = Mapping.load(path)
        self.assertEqual(mapping.component_routing, {})
        self.assertEqual(mapping.component_projects(), [])
        self.assertEqual(mapping.component_empty(), "projeto")
        self.assertEqual(mapping.department_empty(), "erro")
        self.assertEqual(mapping.validate(), [])

    def test_department_global_and_per_project_maps(self):
        mapping = Mapping(department_routing={
            "field": "Departamento Dexterity", "projects": ["TAD"],
            "map": [
                {"departamento": "FI - Financeiro", "odoo": "Global"},
                {"departamento": "FI - Financeiro", "odoo": "Só TAD", "projeto": "tad"},
            ],
        })
        self.assertEqual(mapping.department_map(), {"fi - financeiro": "Global"})
        self.assertEqual(mapping.department_map_by_project(), {"TAD": {"fi - financeiro": "Só TAD"}})
        self.assertEqual(mapping.validate(), [])

    def test_validate_new_rules(self):
        mapping = Mapping(
            department_routing={"field": "Departamento Dexterity", "projects": ["TAD", "JI"],
                                "empty": "talvez"},
            component_routing={
                "projects": ["JI"], "empty": "nada",
                "map": [
                    {"componente": "Hub", "odoo": "A", "projeto": "JI"},
                    {"componente": "hub", "odoo": "B", "projeto": "JI"},
                    {"componente": "Hub", "odoo": "C"},  # global: não conflita
                    {"componente": "", "odoo": "D"},
                ],
            },
        )
        errors = mapping.validate()
        self.assertEqual(len(errors), 5, errors)
        text = " | ".join(errors)
        self.assertIn("roteamento por departamento: \"empty\"", text)
        self.assertIn("roteamento por componente: \"empty\"", text)
        self.assertIn("'hub' (projeto JI) aparece em mais de uma linha", text)
        self.assertIn("roteamento por componente, linha 4", text)
        self.assertIn("projeto Jira JI está no roteamento por departamento e no", text)

    def test_component_routing_off_is_valid(self):
        self.assertEqual(Mapping(component_routing={"projects": [], "concat": True,
                                                    "map": []}).validate(), [])
        errors = Mapping(component_routing={
            "map": [{"componente": "Hub", "odoo": "A"}]}).validate()
        self.assertEqual(errors, ["roteamento por componente: informe as keys dos projetos Jira"])


class CostCenterMappingTest(unittest.TestCase):
    """De-para (projeto, componente) → centro de custo, regra IMI/IPA."""

    ROUTING = {
        "projects": ["JI", "DU"],
        "concat": False,
        "empty": "erro",
        "map": [
            {"projeto": "ji", "componente": "Dexterity Hub", "centro_custo": "TI - Tecnologia"},
            {"projeto": "JI", "componente": "", "centro_custo": "R&D - Inovação & Melhoria"},
            {"projeto": "DU", "componente": "", "odoo": "Dexterity University"},
            {"projeto": "JI", "componente": "Legado", "centro_custo": "FI - Financeiro",
             "odoo": "Projeto Legado"},
        ],
    }

    def test_accessors(self):
        mapping = Mapping(component_routing=dict(self.ROUTING))
        self.assertEqual(mapping.validate(), [])
        self.assertEqual(mapping.component_cost_centers(), {
            "JI": {"dexterity hub": "TI - Tecnologia", "": "R&D - Inovação & Melhoria",
                   "legado": "FI - Financeiro"},
        })
        # "" = issue sem componente; o nome exato fica nas exceções
        self.assertEqual(mapping.component_map_by_project(), {
            "DU": {"": "Dexterity University"}, "JI": {"legado": "Projeto Legado"},
        })
        self.assertEqual(mapping.component_map(), {})
        self.assertFalse(mapping.component_concat())
        self.assertEqual(mapping.component_empty(), "erro")

    def test_roundtrip_keeps_cost_centers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mapping.json"
            original = Mapping(component_routing=dict(self.ROUTING))
            original.save(path)
            self.assertEqual(Mapping.load(path), original)

    def test_validation(self):
        errors = Mapping(component_routing={
            "projects": ["JI"],
            "map": [
                {"componente": "Hub", "centro_custo": "TI - Tecnologia"},          # sem projeto
                {"projeto": "JI", "componente": "Sem destino"},                     # sem destino
                {"componente": "", "odoo": "X"},                                    # vazio sem projeto
                {"projeto": "JI", "componente": "", "centro_custo": "A"},
                {"projeto": "JI", "componente": "", "odoo": "B"},                   # repetida
            ],
        }).validate()
        self.assertEqual(len(errors), 4, errors)
        text = " | ".join(errors)
        self.assertIn("linha 1: o centro de custo vale por projeto", text)
        self.assertIn("linha 2: preencha o centro de custo ou o projeto Odoo", text)
        self.assertIn("linha 3: preencha os dois lados", text)
        self.assertIn("a issue sem componente (projeto JI) aparece em mais de uma linha", text)

    def test_department_rows_do_not_accept_cost_center(self):
        # no departamento o próprio valor já é o centro de custo
        errors = Mapping(department_routing={
            "field": "Departamento Dexterity", "projects": ["TAD"],
            "map": [{"departamento": "FI - Financeiro", "centro_custo": "X", "projeto": "TAD"}],
        }).validate()
        self.assertEqual(errors, ["roteamento por departamento, linha 1: preencha os dois lados"])
