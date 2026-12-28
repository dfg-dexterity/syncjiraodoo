"""Sincronização do roadmap contra um Notion e um Jira falsos (HTTP de verdade,
em 127.0.0.1): os clientes reais montam as chamadas e o servidor de teste
guarda o estado, como as duas APIs fariam."""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import tempfile
import threading
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from sync_jira_odoo import roadmap, roadmap_sync
from sync_jira_odoo.jira_client import JiraClient
from sync_jira_odoo.roadmap_sync import JiraRoadmap, NotionClient, SyncAborted, sincronizar

STATUS_CATEGORY = {
    "A fazer": "new",
    "Em andamento": "indeterminate",
    "Aguardando retorno": "indeterminate",
    "Concluído": "done",
    "Cancelado": "done",
}
HOJE = "2026-12-28"
JIRA_CFG = {
    "projeto": "JI",
    "epico": "JI-1103",
    "tipo": "História",
    "componente": "Sincronizador Horas JIRA Odoo",
    "campo_departamento": "customfield_10924",
    "departamento": "TI - Tecnologia",
    "responsavel": "conta-do-responsavel",
}


def _transition(tid, name, to, screen=False, fields=None):
    return {
        "id": tid,
        "name": name,
        "to": {"name": to, "statusCategory": {"key": STATUS_CATEGORY[to]}},
        "hasScreen": screen,
        "fields": fields or {},
    }


def transitions_for(status):
    cancelar = _transition(
        "101", "Cancelar", "Cancelado", True,
        {"customfield_11694": {"name": "Motivo do cancelamento", "required": False}},
    )
    if status == "A fazer":
        return [
            _transition("61", "Aguardar retorno", "Aguardando retorno", True),
            _transition("11", "Iniciar", "Em andamento"),
            cancelar,
        ]
    if status in ("Em andamento", "Aguardando retorno"):
        return [
            _transition("31", "Concluir", "Concluído", True),
            _transition("41", "Concluir sem validação", "Concluído"),
            cancelar,
        ]
    return []


