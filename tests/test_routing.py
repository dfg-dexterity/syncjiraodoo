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
    def test_most_specific_mode(self):
        self.assertEqual(suggested_mode("IMI"), "componente")
        self.assertEqual(suggested_mode("IPA"), "componente")
        self.assertEqual(suggested_mode("ITPR"), "departamento")
        self.assertEqual(suggested_mode("DAMS"), "projeto")
        self.assertEqual(suggested_mode("ARQ"), "projeto")
        self.assertEqual(suggested_mode(""), "projeto")

    def test_allowed_modes(self):
        self.assertEqual(allowed_modes("IMI"), ("projeto", "componente"))
        self.assertEqual(allowed_modes("PEF"), ("projeto",))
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


if __name__ == "__main__":
    unittest.main()
