"""Tests for bin/ops-cli: configuration resolution, long-poll wait, sessions, runs, logs, failures and reset-db."""
import hermetic  # noqa: F401 - must be first
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent


def load_cli():
    path = ROOT / "bin/ops-cli"
    spec = spec_from_loader("ops_cli", SourceFileLoader("ops_cli", str(path)))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OpsCliTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        self.requests = []
        self.poll_calls = 0
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_json(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_any(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                body = (raw if self.headers.get("Content-Type") == "application/gzip" else json.loads(raw)) if raw else None
                parsed = urlsplit(self.path)
                query = parse_qs(parsed.query)
                test.requests.append((self.command, parsed.path, query, body, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != "Bearer ops_test_token_1234":
                    return self.send_json(401, {"error": "unauthorized", "status": 401})
                if self.command == "GET" and parsed.path == "/api/v1/test-sessions/ts-aaaaaaaaaaaa/report":
                    return self.send_json(200, {"session": {}, "report": {"gate": {"verdict": "pass"}}})
                if self.command == "GET" and parsed.path == "/api/v1/test-sessions":
                    return self.send_json(200, {"sessions": [
                        {"id": "ts-aaaaaaaaaaaa", "project": "alpha", "status": "ready", "host": "local", "poisoned": False},
                        {"id": "ts-bbbbbbbbbbbb", "project": "beta", "status": "ready", "host": "test-host.example", "poisoned": True},
                    ]})
                if self.command == "GET" and parsed.path == "/api/v1/test-sessions/ts-aaaaaaaaaaaa":
                    return self.send_json(200, {
                        "session": {"id": "ts-aaaaaaaaaaaa", "project": "alpha", "status": "ready", "host": "local",
                                    "poisoned": True, "poisoned_by": "run-111111111111", "poisoned_reason": "ISOLATED RUN STOPPED"},
                        "runs": [{"id": "run-111111111111", "status": "failed", "summary": {"passed": 2, "failed": 1, "skipped": 0}}],
                    })
                if self.command == "POST" and parsed.path == "/api/v1/runs":
                    return self.send_json(202, {"run": {"id": "run-222222222222", "status": "queued",
                                                        "session": body.get("session"), "shard": body.get("shard")}, "created": True})
                if self.command == "GET" and parsed.path == "/api/v1/runs/run-222222222222":
                    if "wait" in query:
                        test.poll_calls += 1
                        if test.poll_calls == 1:
                            return self.send_json(200, {"run": {"id": "run-222222222222", "status": "running",
                                                                "progress": {"done": 3, "total": 10}}})
                        return self.send_json(200, {"run": {"id": "run-222222222222", "status": "passed",
                                                            "release_gate": "fail", "summary": {"passed": 10, "failed": 0, "flaky": 0, "skipped": 0}}})
                    return self.send_json(200, {"run": {"id": "run-222222222222", "status": "failed", "tests": [
                        {"id": "CART-7", "title": "[CODE] CART-7 pays", "status": "failed", "file": "cart.spec.ts",
                         "line": 12, "error": "Expected 200\nmore detail"},
                    ]}})
                if self.command == "GET" and parsed.path == "/api/v1/runs/run-222222222222/log":
                    offset = int(query.get("offset", ["0"])[0])
                    if offset == 0:
                        return self.send_json(200, {"log": "line 1\n", "offset": 0, "next_offset": 7, "size": 14, "eof": False})
                    return self.send_json(200, {"log": "line 2\n", "offset": 7, "next_offset": 14, "size": 14, "eof": True})
                if self.command == "GET" and parsed.path == "/api/v1/runs/run-222222222222/artifacts/dump.json":
                    raw = b'{"x": 1}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return None
                if self.command == "POST" and parsed.path == "/api/v1/test-sessions/ts-aaaaaaaaaaaa/reset-db":
                    return self.send_json(202, {"session": {"id": "ts-aaaaaaaaaaaa", "status": "ready", "step": "reset-db"}})
                job = {"id": "20261221T000000Z-abcdef", "running": False, "exit": 0, "output": "==> done",
                       "poll": "/api/v1/jobs/20261221T000000Z-abcdef"}
                if self.command == "GET" and parsed.path == "/api/v1/server/ssh-key":
                    return self.send_json(200, {"public_key": "ssh-ed25519 AAAAKey setup@worker", "fingerprint": "SHA256:x"})
                if self.command == "POST" and parsed.path == "/api/v1/projects":
                    return self.send_json(202, {"job": {**job, "running": True, "retry_after": 1, "output": ""}})
                if parsed.path == "/api/v1/projects/alpha/backups/import":
                    return self.send_json(200, {"job": job, "backup": {"environment": "stage", "size_bytes": len(body)}})
                if parsed.path == "/api/v1/projects/alpha/variables":
                    return self.send_json(200, {"variables": [{"key": "DOMAIN", "secured": False}], "created": []})
                if parsed.path == "/api/v1/projects/alpha/pipelines":
                    return self.send_json(200, {"pipeline": {"number": 42, "url": "https://bitbucket.example/42"}})
                if parsed.path in ("/api/v1/runners", "/api/v1/runners/second", "/api/v1/projects/alpha",
                                   "/api/v1/projects/alpha/backup-policy", "/api/v1/test-hosts/check"):
                    return self.send_json(200, {"job": job, "github": [], "bitbucket": [], "hosts": []})
                if parsed.path == "/api/v1/jobs/20261221T000000Z-abcdef" or (
                        parsed.path.startswith("/api/v1/projects/alpha/targets") and self.command in ("POST", "DELETE")):
                    return self.send_json(200, {"job": job, "project": "alpha"})
                return self.send_json(404, {"error": "not found", "status": 404})

            do_GET = handle_any
            do_POST = handle_any
            do_DELETE = handle_any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def run_cli(self, *args, env=None):
        out, err = io.StringIO(), io.StringIO()
        merged = {"OPS_URL": self.base_url, "OPS_TOKEN": "ops_test_token_1234", **(env or {})}
        with patch.dict(os.environ, merged, clear=False), patch("sys.stdout", out), patch("sys.stderr", err):
            code = self.cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_project_onboarding_commands_send_the_api_bodies_and_follow_the_job(self):
        code, out, _ = self.run_cli("ssh-key")
        self.assertEqual((code, out), (0, "ssh-ed25519 AAAAKey setup@worker\n"))
        with patch.object(self.cli.time, "sleep"):
            code, out, err = self.run_cli("add-project", "git@bitbucket.org:example-team/alpha-docker.git", "--name", "alpha",
                                          "--target", "local", "--target", "stage=ssh://deploy@stage.example/srv/alpha",
                                          "--check")
        self.assertEqual((code, out), (0, "==> done\n"), err)
        posted = [r for r in self.requests if r[1] == "/api/v1/projects"][-1]
        self.assertEqual(posted[3], {"env_repo": "git@bitbucket.org:example-team/alpha-docker.git", "name": "alpha",
                                     "check": True, "targets": {"all": "local",
                                                                "stage": "ssh://deploy@stage.example/srv/alpha"}})
        self.assertEqual(self.requests[-1][:2], ("GET", "/api/v1/jobs/20261221T000000Z-abcdef"), "the job is followed")
        self.assertEqual(self.run_cli("set-target", "alpha", "stage", "local")[0], 0)
        self.assertEqual(self.requests[-1][:2] + (self.requests[-1][3],),
                         ("POST", "/api/v1/projects/alpha/targets", {"environment": "stage", "target": "local", "check": False}))
        self.assertEqual(self.run_cli("remove-target", "alpha", "stage", "--check")[0], 0)
        self.assertEqual(self.requests[-1][:2] + (self.requests[-1][3],),
                         ("DELETE", "/api/v1/projects/alpha/targets/stage", {"check": True}))
        with tempfile.TemporaryDirectory() as work:
            dump = Path(work) / "stage.sql.gz"
            dump.write_bytes(b"\x1f\x8bdump")
            self.assertEqual(self.run_cli("backup-import", "alpha", str(dump), "--env", "stage", "--check")[0], 0)
        method, path, query, body, _ = self.requests[-1]
        self.assertEqual((method, path, query, body),
                         ("POST", "/api/v1/projects/alpha/backups/import", {"environment": ["stage"], "check": ["1"]},
                          b"\x1f\x8bdump"))
        code, out, _ = self.run_cli("--json", "job", "20261221T000000Z-abcdef")
        self.assertEqual((code, json.loads(out)["project"]), (0, "alpha"))

    def test_management_commands_send_the_api_bodies(self):
        with patch("sys.stdin", io.StringIO("the dialog text")):
            self.assertEqual(self.run_cli("add-runner", "--name", "second", "--check")[0], 0)
        self.assertEqual(self.requests[-1][:2] + (self.requests[-1][3],), ("POST", "/api/v1/runners", {
            "provider": "bitbucket", "dialog": "the dialog text", "name": "second", "check": True}))
        self.assertEqual(self.run_cli("remove-runner", "second")[0], 0)
        self.assertEqual(self.requests[-1][:2] + (self.requests[-1][3],), ("DELETE", "/api/v1/runners/second", {"check": False}))
        self.assertEqual(self.run_cli("backup-policy", "alpha", "prod", "--db-short", "daily", "--db-full", "weekly",
                                      "--files", "off")[0], 0)
        self.assertEqual(self.requests[-1][3], {"environment": "prod", "db-short": "daily", "db-full": "weekly",
                                                "files": "off", "check": False})
        self.assertEqual(self.run_cli("remove-project", "alpha", "--confirm", "alpha", "--with-backups")[0], 0)
        self.assertEqual(self.requests[-1][:2] + (self.requests[-1][3],),
                         ("DELETE", "/api/v1/projects/alpha", {"confirm": "alpha", "with_backups": True, "check": False}))
        self.assertEqual(self.run_cli("check-hosts", "--project", "alpha")[0], 0)
        self.assertEqual(self.requests[-1][:3], ("GET", "/api/v1/test-hosts/check", {"project": ["alpha"]}))
        self.assertEqual(self.run_cli("runners")[0], 0)
        with patch("sys.stdin", io.StringIO("s3cret\n")):
            self.assertEqual(self.run_cli("set-variable", "alpha", "DATABASE_PASSWORD", "--env", "stage")[0], 0)
        self.assertEqual(self.requests[-1][3], {"variables": {"DATABASE_PASSWORD": {"value": "s3cret", "secured": True}},
                                                "check": False, "environment": "stage"})
        code, out, _ = self.run_cli("variables", "alpha")
        self.assertEqual((code, out), (0, "DOMAIN\n"))
        code, out, _ = self.run_cli("pipeline", "alpha", "deploy-stage", "--ref", "v1.2", "--images", "--var", "CACHE=yes")
        self.assertEqual((code, out), (0, "#42 https://bitbucket.example/42\n"))
        self.assertEqual(self.requests[-1][3], {"pipeline": "deploy-stage", "check": False, "variables": {"CACHE": "yes"},
                                                "ref": "v1.2", "images": True})

    def test_repeated_file_selectors_keep_the_earlier_locations(self):
        code, _, err = self.run_cli("run", "ts-aaaaaaaaaaaa", "--files", "specs/x.spec.ts:1",
                                    "--files", "test-framework/core/y.spec.ts:2")
        self.assertEqual(code, 0, err)
        body = [r[3] for r in self.requests if r[0] == "POST"][-1]
        self.assertEqual(body["files"], ["specs/x.spec.ts:1", "test-framework/core/y.spec.ts:2"])

    def test_preserve_closed_report_without_overwriting_evidence(self):
        with tempfile.TemporaryDirectory() as work:
            args = ("report", "ts-aaaaaaaaaaaa", "--out", str(Path(work) / "base"))
            self.assertEqual(self.run_cli(*args)[0], 0)
            report = Path(work) / "base/report.json"
            self.assertEqual(json.loads(report.read_text()), {"gate": {"verdict": "pass"}})
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            self.assertNotEqual(self.run_cli(*args)[0], 0)

    def test_check_selectors_are_forwarded(self):
        code, _, err = self.run_cli("run", "ts-aaaaaaaaaaaa", "--kind", "phpunit", "--module", "alpha", "--case", "A-1")
        self.assertEqual(code, 0, err)
        body = [r[3] for r in self.requests if r[0] == "POST"][-1]
        self.assertEqual((body["kind"], body["module"], body["case"]), ("phpunit", "alpha", "A-1"))

    def test_sessions_status_run_wait_logs_failures_and_reset_db(self):
        code, out, _ = self.run_cli("sessions", "--project", "alpha")
        self.assertEqual(code, 0)
        self.assertIn("ts-aaaaaaaaaaaa", out)
        self.assertNotIn("ts-bbbbbbbbbbbb", out)

        code, out, _ = self.run_cli("status", "ts-aaaaaaaaaaaa")
        self.assertEqual(code, 0)
        self.assertIn("POISONED", out)
        self.assertIn("run-111111111111", out)

        code, out, _ = self.run_cli("run", "ts-aaaaaaaaaaaa", "--grep", "@smoke", "--workers", "auto", "--shard", "1/4")
        self.assertEqual(code, 0)
        self.assertIn("run-222222222222", out)
        posted = [req for req in self.requests if req[0] == "POST" and req[1] == "/api/v1/runs"][-1]
        self.assertEqual(posted[3], {"target": "test", "session": "ts-aaaaaaaaaaaa", "grep": "@smoke",
                                     "workers": "auto", "shard": "1/4"})

        # wait uses ?wait= long-poll without sleep loops.
        code, out, err = self.run_cli("wait", "ts-aaaaaaaaaaaa", "run-222222222222", "--chunk", "30")
        self.assertEqual(code, 0, out + err)
        self.assertIn("run-222222222222: passed", out)
        self.assertIn("Release gate: fail", out)
        self.assertEqual(self.poll_calls, 2)
        wait_reqs = [req for req in self.requests if req[1] == "/api/v1/runs/run-222222222222" and "wait" in req[2]]
        self.assertEqual(len(wait_reqs), 2)
        self.assertEqual(wait_reqs[0][2]["wait"], ["30"])

        code, out, _ = self.run_cli("logs", "ts-aaaaaaaaaaaa", "run-222222222222", "--all")
        self.assertEqual(code, 0)
        self.assertEqual(out, "line 1\nline 2\n")

        code, out, _ = self.run_cli("failures", "ts-aaaaaaaaaaaa", "run-222222222222")
        self.assertEqual(code, 0)
        self.assertIn("[CART-7]", out)
        self.assertIn("Expected 200", out)

        code, out, _ = self.run_cli("reset-db", "ts-aaaaaaaaaaaa")
        self.assertEqual(code, 0)
        self.assertIn("reset-db started", out)

    def test_run_with_a_patch_file_and_artifact_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff = Path(tmp) / "probe.patch"
            diff.write_text("diff --git a/tests/playwright/x b/tests/playwright/x\n", encoding="utf-8")
            code, _, _ = self.run_cli("run", "ts-aaaaaaaaaaaa", "--patch", str(diff))
            self.assertEqual(code, 0)
            posted = [req for req in self.requests if req[0] == "POST" and req[1] == "/api/v1/runs"][-1]
            self.assertEqual(posted[3]["patch"], "diff --git a/tests/playwright/x b/tests/playwright/x\n")

            out_file = Path(tmp) / "saved.json"
            code, out, _ = self.run_cli("artifact", "run-222222222222", "dump.json", "-o", str(out_file))
            self.assertEqual(code, 0)
            self.assertEqual(out_file.read_bytes(), b'{"x": 1}')
            self.assertIn("8 bytes", out)

            code, _, err = self.run_cli("artifact", "run-222222222222", "missing.json", "-o", str(Path(tmp) / "m"))
            self.assertNotEqual(code, 0)
            self.assertIn("HTTP 404", err)
            self.assertFalse((Path(tmp) / "m").exists())

    def test_config_file_fallback_from_ops_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "ops.env"
            cfg.write_text(f'OPS_URL="{self.base_url}"\nOPS_TOKEN=ops_test_token_1234\n')
            env = {k: v for k, v in os.environ.items() if k not in ("OPS_URL", "OPS_TOKEN", "OPS_CONFIG")}
            out = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch("sys.stdout", out):
                code = self.cli.main(["--config", str(cfg), "--json", "sessions"])
            self.assertEqual(code, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(len(data["sessions"]), 2)


class BackupFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = Path(folder.name) / "backup.env"
        config.write_text("BACKUP_SSH=setup@worker.example\n")
        self.args = ["--json", "ensure-db", "alpha", "stage", "--since", "2026-01-02T02:00:00+02:00",
                     "--backup-config", str(config)]
        self.old = "worker-stage-20260101T235959Z.sql.gz 321\n"
        self.new = "fresh-stage-20260102T000005Z.sql.gz 456\n"

    def invoke(self, replies, *extra):
        import subprocess
        out, err = io.StringIO(), io.StringIO()
        calls = []

        def ssh(argv, **kwargs):
            self.assertEqual(argv[0], "ssh")
            self.assertIn("StrictHostKeyChecking=yes", argv)
            self.assertEqual(argv[-2], "setup@worker.example")
            calls.append(argv[-1])
            value = replies[len(calls) - 1]
            if isinstance(value, Exception):
                raise value
            return subprocess.CompletedProcess(argv, 65, "", value[1]) if isinstance(value, tuple) else (
                subprocess.CompletedProcess(argv, 0, value, ""))

        with patch.object(self.cli.subprocess, "run", side_effect=ssh), patch("sys.stdout", out), patch("sys.stderr", err):
            code = self.cli.main(self.args + list(extra))
        return code, calls, out.getvalue(), err.getvalue()

    def test_only_refresh_a_stale_or_missing_backup_and_wait_for_its_name(self):
        code, calls, out, _ = self.invoke([self.new])
        self.assertEqual((code, calls), (0, ["info alpha stage"]))
        self.assertFalse(json.loads(out)["refreshed"])
        self.assertEqual(self.invoke([self.new], "--check")[:2], (0, ["info alpha stage"]))
        for before in (self.old, "alpha-stage-20260102T000010.sql.gz 500\n",
                       (65, "setup-server-backup-pull: no stage backup of alpha yet\n")):
            code, calls, out, _ = self.invoke([before, self.new])
            self.assertEqual((code, calls), (0, ["info alpha stage", "fresh alpha stage"]))
            self.assertEqual(json.loads(out)["created_at"], "2026-01-02T00:00:05Z")
            self.assertTrue(json.loads(out)["refreshed"])

    def test_reject_reused_stale_or_unverifiable_results_without_downloading(self):
        import subprocess
        for value in (self.old, self.new.replace("stage", "prod"), self.new.replace("456", "0"),
                      self.new.replace("fresh", "full"), self.new.replace("20260102", "99990102"),
                      "bad reply", (65, "private"), subprocess.TimeoutExpired("ssh", 1)):
            code, calls, out, err = self.invoke([self.old, value])
            self.assertNotEqual(code, 0)
            self.assertNotIn("private", out + err)
            self.assertEqual(calls, ["info alpha stage", "fresh alpha stage"])
        self.assertEqual(self.invoke([(65, "private")])[:2], (2, ["info alpha stage"]))
        self.assertEqual(self.invoke([self.old], "--check")[:2], (2, ["info alpha stage"]))

    def test_never_send_untrusted_remote_words_or_naive_times(self):
        for i, bad in [(2, "alpha;other"), (3, "../prod"), (5, "2026-01-02T00:00:00")]:
            with patch.object(self, "args", self.args[:i] + [bad] + self.args[i + 1:]):
                self.assertEqual(self.invoke([])[:2], (2, []))


class SessionWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.cli = load_cli()
        self.ids = ["ts-aaaaaaaaaaaa", "ts-bbbbbbbbbbbb"]
        self.sessions = [{
            "id": sid, "project": "alpha", "host": host, "status": "ready", "db": "dataset:dev",
            "env_commit": "a" * 40, "shop_commit": "b" * 40, "tests_commit": "c" * 40,
            "framework_commit": "d" * 40, "setup": {"commit": "e" * 40},
        } for sid, host in zip(self.ids, ["local", "test-host.example"])]
        self.runs = {}
        self.requests = []

    def invoke(self, *args, api=None):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(self.cli, "resolve_connection", return_value=(None, None)), \
                patch.object(self.cli, "api_request", side_effect=api or self.api), \
                patch("sys.stdout", out), patch("sys.stderr", err):
            code = self.cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_wait_keeps_polling_a_terminal_run_that_still_holds_its_slot(self):
        rid = "run-aaaaaaaaaaaa"
        pending = {"run": {"id": rid, "status": "passed", "cleanup_pending": True}}
        ready = {"run": {"id": rid, "status": "passed"}}
        code, out, _ = self.invoke("--json", "wait", rid, api=[(200, pending), (200, ready)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), ready)
        with patch.object(self.cli, "poll_run", return_value=pending):
            code, out, _ = self.invoke("--json", "wait", rid)
        self.assertEqual(code, 2)
        self.assertTrue(json.loads(out)["run"]["cleanup_pending"])

    def test_create_selects_content_without_requesting_a_new_backup(self):
        def api(url, token, method, path, body=None, **kwargs):
            self.requests.append((method, path, body))
            return 202, {"session": self.sessions[0]}
        code, _, err = self.invoke("--json", "create", "alpha", "--db", "backup:stage", "--db-kind", "db", api=api)
        self.assertEqual(code, 0, err)
        (method, path, body), = self.requests
        self.assertEqual((method, path, body["db"], body["db_kind"]), ("POST", "/test-sessions", "backup:stage", "db"))

    def test_create_requires_server_confirmation_of_the_requested_reversal(self):
        base, fix, tree = "a" * 40, "b" * 40, "c" * 40
        args = ("--json", "create", "alpha", "--shop-ref", base, "--shop-revert", fix)

        def accept(url, token, method, path, body=None, **kwargs):
            self.assertEqual((body["shop_ref"], body["shop_revert"]), (base, fix))
            return 202, {"session": dict(self.sessions[0], shop_ref=base, shop_revert=fix, shop_tree=tree, shop_commit=None)}

        self.assertEqual(self.invoke(*args, api=accept)[0], 0)
        for override in ({}, {"shop_revert": fix, "shop_ref": base}, {"shop_ref": base, "shop_revert": tree}):
            code, _, error = self.invoke(*args, api=[(202, {"session": dict(self.sessions[0], **override)})])
            self.assertNotEqual(code, 0)
            self.assertIn("shop_revert", error)

    def test_create_wait_polls_pending_memory_and_preserves_create_result(self):
        session = self.sessions[0]
        responses = [(202, {"session": dict(session, status="pending_memory"), "created": True}),
                     (200, {"session": dict(session, status="creating")}),
                     (200, {"session": session, "runs": []})]

        def respond(url, token, method, path, body=None, timeout=None):
            self.requests.append((method, path, body))
            return responses.pop(0)

        with patch.object(self.cli.time, "sleep"):
            code, out, err = self.invoke("--json", "create", "alpha", "--db", "dataset:dev", "--env-ref", "main",
                                         "--shop-ref", "beta", "--ttl-minutes", "90", "--client-run-id", "demo-1",
                                         "--memory-mb", "6000", "--mock-memory-mb", "1536", "--wait-for-memory", "--wait", api=respond)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), {"session": session, "created": True})
        self.assertEqual(self.requests, [("POST", "/test-sessions", {"project": "alpha", "db": "dataset:dev",
                                         "env_ref": "main", "shop_ref": "beta", "ttl_minutes": 90,
                                         "client_run_id": "demo-1", "wait_for_memory": True, "memory_mb": 6000,
                                         "mock_memory_mb": 1536}),
                                        ("GET", f"/test-sessions/{self.ids[0]}", None),
                                        ("GET", f"/test-sessions/{self.ids[0]}", None)])

    def test_session_wait_retries_only_the_status_read_after_a_bad_gateway(self):
        for command, sid, state, final in (("create", "alpha", "creating", "ready"),
                                            ("destroy", self.ids[0], "destroying", "destroyed")):
            methods = []
            def reply(url, token, method, path, **kwargs):
                methods.append(method)
                if len(methods) == 2:
                    raise self.cli.ApiError(502, "gateway unavailable")
                return 200, {"session": dict(self.sessions[0], status=state if len(methods) == 1 else final)}
            with patch.object(self.cli.time, "sleep"):
                code, out, _ = self.invoke("--json", command, sid, "--wait", api=reply)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["session"]["status"], final)
            self.assertEqual(methods, ["POST" if command == "create" else "DELETE", "GET", "GET"])

    def test_create_keys_are_unique_and_wait_does_not_destroy_on_failure_or_timeout(self):
        def respond(url, token, method, path, body=None):
            self.requests.append((method, body))
            return 202, {"session": dict(self.sessions[0], status="creating" if len(self.requests) == 1 else "failed")}

        code, out, err = self.invoke("create", "alpha", "--wait", "--timeout", "0", api=respond)
        self.assertEqual(code, 2)
        self.assertIn(self.ids[0], out)
        self.assertIn("Timed out", err)
        self.assertEqual(self.invoke("create", "alpha", "--wait", api=respond)[0], 1)
        self.assertEqual([method for method, _ in self.requests], ["POST", "POST"])
        self.assertEqual(len({body["client_run_id"] for _, body in self.requests}), 2)
        self.assertEqual(set(self.requests[0][1]), {"project", "client_run_id"})

    def test_destroy_wait_uses_only_the_named_session(self):
        def respond(url, token, method, path, body=None, timeout=None):
            self.requests.append((method, path, body))
            return 202, {"session": dict(self.sessions[0], status="destroying" if method == "DELETE" else "destroyed")}

        with patch.object(self.cli.time, "sleep"):
            code, out, err = self.invoke("destroy", self.ids[0], "--wait", api=respond)
        self.assertEqual(code, 0, err)
        self.assertIn("destroyed", out)
        self.assertEqual(self.requests, [(method, f"/test-sessions/{self.ids[0]}", None) for method in ("DELETE", "GET")])

    def api(self, url, token, method, path, body=None, query=None, timeout=None):
        self.requests.append((method, path, body))
        if (method, path) == ("GET", "/test-sessions"):
            return 200, {"sessions": self.sessions}
        if (method, path) == ("POST", "/runs"):
            session = self.sessions[self.ids.index(body["session"])]
            rid = "run-" + session["id"][3:]
            commits = {"env": "a" * 40, "shop": "b" * 40, "specs": "c" * 40, "framework": "d" * 40, "setup": "e" * 40}
            if body.get("tests_ref"):
                commits["framework"] = "1" * 40
            if body.get("specs_ref"):
                commits["specs"] = "2" * 40
            self.runs[rid] = {
                **body, "id": rid, "host": session["host"], "project": "alpha", "kind": "run", "test_kind": "e2e",
                "status": "passed", "executed": True, "release_gate": "fail", "env_commit": commits["env"],
                "shop_commit": commits["shop"], "tests_commit": commits["framework"] if body.get("tests_ref") else "c" * 40,
                "specs_commit": commits["specs"], "summary": {"passed": 1},
                "shard_evidence": {"shard": body["shard"], "complete": True, "passed": True, "not_applicable": False,
                                   "results": 1, "commits": commits, "selection": "e" * 64, "case_hashes": [rid[-1] * 32]},
            }
            return 202, {"run": {"id": rid, "status": "queued"}, "created": True}
        self.assertEqual(method, "GET")
        self.assertIn("wait", query)
        return 200, {"run": self.runs[path.split("/")[-1]]}

    def test_parallel_runs_and_waits_concurrently_without_merging_release_gates(self):
        both_started, both_polling = threading.Barrier(2, timeout=5), threading.Barrier(2, timeout=5)

        def overlap(url, token, method, path, **kwargs):
            if method == "POST":
                both_started.wait()
            elif path.startswith("/runs/"):
                both_polling.wait()
            return self.api(url, token, method, path, **kwargs)

        code, out, err = self.invoke("--json", "parallel", *reversed(self.ids), "--workers", "2",
                                     "--files", "specs/x.spec.ts", "--projects", "candidate",
                                     "--tests-ref", "beta", "--specs-ref", "main", api=overlap)
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertTrue(result["all_passed"])
        self.assertIsNone(result["release_gate"])
        self.assertEqual([row["release_gate"] for row in result["shards"]], ["fail", "fail"])
        keys = set()
        for index, row in enumerate(result["shards"], 1):
            keys.add(row["client_run_id"])
            self.assertEqual(self.runs[row["id"]]["session"], self.ids[-index])
            body = next(body for method, _, body in self.requests if method == "POST" and body["session"] == row["session"])
            self.assertEqual(body, {"target": "test", "session": self.ids[-index], "shard": f"{index}/2",
                                    "client_run_id": row["client_run_id"], "workers": 2, "report": "add",
                                    "files": ["specs/x.spec.ts"], "projects": ["candidate"],
                                    "tests_ref": "beta", "specs_ref": "main"})
        self.assertEqual(len(keys), 2)

    def test_parallel_validates_every_session_before_any_post(self):
        other = self.sessions[1]
        for change in ({"project": "beta"}, {"host": "local"}, {"status": "creating"}, {"poisoned": True},
                       {"active_run": "run-aaaaaaaaaaaa"}, {"queue": {"queued": 1}}, {"step": "reset-db"},
                       {"db": "dataset:beta"}, {"db_backup": {"file": "beta"}}, {"media": {"present": True}},
                       {"tests_commit": "1" * 40},
                       {"shop_commit": "2" * 40}, {"framework_commit": None}, {"setup": {"commit": "3" * 40}}):
            with self.subTest(change=change):
                self.sessions[1] = {**other, **change}
                self.assertNotEqual(self.invoke("parallel", *self.ids)[0], 0)
        for ids in ((self.ids[0],), (self.ids[0], self.ids[0])):
            self.assertNotEqual(self.invoke("parallel", *ids)[0], 0)
        self.assertTrue(all(method == "GET" for method, _, _ in self.requests))

    def test_parallel_preserves_sibling_when_submission_fails(self):
        def refuse(url, token, method, path, **kwargs):
            if method == "POST" and kwargs["body"]["session"] == self.ids[0]:
                raise self.cli.ApiError(409, "queue full")
            return self.api(url, token, method, path, **kwargs)

        code, out, _ = self.invoke("--json", "parallel", *self.ids, "--report", "new", api=refuse)
        self.assertEqual(code, 1)
        result = json.loads(out)
        self.assertFalse(result["all_passed"])
        self.assertEqual(result["shards"][0]["error"], "queue full")
        self.assertEqual(result["shards"][1]["status"], "passed")
        self.assertEqual(next(iter(self.runs.values()))["report"], "new")
        self.assertFalse(any(method == "DELETE" for method, _, _ in self.requests))

    def test_a_transport_failure_after_submission_keeps_both_ids_and_the_sibling_result(self):
        def partial(url, token, method, path, **kwargs):
            if method == "GET" and path.endswith("run-aaaaaaaaaaaa"):
                raise problem
            return self.api(url, token, method, path, **kwargs)

        for problem in (TimeoutError("timeout"), self.cli.http.client.IncompleteRead(b""),
                        json.JSONDecodeError("invalid", "", 0)):
            code, out, _ = self.invoke("--json", "parallel", *self.ids, api=partial)
            self.assertEqual(code, 1)
            rows = json.loads(out)["shards"]
            self.assertEqual([row["id"] for row in rows], ["run-aaaaaaaaaaaa", "run-bbbbbbbbbbbb"])
            self.assertTrue(rows[0]["error"])
            self.assertEqual(rows[1]["status"], "passed")

    def test_local_timeout_keeps_the_accepted_run_ids_and_reports_no_combined_gate(self):
        def partial(url, token, rid, timeout, quiet):
            return {"run": {"id": rid, "status": "running"} if rid.endswith("a") else self.runs[rid]}

        with patch.object(self.cli, "poll_run", side_effect=partial):
            code, out, _ = self.invoke("parallel", *self.ids, "--timeout", "1")
        self.assertEqual(code, 2)
        self.assertIn("timed out waiting for run-aaaaaaaaaaaa", out)
        self.assertIn("run-bbbbbbbbbbbb  passed", out)
        self.assertIn("No combined release gate", out)
        self.assertNotIn("All shards passed", out)
        self.assertEqual(sum(method == "POST" for method, _, _ in self.requests), 2)

    def test_parallel_requires_all_parts_on_matching_revisions_and_some_execution(self):
        def altered(url, token, method, path, **kwargs):
            status, data = self.api(url, token, method, path, **kwargs)
            if method == "GET" and path.startswith("/runs/"):
                run = data["run"]
                if mode == "none executed" or (mode == "inapplicable" and run["shard"] == "1/2"):
                    run.update(executed=False, summary={"skipped": 1})
                    run["shard_evidence"]["not_applicable"] = True
                elif run["shard"] == "2/2":
                    if mode == "different revision":
                        run["specs_commit"] = run["shard_evidence"]["commits"]["specs"] = "3" * 40
                    elif mode == "missing evidence":
                        del run["shard_evidence"]
                    elif mode == "incomplete":
                        run["shard_evidence"]["complete"] = False
                    elif mode == "wrong shard":
                        run["shard_evidence"]["shard"] = "1/2"
                    elif mode == "overlap":
                        run["shard_evidence"]["case_hashes"] = ["a" * 32]
                    elif mode == "other selection":
                        run["shard_evidence"]["selection"] = "2" * 64
                    elif mode == "grep changed":
                        run["grep"] = "unrelated"
                    elif mode == "failed":
                        run.update(status="failed", release_gate="pass")
            return status, data

        for mode in ("none executed", "different revision", "missing evidence", "incomplete", "wrong shard", "failed",
                     "other selection", "grep changed", "overlap", "inapplicable"):
            with self.subTest(mode=mode):
                code, out, _ = self.invoke("--json", "parallel", *self.ids, "--specs-ref", "main", api=altered)
                self.assertEqual(code, 0 if mode == "inapplicable" else 1, out)
                self.assertEqual(json.loads(out)["all_passed"], mode == "inapplicable")


if __name__ == "__main__":
    unittest.main()
