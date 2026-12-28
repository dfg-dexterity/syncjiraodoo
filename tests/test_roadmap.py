from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sync_jira_odoo import roadmap


def _item(**extra):
    base = {"id": "S001", "estagio": "planejado", "titulo": "🔔 Aviso", "descricao": "Texto."}
    base.update(extra)
    return base


class RoadmapParseTest(unittest.TestCase):
    def test_parses_items_in_file_order(self):
        rm = roadmap.parse(
            {
                "produto": "Sincronizador de Horas",
                "notion": {"base": "https://app.notion.com/p/" + "a" * 32},
                "jira": {"projeto": "JI", "epico": "JI-1"},
                "itens": [_item(), _item(id="S002", estagio="avaliacao")],
            }
        )
        self.assertEqual([i.id for i in rm.itens], ["S001", "S002"])
        self.assertEqual([i.ordem for i in rm.itens], [1, 2])
        self.assertEqual(rm.itens[1].estagio_nome, "Em avaliação")
        self.assertEqual(rm.jira["epico"], "JI-1")
        self.assertEqual(rm.proximo_id(), "S003")

    def test_reports_every_problem_at_once(self):
        with self.assertRaises(roadmap.RoadmapError) as ctx:
            roadmap.parse(
                {
                    "itens": [
                        _item(),
                        _item(),  # id repetido
                        _item(id="R404"),  # formato do Hub, não do Sincronizador
                        _item(id="S004", estagio="talvez"),
                        _item(id="S005", titulo=" "),
                        _item(id="S006", descricao=""),
                        _item(id="S007", estagio="entregue", entregue_em="28/12/2026"),
                    ]
                }
            )
        mensagem = str(ctx.exception)
        for trecho in (
            "S001: id repetido",
            "R404: id ausente ou fora do formato",
            "S004: estágio 'talvez' desconhecido",
            "S005: título vazio",
            "S006: descrição vazia",
            "S007: entregue_em deve ser AAAA-MM-DD",
        ):
            self.assertIn(trecho, mensagem)

    def test_rejects_empty_or_wrong_shape(self):
        for ruim in ([], {}, {"itens": []}, {"itens": "S001"}):
            with self.assertRaises(roadmap.RoadmapError):
                roadmap.parse(ruim)

    def test_screen_payload_hides_jira_settings_and_inactive_items(self):
        rm = roadmap.parse(
            {
                "notion": {"pagina": "https://notion/pagina", "base": "https://notion/base"},
                "jira": {"projeto": "JI", "responsavel": "conta-interna"},
                "itens": [
                    _item(),
                    _item(id="S002", estagio="fazendo"),
                    _item(id="S003", estagio="entregue", entregue_em="2026-12-28"),
                    _item(id="S004", estagio="fora", motivo="duplicado"),
                ],
            }
        )
        tela = rm.para_tela()
        self.assertEqual([i["id"] for i in tela["itens"]], ["S001", "S002"])
        self.assertEqual(tela["entregues"][0]["entregue_em"], "2026-12-28")
        self.assertEqual(tela["notion_url"], "https://notion/pagina")
        self.assertNotIn("conta-interna", json.dumps(tela))

    def test_load_reports_missing_and_broken_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = Path(tmp) / "roadmap.json"
            with self.assertRaises(roadmap.RoadmapError):
                roadmap.load(caminho)
            caminho.write_text("{não é json", encoding="utf-8")
            with self.assertRaises(roadmap.RoadmapError):
                roadmap.load(caminho)
            caminho.write_text(json.dumps({"itens": [_item()]}), encoding="utf-8")
            self.assertEqual(roadmap.load(caminho).itens[0].id, "S001")


class ShippedRoadmapTest(unittest.TestCase):
    """O roadmap.json que vai na imagem precisa estar sempre válido."""

    def test_shipped_file_is_valid_and_configured(self):
        rm = roadmap.load(roadmap.DEFAULT_ROADMAP_FILE)
        self.assertGreaterEqual(len(rm.itens), 1)
        self.assertEqual(rm.jira.get("projeto"), "JI")
        self.assertTrue(rm.jira.get("epico"))
        self.assertTrue(rm.notion.get("base"))
        for item in rm.itens:
            self.assertRegex(item.id, r"^S\d{3}$")


if __name__ == "__main__":
    unittest.main()
