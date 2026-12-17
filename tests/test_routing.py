from __future__ import annotations

import unittest

from sync_jira_odoo.routing import (
    CATEGORY_MODES,
    MODES,
    RoutingRule,
    allowed_modes,
    category_prefix,
    resolve_destination,
    suggested_mode,
)


class CategoryPrefixTest(unittest.TestCase):
    def test_archived_project_with_tilde(self):
        self.assertEqual(category_prefix("~ARQ | Casa dos Ventos", "ARQ | Arquivado"), "ARQ")

    def test_name_prefix_wins_over_category(self):
        # JI chama "IMI | ..." mas está na categoria IPA no Jira
        self.assertEqual(
            category_prefix("IMI | Desenvolvimentos Claude",
                            "IPA | Interno - Produtos e aceleradores Dexterity "),
            "IMI",
        )

    def test_name_without_known_prefix_falls_back_to_category(self):
        self.assertEqual(category_prefix("Projeto Antigo", "PEA | Parceria - Escopo Aberto"), "PEA")
        self.assertEqual(category_prefix("XYZ | Coisa", "ITPR | Interno - Tarefas"), "ITPR")

    def test_unknown_prefix_is_empty(self):
        self.assertEqual(category_prefix("Casa dos Ventos", ""), "")
        self.assertEqual(category_prefix("", None), "")

    def test_case_and_spaces(self):
        self.assertEqual(category_prefix("  itpr|Tarefas Avulsas"), "ITPR")


class SuggestedModeTest(unittest.TestCase):
    def test_mode_of_each_category(self):
        self.assertEqual(suggested_mode("IMI"), "componente")
        self.assertEqual(suggested_mode("IPA"), "componente")
        self.assertEqual(suggested_mode("ITPR"), "departamento")
        self.assertEqual(suggested_mode("DAMS"), "projeto")
        self.assertEqual(suggested_mode("ARQ"), "projeto")
        self.assertEqual(suggested_mode(""), "projeto")

    def test_category_fixes_a_single_mode(self):
        # regra da empresa: a categoria decide, sem escolha
        for prefix in ("DAMS", "PAMS", "DEF", "DEA", "PEF", "PEA", "ARQ"):
            self.assertEqual(allowed_modes(prefix), ("projeto",), prefix)
        for prefix in ("IMI", "IPA"):
            self.assertEqual(allowed_modes(prefix), ("componente",), prefix)
        self.assertEqual(allowed_modes("ITPR"), ("departamento",))
        for prefix, modes in CATEGORY_MODES.items():
            self.assertEqual((suggested_mode(prefix),), modes, prefix)
        self.assertEqual(allowed_modes(""), MODES)  # sem regra conhecida
        self.assertEqual(set(CATEGORY_MODES), {
            "DAMS", "PAMS", "DEF", "DEA", "PEF", "PEA", "ARQ", "IMI", "IPA", "ITPR",
        })


class ResolveDestinationTest(unittest.TestCase):
    RULE = RoutingRule(
        mode="componente",
        projects=frozenset({"JI", "DD"}),
        concat=True,
        empty="projeto",
        map_by_project={"JI": {"dexterity hub": "Jira Insights"}},
        map_global={"dexterity hub": "Hub Global", "outros": "Diversos"},
    )

    def resolve(self, values, key="JI", name="IMI | Desenvolvimentos Claude", rule=None):
        return resolve_destination(rule or self.RULE, key, name, values)

    def test_project_exception_wins_over_global(self):
        dest = self.resolve(["Dexterity Hub"])
        self.assertEqual((dest.kind, dest.name), ("nome", "Jira Insights"))

    def test_global_exception_wins_over_concat(self):
        dest = self.resolve(["Dexterity Hub"], key="DD", name="IPA | Desenvolvimentos Dexterity")
        self.assertEqual(dest.name, "Hub Global")
        dest = self.resolve(["Outros"], key="DD")
        self.assertEqual(dest.name, "Diversos")

    def test_concat_builds_name(self):
        dest = self.resolve(["Dexterity Controlling"])
        self.assertEqual(dest.kind, "nome")
        self.assertEqual(dest.name, "IMI | Desenvolvimentos Claude | Dexterity Controlling")

    def test_empty_values(self):
        for values in ([], None, ["", "  "]):
            dest = self.resolve(values)
            self.assertEqual(dest.kind, "vazio")
            self.assertEqual(dest.values, ())

    def test_multiple_values(self):
        dest = self.resolve(["Dexterity Hub", "Dexterity Controlling"])
        self.assertEqual(dest.kind, "multiplo")
        self.assertEqual(dest.values, ("Dexterity Hub", "Dexterity Controlling"))

    def test_repeated_value_counts_once(self):
        dest = self.resolve(["Dexterity Hub", " dexterity hub "])
        self.assertEqual((dest.kind, dest.name), ("nome", "Jira Insights"))

    def test_without_rule(self):
        rule = RoutingRule(mode="componente", projects=frozenset({"JI"}), concat=False)
        dest = self.resolve(["Dexterity Controlling"], rule=rule)
        self.assertEqual(dest.kind, "sem_regra")
        self.assertEqual(dest.values, ("Dexterity Controlling",))

    def test_case_and_spaces_in_value_and_key(self):
        dest = self.resolve(["  DEXTERITY HUB "], key="ji")
        self.assertEqual(dest.name, "Jira Insights")
        # o valor entra na montagem sem os espaços das pontas
        dest = self.resolve(["  Skills  "], name=" IMI | X ")
        self.assertEqual(dest.name, "IMI | X | Skills")