class FakeApis(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.pages: list[dict] = []
        self.issues: dict[str, dict] = {}
        self.page_limit = 100
        self.writes: list[tuple[str, str, dict]] = []
        self.seq = itertools.count(1)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def add_page(self, **props) -> dict:
        page = {"id": f"page-{next(self.seq)}", "url": "https://notion/x", "properties": props}
        self.pages.append(page)
        return page

    def add_issue(self, summary, labels, status="A fazer", description=None) -> dict:
        key = f"JI-{200 + next(self.seq)}"
        self.issues[key] = {
            "key": key,
            "status": status,
            "fields": {"summary": summary, "labels": list(labels), "description": description},
        }
        return self.issues[key]

    def page_of(self, item_id) -> dict:
        for page in self.pages:
            if roadmap_sync.parse_row(page)["id"] == item_id:
                return roadmap_sync.parse_row(page)
        raise AssertionError(f"linha {item_id} não existe no Notion falso")

    def issue_of(self, item_id) -> dict:
        for issue in self.issues.values():
            if f"roadmap-{item_id}" in issue["fields"]["labels"]:
                return issue
        raise AssertionError(f"História {item_id} não existe no Jira falso")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silêncio nos testes
        pass

    def _body(self) -> dict:
        size = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(size)) if size else {}

    def _send(self, status: int, payload=None) -> None:
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _issue_json(self, issue: dict) -> dict:
        status = {
            "name": issue["status"],
            "statusCategory": {"key": STATUS_CATEGORY[issue["status"]]},
        }
        return {"key": issue["key"], "fields": {**issue["fields"], "status": status}}

    def do_GET(self) -> None:
        srv: FakeApis = self.server  # type: ignore[assignment]
        path = urlparse(self.path).path
        achou = re.fullmatch(r"/rest/api/3/issue/([^/]+)/transitions", path)
        if achou:
            self._send(200, {"transitions": transitions_for(srv.issues[achou.group(1)]["status"])})
            return
        achou = re.fullmatch(r"/rest/api/3/issue/([^/]+)", path)
        if achou and achou.group(1) in srv.issues:
            self._send(200, self._issue_json(srv.issues[achou.group(1)]))
            return
        self._send(404, {"erro": path})

    def do_POST(self) -> None:
        srv: FakeApis = self.server  # type: ignore[assignment]
        path = urlparse(self.path).path
        body = self._body()
        if re.fullmatch(r"/v1/databases/[^/]+/query", path):
            inicio = int(body.get("start_cursor") or 0)
            fim = inicio + min(int(body.get("page_size") or 100), srv.page_limit)
            resto = fim < len(srv.pages)
            self._send(
                200,
                {
                    "results": srv.pages[inicio:fim],
                    "has_more": resto,
                    "next_cursor": str(fim) if resto else None,
                },
            )
            return
        if path == "/rest/api/3/search/jql":
            self._send(200, {"issues": [self._issue_json(i) for i in srv.issues.values()], "isLast": True})
            return
        srv.writes.append(("POST", path, body))
        if path == "/v1/pages":
            page = srv.add_page(**body["properties"])
            self._send(200, page)
            return
        if path == "/rest/api/3/issue":
            campos = dict(body["fields"])
            issue = srv.add_issue(campos.pop("summary"), campos.pop("labels"), "A fazer",
                                  campos.pop("description"))
            issue["fields"].update(campos)
            self._send(201, {"id": "1", "key": issue["key"]})
            return
        achou = re.fullmatch(r"/rest/api/2/issue/([^/]+)/transitions", path)
        if achou:
            issue = srv.issues[achou.group(1)]
            escolhida = [
                t for t in transitions_for(issue["status"]) if t["id"] == body["transition"]["id"]
            ]
            if not escolhida:
                self._send(400, {"erro": "transição indisponível"})
                return
            issue["status"] = escolhida[0]["to"]["name"]
            issue["transition_fields"] = body.get("fields")
            self._send(204)
            return
        self._send(404, {"erro": path})

    def do_PATCH(self) -> None:
        srv: FakeApis = self.server  # type: ignore[assignment]
        path = urlparse(self.path).path
        body = self._body()
        srv.writes.append(("PATCH", path, body))
        for page in srv.pages:
            if path == f"/v1/pages/{page['id']}":
                page["properties"].update(body["properties"])
                self._send(200, page)
                return
        self._send(404, {"erro": path})

    def do_PUT(self) -> None:
        srv: FakeApis = self.server  # type: ignore[assignment]
        path = urlparse(self.path).path
        body = self._body()
        srv.writes.append(("PUT", path, body))
        achou = re.fullmatch(r"/rest/api/3/issue/([^/]+)", path)
        if achou and achou.group(1) in srv.issues:
            srv.issues[achou.group(1)]["fields"].update(body["fields"])
            self._send(204)
            return
        self._send(404, {"erro": path})


def _item(item_id="S001", estagio="planejado", titulo="🔔 Aviso no Teams", descricao="Texto do item.", **extra):
    return {"id": item_id, "estagio": estagio, "titulo": titulo, "descricao": descricao, **extra}


def _roadmap(*itens):
    return roadmap.parse(
        {
            "produto": "Sincronizador de Horas",
            "notion": {"processo": "TI-14-032", "base": "https://app.notion.com/p/" + "ab" * 16},
            "jira": dict(JIRA_CFG),
            "itens": list(itens),
        }
    )


