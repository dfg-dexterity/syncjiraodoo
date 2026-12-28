"""Interface web local de monitoramento e configuração do de-para.

    python3 -m sync_jira_odoo.web --port 8765

Permite editar a tabela de-para (mapping.json), validar credenciais,
disparar sync/dry-run e acompanhar histórico, avisos e log — tudo com a
stdlib (http.server). Pensada para uso local/rede interna: não há
autenticação, não exponha a porta publicamente.
"""

from __future__ import annotations

import argparse
import collections
import json
import logging
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import time
import webbrowser
from datetime import date
from http.cookies import SimpleCookie

from . import auth, storage
from .catalog import build_catalog, create_odoo_projects, empty_catalog
from .closing import PERIOD_KINDS, PeriodClosing
from .config import Config, ConfigError
from .envfile import DEFAULT_ENV_FILE, load_env_file, save_env_file
from .github_client import DEFAULT_BUG_REPO, GitHubError, create_issue
from .jira_client import JiraClient
from .logsetup import DEFAULT_RUN_LOG_FILE, configure_logging
from .mapping import Mapping
from .odoo_client import OdooClient, OdooError
from .roadmap import RoadmapError, load as load_roadmap
from .scheduler import (
    DEFAULT_SCHEDULE_FILE,
    Scheduler,
    load_schedule,
    next_due,
    save_schedule,
    validate_schedule,
)
from .sync import SyncEngine, connection_report

# variáveis gerenciadas pela tela de configuração; as marcadas são segredos
# e nunca voltam para o navegador (só um "está configurada")
CONFIG_KEYS = (
    "ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_API_KEY",
    "JIRA_URL", "JIRA_USER", "JIRA_API_TOKEN", "DEFAULT_EMPLOYEE_EMAIL",
    "GITHUB_TOKEN", "GITHUB_REPO",
)
SECRET_KEYS = {"ODOO_API_KEY", "JIRA_API_TOKEN", "GITHUB_TOKEN"}
OPTIONAL_KEYS = {"DEFAULT_EMPLOYEE_EMAIL", "GITHUB_TOKEN", "GITHUB_REPO"}
REQUIRED_KEYS = tuple(k for k in CONFIG_KEYS if k not in OPTIONAL_KEYS)
CATALOG_TTL_SECONDS = 300  # cache do catálogo da tela de de-para
MAX_NEW_PROJECTS = 50

log = logging.getLogger("sync_jira_odoo")


class _BufferHandler(logging.Handler):
    def __init__(self, buffer: collections.deque):
        super().__init__()
        self.buffer = buffer
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.buffer.append(self.format(record))


class SyncRunner:
    """Executa o sync em uma thread de fundo, capturando o log para a UI."""

    def __init__(
        self,
        mapping_path: Path,
        state_path: Path,
        history_path: Path,
        import_log_path: Path | None = None,
        env_path: Path | None = None,
    ):
        self.mapping_path = mapping_path
        self.state_path = state_path
        self.history_path = history_path
        self.import_log_path = import_log_path or Path(storage.DEFAULT_IMPORT_LOG_FILE)
        self.closings_path = Path(storage.DEFAULT_CLOSINGS_FILE)
        self.env_path = env_path or Path(DEFAULT_ENV_FILE)
        self.schedule_path = Path(DEFAULT_SCHEDULE_FILE)
        self.lock = threading.Lock()
        self.running = False
        # resultado da última conferência Jira × Odoo (memória do processo)
        self.audit: dict | None = None
        self.log_buffer: collections.deque[str] = collections.deque(maxlen=400)
        log.addHandler(_BufferHandler(self.log_buffer))
        # catálogo da tela de de-para (projetos/componentes do Jira, projetos e
        # funcionários do Odoo), em memória por CATALOG_TTL_SECONDS
        self.catalog_lock = threading.Lock()
        self._catalog: dict | None = None
        self._catalog_at = 0.0

    def catalog_clients(self) -> tuple[JiraClient, OdooClient]:
        """Clientes para o catálogo; levanta ConfigError sem credenciais."""
        cfg = Config.from_env()
        return (
            JiraClient(cfg.jira_url, cfg.jira_user, cfg.jira_api_token, timeout=30),
            OdooClient(cfg.odoo_url, cfg.odoo_db, cfg.odoo_user, cfg.odoo_api_key),
        )

    def catalog(self, refresh: bool = False) -> dict:
        """Catálogo do de-para, do cache quando ainda é recente."""
        with self.catalog_lock:
            fresh = time.monotonic() - self._catalog_at < CATALOG_TTL_SECONDS
            if self._catalog is not None and fresh and not refresh:
                return self._catalog
            try:
                jira, odoo = self.catalog_clients()
            except ConfigError as exc:
                # sem cache: a tela mostra o motivo e tenta de novo depois
                return empty_catalog(ok=False, errors=[f"conexões não configuradas: {exc}"])
            catalog = build_catalog(jira, odoo, Mapping.load(self.mapping_path))
            self._catalog = catalog
            self._catalog_at = time.monotonic()
            return catalog

    def invalidate_catalog(self) -> None:
        with self.catalog_lock:
            self._catalog = None
            self._catalog_at = 0.0

    def _acquire(self) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running = True
        self.log_buffer.clear()
        return True

    def _release(self) -> None:
        with self.lock:
            self.running = False

    def _build_engine(self) -> SyncEngine:
        cfg = Config.from_env()
        mapping = Mapping.load(self.mapping_path)
        errors = mapping.validate()
        if errors:
            raise ConfigError("mapping inválido: " + "; ".join(errors))
        cfg.apply_mapping(mapping)
        odoo = OdooClient(cfg.odoo_url, cfg.odoo_db, cfg.odoo_user, cfg.odoo_api_key)
        jira = JiraClient(cfg.jira_url, cfg.jira_user, cfg.jira_api_token)
        return SyncEngine(jira, odoo, cfg)

    def start(
        self,
        dry_run: bool,
        since: str | None,
        delete: bool,
        scheduled: bool = False,
        close_tasks: bool = False,
    ) -> bool:
        if not self._acquire():
            return False
        threading.Thread(
            target=self._execute,
            args=(dry_run, since, delete, scheduled, close_tasks),
            daemon=True,
        ).start()
        return True

    def start_close_tasks(self) -> bool:
        if not self._acquire():
            return False
        threading.Thread(target=self._execute_close, daemon=True).start()
        return True

    def _execute_close(self) -> None:
        record: dict = {"finished_utc": None, "dry_run": False, "close_only": True, "ok": False}
        try:
            engine = self._build_engine()
            result = engine.close_done_tasks(dry_run=False)
            record.update(
                created=0,
                updated=result.updated,
                skipped=0,
                deleted=0,
                warnings=result.warnings,
                ok=True,
            )
            storage.append_import_items(self.import_log_path, result.items)
        except Exception as exc:
            log.error("conclusão de tarefas falhou: %s", exc)
            record["error"] = str(exc)
        finally:
            record["finished_utc"] = datetime.now(timezone.utc).isoformat()
            storage.append_history(self.history_path, record)
            self._release()

    def start_audit(self, since_str: str) -> bool:
        if not self._acquire():
            return False
        threading.Thread(target=self._execute_audit, args=(since_str,), daemon=True).start()
        return True

    def start_closing(self, kind: str, ref: date, by: str) -> bool:
        if not self._acquire():
            return False
        threading.Thread(
            target=self._execute_closing, args=(kind, ref, by), daemon=True
        ).start()
        return True

    def _execute_closing(self, kind: str, ref: date, by: str) -> None:
        record: dict = {"kind": kind, "start": ref.isoformat(), "finished_utc": None, "by": by}
        try:
            engine = self._build_engine()
            record.update(PeriodClosing(engine).run(kind, ref))
            record["error"] = None
        except Exception as exc:
            log.error("fechamento falhou: %s", exc)
            record.update(error=str(exc), ok=False, label=f"{kind} {ref.isoformat()}")
        finally:
            record["finished_utc"] = datetime.now(timezone.utc).isoformat()
            storage.save_closing(self.closings_path, record)
            self._release()

    def start_reimport(self, worklog_ids: list) -> bool:
        if not self._acquire():
            return False
        threading.Thread(
            target=self._execute_reimport, args=(worklog_ids,), daemon=True
        ).start()
        return True

    def _execute_audit(self, since_str: str) -> None:
        audit: dict = {"since": since_str, "finished_utc": None, "items": [], "error": None}
        try:
            engine = self._build_engine()
            since = storage.load_since(since_str, self.state_path)
            audit["since"] = since.isoformat()
            audit["items"] = engine.audit(since)
            counts = collections.Counter(item["status"] for item in audit["items"])
            log.info(
                "conferência concluída: %d ok, %d divergentes, %d faltando, %d duplicados",
                counts.get("ok", 0),
                counts.get("divergente", 0),
                counts.get("faltando", 0),
                counts.get("duplicado", 0),
            )
        except Exception as exc:
            log.error("conferência falhou: %s", exc)
            audit["error"] = str(exc)
        finally:
            audit["finished_utc"] = datetime.now(timezone.utc).isoformat()
            self.audit = audit
            self._release()

    def _execute_reimport(self, worklog_ids: list) -> None:
        record: dict = {"finished_utc": None, "dry_run": False, "reimport": True, "ok": False}
        try:
            engine = self._build_engine()
            result = engine.resync(worklog_ids)
            log.info(
                "reimportação: %d criados, %d atualizados, %d pulados, %d avisos",
                result.created, result.updated, result.skipped, len(result.warnings),
            )
            record.update(
                created=result.created,
                updated=result.updated,
                skipped=result.skipped,
                deleted=0,
                warnings=result.warnings,
                errors=result.errors,
                ok=True,
            )
            storage.append_import_items(self.import_log_path, result.items)
        except Exception as exc:
            log.error("reimportação falhou: %s", exc)
            record["error"] = str(exc)
        finally:
            record["finished_utc"] = datetime.now(timezone.utc).isoformat()
            storage.append_history(self.history_path, record)
            self._release()

    def _execute(
        self,
        dry_run: bool,
        since_str: str | None,
        delete: bool,
        scheduled: bool = False,
        close_tasks: bool = False,
    ) -> None:
        record: dict = {
            "finished_utc": None,
            "dry_run": dry_run,
            "delete": delete,
            "scheduled": scheduled,
            "ok": False,
        }
        try:
            engine = self._build_engine()
            since = storage.load_since(since_str or None, self.state_path)
            run_started = datetime.now(timezone.utc)
            result = engine.run(since, dry_run=dry_run, delete=delete)
            if close_tasks:
                close_result = engine.close_done_tasks(dry_run=dry_run)
                record["tasks_closed"] = close_result.updated
                result.warnings.extend(close_result.warnings)
                result.errors.extend(close_result.errors)
                result.items.extend(close_result.items)

            log.info(
                "fim: %d criados, %d atualizados, %d pulados, %d removidos, %d avisos, %d erros%s",
                result.created,
                result.updated,
                result.skipped,
                result.deleted,
                len(result.warnings),
                len(result.errors),
                " (dry-run, nada gravado)" if dry_run else "",
            )
            record.update(
                since=since.isoformat(),
                created=result.created,
                updated=result.updated,
                skipped=result.skipped,
                deleted=result.deleted,
                warnings=result.warnings,
                errors=result.errors,
                ok=True,
            )
            if not dry_run:
                storage.append_import_items(self.import_log_path, result.items)
                storage.save_state(self.state_path, run_started)
        except Exception as exc:  # mostra qualquer falha no monitor
            log.error("%s", exc)
            record["error"] = str(exc)
        finally:
            record["finished_utc"] = datetime.now(timezone.utc).isoformat()
            storage.append_history(self.history_path, record)
            with self.lock:
                self.running = False


def _is_configured() -> bool:
    return all(os.environ.get(key, "").strip() for key in REQUIRED_KEYS)


class App(ThreadingHTTPServer):
    def __init__(
        self,
        address: tuple[str, int],
        runner: SyncRunner,
        users_path: Path | None = None,
    ):
        super().__init__(address, Handler)
        self.runner = runner
        self.users_path = users_path or Path(auth.DEFAULT_USERS_FILE)
        self.sessions = auth.SessionStore()


