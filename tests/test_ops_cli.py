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
                body = json.loads(self.rfile.read(length)) if length else None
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
                return self.send_json(404, {"error": "not found", "status": 404})

            do_GET = handle_any
            do_POST = handle_any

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


if __name__ == "__main__":
    unittest.main()