class RoadmapSyncTest(unittest.TestCase):
    def setUp(self):
        self.srv = FakeApis()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.notion = NotionClient("token-notion", "base-1", api_url=self.srv.base + "/v1")
        self.jira = JiraRoadmap(JiraClient(self.srv.base, "bot@exemplo.com", "tok"), self.srv.base, JIRA_CFG)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def run_sync(self, rm, dry=False, **kw):
        return sincronizar(rm, self.notion, self.jira, dry=dry, hoje=HOJE, **kw)

    # ---- primeira carga, simulação e repetição ----

    def test_first_run_creates_story_and_row(self):
        rm = _roadmap(_item(), _item("S002", "avaliacao", "🔒 Trava"))
        rep = self.run_sync(rm)
        self.assertEqual(rep.erros, [])
        self.assertEqual(rep.contagem["jira_criadas"], 2)
        self.assertEqual(rep.contagem["notion_criadas"], 2)

        historia = self.srv.issue_of("S001")
        self.assertEqual(historia["fields"]["summary"], "S001 🔔 Aviso no Teams")
        self.assertEqual(
            sorted(historia["fields"]["labels"]),
            ["roadmap-S001", "roadmap-sincronizador", "sincronizador-horas"],
        )
        self.assertEqual(historia["fields"]["parent"], {"key": "JI-1103"})
        self.assertEqual(historia["fields"]["components"], [{"name": "Sincronizador Horas JIRA Odoo"}])
        self.assertEqual(historia["fields"]["customfield_10924"], {"value": "TI - Tecnologia"})
        self.assertEqual(historia["fields"]["assignee"], {"accountId": "conta-do-responsavel"})
        self.assertEqual(historia["fields"]["issuetype"], {"name": "História"})
        texto = roadmap_sync.texto_adf(historia["fields"]["description"])
        self.assertIn("Texto do item.", texto)
        self.assertIn("Roadmap do Sincronizador de Horas · S001", texto)
        self.assertIn("em-avaliacao", self.srv.issue_of("S002")["fields"]["labels"])

        linha = self.srv.page_of("S001")
        self.assertEqual(linha["nome"], "🔔 Aviso no Teams")
        self.assertEqual(linha["estagio"], "Planejado")
        self.assertEqual(linha["ordem"], 1)
        self.assertEqual(linha["status_jira"], "A fazer")
        self.assertEqual(linha["ticket"], f"{self.srv.base}/browse/{historia['key']}")
        self.assertEqual(linha["entrou"], HOJE)
        self.assertEqual(linha["sincronizado"], HOJE)
        self.assertEqual(self.srv.page_of("S002")["estagio"], "Em avaliação")

    def test_second_run_changes_nothing(self):
        rm = _roadmap(_item(), _item("S002", "avaliacao", "🔒 Trava"))
        self.run_sync(rm)
        self.srv.writes.clear()
        rep = self.run_sync(rm)
        self.assertEqual(rep.acoes, [])
        self.assertEqual(self.srv.writes, [])
        self.assertEqual(sum(rep.contagem.values()), 0)

    def test_dry_run_reports_but_writes_nothing(self):
        rep = self.run_sync(_roadmap(_item()), dry=True)
        self.assertEqual(self.srv.writes, [])
        self.assertEqual(self.srv.pages, [])
        self.assertEqual(self.srv.issues, {})
        self.assertTrue(rep.dry)
        self.assertEqual(rep.contagem["jira_criadas"], 1)
        self.assertEqual(rep.contagem["notion_criadas"], 1)
        self.assertTrue(any("criaria a História" in a for a in rep.acoes))
        self.assertTrue(any("criaria a linha" in a for a in rep.acoes))

    def test_brake_refuses_mass_creation_and_writes_nothing(self):
        rm = _roadmap(*[_item(f"S{n:03d}") for n in range(1, 8)])
        with self.assertRaises(SyncAborted) as ctx:
            self.run_sync(rm)
        self.assertIn("--permitir-massa", str(ctx.exception))
        self.assertEqual(self.srv.writes, [])
        rep = self.run_sync(rm, permitir_massa=True)
        self.assertEqual(rep.contagem["jira_criadas"], 7)
        self.assertEqual(len(self.srv.issues), 7)

    def test_brake_refuses_mass_cancellation(self):
        ativos = [_item(f"S{n:03d}") for n in range(1, 5)]
        self.run_sync(_roadmap(*ativos))
        self.srv.writes.clear()
        fora = [_item(f"S{n:03d}", "fora") for n in range(1, 5)]
        with self.assertRaises(SyncAborted):
            self.run_sync(_roadmap(*fora))
        self.assertEqual(self.srv.writes, [])

    # ---- app → Jira e Notion ----

    def test_app_changes_reach_jira_and_notion(self):
        self.run_sync(_roadmap(_item("S001", "avaliacao")))
        self.srv.writes.clear()
        rep = self.run_sync(
            _roadmap(_item("S001", "planejado", "🔔 Aviso novo", "Descrição reescrita."))
        )
        historia = self.srv.issue_of("S001")
        self.assertEqual(historia["fields"]["summary"], "S001 🔔 Aviso novo")
        self.assertIn("Descrição reescrita.", roadmap_sync.texto_adf(historia["fields"]["description"]))
        self.assertNotIn("em-avaliacao", historia["fields"]["labels"])
        linha = self.srv.page_of("S001")
        self.assertEqual((linha["nome"], linha["estagio"], linha["descricao"]),
                         ("🔔 Aviso novo", "Planejado", "Descrição reescrita."))
        self.assertEqual(rep.contagem["jira_atualizadas"], 1)
        self.assertEqual(rep.contagem["notion_atualizadas"], 1)
        self.assertEqual(rep.contagem["jira_criadas"], 0)

    def test_description_written_by_hand_in_other_layout_is_not_rewritten(self):
        """A História criada à mão (markdown → ADF do Jira, com link-cartão e
        emoji como nós próprios) já vale como igual."""
        rm = _roadmap(_item(descricao="Abra a aba 📋 Atividade."))
        base = rm.notion["base"]
        adf = {
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Abra a aba "},
                    {"type": "emoji", "attrs": {"shortName": ":clipboard:", "text": "📋"}},
                    {"type": "text", "text": " Atividade."},
                ]},
                {"type": "rule"},
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Roadmap do Sincronizador de Horas · S001",
                     "marks": [{"type": "strong"}]},
                    {"type": "text", "text": " — item do roadmap do app ("},
                    {"type": "text", "text": "roadmap.json", "marks": [{"type": "code"}]},
                    {"type": "text", "text": "); as dimensões de planejamento ficam na base do "
                                             "Notion (TI-14-032): "},
                    {"type": "inlineCard", "attrs": {"url": base}},
                ]},
            ],
        }
        self.srv.add_issue(
            "S001 🔔 Aviso no Teams",
            ["sincronizador-horas", "roadmap-sincronizador", "roadmap-S001"],
            description=adf,
        )
        rep = self.run_sync(rm)
        self.assertEqual(rep.contagem["jira_atualizadas"], 0)
        self.assertEqual(rep.contagem["jira_criadas"], 0)
        self.assertEqual(self.srv.issue_of("S001")["fields"]["description"], adf)

    def test_stage_fazendo_starts_the_story(self):
        self.run_sync(_roadmap(_item()))
        rep = self.run_sync(_roadmap(_item("S001", "fazendo")))
        self.assertEqual(self.srv.issue_of("S001")["status"], "Em andamento")
        self.assertEqual(self.srv.page_of("S001")["status_jira"], "Em andamento")
        self.assertEqual(self.srv.page_of("S001")["estagio"], "Em desenvolvimento")
        self.assertEqual(rep.contagem["jira_movidas"], 1)

    def test_stage_entregue_closes_story_without_validation_screen(self):
        self.run_sync(_roadmap(_item()))
        self.srv.writes.clear()
        rep = self.run_sync(
            _roadmap(_item("S001", "entregue", entregue_em="2026-12-30",
                           pr="https://github.com/dfg-dexterity/syncjiraodoo/pull/16"))
        )
        self.assertEqual(rep.erros, [])
        self.assertEqual(self.srv.issue_of("S001")["status"], "Concluído")
        usadas = [b["transition"]["id"] for m, p, b in self.srv.writes if p.endswith("/transitions")]
        self.assertEqual(usadas, ["11", "41"])  # Iniciar, depois Concluir sem validação
        linha = self.srv.page_of("S001")
        self.assertEqual(linha["estagio"], "Entregue")
        self.assertEqual(linha["status_jira"], "Concluído")
        self.assertEqual(linha["entregue"], "2026-12-30")
        self.assertEqual(linha["pr"], "https://github.com/dfg-dexterity/syncjiraodoo/pull/16")
        self.srv.writes.clear()
        self.assertEqual(self.run_sync(_roadmap(_item("S001", "entregue", entregue_em="2026-12-30",
                         pr="https://github.com/dfg-dexterity/syncjiraodoo/pull/16"))).acoes, [])

    def test_stage_fora_cancels_story_with_reason(self):
        self.run_sync(_roadmap(_item()))
        self.run_sync(_roadmap(_item("S001", "fora", motivo="Resolvido de outro jeito.")))
        historia = self.srv.issue_of("S001")
        self.assertEqual(historia["status"], "Cancelado")
        self.assertEqual(historia["transition_fields"], {"customfield_11694": "Resolvido de outro jeito."})
        linha = self.srv.page_of("S001")
        self.assertEqual(linha["estagio"], "Fora do roadmap")
        self.assertEqual(linha["saiu"], HOJE)
        self.assertEqual(linha["status_jira"], "Cancelado")

    def test_delivered_item_without_story_does_not_get_one(self):
        rep = self.run_sync(_roadmap(_item("S001", "entregue", entregue_em="2026-12-01")))
        self.assertEqual(self.srv.issues, {})
        self.assertEqual(rep.contagem["jira_criadas"], 0)
        linha = self.srv.page_of("S001")
        self.assertEqual((linha["estagio"], linha["ticket"]), ("Entregue", ""))

    # ---- Notion → Jira ----

    def test_notion_wave_and_category_become_jira_labels(self):
        rm = _roadmap(_item())
        self.run_sync(rm)
        historia = self.srv.issue_of("S001")
        historia["fields"]["labels"] += ["onda-1", "prioridade-do-diego"]
        page = self.srv.pages[0]
        page["properties"]["Onda"] = {"select": {"name": "2 · Menos trabalho manual"}}
        page["properties"]["Categoria"] = {"select": {"name": "Automação"}}
        rep = self.run_sync(rm)
        self.assertEqual(
            sorted(historia["fields"]["labels"]),
            ["cat-automacao", "onda-2", "prioridade-do-diego", "roadmap-S001",
             "roadmap-sincronizador", "sincronizador-horas"],
        )
        self.assertEqual(rep.contagem["jira_atualizadas"], 1)
        self.assertEqual(rep.contagem["notion_atualizadas"], 0)
        self.assertEqual(self.run_sync(rm).acoes, [])

    def test_unclassified_row_keeps_existing_wave_labels(self):
        rm = _roadmap(_item())
        self.run_sync(rm)
        historia = self.srv.issue_of("S001")
        historia["fields"]["labels"] += ["onda-3", "cat-plataforma"]
        self.assertEqual(self.run_sync(rm).acoes, [])
        self.assertIn("onda-3", historia["fields"]["labels"])

    # ---- Jira → Notion ----

    def test_jira_status_reaches_notion_and_warns_about_the_stage(self):
        rm = _roadmap(_item())
        self.run_sync(rm)
        self.srv.issue_of("S001")["status"] = "Em andamento"
        rep = self.run_sync(rm)
        self.assertEqual(self.srv.page_of("S001")["status_jira"], "Em andamento")
        self.assertEqual(self.srv.issue_of("S001")["status"], "Em andamento")  # o app não reabre
        self.assertTrue(any("mude o estágio para 'fazendo'" in a for a in rep.avisos))

    def test_story_closed_in_jira_is_not_reopened(self):
        rm = _roadmap(_item())
        self.run_sync(rm)
        self.srv.issue_of("S001")["status"] = "Concluído"
        rep = self.run_sync(rm)
        self.assertEqual(self.srv.issue_of("S001")["status"], "Concluído")
        self.assertEqual(self.srv.page_of("S001")["status_jira"], "Concluído")
        self.assertTrue(any("Concluído no Jira, mas planejado no app" in a for a in rep.avisos))

    # ---- o que a sincronização não toca ----

    def test_orphans_only_warn(self):
        self.srv.add_page(**roadmap_sync.encode_values({"nome": "Ideia solta"}))
        self.srv.add_page(**roadmap_sync.encode_values({"nome": "Item antigo", "id": "S099"}))
        self.srv.add_issue("S098 item sem par", ["roadmap-sincronizador", "roadmap-S098"])
        self.srv.add_issue("[Sincronizador de Horas] Roadmap", ["roadmap-sincronizador"])  # o épico
        antes = json.dumps([self.srv.pages, self.srv.issues], sort_keys=True)
        rep = self.run_sync(_roadmap(_item()))
        self.assertEqual(len(self.srv.pages), 3)
        self.assertEqual(len(self.srv.issues), 3)
        self.assertEqual(json.dumps([self.srv.pages[:2], dict(list(self.srv.issues.items())[:2])],
                                    sort_keys=True), antes)
        texto = "\n".join(rep.avisos)
        self.assertIn("S099: linha no Notion sem item no roadmap.json", texto)
        self.assertIn("S098", texto)
        self.assertIn("1 linha(s) no Notion sem 'ID no app'", texto)

    def test_planning_columns_are_never_sent(self):
        rm = _roadmap(_item())
        self.run_sync(rm)
        self.srv.pages[0]["properties"]["Tamanho"] = {"select": {"name": "M"}}
        self.run_sync(_roadmap(_item(titulo="🔔 Outro título")))
        enviados = {
            nome for m, p, b in self.srv.writes if p.startswith("/v1/pages") for nome in b["properties"]
        }
        self.assertLessEqual(enviados, set(roadmap_sync.P.values()))
        self.assertNotIn("Tamanho", enviados)
        self.assertEqual(self.srv.pages[0]["properties"]["Tamanho"], {"select": {"name": "M"}})

    def test_duplicates_are_errors_and_the_item_is_skipped(self):
        for _ in range(2):
            self.srv.add_page(**roadmap_sync.encode_values({"nome": "x", "id": "S001"}))
            self.srv.add_issue("S002 y", ["roadmap-sincronizador", "roadmap-S002"])
        rep = self.run_sync(_roadmap(_item("S001"), _item("S002"), _item("S003")))
        self.assertEqual(len(rep.erros), 2)
        self.assertIn("S001: mais de uma linha no Notion", rep.erros[0])
        self.assertIn("S002: mais de uma História no Jira", rep.erros[1])
        self.assertEqual(self.srv.page_of("S003")["estagio"], "Planejado")
        self.assertEqual(len(self.srv.issues), 3)  # só a S003 foi criada

    def test_archived_rows_are_ignored(self):
        page = self.srv.add_page(**roadmap_sync.encode_values({"nome": "x", "id": "S001"}))
        page["archived"] = True
        rep = self.run_sync(_roadmap(_item()))
        self.assertEqual(rep.contagem["notion_criadas"], 1)

    def test_error_in_one_item_does_not_stop_the_others(self):
        rm = _roadmap(_item("S001"), _item("S002"))
        self.run_sync(rm)
        with unittest.mock.patch.object(
            roadmap_sync.JiraRoadmap, "move", side_effect=roadmap_sync.JiraError("falhou")
        ):
            rep = self.run_sync(_roadmap(_item("S001", "entregue"), _item("S002", titulo="🧹 Novo")))
        self.assertEqual(len(rep.erros), 1)
        self.assertIn("S001: falhou", rep.erros[0])
        self.assertEqual(self.srv.page_of("S002")["nome"], "🧹 Novo")

    # ---- cliente do Notion ----

    def test_notion_pagination_and_long_description(self):
        longa = "ã" * 4500
        itens = [_item(f"S{n:03d}", descricao=longa if n == 1 else "curta") for n in range(1, 6)]
        self.run_sync(_roadmap(*itens))
        self.srv.page_limit = 2
        self.assertEqual(len(self.notion.rows()), 5)
        pedacos = self.srv.pages[0]["properties"]["Descrição"]["rich_text"]
        self.assertEqual([len(p["text"]["content"]) for p in pedacos], [2000, 2000, 500])
        self.assertEqual(self.srv.page_of("S001")["descricao"], longa)
        self.srv.writes.clear()
        self.assertEqual(self.run_sync(_roadmap(*itens)).acoes, [])
        self.assertEqual(self.srv.writes, [])

    def test_notion_error_carries_status_and_detail(self):
        ruim = NotionClient("t", "base", api_url=self.srv.base + "/nao-existe")
        with self.assertRaises(roadmap_sync.NotionError) as ctx:
            ruim.rows()
        self.assertIn("HTTP 404", str(ctx.exception))