class Handler(BaseHTTPRequestHandler):
    server: App

    def log_message(self, format: str, *args) -> None:  # silencia o access log
        pass

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    # -------------------------------------------------------------- sessão

    def _session_token(self) -> str | None:
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get(auth.SESSION_COOKIE)
        return morsel.value if morsel else None

    def _current_user(self) -> dict | None:
        email = self.server.sessions.get(self._session_token())
        if not email:
            return None
        record = auth.load_users(self.server.users_path).get(email)
        if record is None:
            return None
        return {"email": email, "admin": bool(record.get("admin"))}

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        runner = self.server.runner
        user = self._current_user()
        parsed = urlparse(self.path)
        if self.path == "/":
            self._send_html(INDEX_HTML if user else LOGIN_HTML)
            return
        if self.path == "/api/auth-state":
            self._send_json(
                {
                    "needs_setup": not auth.load_users(self.server.users_path),
                    "logged_in": user is not None,
                    "email": user["email"] if user else "",
                    "admin": bool(user and user["admin"]),
                }
            )
            return
        if user is None:
            self._send_json({"error": "faça login para continuar"}, status=401)
            return
        if self.path == "/api/schedule":
            schedule = load_schedule(runner.schedule_path)
            due = next_due(schedule, datetime.now(timezone.utc))
            schedule.pop("last_started_utc", None)
            self._send_json({"schedule": schedule, "next_utc": due.isoformat() if due else None})
            return
        if self.path == "/api/audit":
            self._send_json({"running": runner.running, "audit": runner.audit})
            return
        if self.path == "/api/roadmap":
            try:
                self._send_json(load_roadmap().para_tela())
            except RoadmapError as exc:
                self._send_json({"error": str(exc), "itens": [], "entregues": []}, status=500)
            return
        if parsed.path == "/api/catalog":
            refresh = (parse_qs(parsed.query).get("refresh") or ["0"])[0] == "1"
            self._send_json(runner.catalog(refresh=refresh))
            return
        if parsed.path == "/api/closings":
            closings = storage.read_closings(runner.closings_path)
            wanted = (parse_qs(parsed.query).get("id") or [None])[0]
            summaries = [
                {k: c.get(k) for k in (
                    "id", "kind", "start", "end", "label", "finished_utc", "by",
                    "jira_hours", "odoo_hours", "diff", "ok", "error", "n_worklogs",
                )}
                for c in closings
            ]
            detail = None
            for closing in closings:
                if wanted is None or closing.get("id") == wanted:
                    detail = closing
                    break
            self._send_json({"running": runner.running, "closings": summaries, "detail": detail})
            return
        if self.path == "/api/users":
            if not user["admin"]:
                self._send_json({"error": "somente administradores"}, status=403)
                return
            users = auth.load_users(self.server.users_path)
            self._send_json(
                {
                    "users": [
                        {"email": email, "admin": bool(record.get("admin"))}
                        for email, record in sorted(users.items())
                    ]
                }
            )
        elif self.path == "/api/config":
            fields = {}
            for key in CONFIG_KEYS:
                value = os.environ.get(key, "")
                fields[key] = {
                    "set": bool(value.strip()),
                    "value": "" if key in SECRET_KEYS else value,
                }
            self._send_json({"fields": fields, "configured": _is_configured()})
        elif self.path.startswith("/api/import-log"):
            query = parse_qs(urlparse(self.path).query)
            try:
                limit = min(int(query.get("limit", ["500"])[0]), 2000)
            except ValueError:
                limit = 500
            entries = storage.read_import_log(runner.import_log_path, limit)
            self._send_json({"items": list(reversed(entries))})
        elif self.path == "/api/state":
            mapping = Mapping.load(runner.mapping_path)
            history = storage.read_history(runner.history_path)
            self._send_json(
                {
                    "running": runner.running,
                    "configured": _is_configured(),
                    "user": user,
                    "mapping": {
                        "restrict_to_mapped_projects": mapping.restrict_to_mapped_projects,
                        "projects": mapping.projects,
                        "users": mapping.users,
                        "department_routing": mapping.department_routing,
                        "component_routing": mapping.component_routing,
                    },
                    "history": list(reversed(history[-50:])),
                    "log": list(runner.log_buffer),
                }
            )
        else:
            self._send_json({"error": "não encontrado"}, status=404)

    def _set_session_cookie(self, token: str, expire: bool = False) -> None:
        attrs = f"{auth.SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax"
        if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
            # atrás de um proxy HTTPS (Caddy etc.), o cookie nunca viaja em claro
            attrs += "; Secure"
        if expire:
            attrs += "; Max-Age=0"
        self.send_header("Set-Cookie", attrs)

    def _login_ok(self, email: str, admin: bool) -> None:
        token = self.server.sessions.create(email)
        body = json.dumps({"ok": True, "admin": admin}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._set_session_cookie(token)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        runner = self.server.runner
        if self.path == "/api/login":
            data = self._read_json()
            email = str(data.get("email", "")).strip().lower()
            record = auth.verify_user(self.server.users_path, email, str(data.get("senha", "")))
            if record is None:
                time.sleep(0.4)  # desestimula tentativa e erro
                self._send_json({"ok": False, "error": "e-mail ou senha incorretos"}, 401)
                return
            self._login_ok(email, bool(record.get("admin")))
            return
        if self.path == "/api/setup":
            if auth.load_users(self.server.users_path):
                self._send_json({"ok": False, "error": "o aplicativo já tem usuários"}, 403)
                return
            data = self._read_json()
            try:
                auth.add_user(
                    self.server.users_path,
                    str(data.get("email", "")),
                    str(data.get("senha", "")),
                    admin=True,
                )
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            self._login_ok(str(data.get("email", "")).strip().lower(), True)
            return

        user = self._current_user()
        if user is None:
            self._send_json({"error": "faça login para continuar"}, status=401)
            return
        if self.path == "/api/logout":
            self.server.sessions.drop(self._session_token())
            body = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._set_session_cookie("saiu", expire=True)
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/schedule":
            data = self._read_json()
            schedule, error = validate_schedule(data)
            if schedule is None:
                self._send_json({"ok": False, "error": error}, 400)
                return
            # preserva o último disparo para não duplicar execuções
            previous = load_schedule(runner.schedule_path)
            if previous.get("last_started_utc"):
                schedule["last_started_utc"] = previous["last_started_utc"]
            save_schedule(runner.schedule_path, schedule)
            log.info("agenda de sincronização alterada por %s: %s", user["email"], schedule)
            due = next_due(schedule, datetime.now(timezone.utc))
            self._send_json({"ok": True, "next_utc": due.isoformat() if due else None})
            return
        if self.path == "/api/closing":
            data = self._read_json()
            kind = str(data.get("kind", "")).strip().lower()
            if kind not in PERIOD_KINDS:
                self._send_json({"ok": False, "error": "tipo de período inválido (dia, semana ou mes)"}, 400)
                return
            try:
                ref = date.fromisoformat(str(data.get("date", "")).strip())
            except ValueError:
                self._send_json({"ok": False, "error": "informe a data de referência"}, 400)
                return
            if not runner.start_closing(kind, ref, user["email"]):
                self._send_json({"ok": False, "error": "já existe uma execução em andamento"}, 409)
                return
            log.info("fechamento (%s, %s) solicitado por %s", kind, ref.isoformat(), user["email"])
            self._send_json({"ok": True})
            return
        if self.path == "/api/audit":
            data = self._read_json()
            since = str(data.get("since", "")).strip()
            if not since:
                self._send_json({"ok": False, "error": "informe a data inicial"}, 400)
                return
            if not runner.start_audit(since):
                self._send_json({"ok": False, "error": "já existe uma execução em andamento"}, 409)
                return
            self._send_json({"ok": True})
            return
        if self.path == "/api/reimport":
            data = self._read_json()
            worklogs = [str(w).strip() for w in data.get("worklogs", []) if str(w).strip()]
            if not worklogs:
                self._send_json({"ok": False, "error": "selecione ao menos um item"}, 400)
                return
            if not all(w.isdigit() for w in worklogs):
                self._send_json({"ok": False, "error": "ids de worklog inválidos"}, 400)
                return
            if not runner.start_reimport(worklogs):
                self._send_json({"ok": False, "error": "já existe uma execução em andamento"}, 409)
                return
            log.info("reimportação solicitada por %s: %s", user["email"], worklogs)
            self._send_json({"ok": True})
            return
        if self.path == "/api/bug":
            data = self._read_json()
            titulo = str(data.get("titulo", "")).strip()
            descricao = str(data.get("descricao", "")).strip()
            if not titulo or not descricao:
                self._send_json({"ok": False, "error": "preencha o título e a descrição"}, 400)
                return
            token = os.environ.get("GITHUB_TOKEN", "").strip()
            if not token:
                self._send_json(
                    {
                        "ok": False,
                        "error": "reporte de bugs não configurado: informe o token do "
                        "GitHub na seção Conexões",
                    },
                    400,
                )
                return
            repo = os.environ.get("GITHUB_REPO", "").strip() or DEFAULT_BUG_REPO
            corpo = [
                f"**Reportado por:** {user['email']} (pelo aplicativo Sincronizador de Horas)",
                "",
                "## Descrição",
                "",
                descricao,
            ]
            history = storage.read_history(runner.history_path)
            if history:
                last = history[0]
                resultado = "ok" if last.get("ok") else f"erro: {last.get('error', '?')}"
                corpo += [
                    "",
                    "---",
                    f"**Última execução:** {last.get('finished_utc', '?')} — {resultado} "
                    f"({'simulação' if last.get('dry_run') else 'real'}; "
                    f"{last.get('created', 0)} criados, {last.get('updated', 0)} atualizados, "
                    f"{len(last.get('warnings', []))} avisos)",
                ]
            try:
                issue_url = create_issue(repo, token, f"[bug] {titulo}", "\n".join(corpo))
            except GitHubError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 502)
                return
            log.info("bug reportado por %s: %s", user["email"], issue_url)
            self._send_json({"ok": True, "url": issue_url})
            return
        if self.path == "/api/odoo-projects":
            self._create_odoo_projects(user)
            return
        if self.path in ("/api/users", "/api/users/delete"):
            if not user["admin"]:
                self._send_json({"error": "somente administradores"}, status=403)
                return
            data = self._read_json()
            try:
                if self.path == "/api/users":
                    auth.add_user(
                        self.server.users_path,
                        str(data.get("email", "")),
                        str(data.get("senha", "")),
                        admin=bool(data.get("admin")),
                    )
                else:
                    auth.remove_user(self.server.users_path, str(data.get("email", "")))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            self._send_json({"ok": True})
            return
        if self.path == "/api/config":
            data = self._read_json()
            values = {
                key: str(data[key]).strip()
                for key in CONFIG_KEYS
                if str(data.get(key, "")).strip()
            }
            if not values:
                self._send_json({"ok": False, "error": "nada para salvar"}, status=400)
                return
            os.environ.update(values)
            save_env_file(runner.env_path, values)
            self._send_json({"ok": True, "configured": _is_configured()})
        elif self.path == "/api/mapping":
            data = self._read_json()
            mapping = Mapping(
                restrict_to_mapped_projects=bool(data.get("restrict_to_mapped_projects")),
                projects=list(data.get("projects", [])),
                users=list(data.get("users", [])),
                department_routing=dict(data.get("department_routing") or {}),
                component_routing=dict(data.get("component_routing") or {}),
            )
            errors = mapping.validate()
            if errors:
                self._send_json({"ok": False, "errors": errors}, status=400)
                return
            mapping.save(runner.mapping_path)
            self._send_json({"ok": True})
        elif self.path == "/api/close-tasks":
            if runner.start_close_tasks():
                log.info("conclusão de tarefas solicitada por %s", user["email"])
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "já existe uma execução em andamento"}, 409)
        elif self.path == "/api/sync":
            data = self._read_json()
            started = runner.start(
                dry_run=bool(data.get("dry_run")),
                since=data.get("since") or None,
                delete=bool(data.get("delete")),
                close_tasks=bool(data.get("close_tasks")),
            )
            if started:
                self._send_json({"ok": True})
            else:
                self._send_json({"ok": False, "error": "sincronização já em execução"}, 409)
        elif self.path == "/api/test":
            try:
                detail = connection_report(Config.from_env())
                self._send_json({"ok": True, "detail": detail})
            except Exception as exc:
                self._send_json({"ok": False, "detail": str(exc)})
        else:
            self._send_json({"error": "não encontrado"}, status=404)


    def _create_odoo_projects(self, user: dict) -> None:
        """Cria no Odoo os projetos de destino que faltam (só administrador)."""
        if not user["admin"]:
            self._send_json({"ok": False, "error": "somente administradores"}, status=403)
            return
        data = self._read_json()
        raw = data.get("names")
        if not isinstance(raw, list):
            self._send_json({"ok": False, "error": "informe a lista de nomes"}, 400)
            return
        names: list[str] = []
        for item in raw:
            name = str(item or "").strip()
            if not name or len(name) > 200:
                self._send_json(
                    {"ok": False, "error": "cada nome deve ter de 1 a 200 caracteres"}, 400
                )
                return
            if name not in names:
                names.append(name)
        if not 1 <= len(names) <= MAX_NEW_PROJECTS:
            self._send_json(
                {"ok": False, "error": f"informe de 1 a {MAX_NEW_PROJECTS} nomes"}, 400
            )
            return
        runner = self.server.runner
        try:
            _, odoo = runner.catalog_clients()
        except ConfigError as exc:
            self._send_json({"ok": False, "error": f"conexões não configuradas: {exc}"}, 400)
            return
        try:
            outcome = create_odoo_projects(odoo, names)
        except (OdooError, OSError) as exc:
            log.error("criação de projetos no Odoo pedida por %s falhou: %s", user["email"], exc)
            self._send_json({"ok": False, "error": str(exc)}, 502)
            return
        finally:
            runner.invalidate_catalog()
        log.info(
            "projetos criados no Odoo por %s: %s (já existiam: %s)",
            user["email"], outcome["created"] or "nenhum", outcome["existing"] or "nenhum",
        )
        self._send_json({"ok": True, **outcome})