class CostCenterTest(unittest.TestCase):
    """IMI / IPA: (projeto, componente) → centro de custo → "Projeto | Centro"."""

    NAME = "IMI | Desenvolvimentos Claude"
    RULE = RoutingRule(
        mode="componente",
        projects=frozenset({"JI", "DU"}),
        cost_centers={
            "JI": {"dexterity hub": "TI - Tecnologia",
                   "dexterity controlling": "FI - Financeiro",
                   "": "R&D - Inovação & Melhoria"},
        },
        map_by_project={"JI": {"dexterity controlling": "Controlling (projeto antigo)"},
                        "DU": {"": "Dexterity University"}},
        map_global={"skills": "Skills Global"},
    )

    def resolve(self, values, key="JI", name=NAME, rule=None):
        return resolve_destination(rule or self.RULE, key, name, values)

    def test_component_goes_to_project_and_cost_center(self):
        dest = self.resolve(["Dexterity Hub"])
        self.assertEqual((dest.kind, dest.name),
                         ("nome", "IMI | Desenvolvimentos Claude | TI - Tecnologia"))
        self.assertEqual(dest.values, ("Dexterity Hub",))

    def test_exact_name_exception_wins_over_cost_center(self):
        self.assertEqual(self.resolve(["Dexterity Controlling"]).name,
                         "Controlling (projeto antigo)")

    def test_issue_without_component_uses_its_own_row(self):
        dest = self.resolve([])
        self.assertEqual((dest.kind, dest.name),
                         ("nome", "IMI | Desenvolvimentos Claude | R&D - Inovação & Melhoria"))
        self.assertEqual(dest.values, ())
        # a linha "sem componente" também aceita o nome exato (exceção)
        dest = self.resolve(None, key="DU", name="IMI | Dexterity University")
        self.assertEqual((dest.kind, dest.name), ("nome", "Dexterity University"))

    def test_cost_center_is_per_project(self):
        # o centro de custo de JI não vale para DU
        dest = self.resolve(["Dexterity Hub"], key="DU", name="IMI | Dexterity University")
        self.assertEqual(dest.kind, "sem_regra")

    def test_component_without_cost_center_has_no_rule(self):
        dest = self.resolve(["Componente Novo"])
        self.assertEqual((dest.kind, dest.values), ("sem_regra", ("Componente Novo",)))

    def test_component_name_is_not_concatenated(self):
        # regra nova: o componente nunca vira parte do nome do projeto
        self.assertFalse(self.RULE.concat)
        self.assertEqual(self.resolve(["Outro"]).name, "")

    def test_without_row_empty_stays_empty(self):
        rule = RoutingRule(mode="componente", projects=frozenset({"JI"}),
                           map_global={"": "Nunca usado"})
        self.assertEqual(self.resolve([], rule=rule).kind, "vazio")

    def test_cost_center_wins_over_old_concat(self):
        rule = RoutingRule(mode="componente", projects=frozenset({"JI"}), concat=True,
                           cost_centers={"JI": {"dexterity hub": "TI - Tecnologia"}})
        self.assertEqual(self.resolve(["Dexterity Hub"], rule=rule).name,
                         "IMI | Desenvolvimentos Claude | TI - Tecnologia")
        # arquivo antigo (concat ligado) segue montando o que não tem linha
        self.assertEqual(self.resolve(["Outro"], rule=rule).name,
                         "IMI | Desenvolvimentos Claude | Outro")

    def test_two_components_is_still_an_error(self):
        self.assertEqual(self.resolve(["Dexterity Hub", "Dexterity Controlling"]).kind, "multiplo")


if __name__ == "__main__":
    unittest.main()