class RoadmapSyncCliTest(unittest.TestCase):
    def setUp(self):
        self.srv = FakeApis()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.arquivo = Path(self.tmp.name) / "roadmap.json"
        self.arquivo.write_text(
            json.dumps(
                {
                    "notion": {"base": "https://app.notion.com/p/Roadmap-" + "cd" * 16 + "?v=1"},
                    "jira": dict(JIRA_CFG),
                    "itens": [_item()],
                }
            ),
            encoding="utf-8",
        )
        self.env = {
            "NOTION_TOKEN": "tok",
            "NOTION_API_URL": self.srv.base + "/v1",
            "JIRA_URL": self.srv.base,
            "JIRA_USER": "bot@exemplo.com",
            "JIRA_API_TOKEN": "tok",
        }

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def run_cli(self, *args, env=None):
        ambiente = self.env if env is None else env
        saida, erro = io.StringIO(), io.StringIO()
        limpo = {k: v for k, v in os.environ.items()
                 if not k.startswith(("NOTION_", "JIRA_")) and k != "GITHUB_ACTIONS"}
        with unittest.mock.patch.dict(os.environ, {**limpo, **ambiente}, clear=True):
            with redirect_stdout(saida), redirect_stderr(erro):
                codigo = roadmap_sync.main(
                    ["--arquivo", str(self.arquivo), "--env-file", "", *args]
                )
        return codigo, saida.getvalue(), erro.getvalue()

    def test_dry_then_write(self):
        codigo, saida, _ = self.run_cli("--dry")
        self.assertEqual(codigo, 0)
        self.assertIn("SIMULAÇÃO", saida)
        self.assertEqual(self.srv.writes, [])
        codigo, saida, _ = self.run_cli()
        self.assertEqual(codigo, 0)
        self.assertIn("História criada", saida)
        self.assertEqual(len(self.srv.issues), 1)
        codigo, saida, _ = self.run_cli()
        self.assertIn("nada a fazer", saida)

    def test_database_id_comes_from_the_notion_link(self):
        self.assertEqual(
            roadmap_sync.database_id_from_url("https://app.notion.com/p/Roadmap-" + "cd" * 16 + "?v=" + "9" * 32),
            "cd" * 16,
        )
        self.assertEqual(roadmap_sync.database_id_from_url(""), "")

    def test_missing_credentials(self):
        codigo, saida, erro = self.run_cli(env={})
        self.assertEqual(codigo, 2)
        self.assertIn("NOTION_TOKEN", erro)
        codigo, saida, erro = self.run_cli("--se-configurado", env={})
        self.assertEqual(codigo, 0)
        self.assertIn("::warning::", saida)
        self.assertEqual(self.srv.writes, [])

    def test_invalid_file_and_brake_exit_codes(self):
        self.arquivo.write_text(json.dumps({"itens": [_item(), _item()]}), encoding="utf-8")
        codigo, _, erro = self.run_cli()
        self.assertEqual(codigo, 2)
        self.assertIn("id repetido", erro)
        self.arquivo.write_text(
            json.dumps({"notion": {"base": "https://app.notion.com/p/" + "cd" * 16},
                        "jira": dict(JIRA_CFG),
                        "itens": [_item(f"S{n:03d}") for n in range(1, 9)]}),
            encoding="utf-8",
        )
        codigo, _, erro = self.run_cli()
        self.assertEqual(codigo, 3)
        self.assertIn("freio", erro)
        self.assertEqual(self.srv.writes, [])

    def test_errors_make_the_exit_code_fail(self):
        self.srv.add_page(**roadmap_sync.encode_values({"nome": "x", "id": "S001"}))
        self.srv.add_page(**roadmap_sync.encode_values({"nome": "y", "id": "S001"}))
        codigo, saida, _ = self.run_cli()
        self.assertEqual(codigo, 1)
        self.assertIn("ERRO", saida)


class HelpersTest(unittest.TestCase):
    def test_labels_from_notion_options(self):
        self.assertEqual(roadmap_sync.onda_label("3 · Plataforma e governança"), "onda-3")
        self.assertEqual(roadmap_sync.onda_label(""), "")
        self.assertEqual(roadmap_sync.categoria_label("Segurança e governança"), "cat-seguranca")
        self.assertEqual(roadmap_sync.categoria_label("Experiência nova"), "cat-experiencia")
        self.assertEqual(roadmap_sync.categoria_label(""), "")

    def test_transition_choice_prefers_no_screen(self):
        escolhida = roadmap_sync.escolher_transicao(transitions_for("Em andamento"), "concluido")
        self.assertEqual(escolhida["name"], "Concluir sem validação")
        self.assertEqual(
            roadmap_sync.escolher_transicao(transitions_for("A fazer"), "andamento")["name"], "Iniciar"
        )
        self.assertIsNone(roadmap_sync.escolher_transicao(transitions_for("A fazer"), "concluido"))
        self.assertEqual(
            roadmap_sync.escolher_transicao(transitions_for("A fazer"), "cancelado")["name"], "Cancelar"
        )


if __name__ == "__main__":
    unittest.main()