LOGIN_HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Entrar — Sincronizador de Horas</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #f6f7f9; color: #1b2029;
    font: 15px/1.5 ui-sans-serif, system-ui, "Segoe UI", Roboto, Arial, sans-serif;
  }
  .box {
    width: min(400px, 92vw); background: #fff; border: 1px solid #dfe3ea;
    border-radius: 16px; padding: 2rem;
    box-shadow: 0 1px 2px rgba(27,32,41,.06), 0 8px 28px rgba(27,32,41,.08);
  }
  .logo { font-size: 2rem; text-align: center; }
  h1 { font-size: 1.1rem; text-align: center; margin: .4rem 0 .2rem; }
  p.sub { font-size: .82rem; color: #5d6674; text-align: center; margin: 0 0 1.2rem; }
  label { display: block; font-size: .78rem; font-weight: 600; color: #5d6674; margin: .8rem 0 .2rem; }
  input {
    width: 100%; font: inherit; padding: .55rem .7rem;
    border: 1px solid #c3c9d4; border-radius: 9px;
  }
  input:focus-visible { outline: 2px solid #1257b8; outline-offset: 1px; }
  button {
    width: 100%; margin-top: 1.2rem; font: inherit; font-weight: 700; cursor: pointer;
    padding: .7rem; border-radius: 10px; border: none; background: #1b2029; color: #fff;
  }
  button:hover { opacity: .9; }
  #err { color: #ab3226; font-size: .84rem; margin-top: .8rem; text-align: center; min-height: 1.2em; }
  #confirmWrap { display: none; }
</style>
</head>
<body>
<form class="box" id="form">
  <div class="logo">⏱</div>
  <h1 id="title">Entrar</h1>
  <p class="sub" id="subtitle">Sincronizador de Horas — Jira → Odoo</p>
  <label>E-mail</label>
  <input id="email" type="email" autocomplete="username" required autofocus>
  <label>Senha</label>
  <input id="senha" type="password" autocomplete="current-password" required minlength="8">
  <div id="confirmWrap">
    <label>Confirme a senha</label>
    <input id="confirma" type="password" autocomplete="new-password" minlength="8">
  </div>
  <label style="display:flex; gap:.4rem; align-items:center; font-size:.8rem; color:#5d6674; margin-top:.7rem">
    <input type="checkbox" id="verSenha" style="width:auto"> mostrar senhas
  </label>
  <button type="submit" id="btn">Entrar</button>
  <div id="err"></div>
</form>
<script>
"use strict";
let needsSetup = false;
fetch("/api/auth-state").then(r => r.json()).then(data => {
  needsSetup = !!data.needs_setup;
  if (needsSetup) {
    document.getElementById("title").textContent = "Bem-vindo! Crie o primeiro acesso";
    document.getElementById("subtitle").textContent =
      "Este será o usuário administrador do Sincronizador de Horas.";
    document.getElementById("confirmWrap").style.display = "block";
    document.getElementById("btn").textContent = "Criar e entrar";
    // impede o navegador de sobrescrever o campo com senha gerada/salva
    const senhaInput = document.getElementById("senha");
    senhaInput.setAttribute("autocomplete", "new-password");
    senhaInput.value = "";
  }
});
document.getElementById("verSenha").addEventListener("change", event => {
  const type = event.target.checked ? "text" : "password";
  document.getElementById("senha").type = type;
  document.getElementById("confirma").type = type;
});
document.getElementById("form").addEventListener("submit", async event => {
  event.preventDefault();
  const err = document.getElementById("err");
  err.textContent = "";
  const email = document.getElementById("email").value.trim();
  const senha = document.getElementById("senha").value;
  if (needsSetup && senha !== document.getElementById("confirma").value) {
    err.textContent = "as senhas não conferem";
    return;
  }
  const res = await fetch(needsSetup ? "/api/setup" : "/api/login", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ email, senha }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) location.reload();
  else err.textContent = data.error || "não foi possível entrar";
});
</script>
</body>
</html>
"""

INDEX_HTML = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sincronizador de Horas — Jira → Odoo</title>
<style>
  :root {
    --bg: #f6f7f9; --surface: #fff; --surface-2: #eef0f4;
    --ink: #1b2029; --muted: #5d6674; --line: #dfe3ea; --line-strong: #c3c9d4;
    --jira: #1257b8; --jira-bg: #e8f0fb; --odoo: #714b67; --odoo-bg: #f3ecf1;
    --ok: #17703f; --ok-bg: #e4f3ea; --warn: #8a5a0b; --warn-bg: #f7eeda;
    --err: #ab3226; --err-bg: #f9e9e7; --focus: #1257b8;
    --shadow: 0 1px 2px rgba(27,32,41,.06), 0 4px 14px rgba(27,32,41,.05);
    --mono: ui-monospace, Menlo, Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 0 0 5rem; background: var(--bg); color: var(--ink);
    font: 15px/1.5 ui-sans-serif, system-ui, "Segoe UI", Roboto, Arial, sans-serif;
  }
  main { max-width: 1080px; margin: 0 auto; padding: 0 1.25rem; }
  .topbar { background: var(--surface); border-bottom: 1px solid var(--line); box-shadow: var(--shadow); }
  .topbar-inner {
    max-width: 1080px; margin: 0 auto; padding: 1rem 1.25rem;
    display: flex; align-items: center; gap: .9rem; flex-wrap: wrap;
  }
  .logo { font-size: 1.5rem; }
  .titles h1 { font-size: 1.15rem; margin: 0; }
  .titles p { margin: 0; font-size: .8rem; color: var(--muted); }
  .titles p b.j { color: var(--jira); } .titles p b.o { color: var(--odoo); }
  .spacer { flex: 1; }
  .pill { font-size: .8rem; font-weight: 600; padding: .28rem .75rem; border-radius: 999px; }
  .pill.ok { color: var(--ok); background: var(--ok-bg); }
  .pill.warn { color: var(--warn); background: var(--warn-bg); }
  .pill.err { color: var(--err); background: var(--err-bg); }

  .tabs {
    position: sticky; top: 0; z-index: 10;
    background: var(--surface); border-bottom: 1px solid var(--line);
  }
  .tabs-inner {
    max-width: 1080px; margin: 0 auto; padding: .45rem 1.25rem;
    display: flex; gap: .35rem; flex-wrap: wrap;
  }
  .tab {
    font-size: .88rem; font-weight: 600; border: none; background: none;
    color: var(--muted); padding: .45rem .85rem; border-radius: 9px; cursor: pointer;
  }
  .tab:hover { background: var(--surface-2); color: var(--ink); }
  .tab.active { background: var(--ink); color: var(--bg); }
  section[data-page] { display: none; }
  .rm-group { font-size: .92rem; margin: 1.3rem 0 .2rem; }
  .rm-group .muted { margin-left: .4rem; }
  .rm-item { border: 1px solid var(--line); border-radius: 11px; padding: .7rem .95rem; margin: .5rem 0; }
  .rm-item b { display: block; font-size: .92rem; line-height: 1.4; }
  .rm-item p { margin: .3rem 0 0; font-size: .84rem; color: var(--muted); line-height: 1.5; }
  .rm-id {
    font-size: .72rem; font-weight: 600; color: var(--muted); border: 1px solid var(--line-strong);
    border-radius: 6px; padding: .05rem .38rem; margin-right: .5rem; white-space: nowrap;
  }

  .card {
    background: var(--surface); border: 1px solid var(--line); border-radius: 14px;
    padding: 1.1rem 1.25rem; margin-top: 1.25rem; box-shadow: var(--shadow);
  }
  .card h2 { font-size: 1.02rem; margin: 0 0 .25rem; }
  .card .sub { font-size: .82rem; color: var(--muted); margin: 0 0 .9rem; }

  button {
    font: inherit; font-weight: 600; cursor: pointer; border-radius: 9px;
    border: 1px solid var(--line-strong); background: var(--surface); color: var(--ink);
    padding: .5rem 1rem;
  }
  button:hover { background: var(--surface-2); }
  button:focus-visible, input:focus-visible { outline: 2px solid var(--focus); outline-offset: 1px; }
  button.big {
    font-size: 1.02rem; padding: .75rem 1.5rem; border-radius: 11px;
    background: var(--ink); color: var(--bg); border-color: var(--ink);
  }
  button.big:hover { opacity: .88; }
  button.big.ghost { background: var(--surface); color: var(--ink); border-color: var(--line-strong); }
  button.big.ghost:hover { background: var(--surface-2); opacity: 1; }
  button:disabled { opacity: .45; cursor: not-allowed; }
  button.mini { font-size: .78rem; padding: .25rem .6rem; }

  .summary { display: flex; gap: .75rem; flex-wrap: wrap; margin-bottom: 1rem; }
  .stat {
    background: var(--surface-2); border-radius: 10px; padding: .55rem .9rem;
    min-width: 7.5rem;
  }
  .stat b { display: block; font-size: 1.25rem; font-variant-numeric: tabular-nums; }
  .stat span { font-size: .74rem; color: var(--muted); }
  #lastRunLine { font-size: .86rem; color: var(--muted); margin: 0 0 .9rem; }
  #lastRunLine.err { color: var(--err); }
  .actions { display: flex; gap: .7rem; flex-wrap: wrap; align-items: center; }
  #warnBox {
    display: none; margin-top: .9rem; padding: .7rem .95rem; border-radius: 10px;
    background: var(--warn-bg); color: var(--warn); font-size: .84rem; white-space: pre-wrap;
  }
  #errBox {
    display: none; margin-top: .9rem; padding: .7rem .95rem; border-radius: 10px;
    background: var(--err-bg); color: var(--err); font-size: .84rem; white-space: pre-wrap;
    border: 1px solid var(--err); font-weight: 500;
  }

  .grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
  @media (max-width: 760px) { .grid2 { grid-template-columns: 1fr; } }
  fieldset {
    border: 1px solid var(--line); border-radius: 11px; padding: .8rem 1rem 1rem; margin: 0;
  }
  fieldset legend { font-size: .8rem; font-weight: 700; padding: 0 .35rem; }
  fieldset.f-jira legend { color: var(--jira); }
  fieldset.f-odoo legend { color: var(--odoo); }
  .field { margin-top: .6rem; }
  .field label { display: block; font-size: .76rem; font-weight: 600; color: var(--muted); margin-bottom: .2rem; }
  .field input, .field textarea {
    width: 100%; font: inherit; font-size: .88rem; padding: .45rem .6rem;
    border: 1px solid var(--line-strong); border-radius: 8px;
    background: var(--surface); color: var(--ink); resize: vertical;
  }
  #cfgMsg, #msg { margin-top: .7rem; font-size: .85rem; white-space: pre-wrap; }
  .ok-text { color: var(--ok); } .err-text { color: var(--err); } .warn-text { color: var(--warn); }

  table { border-collapse: collapse; width: 100%; margin: .4rem 0; font-size: .88rem; }
  th, td { border: 1px solid var(--line); padding: .38rem .55rem; text-align: left; }
  th { background: var(--surface-2); font-size: .78rem; }
  td input[type=text] { width: 100%; border: none; background: transparent; font: inherit; }
  .del { color: var(--err); border: none; background: none; font-size: 1rem; cursor: pointer; }
  .muted { color: var(--muted); font-weight: normal; font-size: .8rem; }
  .table-wrap { overflow-x: auto; }
  details.adv { margin-top: .8rem; }
  details.adv summary { cursor: pointer; font-size: .82rem; color: var(--muted); }
  details.adv .inner { margin-top: .6rem; display: flex; gap: 1.1rem; flex-wrap: wrap; font-size: .86rem; }
  pre {
    background: #111827; color: #e5e7eb; padding: .9rem; border-radius: 9px;
    max-height: 300px; overflow: auto; font-size: .76rem;
  }
  .hidden { display: none !important; }
  .legend {
    display: grid; gap: .2rem; font-size: .82rem; background: var(--surface-2);
    border-radius: 10px; padding: .6rem .85rem; margin: .4rem 0 .8rem;
  }
  .mapbar { display: flex; flex-wrap: wrap; gap: .5rem .8rem; align-items: center; margin-bottom: .6rem; font-size: .84rem; }
  .mapbar input[type=search], input.txt, .rulesbox select {
    font: inherit; font-size: .84rem; padding: .3rem .55rem; border: 1px solid var(--line-strong);
    border-radius: 8px; background: var(--surface); color: var(--ink);
  }
  .mapbar input[type=search] { min-width: 220px; }
  .banner {
    padding: .55rem .9rem; border-radius: 10px; background: var(--warn-bg); color: var(--warn);
    font-size: .85rem; margin-bottom: .6rem; display: flex; flex-wrap: wrap; gap: .5rem; align-items: center;
  }
  .missing-list { flex-basis: 100%; display: grid; gap: .15rem; max-height: 220px; overflow: auto; color: var(--ink); }
  .missing-list label { font-size: .82rem; }
  .maptable { min-width: 860px; }
  .maptable td { vertical-align: middle; }
  .maptable td input[type=text], .maptable select {
    width: 100%; font: inherit; font-size: .84rem; padding: .25rem .45rem;
    border: 1px solid var(--line-strong); border-radius: 7px; background: var(--surface); color: var(--ink);
  }
  .maptable td input:disabled, .maptable select:disabled { background: var(--surface-2); }
  .maptable tr.grp td { background: var(--surface-2); font-weight: 700; font-size: .8rem; }
  .maptable tr.off td { opacity: .5; }
  .maptable tr.sub td { font-size: .82rem; background: var(--bg); }
  .maptable tr.sub td:nth-child(2) { padding-left: 1.4rem; }
  .maptable .pname { font-weight: 600; }
  .maptable .key { font-family: var(--mono); font-size: .74rem; color: var(--muted); margin-right: .35rem; }
  .maptable .tag {
    font-size: .68rem; font-weight: 700; padding: .02rem .4rem; border-radius: 6px;
    background: var(--jira-bg); color: var(--jira); margin-right: .35rem;
  }
  .maptable .pattern { font-size: .8rem; color: var(--muted); }
  .maptable .pattern + input[type=text] { margin-top: .25rem; }
  .maptable td input[type=text] + button.link { display: block; margin-top: .3rem; }
  .maptable .st { font-size: .8rem; display: block; }
  .maptable .modefix {
    display: inline-block; font-size: .8rem; font-weight: 600; padding: .2rem .55rem;
    border-radius: 7px; background: var(--surface-2); color: var(--ink); white-space: nowrap;
  }
  .maptable .ccpick { display: grid; gap: .25rem; }
  .maptable .ccpick .cclabel { font-size: .78rem; color: var(--muted); }
  .maptable .ccpick button.link { justify-self: start; text-align: left; }
  .maptable .ccpick + button.link { display: block; margin-top: .35rem; }
  .legend { overflow-x: auto; }
  .legend table { border-collapse: collapse; font-size: .82rem; min-width: 560px; }
  .legend th { background: none; border: none; text-align: left; font-size: .72rem; text-transform: uppercase; letter-spacing: .03em; color: var(--muted); padding: 0 .9rem .15rem 0; }
  .legend td { padding: .12rem .9rem .12rem 0; vertical-align: top; border: none; }
  button.link { border: none; background: none; padding: 0; font-size: .8rem; color: var(--jira); font-weight: 600; }
  button.link:hover { background: none; text-decoration: underline; }
  .rulesbox { display: grid; grid-template-columns: 1fr 1fr; gap: .8rem; margin-top: 1rem; }
  @media (max-width: 760px) { .rulesbox { grid-template-columns: 1fr; } }
  .rulesbox label { display: block; font-size: .84rem; margin-top: .45rem; }
  .rulesbox .muted { display: block; margin-top: .45rem; }
  #implogFilter { padding: .4rem .6rem; min-width: 250px; border: 1px solid var(--line-strong); border-radius: 8px; font: inherit; font-size: .85rem; }
</style>
</head>
<body>

<div class="topbar"><div class="topbar-inner">
  <div class="logo">⏱</div>
  <div class="titles">
    <h1>Sincronizador de Horas</h1>
    <p>leva os apontamentos do <b class="j">Jira/Clockwork</b> para as planilhas de horas do <b class="o">Odoo</b></p>
  </div>
  <span class="spacer"></span>
  <span id="whoami" class="muted"></span>
  <button class="mini" id="btnBug" title="algo deu errado? conte para a TI">🐞 Reportar problema</button>
  <button class="mini" id="btnLogout" style="display:none">sair</button>
  <span id="status" class="pill ok">…</span>
</div></div>

<nav class="tabs"><div class="tabs-inner">
  <button class="tab" data-page="sync">▶ Sincronizar</button>
  <button class="tab" data-page="audit">🔍 Conferência</button>
  <button class="tab" data-page="closing">📅 Fechamento</button>
  <button class="tab" data-page="mapping">🗺️ De-para</button>
  <button class="tab" data-page="activity">📋 Atividade</button>
  <button class="tab" data-page="roadmap">🚀 Roadmap</button>
  <button class="tab" data-page="settings">⚙️ Configurações</button>
</div></nav>

<main>

<!-- ============ REPORTAR BUG ============ -->
<section class="card" id="bugCard" style="display:none">
  <h2>🐞 Reportar um problema</h2>
  <p class="sub">Descreva o que aconteceu. O relato vira um chamado para a equipe de TI
  (issue no GitHub), já com o seu e-mail e o resumo da última execução anexados.</p>
  <div class="field"><label>Título curto</label>
    <input id="bugTitle" placeholder="ex.: horas do projeto Fiagril não apareceram no Odoo"></div>
  <div class="field"><label>O que aconteceu?</label>
    <textarea id="bugDesc" rows="5"
      placeholder="conte o que você estava fazendo, o que esperava e o que apareceu (inclua issue/projeto/data se souber)…"></textarea></div>
  <div class="actions" style="margin-top:.8rem">
    <button id="btnBugSend">Enviar relato</button>
    <button class="mini" id="btnBugCancel">cancelar</button>
    <span id="bugMsg" style="font-size:.85rem"></span>
  </div>
</section>

<!-- ============ SINCRONIZAR ============ -->
<section class="card" data-page="sync">
  <h2>Sincronizar</h2>
  <p class="sub">Traz para o Odoo tudo que mudou no Jira desde a última execução. Rodar duas vezes não duplica nada.</p>
  <div class="summary" id="statCards" style="display:none">
    <div class="stat"><b id="stCreated">–</b><span>importados</span></div>
    <div class="stat"><b id="stUpdated">–</b><span>atualizados</span></div>
    <div class="stat"><b id="stWarnings">–</b><span>avisos</span></div>
    <div class="stat"><b id="stErrors" class="err-text">–</b><span>erros</span></div>
  </div>
  <p id="lastRunLine">nenhuma execução registrada ainda</p>
  <div class="actions">
    <button class="big" id="btnSync">▶ Sincronizar agora</button>
    <button class="big ghost" id="btnDry">Simular (não grava nada)</button>
    <button id="btnCloseTasks" title="marca como concluídas no Odoo as tarefas cujas issues já foram finalizadas no Jira">✅ Concluir tarefas</button>
    <span id="msg"></span>
  </div>
  <div id="errBox"></div>
  <div id="warnBox"></div>
  <details class="adv">
    <summary>Opções avançadas</summary>
    <div class="inner">
      <label>buscar desde: <input type="date" id="since"></label>
      <label><input type="checkbox" id="propDelete"> apagar no Odoo os apontamentos excluídos no Jira</label>
      <label><input type="checkbox" id="closeTasks"> concluir no Odoo as tarefas finalizadas no Jira</label>
    </div>
  </details>

  <h3 style="font-size:.92rem; margin:1.2rem 0 .3rem">⏰ Sincronização automática</h3>
  <p class="sub" style="margin-bottom:.5rem">O aplicativo roda a sincronização sozinho na frequência
  que você escolher (traz só o que mudou; nunca em paralelo com uma execução manual).</p>
  <div class="actions">
    <select id="schedMode" style="font:inherit; font-size:.86rem; padding:.4rem .6rem; border:1px solid var(--line-strong); border-radius:8px">
      <option value="off">desligada</option>
      <option value="30">a cada 30 minutos</option>
      <option value="60">a cada 1 hora</option>
      <option value="240">a cada 4 horas</option>
      <option value="daily">uma vez por dia às…</option>
    </select>
    <input type="time" id="schedTime" value="06:00" style="display:none; font:inherit; font-size:.86rem; padding:.35rem .6rem; border:1px solid var(--line-strong); border-radius:8px">
    <span class="muted" id="schedTimeHint" style="display:none">(horário de Brasília)</span>
    <label style="font-size:.82rem"><input type="checkbox" id="schedClose"> concluir tarefas também</label>
    <button class="mini" id="btnSchedSave">salvar agenda</button>
    <span id="schedMsg" style="font-size:.85rem"></span>
  </div>
  <p id="schedNext" class="muted" style="font-size:.82rem; margin:.4rem 0 0"></p>
</section>

<!-- ============ CONEXÕES ============ -->
<section class="card" data-page="settings">
  <h2>Conexões <span id="cfgState" class="pill warn" style="display:none">configure para começar</span></h2>
  <p class="sub">Preencha uma vez; fica salvo com segurança neste computador (arquivo .env, fora do controle de versão).</p>
  <details id="cfgDetails">
    <summary style="cursor:pointer; font-size:.86rem; color:var(--muted)">mostrar/editar credenciais</summary>
    <div class="grid2" style="margin-top:.9rem">
      <fieldset class="f-jira">
        <legend>Jira — origem dos apontamentos</legend>
        <div class="field"><label>Endereço</label>
          <input id="cfg_JIRA_URL" placeholder="https://suaempresa.atlassian.net"></div>
        <div class="field"><label>E-mail da conta</label>
          <input id="cfg_JIRA_USER" placeholder="voce@suaempresa.com.br"></div>
        <div class="field"><label>Token de API <span class="muted">(id.atlassian.com → Security → API tokens)</span></label>
          <input id="cfg_JIRA_API_TOKEN" type="password" autocomplete="off"></div>
      </fieldset>
      <fieldset class="f-odoo">
        <legend>Odoo — destino das horas</legend>
        <div class="field"><label>Endereço</label>
          <input id="cfg_ODOO_URL" placeholder="https://suaempresa.odoo.com"></div>
        <div class="field"><label>Banco de dados</label>
          <input id="cfg_ODOO_DB" placeholder="suaempresa"></div>
        <div class="field"><label>Usuário (e-mail)</label>
          <input id="cfg_ODOO_USER" placeholder="voce@suaempresa.com.br"></div>
        <div class="field"><label>Chave de API <span class="muted">(Preferências → Segurança da Conta)</span></label>
          <input id="cfg_ODOO_API_KEY" type="password" autocomplete="off"></div>
      </fieldset>
      <fieldset>
        <legend>GitHub — reporte de bugs (opcional)</legend>
        <div class="field"><label>Repositório</label>
          <input id="cfg_GITHUB_REPO" placeholder="dfg-dexterity/syncjiraodoo"></div>
        <div class="field"><label>Token <span class="muted">(github.com → Settings → Developer settings → Fine-grained tokens, permissão Issues: write)</span></label>
          <input id="cfg_GITHUB_TOKEN" type="password" autocomplete="off"></div>
      </fieldset>
    </div>
    <div class="actions" style="margin-top:.9rem">
      <button id="btnSaveCfg">Salvar conexões</button>
      <button id="btnTest">Testar conexões</button>
    </div>
    <div id="cfgMsg"></div>
  </details>
</section>

<!-- ============ DE-PARA ============ -->
<section class="card" data-page="mapping">
  <h2>De-para de projetos <span class="muted">— em qual projeto do Odoo caem as horas de cada projeto do Jira</span></h2>
  <div class="legend">
    <table>
      <tr><th>Categoria</th><th>Modo</th><th>No Jira</th><th>No Odoo</th></tr>
      <tr><td>DAMS, PAMS, DEF, DEA, PEF, PEA <span class="muted">(e ARQ)</span></td><td><b>Projeto</b></td>
        <td>Projeto</td><td>Projeto <span class="muted">— sempre projeto por projeto</span></td></tr>
      <tr><td>IMI, IPA</td><td><b>Componente</b></td>
        <td>Projeto + Componente</td><td>Projeto | Centro de custo <span class="muted">— você escolhe o centro de custo de cada componente</span></td></tr>
      <tr><td>ITPR</td><td><b>Departamento</b></td>
        <td>Projeto + Departamento Dexterity</td><td>Projeto | Centro de custo <span class="muted">— o departamento da issue é o centro de custo</span></td></tr>
    </table>
    <div class="muted">Regra da empresa TI-04-016: o modo é definido pela categoria (prefixo do nome do projeto no Jira).</div>
  </div>
  <div class="mapbar">
    <button class="mini" id="btnCatalog" title="busca de novo os projetos e componentes do Jira e os projetos e funcionários do Odoo">↻ Atualizar listas do Jira e do Odoo</button>
    <button class="mini" id="btnApplyRule" title="coloca cada projeto no modo da sua categoria; não apaga os destinos já preenchidos">✨ Aplicar regra da empresa</button>
    <input type="search" id="mapFilter" placeholder="filtrar por nome ou key…">
    <label><input type="checkbox" id="mapOnlySync"> mostrar só os que sincronizam</label>
    <span id="catalogState" class="muted"></span>
  </div>
  <div id="mapMissing" class="banner hidden">
    <span id="mapMissingText"></span>
    <button class="mini" id="btnMissingList">ver lista</button>
    <button class="mini" id="btnMissingCreate" title="cria no Odoo os projetos marcados na lista">➕ Criar no Odoo</button>
    <span id="mapMissingMsg"></span>
    <div id="mapMissingList" class="missing-list hidden"></div>
  </div>
  <div class="table-wrap">
  <table id="projTable" class="maptable">
    <thead><tr><th style="width:5.5rem">Sincroniza</th><th>Projeto Jira</th>
    <th style="width:12rem">Modo</th><th style="width:30%">Destino no Odoo</th>
    <th style="width:13rem">Situação</th></tr></thead>
    <tbody></tbody>
  </table>
  </div>
  <div class="actions" style="margin-top:.5rem">
    <input id="addKey" class="txt" placeholder="KEY do Jira (ex.: CDV)" style="width:11rem">
    <button class="mini" id="btnAddKey">+ adicionar projeto pela key</button>
    <span id="addKeyMsg" style="font-size:.82rem"></span>
  </div>
  <div class="rulesbox">
    <fieldset>
      <legend>Regras do modo Departamento</legend>
      <label>Campo na issue do Jira:
        <input type="text" id="deptField" class="txt" placeholder="Departamento Dexterity"></label>
      <label><input type="checkbox" id="deptConcat"> montar automaticamente <b>"Projeto Jira | Departamento"</b>
        <span class="muted">(o departamento é o centro de custo — ex.: ITPR | Tarefas Avulsas | FI - Financeiro)</span></label>
      <label>Issue sem departamento:
        <select id="deptEmpty"><option value="erro">erro (pula até preencher no Jira)</option>
        <option value="projeto">usar o projeto padrão</option></select></label>
    </fieldset>
    <fieldset>
      <legend>Regras do modo Componente</legend>
      <span class="muted">O projeto do Odoo é <b>"Projeto Jira | Centro de custo"</b>
        (ex.: IMI | Desenvolvimentos Claude | TI - Tecnologia). O centro de custo vem do de-para
        de cada <b>projeto + componente</b>, preenchido na tabela acima.</span>
      <span class="muted">Issue sem componente: usa o centro de custo da linha "issue sem componente"
        do projeto; sem ele, vira erro.</span>
      <span class="muted">Componente sem centro de custo: as horas são puladas com aviso.
        Issue com mais de um componente sempre vira erro.</span>
      <span id="compLegacy" class="warn-text hidden">⚠ O de-para salvo ainda usa a regra antiga
        ("Projeto Jira | Componente"). Ao salvar, passa a valer só o centro de custo de cada componente.</span>
    </fieldset>
  </div>
  <label style="font-size:.85rem; display:block; margin-top:.7rem">
    <input type="checkbox" id="restrict"> sincronizar somente os projetos marcados</label>

  <h2 style="margin-top:1.4rem">De-para de pessoas</h2>
  <p class="sub">Quem aponta no Jira → qual funcionário recebe as horas no Odoo.</p>
  <div class="table-wrap">
  <table id="userTable">
    <thead><tr><th>Pessoa no Jira (e-mail ou accountId)</th>
    <th>Funcionário no Odoo (e-mail)</th><th>Nome (opcional)</th>
    <th style="width:11rem">Situação</th>
    <th style="width:2rem"></th></tr></thead>
    <tbody></tbody>
  </table>
  </div>
  <button class="mini" onclick="addUserRow()">+ adicionar pessoa</button>
  <datalist id="dlOdooProjects"></datalist>
  <datalist id="dlOdooEmails"></datalist>
  <datalist id="dlDepartments"></datalist>

  <div class="actions" style="margin-top:.8rem">
    <button id="btnSaveMapping">💾 Salvar de-para</button>
    <span id="mapDirty" class="warn-text hidden" style="font-size:.85rem">● alterações não salvas</span>
    <span id="mapMsg" style="font-size:.85rem"></span>
  </div>
</section>

<!-- ============ EQUIPE ============ -->
<section class="card" id="teamCard" data-page="settings">
  <h2>Equipe</h2>
  <p class="sub">Quem pode entrar neste aplicativo. Somente administradores veem esta seção.</p>
  <div class="table-wrap">
  <table id="usersTable">
    <thead><tr><th>E-mail</th><th>Perfil</th><th style="width:2rem"></th></tr></thead>
    <tbody></tbody>
  </table>
  </div>
  <div class="actions" style="margin-top:.6rem">
    <input id="tm_email" type="email" placeholder="email@empresa.com.br"
           style="font:inherit; font-size:.85rem; padding:.4rem .6rem; border:1px solid var(--line-strong); border-radius:8px">
    <input id="tm_senha" type="password" placeholder="senha inicial (mín. 8)"
           style="font:inherit; font-size:.85rem; padding:.4rem .6rem; border:1px solid var(--line-strong); border-radius:8px">
    <label style="font-size:.82rem"><input type="checkbox" id="tm_admin"> administrador</label>
    <button class="mini" id="btnTeamAdd">+ adicionar pessoa</button>
    <span id="teamMsg" style="font-size:.82rem"></span>
  </div>
</section>

<!-- ============ CONFERÊNCIA ============ -->
<section class="card" data-page="audit">
  <h2>Conferência Jira × Odoo</h2>
  <p class="sub">Compara item a item o que está no Jira com o que foi gravado no Odoo
  (data, horas, descrição) — <b>sem alterar nada</b>. O que estiver diferente ou
  faltando pode ser reimportado com um clique.</p>
  <div class="actions">
    <label style="font-size:.86rem">conferir desde: <input type="date" id="auditSince"></label>
    <button id="btnAudit">🔍 Conferir</button>
    <span id="auditMsg" style="font-size:.85rem"></span>
  </div>
  <div class="summary" id="auditStats" style="display:none; margin-top:.9rem">
    <div class="stat"><b id="auOk">–</b><span>✓ iguais</span></div>
    <div class="stat"><b id="auDiff">–</b><span>≠ divergentes</span></div>
    <div class="stat"><b id="auMissing">–</b><span>faltando no Odoo</span></div>
  </div>
  <div class="table-wrap" id="auditWrap" style="display:none">
  <table id="auditTable">
    <thead><tr><th style="width:2rem"><input type="checkbox" id="auAll" title="marcar todos os não-ok"></th>
    <th>Issue</th><th>Pessoa</th><th>Data</th><th>Horas (Jira)</th><th>Horas (Odoo)</th>
    <th>Situação</th></tr></thead>
    <tbody></tbody>
  </table>
  </div>
  <div class="actions" id="auditActions" style="display:none; margin-top:.8rem">
    <button id="btnReimport">↻ Reimportar selecionados</button>
    <label style="font-size:.82rem"><input type="checkbox" id="auOnlyProblems" checked> mostrar só divergentes/faltando</label>
    <span id="reimportMsg" style="font-size:.85rem"></span>
  </div>
</section>

<!-- ============ FECHAMENTO ============ -->
<section class="card" data-page="closing">
  <h2>Fechamento de período</h2>
  <p class="sub">Soma as horas apontadas no <b>Clockwork Pro</b> e as gravadas no <b>Odoo</b> em um
  dia, semana ou mês, e compara projeto a projeto e pessoa a pessoa. Qualquer diferença aparece
  nominalmente. <b>Nada é alterado</b> — é a garantia de que tudo foi sincronizado nos projetos certos.</p>
  <div class="actions">
    <select id="clKind" style="font:inherit; font-size:.86rem; padding:.4rem .6rem; border:1px solid var(--line-strong); border-radius:8px">
      <option value="dia">dia</option>
      <option value="semana" selected>semana</option>
      <option value="mes">mês</option>
    </select>
    <input type="date" id="clDate">
    <button id="btnClosing">📅 Fechar período</button>
    <span id="clMsg" style="font-size:.85rem"></span>
  </div>

  <div id="clResult" style="display:none">
    <p id="clHeadline" style="margin:1rem 0 .4rem; font-weight:600"></p>
    <div class="summary">
      <div class="stat"><b id="clJira">–</b><span>horas no Clockwork</span></div>
      <div class="stat"><b id="clOdoo">–</b><span>horas no Odoo</span></div>
      <div class="stat"><b id="clDiff">–</b><span>diferença (Odoo − Clockwork)</span></div>
      <div class="stat"><b id="clProblems">–</b><span>itens com problema</span></div>
    </div>
    <div id="clErrBox" style="display:none; margin-top:.8rem; padding:.7rem .95rem; border-radius:10px; background:var(--err-bg); color:var(--err); font-size:.84rem; white-space:pre-wrap"></div>

    <h3 style="font-size:.92rem; margin:1.2rem 0 .4rem">Por projeto</h3>
    <div class="table-wrap">
    <table id="clProjects">
      <thead><tr><th>Projeto (Odoo)</th><th>Clockwork</th><th>Odoo</th><th>Diferença</th><th></th></tr></thead>
      <tbody></tbody>
    </table>
    </div>

    <h3 style="font-size:.92rem; margin:1.2rem 0 .4rem">Por pessoa</h3>
    <div class="table-wrap">
    <table id="clPeople">
      <thead><tr><th>Pessoa</th><th>Clockwork</th><th>Odoo</th><th>Diferença</th><th></th></tr></thead>
      <tbody></tbody>
    </table>
    </div>

    <h3 style="font-size:.92rem; margin:1.2rem 0 .4rem">Diferenças encontradas
      <span class="muted" id="clItemsCount"></span></h3>
    <div class="table-wrap">
    <table id="clItems">
      <thead><tr><th>Situação</th><th>Issue</th><th>Pessoa</th><th>Data</th>
      <th>Clockwork</th><th>Odoo</th><th>Projeto esperado</th><th>Projeto no Odoo</th><th>Detalhe</th></tr></thead>
      <tbody></tbody>
    </table>
    </div>
  </div>

  <h3 style="font-size:.92rem; margin:1.4rem 0 .4rem">Fechamentos anteriores
    <span class="muted">(clique para rever)</span></h3>
  <div class="table-wrap">
  <table id="clHistory">
    <thead><tr><th>Período</th><th>Fechado em</th><th>Por</th><th>Clockwork</th><th>Odoo</th><th>Diferença</th><th>Situação</th></tr></thead>
    <tbody></tbody>
  </table>
  </div>
</section>

<!-- ============ ROADMAP ============ -->
<section class="card" data-page="roadmap">
  <h2>🚀 Roadmap <span class="muted">— o que vem por aí no Sincronizador de Horas</span></h2>
  <p class="sub">O que está em desenvolvimento, planejado e em avaliação. Tem uma ideia ou sentiu
  falta de algo? Use o <b>🐞 Reportar problema</b> no topo da tela.
  <a id="rmNotion" href="#" target="_blank" rel="noopener" style="display:none">🗂 Abrir o planejamento no Notion</a></p>
  <div id="rmBody"><p class="muted">carregando…</p></div>
</section>

<!-- ============ ATIVIDADE ============ -->
<section class="card" data-page="activity">
  <h2>Atividade</h2>
  <p class="sub">Tudo fica registrado: o resumo de cada execução e cada apontamento que entrou no Odoo.</p>

  <h3 style="font-size:.92rem; margin:.4rem 0">Últimas execuções</h3>
  <div class="table-wrap">
  <table id="histTable">
    <thead><tr><th>Quando</th><th>Tipo</th><th>Desde</th><th>Importados</th>
    <th>Atualizados</th><th>Pulados</th><th>Removidos</th><th>Avisos</th><th>Resultado</th></tr></thead>
    <tbody></tbody>
  </table>
  </div>

  <h3 style="font-size:.92rem; margin:1.2rem 0 .4rem">Apontamentos importados no Odoo
    <span class="muted">(simulações não entram aqui)</span></h3>
  <p style="margin:.2rem 0 .5rem">
    <input type="text" id="implogFilter" placeholder="filtrar por issue, pessoa, texto…">
    <button class="mini" onclick="loadImportLog()">↻ atualizar</button>
  </p>
  <div class="table-wrap">
  <table id="implogTable">
    <thead><tr><th>Gravado em</th><th>Ação</th><th>Issue</th><th>Data</th>
    <th>Horas</th><th>Pessoa</th><th>Descrição</th></tr></thead>
    <tbody></tbody>
  </table>
  </div>

  <details class="adv" style="margin-top:1rem">
    <summary>Log técnico da execução atual</summary>
    <pre id="log"></pre>
  </details>
</section>

</main>

<script>
"use strict";
let mappingLoaded = false;
// de-para: modelo em memória, catálogo do Jira/Odoo e índices derivados
let mapModel = null;
let catalog = null;
let catalogRequested = false;
let mapDirty = false;
let odooByName = null;        // nome exato do projeto → ativo? (null = lista não carregada)
let employeesByEmail = null;  // e-mail minúsculo → funcionário (null = lista não carregada)
const missingUnchecked = new Set();
let wasRunning = false;
let importLog = [];
let currentPage = "sync";

/* ---------- navegação por abas ---------- */
const PAGES = ["sync", "audit", "closing", "mapping", "activity", "roadmap", "settings"];

function renderPages() {
  for (const section of document.querySelectorAll("section[data-page]")) {
    let visible = section.dataset.page === currentPage;
    if (section.id === "teamCard" && !(me && me.admin)) visible = false;
    section.style.display = visible ? "block" : "none";
  }
  for (const tab of document.querySelectorAll(".tab"))
    tab.classList.toggle("active", tab.dataset.page === currentPage);
}

function showPage(name) {
  if (!PAGES.includes(name)) name = "sync";
  currentPage = name;
  history.replaceState(null, "", "#" + name);
  renderPages();
  if (name === "mapping" && !catalogRequested) loadCatalog(false);
  if (name === "roadmap" && !roadmapLoaded) loadRoadmap();
  window.scrollTo({ top: 0 });
}

document.querySelectorAll(".tab").forEach(tab =>
  tab.addEventListener("click", () => showPage(tab.dataset.page)));

function el(tag, attrs = {}, text = "") {
  const node = document.createElement(tag);
  Object.assign(node, attrs);
  if (text) node.textContent = text;
  return node;
}
function show(id, text, cls) {
  const n = document.getElementById(id);
  n.textContent = text;
  n.className = cls || "";
}

/* ---------- conexões ---------- */
const CFG_KEYS = ["ODOO_URL","ODOO_DB","ODOO_USER","ODOO_API_KEY",
                  "JIRA_URL","JIRA_USER","JIRA_API_TOKEN",
                  "GITHUB_REPO","GITHUB_TOKEN"];
const CFG_SECRETS = ["ODOO_API_KEY","JIRA_API_TOKEN","GITHUB_TOKEN"];

async function loadConfig() {
  const data = await (await fetch("/api/config")).json();
  for (const key of CFG_KEYS) {
    const input = document.getElementById("cfg_" + key);
    const field = data.fields[key] || {};
    if (CFG_SECRETS.includes(key)) {
      input.placeholder = field.set ? "•••• já configurada — deixe em branco para manter"
                                    : "cole aqui";
    } else if (field.value) {
      input.value = field.value;
    }
  }
  applyConfigured(data.configured);
}
let onboardingShown = false;
function applyConfigured(configured) {
  document.getElementById("cfgState").style.display = configured ? "none" : "";
  document.getElementById("btnSync").disabled = !configured;
  document.getElementById("btnDry").disabled = !configured;
  if (!configured) {
    document.getElementById("cfgDetails").open = true;
    if (!onboardingShown) { onboardingShown = true; showPage("settings"); }
  }
}
async function saveConfig() {
  const body = {};
  for (const key of CFG_KEYS) {
    const value = document.getElementById("cfg_" + key).value.trim();
    if (value) body[key] = value;
  }
  const res = await fetch("/api/config", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    show("cfgMsg", "Salvo. Testando conexões…", "ok-text");
    for (const key of CFG_SECRETS) document.getElementById("cfg_" + key).value = "";
    applyConfigured(data.configured);
    await testConnection();
  } else {
    show("cfgMsg", data.error || "não foi possível salvar", "err-text");
  }
}
async function testConnection() {
  show("cfgMsg", "Testando conexões…");
  const data = await (await fetch("/api/test", {method: "POST"})).json();
  show("cfgMsg", data.detail, data.ok ? "ok-text" : "err-text");
}

/* ---------- de-para ---------- */
// A tela é desenhada a partir de mapModel (modelo em memória) e os campos
// escrevem nele: atualizar o catálogo, filtrar ou redesenhar não perde
// edições ainda não salvas.
const MODE_LABELS = { projeto: "Projeto", componente: "Componente", departamento: "Departamento" };
const MODE_RULES = {
  projeto: "sempre projeto por projeto (1 projeto do Jira → 1 projeto do Odoo)",
  componente: "Projeto + Componente → Projeto | Centro de custo",
  departamento: "Projeto + Departamento Dexterity → Projeto | Centro de custo",
};
const ALL_MODES = ["projeto", "componente", "departamento"];
const PREFIX_ORDER = ["DAMS", "PAMS", "DEF", "DEA", "PEF", "PEA", "IMI", "IPA", "ITPR", "ARQ", ""];

function newMapRow(key) {
  return {
    key, name: key, category: "", prefix: "", allowed: ALL_MODES.slice(),
    suggested: "projeto", components: [], fromCatalog: false,
    sync: false, mode: "projeto", dest: "", configured: false, open: false, autoOpened: false,
    // por valor minúsculo → {value, odoo}; no componente também {cc} (centro
    // de custo) e a chave "" é a issue sem componente
    exc: { componente: {}, departamento: {} },
    extra: { componente: [], departamento: [] },   // valores acrescentados à mão
  };
}
function cell(...children) {
  const td = el("td");
  for (const child of children)
    if (child != null) td.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  return td;
}
function setStatus(node, status) {
  node.textContent = status.text;
  node.className = "st " + (status.cls || "");
}
function setDirty(value) {
  mapDirty = value;
  document.getElementById("mapDirty").classList.toggle("hidden", !value);
  if (value) show("mapMsg", "");
}
function touch() { setDirty(true); renderMissing(); }
// modo fixado pela categoria (regra da empresa); "" = projeto sem categoria conhecida
function ruleMode(r) { return r.allowed.length === 1 ? r.allowed[0] : ""; }
function departments() { return (catalog && catalog.departments) || []; }
function setMode(r, mode) {
  r.mode = mode;
  r.configured = true;
  if (mode === "componente") adoptDefaultProject(r);
}
// o projeto que recebia todas as horas passa a ser o destino da issue sem
// componente, até alguém escolher o centro de custo — nada muda de lugar sozinho
function adoptDefaultProject(r) {
  if (r.dest.trim() && !r.exc.componente[""])
    r.exc.componente[""] = { value: "", odoo: r.dest.trim(), cc: "" };
}

function renderMapping(mapping) {
  const m = {
    rows: {}, restrict: !!mapping.restrict_to_mapped_projects,
    dept: { field: "", concat: false, empty: "erro" },
    compLegacyConcat: false,
  };
  const row = key => (m.rows[key] = m.rows[key] || newMapRow(key));
  for (const p of mapping.projects || [])
    for (const k of p.jira || []) {
      const key = String(k).trim().toUpperCase();
      if (!key) continue;
      const r = row(key);
      Object.assign(r, { sync: true, configured: true, dest: String(p.odoo || "") });
    }
  const routings = [
    ["departamento", mapping.department_routing || {}],
    ["componente", mapping.component_routing || {}],
  ];
  for (const [mode, routing] of routings)
    for (const k of routing.projects || []) {
      const key = String(k).trim().toUpperCase();
      if (key) Object.assign(row(key), { sync: true, configured: true, mode });
    }
  // linhas do de-para: as do projeto primeiro; as globais (arquivos antigos,
  // sem "projeto") aparecem em todos os projetos daquele modo
  for (const [mode, routing] of routings)
    for (const global of [false, true])
      for (const ex of routing.map || []) {
        const comp = mode === "componente";
        const value = String(ex[mode] || "").trim();
        const odoo = String(ex.odoo || "").trim();
        const proj = String(ex.projeto || "").trim().toUpperCase();
        const cc = comp && proj ? String(ex.centro_custo || "").trim() : "";
        if (global === !!proj || (!odoo && !cc)) continue;
        if (!value && !(comp && proj)) continue;   // sem valor só vale a "issue sem componente"
        const keys = proj ? [proj] : Object.keys(m.rows).filter(k => m.rows[k].mode === mode);
        for (const key of keys) {
          const r = row(key);
          if (!r.exc[mode][value.toLowerCase()]) r.exc[mode][value.toLowerCase()] = { value, odoo, cc };
        }
      }
  const dept = mapping.department_routing || {};
  m.dept = { field: String(dept.field || "Departamento Dexterity"), concat: !!dept.concat,
             empty: dept.empty === "projeto" ? "projeto" : "erro" };
  const comp = mapping.component_routing || {};
  m.compLegacyConcat = !!comp.concat && (comp.projects || []).length > 0;
  // arquivos antigos: o "projeto padrão" da key recebia a issue sem componente
  if (comp.empty !== "erro")
    for (const r of Object.values(m.rows)) if (r.mode === "componente") adoptDefaultProject(r);
  mapModel = m;

  const userBody = document.querySelector("#userTable tbody");
  userBody.replaceChildren();
  for (const u of mapping.users || [])
    userBody.appendChild(userRow(u.jira || "", u.odoo || "", u.nome || ""));

  mergeCatalog();
  renderMapControls();
  renderProjRows();
  setDirty(false);
}
function renderMapControls() {
  document.getElementById("restrict").checked = mapModel.restrict;
  document.getElementById("deptField").value = mapModel.dept.field;
  document.getElementById("deptConcat").checked = mapModel.dept.concat;
  document.getElementById("deptEmpty").value = mapModel.dept.empty;
  document.getElementById("compLegacy").classList.toggle("hidden", !mapModel.compLegacyConcat);
}

/* catálogo ao vivo: Jira (projetos, componentes, departamentos) e Odoo */
function mergeCatalog() {
  if (!mapModel || !catalog) return;
  for (const p of catalog.jira_projects || []) {
    const r = mapModel.rows[p.key] || (mapModel.rows[p.key] = newMapRow(p.key));
    Object.assign(r, {
      name: p.name || p.key, category: p.category || "", prefix: p.prefix || "",
      allowed: (p.allowed_modes && p.allowed_modes.length) ? p.allowed_modes : ALL_MODES.slice(),
      suggested: p.suggested_mode || "projeto", components: p.components || [], fromCatalog: true,
    });
    // linha nunca configurada já nasce no modo da categoria
    if (!r.configured && ruleMode(r)) r.mode = ruleMode(r);
  }
  // abre sozinho (uma vez) o projeto com componente ainda sem centro de custo
  for (const r of Object.values(mapModel.rows))
    if (r.sync && r.mode === "componente" && !r.autoOpened) {
      r.autoOpened = true;
      if (routedValues(r).some(v => !componentTarget(r, v))) r.open = true;
    }
}
function fillDatalist(id, values) {
  const list = document.getElementById(id);
  list.replaceChildren();
  for (const value of values) list.appendChild(el("option", { value }));
}
function indexCatalog() {
  const sources = (catalog && catalog.sources) || {};
  odooByName = null;
  employeesByEmail = null;
  if (catalog && catalog.ok && sources.odoo_projects) {
    odooByName = new Map();
    for (const p of catalog.odoo_projects || []) odooByName.set(p.name, p.active);
  }
  if (catalog && catalog.ok && sources.odoo_employees) {
    employeesByEmail = new Map();
    for (const e of catalog.odoo_employees || [])
      if (e.email) employeesByEmail.set(e.email.trim().toLowerCase(), e);
  }
  fillDatalist("dlOdooProjects", (catalog && catalog.odoo_projects || []).map(p => p.name));
  fillDatalist("dlOdooEmails", (catalog && catalog.odoo_employees || []).map(e => e.email).filter(Boolean));
  fillDatalist("dlDepartments", departments());
}
function renderCatalogState() {
  if (!catalog) return;
  const errors = catalog.errors || [];
  if (!catalog.ok) {
    show("catalogState", "listas indisponíveis — " + (errors.join(" · ") || "erro desconhecido"), "warn-text");
    return;
  }
  const hora = new Date(catalog.updated_utc).toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" });
  let text = `${(catalog.jira_projects || []).length} projetos do Jira · `
    + `${(catalog.odoo_projects || []).length} do Odoo · atualizado às ${hora}`;
  if (errors.length) text += " · ⚠ " + errors.join(" · ");
  show("catalogState", text, errors.length ? "warn-text" : "muted");
}
async function loadCatalog(refresh) {
  catalogRequested = true;
  const btn = document.getElementById("btnCatalog");
  btn.disabled = true;
  show("catalogState", "carregando as listas do Jira e do Odoo…", "muted");
  try {
    const res = await fetch("/api/catalog" + (refresh ? "?refresh=1" : ""));
    if (res.status === 401) { location.reload(); return; }
    catalog = await res.json();
  } catch (e) {
    show("catalogState", "não foi possível carregar as listas do Jira e do Odoo", "err-text");
    return;
  } finally {
    btn.disabled = false;
  }
  indexCatalog();
  mergeCatalog();
  renderCatalogState();
  renderProjRows();
  refreshUserStatuses();
}

/* situação de um nome de projeto no Odoo */
function odooStatus(name) {
  name = String(name || "").trim();
  if (!name) return { text: "informe o destino", cls: "warn-text" };
  if (!odooByName) return { text: "— lista do Odoo não carregada", cls: "muted" };
  if (odooByName.has(name))
    return odooByName.get(name) ? { text: "✓ existe no Odoo", cls: "ok-text" }
                                : { text: "✓ existe no Odoo (arquivado)", cls: "ok-text" };
  return { text: "✕ não existe no Odoo", cls: "err-text" };
}
// valores conhecidos da linha: componentes do projeto (ou departamentos do
// Jira), mais os do de-para salvo e os acrescentados à mão
function routedValues(r) {
  const mode = r.mode;
  const base = mode === "componente" ? r.components : departments();
  const seen = new Set();
  const out = [];
  for (const v of [...base, ...Object.values(r.exc[mode]).map(e => e.value), ...r.extra[mode]]) {
    const text = String(v || "").trim();
    if (text && !seen.has(text.toLowerCase())) { seen.add(text.toLowerCase()); out.push(text); }
  }
  return out;
}
// departamento: "Projeto Jira | Departamento" (o departamento é o centro de custo)
function autoTarget(r, value) {
  return mapModel.dept.concat ? `${r.name} | ${value}` : "";
}
function departmentTarget(r, value) {
  const ex = r.exc.departamento[value.toLowerCase()];
  return (ex && ex.odoo.trim()) || autoTarget(r, value);
}
// componente ("" = issue sem componente): exceção → "Projeto Jira | Centro de custo"
function componentEntry(r, value) {
  const key = value.toLowerCase();
  return r.exc.componente[key] || (r.exc.componente[key] = { value, odoo: "", cc: "" });
}
function componentTarget(r, value) {
  const ex = r.exc.componente[value.toLowerCase()];
  if (!ex) return "";
  if (ex.odoo.trim()) return ex.odoo.trim();
  return ex.cc ? `${r.name} | ${ex.cc}` : "";
}
function rowTargets(r) {
  // nomes de projeto Odoo que a linha usa (para "faltando no Odoo")
  if (r.mode === "projeto") return r.dest.trim() ? [r.dest.trim()] : [];
  if (r.mode === "componente")
    return ["", ...routedValues(r)].map(v => componentTarget(r, v)).filter(Boolean);
  const names = routedValues(r).map(v => departmentTarget(r, v)).filter(Boolean);
  if (mapModel.dept.empty === "projeto" && r.dest.trim()) names.push(r.dest.trim());
  return names;
}
function missingTargets() {
  if (!mapModel || !odooByName) return [];
  const names = new Set();
  for (const r of Object.values(mapModel.rows))
    if (r.sync) for (const name of rowTargets(r)) if (!odooByName.has(name)) names.add(name);
  return [...names].sort((a, b) => a.localeCompare(b, "pt-BR"));
}
const NOT_SYNCED = { text: "não sincroniza", cls: "muted" };
function departmentSummary(r) {
  const values = routedValues(r);
  const targets = values.map(v => departmentTarget(r, v));
  const missing = odooByName ? targets.filter(t => t && !odooByName.has(t)).length : 0;
  const noRule = targets.filter(t => !t).length;
  const label = `${r.open ? "▾" : "▸"} ${values.length} ${values.length === 1 ? "departamento" : "departamentos"}`
    + (odooByName ? ` · ${missing} faltando no Odoo` : "");
  let status;
  if (!odooByName) status = { text: "— lista do Odoo não carregada", cls: "muted" };
  else if (missing) status = { text: `✕ ${missing} destino(s) não existem no Odoo`, cls: "err-text" };
  else if (noRule) status = { text: `${noRule} departamento(s) sem destino`, cls: "warn-text" };
  else if (!values.length) status = { text: "nenhum departamento conhecido no Jira", cls: "muted" };
  else status = { text: "✓ todos os destinos existem", cls: "ok-text" };
  // para onde vão as issues sem departamento
  let fallback;
  if (mapModel.dept.empty !== "projeto")
    fallback = { text: "issue sem departamento: vira erro", cls: "muted" };
  else if (!r.dest.trim())
    fallback = { text: "sem projeto padrão: issue sem departamento é pulada", cls: "warn-text" };
  else {
    const st = odooStatus(r.dest);
    fallback = { text: "padrão: " + st.text, cls: st.cls };
  }
  return { label, status, fallback };
}
function componentSummary(r) {
  const values = routedValues(r);
  const targets = values.map(v => componentTarget(r, v));
  const missing = odooByName ? targets.filter(t => t && !odooByName.has(t)).length : 0;
  const noRule = targets.filter(t => !t).length;
  const n = values.length;
  let label = `${r.open ? "▾" : "▸"} ` + (n ? `${n} ${n === 1 ? "componente" : "componentes"}` : "nenhum componente no Jira");
  if (noRule) label += ` · ${noRule} sem centro de custo`;
  if (missing) label += ` · ${missing} faltando no Odoo`;
  let status;
  if (!n) status = { text: "", cls: "" };
  else if (missing || noRule) {
    const parts = [];
    if (missing) parts.push(`✕ ${missing} destino(s) de componente não existem no Odoo`);
    if (noRule) parts.push(`${noRule} componente(s) sem centro de custo`);
    status = { text: parts.join(" · "), cls: missing ? "err-text" : "warn-text" };
  }
  else if (!odooByName) status = { text: "componentes: lista do Odoo não carregada", cls: "muted" };
  else status = { text: "✓ componentes com destino no Odoo", cls: "ok-text" };
  return { label, status };
}

/* seletor de centro de custo de um (projeto, componente); value "" = issue sem
   componente. Escolher o centro de custo limpa a exceção (vale a última ação). */
function costCenterPicker(r, value, onChange) {
  const ex = componentEntry(r, value);
  const list = departments();
  const wrap = el("div", { className: "ccpick" });
  const tip = "centro de custo (Departamento Dexterity) que recebe estas horas";
  let picker;
  if (list.length) {
    picker = el("select", { disabled: !r.sync, title: tip });
    picker.appendChild(el("option", { value: "" }, "— escolha o centro de custo —"));
    let known = false;
    for (const d of list) {
      const selected = d.toLowerCase() === ex.cc.toLowerCase();
      known = known || selected;
      picker.appendChild(el("option", { value: d, selected }, d));
    }
    if (ex.cc && !known)
      picker.appendChild(el("option", { value: ex.cc, selected: true }, ex.cc + " (fora da lista do Jira)"));
  } else {
    picker = el("input", { type: "text", value: ex.cc, disabled: !r.sync, title: tip,
                           placeholder: "centro de custo (ex.: TI - Tecnologia)" });
  }
  const derived = el("div", { className: "pattern" });
  const exInput = el("input", { type: "text", value: ex.odoo, disabled: !r.sync,
                                placeholder: "exceção: nome exato de outro projeto do Odoo" });
  exInput.setAttribute("list", "dlOdooProjects");
  const exLink = el("button", { className: "link", disabled: !r.sync,
    title: "para quando o projeto do Odoo não segue o padrão Projeto | Centro de custo" },
    "✎ exceção: usar outro projeto do Odoo");
  const status = el("span", { className: "st" });
  let exOpen = !!ex.odoo.trim();
  const update = () => {
    derived.textContent = ex.cc ? `${r.name} | ${ex.cc}` : "";
    derived.classList.toggle("hidden", !ex.cc);
    derived.style.textDecoration = ex.odoo.trim() ? "line-through" : "none";
    exInput.classList.toggle("hidden", !exOpen);
    exLink.classList.toggle("hidden", exOpen);
    const target = componentTarget(r, value);
    if (!r.sync) setStatus(status, { text: "", cls: "" });
    else if (target) setStatus(status, odooStatus(target));
    else setStatus(status, value
      ? { text: "sem centro de custo — horas puladas com aviso", cls: "warn-text" }
      : { text: "sem centro de custo — issue sem componente vira erro", cls: "warn-text" });
  };
  picker.addEventListener(list.length ? "change" : "input", () => {
    ex.cc = picker.value.trim();
    ex.odoo = ""; exInput.value = ""; exOpen = false;
    r.configured = true; update(); onChange(); touch();
  });
  exInput.addEventListener("input", () => {
    ex.odoo = exInput.value; r.configured = true; update(); onChange(); touch();
  });
  exLink.addEventListener("click", () => { exOpen = true; update(); exInput.focus(); });
  update();
  wrap.append(picker, derived, exLink, exInput);
  return { wrap, status };
}

/* tabela de projetos */
function renderProjRows() {
  const body = document.querySelector("#projTable tbody");
  body.replaceChildren();
  if (!mapModel) return;
  const filter = document.getElementById("mapFilter").value.trim().toLowerCase();
  const onlySync = document.getElementById("mapOnlySync").checked;
  const rows = Object.values(mapModel.rows).filter(r =>
    (!onlySync || r.sync) &&
    (!filter || r.name.toLowerCase().includes(filter) || r.key.toLowerCase().includes(filter)));
  const groups = new Map();
  for (const r of rows) {
    const prefix = PREFIX_ORDER.includes(r.prefix) ? r.prefix : "";
    if (!groups.has(prefix)) groups.set(prefix, []);
    groups.get(prefix).push(r);
  }
  if (!rows.length) {
    const td = el("td", { colSpan: 5, className: "muted" },
      mapModel && Object.keys(mapModel.rows).length ? "nenhum projeto com esse filtro"
                                                    : "nenhum projeto — atualize as listas ou adicione pela key");
    const tr = el("tr");
    tr.appendChild(td);
    body.appendChild(tr);
  }
  for (const prefix of PREFIX_ORDER) {
    const group = groups.get(prefix);
    if (!group) continue;
    group.sort((a, b) => a.name.localeCompare(b.name, "pt-BR") || a.key.localeCompare(b.key));
    const rule = prefix ? ruleMode(group[0]) : "";
    const header = !prefix ? "Sem categoria conhecida (ou fora da lista do Jira) — escolha o modo"
      : rule ? `${prefix} — modo ${MODE_LABELS[rule]}: ${MODE_RULES[rule]}` : prefix;
    const tr = el("tr", { className: "grp" });
    tr.appendChild(el("td", { colSpan: 5 }, header));
    body.appendChild(tr);
    for (const r of group) for (const row of projRowEls(r)) body.appendChild(row);
  }
  renderMissing();
}
function projRowEls(r) {
  const tr = el("tr", { className: r.sync ? "" : "off" });
  const rule = ruleMode(r);

  const sync = el("input", { type: "checkbox", checked: r.sync, title: "incluir este projeto no de-para" });
  sync.addEventListener("change", () => {
    r.sync = sync.checked; r.configured = true; touch(); renderProjRows();
  });
  tr.appendChild(cell(sync));

  const meta = el("div");
  meta.appendChild(el("span", { className: "key" }, r.key));
  if (r.prefix) meta.appendChild(el("span", { className: "tag", title: r.category }, r.prefix));
  if (!r.fromCatalog && catalog && catalog.sources && catalog.sources.jira_projects)
    meta.appendChild(el("span", { className: "muted" }, "não veio da lista do Jira "));
  if (!r.fromCatalog) {
    const del = el("button", { className: "link", title: "tirar esta linha do de-para" }, "remover");
    del.addEventListener("click", () => { delete mapModel.rows[r.key]; touch(); renderProjRows(); });
    meta.appendChild(del);
  }
  tr.appendChild(cell(el("div", { className: "pname" }, r.name), meta));

  // modo: fixo pela categoria; só há escolha sem categoria conhecida ou
  // enquanto uma linha antiga ainda está fora da regra
  if (rule && r.mode === rule) {
    tr.appendChild(cell(el("span", { className: "modefix",
      title: `definido pela categoria ${r.prefix} (regra da empresa TI-04-016)` }, "🔒 " + MODE_LABELS[rule])));
  } else {
    const select = el("select", { disabled: !r.sync, title: "como as horas deste projeto chegam ao Odoo" });
    for (const mode of (rule ? [r.mode, rule] : ALL_MODES))
      select.appendChild(el("option", { value: mode, selected: r.mode === mode },
        MODE_LABELS[mode] + (rule && mode !== rule ? " (fora da regra)" : "")));
    select.addEventListener("change", () => { setMode(r, select.value); touch(); renderProjRows(); });
    tr.appendChild(cell(select));
  }

  const status = el("span", { className: "st" });
  const alert = (!rule || r.mode === rule) ? null
    : el("span", { className: "st warn-text" },
        `⚠ fora da regra da empresa: a categoria ${r.prefix} usa o modo ${MODE_LABELS[rule]}`);
  const out = [tr];
  let fallbackStatus = null;
  if (r.mode === "projeto") {
    const input = el("input", { type: "text", value: r.dest, disabled: !r.sync,
                                placeholder: "nome exato do projeto no Odoo" });
    input.setAttribute("list", "dlOdooProjects");
    const update = () => setStatus(status, r.sync ? odooStatus(r.dest) : NOT_SYNCED);
    input.addEventListener("input", () => { r.dest = input.value; r.configured = true; update(); touch(); });
    update();
    tr.appendChild(cell(input));
  } else if (r.mode === "componente") {
    // a issue sem componente fica à vista: na maioria dos projetos é o único destino
    const toggle = el("button", { className: "link", title: "mostrar os componentes e os centros de custo" });
    const refreshSummary = () => {
      const summary = componentSummary(r);
      toggle.textContent = summary.label;
      setStatus(status, r.sync ? summary.status : NOT_SYNCED);
    };
    const picker = costCenterPicker(r, "", refreshSummary);
    picker.wrap.prepend(el("span", { className: "cclabel" }, "Issue sem componente → centro de custo:"));
    toggle.addEventListener("click", () => { r.open = !r.open; renderProjRows(); });
    refreshSummary();
    fallbackStatus = picker.status;
    tr.appendChild(cell(picker.wrap, toggle));
    if (r.open) out.push(...componentRowEls(r, refreshSummary));
  } else {
    const pattern = mapModel.dept.concat ? `${r.name} | ‹departamento›`
                                         : "só as exceções (montagem automática desligada)";
    const toggle = el("button", { className: "link", title: "mostrar os departamentos e as exceções" });
    fallbackStatus = el("span", { className: "st" });
    const refreshSummary = () => {
      const summary = departmentSummary(r);
      toggle.textContent = summary.label;
      setStatus(status, r.sync ? summary.status : NOT_SYNCED);
      setStatus(fallbackStatus, r.sync ? summary.fallback : { text: "", cls: "" });
    };
    toggle.addEventListener("click", () => { r.open = !r.open; renderProjRows(); });
    const kids = [el("div", { className: "pattern" }, pattern)];
    if (mapModel.dept.empty === "projeto") {
      // o projeto padrão fica à vista: é para onde vão as issues sem departamento
      const input = el("input", { type: "text", value: r.dest, disabled: !r.sync,
                                  placeholder: "padrão para issue sem departamento",
                                  title: "projeto do Odoo que recebe as horas das issues sem departamento" });
      input.setAttribute("list", "dlOdooProjects");
      input.addEventListener("input", () => {
        r.dest = input.value; r.configured = true; refreshSummary(); touch();
      });
      kids.push(input);
    }
    kids.push(toggle);
    refreshSummary();
    tr.appendChild(cell(...kids));
    if (r.open) out.push(...departmentRowEls(r, refreshSummary));
  }
  // no componente a 1ª linha da situação é a da issue sem componente
  tr.appendChild(r.mode === "componente" ? cell(fallbackStatus, status, alert)
                                         : cell(status, fallbackStatus, alert));
  return out;
}
function addValueRow(r, noun, listId) {
  const mode = r.mode;
  const add = el("tr", { className: r.sync ? "sub" : "sub off" });
  const addInput = el("input", { type: "text", disabled: !r.sync,
                                 placeholder: `outro ${noun} (valor exato no Jira)` });
  if (listId) addInput.setAttribute("list", listId);
  const addBtn = el("button", { className: "mini", disabled: !r.sync }, `+ outro ${noun}`);
  const addValue = () => {
    const value = addInput.value.trim();
    if (!value) return;
    if (!routedValues(r).some(v => v.toLowerCase() === value.toLowerCase())) r.extra[mode].push(value);
    touch(); renderProjRows();
  };
  addBtn.addEventListener("click", addValue);
  addInput.addEventListener("keydown", e => { if (e.key === "Enter") addValue(); });
  add.append(el("td"), cell(addInput), cell(addBtn), el("td"), el("td"));
  return add;
}
function componentRowEls(r, refreshSummary) {
  const out = [];
  for (const value of routedValues(r)) {
    const tr = el("tr", { className: r.sync ? "sub" : "sub off" });
    const picker = costCenterPicker(r, value, refreshSummary);
    tr.append(el("td"), cell("↳ " + value), el("td"), cell(picker.wrap), cell(picker.status));
    out.push(tr);
  }
  out.push(addValueRow(r, "componente", ""));
  return out;
}
function departmentRowEls(r, refreshSummary) {
  const out = [];
  const sub = () => el("tr", { className: r.sync ? "sub" : "sub off" });
  for (const value of routedValues(r)) {
    const tr = sub();
    const auto = autoTarget(r, value);
    const ex = r.exc.departamento[value.toLowerCase()];
    // o nome montado aparece por extenso; o campo é só para a exceção
    const autoName = auto ? el("div", { className: "pattern" }, auto) : null;
    const input = el("input", { type: "text", value: ex ? ex.odoo : "", disabled: !r.sync,
      placeholder: auto ? "exceção: outro projeto do Odoo"
                        : "projeto no Odoo (obrigatório sem a montagem automática)" });
    input.setAttribute("list", "dlOdooProjects");
    const status = el("span", { className: "st" });
    const update = () => {
      const target = input.value.trim() || auto;
      if (autoName) autoName.style.textDecoration = input.value.trim() ? "line-through" : "none";
      setStatus(status, target ? odooStatus(target)
                               : { text: "sem destino — vira aviso e é pulado", cls: "warn-text" });
    };
    input.addEventListener("input", () => {
      if (input.value.trim()) {
        r.exc.departamento[value.toLowerCase()] = { value, odoo: input.value };
      } else {
        delete r.exc.departamento[value.toLowerCase()];
        // mantém o valor visível mesmo sem exceção
        if (!r.extra.departamento.some(v => v.toLowerCase() === value.toLowerCase())) r.extra.departamento.push(value);
      }
      update(); refreshSummary(); touch();
    });
    update();
    tr.append(el("td"), cell("↳ " + value), el("td"), cell(autoName, input), cell(status));
    out.push(tr);
  }

  const empty = sub();
  empty.append(el("td"), cell("↳ (issue sem departamento)"), el("td"));
  if (mapModel.dept.empty === "projeto") {
    // o campo do projeto padrão fica na linha do projeto, acima
    empty.append(el("td", { colSpan: 2, className: "muted" },
      "vai para o projeto padrão da linha do projeto (sem ele, é pulada com aviso)"));
  } else {
    empty.append(el("td", { colSpan: 2, className: "warn-text" },
      "vira erro até ser preenchido no Jira"));
  }
  out.push(empty);
  out.push(addValueRow(r, "departamento", "dlDepartments"));
  return out;
}

/* faixa "faltando no Odoo" */
function renderMissing() {
  const names = missingTargets();
  document.getElementById("mapMissing").classList.toggle("hidden", !names.length);
  if (!names.length) return;
  document.getElementById("mapMissingText").textContent =
    `⚠ ${names.length} ${names.length === 1 ? "projeto de destino não existe" : "projetos de destino não existem"} no Odoo`;
  document.getElementById("btnMissingCreate").classList.toggle("hidden", !(me && me.admin));
  const list = document.getElementById("mapMissingList");
  list.replaceChildren();
  for (const name of names) {
    const box = el("input", { type: "checkbox", checked: !missingUnchecked.has(name) });
    box.addEventListener("change", () => {
      if (box.checked) missingUnchecked.delete(name); else missingUnchecked.add(name);
    });
    const label = el("label");
    label.append(box, document.createTextNode(" " + name));
    list.appendChild(label);
  }
}
async function createMissing() {
  let names = missingTargets().filter(n => !missingUnchecked.has(n));
  if (!names.length) { show("mapMissingMsg", "marque ao menos um projeto na lista", "warn-text"); return; }
  let note = "";
  if (names.length > 50) { names = names.slice(0, 50); note = "\n\n(no máximo 50 por vez)"; }
  if (!confirm(`Criar ${names.length} projeto(s) no Odoo, com planilha de horas habilitada?\n\n`
               + names.join("\n") + note)) return;
  show("mapMissingMsg", "criando no Odoo…");
  const res = await fetch("/api/odoo-projects", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ names }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    show("mapMissingMsg", `criados: ${data.created.length} · já existiam: ${data.existing.length}`, "ok-text");
    await loadCatalog(true);
  } else {
    show("mapMissingMsg", data.error || "não foi possível criar", "err-text");
  }
}

/* aplicar regra da empresa: põe cada projeto no modo da sua categoria; os
   destinos já preenchidos ficam como estão */
function applyCompanyRule() {
  if (!mapModel) return;
  const changed = [];
  for (const r of Object.values(mapModel.rows)) {
    const rule = ruleMode(r);
    if (rule && r.mode !== rule) {
      setMode(r, rule);
      if (r.mode === "componente") r.open = true;
      changed.push(r.key);
    }
  }
  if (changed.length) touch();
  renderProjRows();
  show("mapMsg", changed.length
    ? `regra aplicada: ${changed.length} projeto(s) com o modo ajustado (${changed.join(", ")}) — revise os destinos e salve`
    : "nada a ajustar: todos os projetos já seguem a regra", changed.length ? "warn-text" : "ok-text");
}
function addProjectByKey() {
  const key = document.getElementById("addKey").value.trim().toUpperCase();
  if (!/^[A-Z][A-Z0-9_]*$/.test(key)) { show("addKeyMsg", "informe uma key válida (ex.: CDV)", "err-text"); return; }
  if (!mapModel) return;
  const r = mapModel.rows[key] || (mapModel.rows[key] = newMapRow(key));
  Object.assign(r, { sync: true, configured: true });
  document.getElementById("addKey").value = "";
  show("addKeyMsg", `${key} adicionado — preencha o destino`, "ok-text");
  touch();
  renderProjRows();
}

/* pessoas */
function userRow(jira = "", odoo = "", nome = "") {
  const tr = el("tr");
  const status = el("span", { className: "st" });
  const inputs = [jira, odoo, nome].map(value => el("input", { type: "text", value }));
  inputs[1].setAttribute("list", "dlOdooEmails");
  const update = () => {
    const email = inputs[1].value.trim().toLowerCase();
    if (!employeesByEmail || !email) { setStatus(status, { text: "" }); return; }
    const employee = employeesByEmail.get(email);
    setStatus(status, !employee ? { text: "✕ não encontrado no Odoo", cls: "err-text" }
      : employee.active ? { text: "✓ " + employee.name, cls: "ok-text" }
      : { text: "✕ " + employee.name + " (arquivado)", cls: "err-text" });
  };
  tr._update = update;
  for (const input of inputs) {
    input.addEventListener("input", () => { update(); setDirty(true); });
    tr.appendChild(cell(input));
  }
  tr.appendChild(cell(status));
  const del = el("button", { className: "del", title: "remover" }, "✕");
  del.onclick = () => { tr.remove(); setDirty(true); };
  tr.appendChild(cell(del));
  update();
  return tr;
}
function addUserRow() { document.querySelector("#userTable tbody").appendChild(userRow()); }
function refreshUserStatuses() {
  for (const tr of document.querySelectorAll("#userTable tbody tr")) if (tr._update) tr._update();
}

/* salvar */
function collectMapping() {
  const rows = Object.values(mapModel.rows).filter(r => r.sync);
  const byDest = new Map();
  for (const r of rows) {
    // no componente não há "projeto padrão": a issue sem componente tem a
    // sua linha no de-para (centro de custo ou exceção)
    const dest = r.mode === "componente" ? "" : r.dest.trim();
    if (!dest) continue;
    if (!byDest.has(dest)) byDest.set(dest, []);
    byDest.get(dest).push(r.key);
  }
  const projects = [...byDest].map(([odoo, jira]) => ({ odoo, jira }));
  const deptRows = rows.filter(r => r.mode === "departamento");
  const deptMap = [];
  for (const r of deptRows)
    for (const ex of Object.values(r.exc.departamento))
      if (ex.odoo.trim()) deptMap.push({ departamento: ex.value, odoo: ex.odoo.trim(), projeto: r.key });
  const compRows = rows.filter(r => r.mode === "componente");
  const compMap = [];
  for (const r of compRows)
    for (const ex of Object.values(r.exc.componente)) {
      const odoo = ex.odoo.trim();
      if (!odoo && !ex.cc) continue;
      const line = { projeto: r.key, componente: ex.value };
      if (ex.cc) line.centro_custo = ex.cc;
      if (odoo) line.odoo = odoo;
      compMap.push(line);
    }
  const users = [...document.querySelectorAll("#userTable tbody tr")].map(tr => {
    const [jira, odoo, nome] = [...tr.querySelectorAll("input")].map(i => i.value.trim());
    return { jira, odoo, nome };
  }).filter(r => r.jira || r.odoo);
  return {
    restrict_to_mapped_projects: mapModel.restrict,
    projects, users,
    department_routing: {
      field: mapModel.dept.field.trim(), projects: deptRows.map(r => r.key).sort(),
      concat: mapModel.dept.concat, empty: mapModel.dept.empty, map: deptMap,
    },
    // regra nova: só o centro de custo decide (sem montar "Projeto | Componente")
    component_routing: {
      projects: compRows.map(r => r.key).sort(), concat: false, empty: "erro", map: compMap,
    },
  };
}
// o que ainda fica de fora nos projetos por componente (não impede salvar)
function componentPending() {
  let semComponente = 0, componentes = 0;
  for (const r of Object.values(mapModel.rows)) {
    if (!r.sync || r.mode !== "componente") continue;
    if (!componentTarget(r, "")) semComponente += 1;
    componentes += routedValues(r).filter(v => !componentTarget(r, v)).length;
  }
  const parts = [];
  if (semComponente) parts.push(`${semComponente} projeto(s) sem centro de custo para a issue sem componente`);
  if (componentes) parts.push(`${componentes} componente(s) sem centro de custo`);
  return parts.join(" e ");
}
async function saveMapping() {
  if (!mapModel) return;
  const semDestino = Object.values(mapModel.rows)
    .filter(r => r.sync && r.mode === "projeto" && !r.dest.trim()).map(r => `${r.name} (${r.key})`);
  if (semDestino.length) {
    show("mapMsg", "informe o projeto do Odoo de: " + semDestino.join(", "), "err-text");
    return;
  }
  const res = await fetch("/api/mapping", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(collectMapping()),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    setDirty(false);
    mapModel.compLegacyConcat = false;
    renderMapControls();
    const pending = componentPending();
    show("mapMsg", pending ? `salvo ✓ — atenção: ${pending}; essas horas ficam de fora até você definir`
                           : "salvo ✓", pending ? "warn-text" : "ok-text");
  }
  else show("mapMsg", (data.errors || [data.error || "erro"]).join(" · "), "err-text");
}

document.getElementById("btnCatalog").addEventListener("click", () => loadCatalog(true));
document.getElementById("btnApplyRule").addEventListener("click", applyCompanyRule);
document.getElementById("mapFilter").addEventListener("input", renderProjRows);
document.getElementById("mapOnlySync").addEventListener("change", renderProjRows);
document.getElementById("btnAddKey").addEventListener("click", addProjectByKey);
document.getElementById("addKey").addEventListener("keydown", e => { if (e.key === "Enter") addProjectByKey(); });
document.getElementById("btnMissingList").addEventListener("click", () =>
  document.getElementById("mapMissingList").classList.toggle("hidden"));
document.getElementById("btnMissingCreate").addEventListener("click", createMissing);
document.getElementById("restrict").addEventListener("change", e => {
  if (mapModel) { mapModel.restrict = e.target.checked; setDirty(true); }
});
document.getElementById("deptField").addEventListener("input", e => {
  if (mapModel) { mapModel.dept.field = e.target.value; setDirty(true); }
});
for (const [id, prop] of [["deptConcat", "concat"], ["deptEmpty", "empty"]]) {
  document.getElementById(id).addEventListener("change", e => {
    if (!mapModel) return;
    mapModel.dept[prop] = prop === "concat" ? e.target.checked : e.target.value;
    touch();
    renderProjRows();
  });
}
window.addEventListener("beforeunload", e => {
  if (mapDirty) { e.preventDefault(); e.returnValue = ""; }
});

/* ---------- sincronizar ---------- */
async function runSync(dryRun) {
  const res = await fetch("/api/sync", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      dry_run: dryRun,
      since: document.getElementById("since").value || null,
      delete: document.getElementById("propDelete").checked,
      close_tasks: document.getElementById("closeTasks").checked,
    }),
  });
  const data = await res.json().catch(() => ({}));
  show("msg", res.ok && data.ok
    ? (dryRun ? "simulação iniciada…" : "sincronização iniciada…")
    : (data.error || "não foi possível iniciar"), res.ok ? "" : "warn-text");
}

function renderHistory(history) {
  const body = document.querySelector("#histTable tbody");
  body.innerHTML = "";
  for (const run of history) {
    const tr = el("tr");
    tr.appendChild(el("td", {}, run.finished_utc ? new Date(run.finished_utc).toLocaleString() : "—"));
    tr.appendChild(el("td", {}, run.close_only ? "conclusão de tarefas"
      : run.reimport ? "reimportação"
      : run.scheduled ? "automática" : run.dry_run ? "simulação" : "real"));
    tr.appendChild(el("td", {}, run.since ? new Date(run.since).toLocaleDateString() : "—"));
    for (const field of ["created", "updated", "skipped", "deleted"])
      tr.appendChild(el("td", {}, String(run[field] ?? "—")));
    tr.appendChild(el("td", {}, String((run.warnings || []).length)));
    const runErrors = (run.errors || []).length;
    const result = el("td", {}, !run.ok ? "✕ " + (run.error || "erro")
      : runErrors ? "⚠ ok com " + runErrors + " erro(s)" : "✓ ok");
    result.className = !run.ok ? "err-text" : runErrors ? "warn-text" : "ok-text";
    tr.appendChild(result);
    body.appendChild(tr);
  }
  const last = history[0];
  const line = document.getElementById("lastRunLine");
  const cards = document.getElementById("statCards");
  const warnBox = document.getElementById("warnBox");
  const errBox = document.getElementById("errBox");
  if (!last) { warnBox.style.display = "none"; errBox.style.display = "none"; return; }
  cards.style.display = "";
  document.getElementById("stCreated").textContent = last.created ?? "–";
  document.getElementById("stUpdated").textContent = last.updated ?? "–";
  document.getElementById("stWarnings").textContent = (last.warnings || []).length;
  document.getElementById("stErrors").textContent = (last.errors || []).length;
  const errs = last.errors || [];
  if (errs.length) {
    errBox.style.display = "block";
    errBox.textContent = "🚫 Erros que precisam de ação:\n• " + errs.join("\n• ");
  } else {
    errBox.style.display = "none";
  }
  const quando = last.finished_utc ? new Date(last.finished_utc).toLocaleString() : "";
  if (last.ok) {
    line.className = "";
    line.textContent = "Última execução (" + (last.dry_run ? "simulação" : "real") + "): "
      + quando + ".";
  } else {
    line.className = "err";
    line.textContent = "A última execução terminou com erro: " + (last.error || "?");
  }
  const warns = last.warnings || [];
  if (warns.length) {
    warnBox.style.display = "block";
    warnBox.textContent = "Avisos:\n• " + warns.join("\n• ");
  } else {
    warnBox.style.display = "none";
  }
}

/* ---------- sincronização automática ---------- */
function renderScheduleNext(nextUtc) {
  const line = document.getElementById("schedNext");
  line.textContent = nextUtc
    ? "próxima execução automática: " + new Date(nextUtc).toLocaleString()
    : "sincronização automática desligada — rode manualmente quando quiser";
}
function applyScheduleForm(schedule) {
  const mode = !schedule.enabled ? "off"
    : schedule.daily_time ? "daily" : String(schedule.interval_minutes || 60);
  const select = document.getElementById("schedMode");
  if ([...select.options].some(o => o.value === mode)) select.value = mode;
  if (schedule.daily_time) document.getElementById("schedTime").value = schedule.daily_time;
  document.getElementById("schedClose").checked = !!schedule.close_tasks;
  toggleScheduleTime();
}
function toggleScheduleTime() {
  const daily = document.getElementById("schedMode").value === "daily";
  document.getElementById("schedTime").style.display = daily ? "" : "none";
  document.getElementById("schedTimeHint").style.display = daily ? "" : "none";
}
async function loadSchedule() {
  try {
    const data = await (await fetch("/api/schedule")).json();
    applyScheduleForm(data.schedule || {});
    renderScheduleNext(data.next_utc);
  } catch (e) { /* servidor ocupado */ }
}
document.getElementById("schedMode").addEventListener("change", toggleScheduleTime);
document.getElementById("btnSchedSave").addEventListener("click", async () => {
  const mode = document.getElementById("schedMode").value;
  const body = {
    enabled: mode !== "off", interval_minutes: 0, daily_time: "",
    close_tasks: document.getElementById("schedClose").checked,
  };
  if (mode === "daily") body.daily_time = document.getElementById("schedTime").value;
  else if (mode !== "off") body.interval_minutes = parseInt(mode, 10);
  const res = await fetch("/api/schedule", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    show("schedMsg", "agenda salva ✓", "ok-text");
    renderScheduleNext(data.next_utc);
  } else show("schedMsg", data.error || "não foi possível salvar", "err-text");
});

/* ---------- fechamento de período ---------- */
let closingWatch = false;
const CL_STATUS = {
  faltando: ["falta no Odoo", "err-text"],
  divergente: ["≠ divergente", "warn-text"],
  sem_destino: ["sem destino no Odoo", "err-text"],
  duplicado: ["duplicado no Odoo", "err-text"],
  so_odoo: ["só no Odoo", "warn-text"],
  manual: ["manual no Odoo", "warn-text"],
};
const fmtH = h => (h == null ? "—" : Number(h).toFixed(2) + "h");
const fmtDiff = d => (Math.abs(d) < 0.005 ? "0,00h" : (d > 0 ? "+" : "") + Number(d).toFixed(2) + "h");

function renderClosingTotals(tableId, rows, key) {
  const body = document.querySelector("#" + tableId + " tbody");
  body.innerHTML = "";
  for (const row of rows) {
    const tr = el("tr");
    tr.appendChild(el("td", {}, row[key] || "—"));
    tr.appendChild(el("td", {}, fmtH(row.jira)));
    tr.appendChild(el("td", {}, fmtH(row.odoo)));
    const ok = Math.abs(row.diff) < 0.005;
    const diff = el("td", {}, fmtDiff(row.diff));
    diff.className = ok ? "ok-text" : "err-text";
    tr.appendChild(diff);
    tr.appendChild(el("td", {}, ok ? "✓" : "≠")).className = ok ? "ok-text" : "err-text";
    body.appendChild(tr);
  }
  if (!rows.length) { const tr = el("tr"); tr.appendChild(el("td", { colSpan: 5 }, "nenhuma hora no período")); body.appendChild(tr); }
}

function renderClosing(record) {
  const box = document.getElementById("clResult");
  if (!record) { box.style.display = "none"; return; }
  box.style.display = "block";
  const head = document.getElementById("clHeadline");
  if (record.error) {
    head.textContent = "✕ fechamento do " + record.label + " falhou: " + record.error;
    head.className = "err-text";
    return;
  }
  const problems = Object.entries(record.counts || {})
    .filter(([s]) => s !== "ok").reduce((n, [, v]) => n + v, 0);
  head.textContent = record.ok
    ? "✓ " + record.label + ": Clockwork Pro e Odoo batem (" + record.n_worklogs + " apontamentos conferidos)"
    : "⚠ " + record.label + ": " + problems + " item(ns) com diferença — veja a lista abaixo";
  head.className = record.ok ? "ok-text" : "err-text";
  document.getElementById("clJira").textContent = fmtH(record.jira_hours);
  document.getElementById("clOdoo").textContent = fmtH(record.odoo_hours);
  const diffEl = document.getElementById("clDiff");
  diffEl.textContent = fmtDiff(record.diff);
  diffEl.className = Math.abs(record.diff) < 0.005 ? "ok-text" : "err-text";
  document.getElementById("clProblems").textContent = problems;
  const errBox = document.getElementById("clErrBox");
  const notes = [...(record.errors || []), ...(record.warnings || [])];
  errBox.style.display = notes.length ? "block" : "none";
  errBox.textContent = notes.length ? "• " + notes.join("\n• ") : "";

  renderClosingTotals("clProjects", record.projects || [], "projeto");
  renderClosingTotals("clPeople", record.people || [], "pessoa");

  const items = record.items || [];
  document.getElementById("clItemsCount").textContent = items.length ? "(" + items.length + ")" : "(nenhuma 🎉)";
  const body = document.querySelector("#clItems tbody");
  body.innerHTML = "";
  for (const item of items) {
    const [label, cls] = CL_STATUS[item.status] || [item.status, ""];
    const tr = el("tr");
    tr.appendChild(el("td", {}, label)).className = cls;
    tr.appendChild(el("td", {}, item.issue || "—"));
    tr.appendChild(el("td", {}, item.pessoa || "—"));
    tr.appendChild(el("td", {}, item.data || "—"));
    tr.appendChild(el("td", {}, fmtH(item.horas_jira)));
    tr.appendChild(el("td", {}, fmtH(item.horas_odoo)));
    tr.appendChild(el("td", {}, item.projeto_esperado || "—"));
    tr.appendChild(el("td", {}, item.projeto_odoo || "—"));
    tr.appendChild(el("td", {}, item.detalhe || item.descricao || ""));
    body.appendChild(tr);
  }
}

function renderClosingHistory(closings) {
  const body = document.querySelector("#clHistory tbody");
  body.innerHTML = "";
  for (const c of closings) {
    const tr = el("tr", { style: "cursor:pointer" });
    tr.title = "clique para rever este fechamento";
    tr.appendChild(el("td", {}, c.label || c.id));
    tr.appendChild(el("td", {}, c.finished_utc ? new Date(c.finished_utc).toLocaleString() : "—"));
    tr.appendChild(el("td", {}, c.by || "—"));
    tr.appendChild(el("td", {}, fmtH(c.jira_hours)));
    tr.appendChild(el("td", {}, fmtH(c.odoo_hours)));
    tr.appendChild(el("td", {}, c.diff == null ? "—" : fmtDiff(c.diff)));
    const st = el("td", {}, c.error ? "✕ erro" : c.ok ? "✓ batem" : "≠ diferenças");
    st.className = c.error ? "err-text" : c.ok ? "ok-text" : "warn-text";
    tr.appendChild(st);
    tr.addEventListener("click", () => loadClosings(c.id));
    body.appendChild(tr);
  }
  if (!closings.length) { const tr = el("tr"); tr.appendChild(el("td", { colSpan: 7 }, "nenhum fechamento ainda")); body.appendChild(tr); }
}

async function loadClosings(id) {
  try {
    const url = "/api/closings" + (id ? "?id=" + encodeURIComponent(id) : "");
    const data = await (await fetch(url)).json();
    renderClosingHistory(data.closings || []);
    if (!data.running) renderClosing(data.detail);
    if (id) document.getElementById("clResult").scrollIntoView({ behavior: "smooth" });
  } catch (e) { /* servidor ocupado */ }
}

document.getElementById("btnClosing").addEventListener("click", async () => {
  const kind = document.getElementById("clKind").value;
  const dateValue = document.getElementById("clDate").value;
  if (!dateValue) { show("clMsg", "escolha a data de referência", "err-text"); return; }
  const res = await fetch("/api/closing", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, date: dateValue }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) { closingWatch = true; show("clMsg", "fechando… (um mês inteiro pode levar alguns minutos)", ""); }
  else show("clMsg", data.error || "não foi possível iniciar", "err-text");
});
document.getElementById("clDate").value = new Date().toISOString().slice(0, 10);

/* ---------- conferência Jira × Odoo ---------- */
let auditWatch = false;
let reimportPending = null;
let auditItems = [];

function statusLabel(item) {
  if (item.status === "ok") return "✓ ok";
  if (item.status === "reimportado") return "↻ reimportado";
  if (item.status === "faltando") return "falta no Odoo";
  if (item.status === "duplicado") return "duplicado no Odoo";
  return "≠ " + (item.diferencas || []).join(", ");
}

function renderAudit(data) {
  const audit = data.audit;
  const msg = document.getElementById("auditMsg");
  if (!audit) return;
  if (audit.error) { show("auditMsg", audit.error, "err-text"); return; }
  auditItems = audit.items || [];
  const counts = { ok: 0, divergente: 0, faltando: 0, duplicado: 0 };
  for (const item of auditItems) counts[item.status] = (counts[item.status] || 0) + 1;
  document.getElementById("auditStats").style.display = "";
  document.getElementById("auOk").textContent = counts.ok;
  document.getElementById("auDiff").textContent = counts.divergente + counts.duplicado;
  document.getElementById("auMissing").textContent = counts.faltando;
  show("auditMsg", auditItems.length + " itens conferidos (desde " +
    new Date(audit.since).toLocaleDateString() + ")", "ok-text");
  document.getElementById("auditWrap").style.display = "";
  document.getElementById("auditActions").style.display = "";
  renderAuditRows();
}

function renderAuditRows() {
  const onlyProblems = document.getElementById("auOnlyProblems").checked;
  const body = document.querySelector("#auditTable tbody");
  body.innerHTML = "";
  for (const item of auditItems) {
    if (onlyProblems && item.status === "ok") continue;
    const tr = el("tr");
    const tdSel = el("td");
    if (item.status !== "ok" && item.status !== "duplicado" && item.status !== "reimportado") {
      tdSel.appendChild(el("input", { type: "checkbox", className: "auSel", value: String(item.worklog) }));
    }
    tr.appendChild(tdSel);
    tr.appendChild(el("td", {}, item.issue || "—"));
    tr.appendChild(el("td", {}, item.autor || "—"));
    tr.appendChild(el("td", {}, item.data_jira || "—"));
    tr.appendChild(el("td", {}, String(item.horas_jira ?? "—")));
    tr.appendChild(el("td", {}, item.horas_odoo != null ? String(item.horas_odoo) : "—"));
    const st = el("td", {}, statusLabel(item));
    st.className = (item.status === "ok" || item.status === "reimportado") ? "ok-text"
      : item.status === "divergente" ? "warn-text" : "err-text";
    tr.appendChild(st);
    body.appendChild(tr);
  }
}

async function loadAudit() {
  try {
    const data = await (await fetch("/api/audit")).json();
    if (!data.running) renderAudit(data);
    return data;
  } catch (e) { return null; }
}

document.getElementById("btnAudit").addEventListener("click", async () => {
  const since = document.getElementById("auditSince").value;
  if (!since) { show("auditMsg", "escolha a data inicial", "err-text"); return; }
  const res = await fetch("/api/audit", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ since }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) { auditWatch = true; show("auditMsg", "conferindo… (períodos longos podem demorar)", ""); }
  else show("auditMsg", data.error || "não foi possível iniciar", "err-text");
});

document.getElementById("auOnlyProblems").addEventListener("change", renderAuditRows);
document.getElementById("auAll").addEventListener("change", event => {
  for (const box of document.querySelectorAll(".auSel")) box.checked = event.target.checked;
});

document.getElementById("btnReimport").addEventListener("click", async () => {
  const ids = [...document.querySelectorAll(".auSel:checked")].map(b => b.value);
  if (!ids.length) { show("reimportMsg", "marque os itens que quer reimportar", "err-text"); return; }
  const res = await fetch("/api/reimport", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ worklogs: ids }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    reimportPending = ids;
    show("reimportMsg", "reimportando " + ids.length + " item(ns)…", "");
  } else show("reimportMsg", data.error || "não foi possível reimportar", "err-text");
});

/* ---------- apontamentos importados ---------- */
async function loadImportLog() {
  try {
    const res = await fetch("/api/import-log?limit=500");
    importLog = (await res.json()).items || [];
    renderImportLog();
  } catch (e) { /* servidor ocupado */ }
}
function renderImportLog() {
  const filter = (document.getElementById("implogFilter").value || "").toLowerCase();
  const body = document.querySelector("#implogTable tbody");
  body.innerHTML = "";
  for (const it of importLog) {
    const hay = [it.issue, it.autor, it.descricao, it.acao, it.data]
      .filter(Boolean).join(" ").toLowerCase();
    if (filter && !hay.includes(filter)) continue;
    const tr = el("tr");
    tr.appendChild(el("td", {}, it.logged_utc ? new Date(it.logged_utc).toLocaleString() : "—"));
    tr.appendChild(el("td", {}, it.acao || "—"));
    tr.appendChild(el("td", {}, it.issue || (it.worklog ? "worklog " + it.worklog : "—")));
    tr.appendChild(el("td", {}, it.data || "—"));
    tr.appendChild(el("td", {}, it.horas != null ? String(it.horas) : "—"));
    tr.appendChild(el("td", {}, it.autor || "—"));
    tr.appendChild(el("td", {}, it.descricao || "—"));
    body.appendChild(tr);
  }
}

/* ---------- equipe ---------- */
let me = null;
let teamLoaded = false;

async function loadTeam() {
  const res = await fetch("/api/users");
  if (!res.ok) return;
  const data = await res.json();
  const body = document.querySelector("#usersTable tbody");
  body.innerHTML = "";
  for (const u of data.users || []) {
    const tr = el("tr");
    tr.appendChild(el("td", {}, u.email));
    tr.appendChild(el("td", {}, u.admin ? "administrador" : "membro"));
    const td = el("td");
    const del = el("button", { className: "del", title: "remover acesso" }, "✕");
    del.onclick = async () => {
      const r = await fetch("/api/users/delete", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ email: u.email }),
      });
      const d = await r.json().catch(() => ({}));
      show("teamMsg", r.ok ? "removido" : (d.error || "erro"), r.ok ? "ok-text" : "err-text");
      loadTeam();
    };
    td.appendChild(del);
    tr.appendChild(td);
    body.appendChild(tr);
  }
}

async function addTeamMember() {
  const email = document.getElementById("tm_email").value.trim();
  const senha = document.getElementById("tm_senha").value;
  const res = await fetch("/api/users", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ email, senha, admin: document.getElementById("tm_admin").checked }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    show("teamMsg", "acesso criado — compartilhe a senha inicial com a pessoa", "ok-text");
    document.getElementById("tm_email").value = "";
    document.getElementById("tm_senha").value = "";
    document.getElementById("tm_admin").checked = false;
    loadTeam();
  } else {
    show("teamMsg", data.error || "não foi possível criar", "err-text");
  }
}

/* ---------- roadmap ---------- */
let roadmapLoaded = false;
const ROADMAP_GROUPS = [
  ["fazendo", "🔨 Em desenvolvimento"],
  ["planejado", "📌 Planejado"],
  ["avaliacao", "🤔 Em avaliação"],
];

function roadmapCard(item) {
  const card = el("div", { className: "rm-item" });
  const title = el("b");
  title.appendChild(el("span", { className: "rm-id" }, item.id));
  title.appendChild(document.createTextNode(item.titulo));
  card.appendChild(title);
  card.appendChild(el("p", {}, item.descricao));
  return card;
}

async function loadRoadmap() {
  const body = document.getElementById("rmBody");
  roadmapLoaded = true;
  let data;
  try {
    const res = await fetch("/api/roadmap");
    data = await res.json();
    if (!res.ok) throw new Error(data.error || "erro " + res.status);
  } catch (e) {
    roadmapLoaded = false;  // tenta de novo na próxima vez que a aba abrir
    body.replaceChildren(el("p", { className: "err-text" },
      "Não foi possível carregar o roadmap agora. Tente de novo em instantes."));
    return;
  }
  const link = document.getElementById("rmNotion");
  if (data.notion_url) { link.href = data.notion_url; link.style.display = "inline"; }
  body.replaceChildren();
  for (const [stage, title] of ROADMAP_GROUPS) {
    const items = (data.itens || []).filter(item => item.estagio === stage);
    if (!items.length) continue;
    const head = el("h3", { className: "rm-group" }, title);
    head.appendChild(el("span", { className: "muted" }, "(" + items.length + ")"));
    body.appendChild(head);
    for (const item of items) body.appendChild(roadmapCard(item));
  }
  if (!(data.itens || []).length)
    body.appendChild(el("p", { className: "muted" }, "Nenhum item no roadmap no momento."));
  const done = data.entregues || [];
  if (done.length) {
    const box = el("details", { className: "adv" });
    box.appendChild(el("summary", {}, "✅ Entregues (" + done.length + ")"));
    for (const item of done) box.appendChild(roadmapCard(item));
    body.appendChild(box);
  }
}

function applyUser(user) {
  me = user || null;
  document.getElementById("whoami").textContent = me ? me.email : "";
  document.getElementById("btnLogout").style.display = me ? "" : "none";
  renderPages();
  if (me && me.admin && !teamLoaded) { teamLoaded = true; loadTeam(); }
}

/* ---------- ciclo ---------- */
async function refresh() {
  try {
    const res = await fetch("/api/state");
    if (res.status === 401) { location.reload(); return; }
    const state = await res.json();
    applyUser(state.user);
    const status = document.getElementById("status");
    if (state.running) { status.className = "pill warn"; status.textContent = "⏳ sincronizando…"; }
    else { status.className = "pill ok"; status.textContent = "pronto"; }
    applyConfigured(!!state.configured && !state.running ? true : !!state.configured);
    if (state.running) {
      document.getElementById("btnSync").disabled = true;
      document.getElementById("btnDry").disabled = true;
    }
    if (!mappingLoaded) { renderMapping(state.mapping); mappingLoaded = true; }
    renderHistory(state.history);
    document.getElementById("log").textContent = state.log.join("\n");
    if (wasRunning && !state.running) {
      loadImportLog();
      if (auditWatch) { auditWatch = false; loadAudit(); }
      if (closingWatch) { closingWatch = false; loadClosings(); }
      if (reimportPending) {
        // marca os itens reimportados na tabela; o botão Conferir confirma no Odoo
        for (const item of auditItems)
          if (reimportPending.includes(String(item.worklog))) item.status = "reimportado";
        reimportPending = null;
        renderAuditRows();
        show("reimportMsg", "reimportação concluída — clique em 🔍 Conferir para confirmar", "ok-text");
      }
    }
    wasRunning = state.running;
  } catch (e) { /* servidor reiniciando */ }
}

/* ---------- reportar problema ---------- */
document.getElementById("btnBug").addEventListener("click", () => {
  const card = document.getElementById("bugCard");
  const hidden = card.style.display === "none";
  card.style.display = hidden ? "" : "none";
  if (hidden) { card.scrollIntoView({ behavior: "smooth" }); document.getElementById("bugTitle").focus(); }
});
document.getElementById("btnBugCancel").addEventListener("click", () => {
  document.getElementById("bugCard").style.display = "none";
});
document.getElementById("btnBugSend").addEventListener("click", async () => {
  const titulo = document.getElementById("bugTitle").value.trim();
  const descricao = document.getElementById("bugDesc").value.trim();
  const msg = document.getElementById("bugMsg");
  msg.className = ""; msg.textContent = "enviando…";
  const res = await fetch("/api/bug", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ titulo, descricao }),
  });
  const data = await res.json().catch(() => ({}));
  msg.innerHTML = "";
  if (res.ok && data.ok) {
    document.getElementById("bugTitle").value = "";
    document.getElementById("bugDesc").value = "";
    msg.className = "ok-text";
    msg.appendChild(document.createTextNode("registrado! acompanhe em "));
    const link = el("a", { href: data.url, target: "_blank" }, data.url);
    msg.appendChild(link);
  } else {
    msg.className = "err-text";
    msg.textContent = data.error || "não foi possível registrar";
  }
});

document.getElementById("btnLogout").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST" });
  location.reload();
});
document.getElementById("btnTeamAdd").addEventListener("click", addTeamMember);
document.getElementById("btnSync").addEventListener("click", () => runSync(false));
document.getElementById("btnDry").addEventListener("click", () => runSync(true));
document.getElementById("btnCloseTasks").addEventListener("click", async () => {
  const res = await fetch("/api/close-tasks", { method: "POST" });
  const data = await res.json().catch(() => ({}));
  show("msg", res.ok && data.ok
    ? "concluindo tarefas finalizadas no Jira…"
    : (data.error || "não foi possível iniciar"), res.ok ? "" : "warn-text");
});
document.getElementById("btnSaveCfg").addEventListener("click", saveConfig);
document.getElementById("btnTest").addEventListener("click", testConnection);
document.getElementById("btnSaveMapping").addEventListener("click", saveMapping);
document.getElementById("implogFilter").addEventListener("input", renderImportLog);

showPage(location.hash.replace("#", "") || "sync");
loadConfig();
loadImportLog();
loadAudit();
loadClosings();
loadSchedule();
refresh();
setInterval(refresh, 2500);
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sync_jira_odoo.web",
        description="Interface web local do sync Jira/Clockwork → Odoo.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--mapping-file", default="mapping.json")
    parser.add_argument("--state-file", default=storage.DEFAULT_STATE_FILE)
    parser.add_argument("--history-file", default=storage.DEFAULT_HISTORY_FILE)
    parser.add_argument("--import-log-file", default=storage.DEFAULT_IMPORT_LOG_FILE)
    parser.add_argument("--log-file", default=DEFAULT_RUN_LOG_FILE)
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    parser.add_argument("--users-file", default=auth.DEFAULT_USERS_FILE)
    parser.add_argument("--schedule-file", default=DEFAULT_SCHEDULE_FILE)
    parser.add_argument("--closings-file", default=storage.DEFAULT_CLOSINGS_FILE)
    parser.add_argument(
        "--add-user",
        metavar="EMAIL",
        help="cadastra (ou redefine a senha de) um administrador pelo terminal e sai",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="não abrir o navegador automaticamente"
    )
    args = parser.parse_args(argv)

    if args.add_user:
        import getpass

        senha = getpass.getpass(f"senha para {args.add_user}: ")
        try:
            auth.add_user(Path(args.users_file), args.add_user, senha, admin=True)
        except ValueError as exc:
            print(f"erro: {exc}")
            return 2
        print("usuário administrador salvo.")
        return 0

    configure_logging(log_file=args.log_file or None)
    load_env_file(args.env_file)
    runner = SyncRunner(
        Path(args.mapping_file),
        Path(args.state_file),
        Path(args.history_file),
        Path(args.import_log_file),
        Path(args.env_file),
    )
    runner.schedule_path = Path(args.schedule_file)
    runner.closings_path = Path(args.closings_file)
    Scheduler(runner, runner.schedule_path).start()
    server = App((args.host, args.port), runner, Path(args.users_file))
    url = f"http://{args.host}:{server.server_address[1]}/"
    print(f"Aplicativo disponível em {url}")
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
