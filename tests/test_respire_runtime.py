"""Offline parity tests using test-owned HTTP listeners and temporary profiles."""

import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
from respire_runtime import RuntimeClient, RuntimeError, TIMEOUTS, _local, _request_path, contains_secret


IDENTITY = {"account_id": "test-account", "instance_id": "test-instance", "generation": 4}
LOCAL_TOKEN = "-".join(("fixture", "local", "token"))
LEASE_TOKEN = "-".join(("fixture", "owner", "lease"))


class ClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="respire-plugin-py-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "runtime").mkdir()
        self.calls = []
        self.health = dict(IDENTITY, status="ready", capabilities=["auth.handshake.v1"])
        self.respond = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.handle_request()

            do_POST = do_GET
            do_PATCH = do_GET
            do_DELETE = do_GET

            def handle_request(self):
                text = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                call = {"path": self.path, "method": self.command, "headers": self.headers,
                        "body": json.loads(text) if text else None}
                owner.calls.append(call)

                def reply(value, status=200, headers=None):
                    encoded = json.dumps(value).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(encoded)))
                    for key, item in (headers or {}).items():
                        self.send_header(key, item)
                    self.end_headers()
                    try:
                        self.wfile.write(encoded)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass  # Timeout tests deliberately close their sockets.

                if owner.respond and owner.respond(call, reply, self):
                    return
                reply(owner.health if self.path == "/v1/health" else {"ok": True})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(stop)
        self.port = server.server_port
        self.url = "http://127.0.0.1:{}".format(self.port)

    def file(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def endpoint(self, value=None):
        self.file("runtime/endpoint.json", json.dumps(value or {"url": self.url, "instance_id": IDENTITY["instance_id"]}))

    def client(self, **options):
        return RuntimeClient(**dict({"main_data_dir": self.root, "env": {}}, **options))

    def error(self, code, action):
        with self.assertRaises(RuntimeError) as raised:
            action()
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def test_local_requires_valid_loopback_address(self):
        self.assertFalse(_local("http://127.999.999.999:15169"))
        for host in ("localhost", "127.0.0.1", "127.1.2.3", "[::1]"):
            with self.subTest(host=host):
                self.assertTrue(_local("http://{}:15169".format(host)))
        for host in ("192.168.1.1", "[2001:db8::1]", "example.com"):
            with self.subTest(host=host):
                self.assertFalse(_local("http://{}:15169".format(host)))

    def test_discovery_endpoint_and_file_bearer(self):
        self.endpoint()
        self.file("runtime/token", LOCAL_TOKEN + "\n")
        self.file("runtime.json", "not endpoint metadata")
        client = self.client(env={"RSRS_RPC_PORT": "1"}).connect()
        client.recall({"query": "ordinary text"})
        self.assertEqual(client.url, self.url)
        self.assertEqual([c["path"] for c in self.calls], ["/v1/health", "/v1/memories/recall"])
        self.assertTrue(all(c["headers"]["Authorization"] == "Bearer " + LOCAL_TOKEN for c in self.calls))
        self.assertEqual(self.calls[-1]["body"], {"query": "ordinary text"})

    def test_env_bearer_and_unreachable_endpoint(self):
        self.file("runtime/token", LOCAL_TOKEN)
        self.file("runtime.json", json.dumps({"url": "http://127.0.0.1:1"}))
        options = {"env": {"RSRS_RPC_PORT": str(self.port), "RSRS_RPC_TOKEN": "environment-token"}}
        self.client(**options).connect()
        self.endpoint({"url": "http://127.0.0.1:1"})
        self.client(**options).connect()
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(c["headers"]["Authorization"] == "Bearer environment-token" for c in self.calls))

    def test_default_port_without_touching_live_runtime(self):
        with patch.object(RuntimeClient, "_send", return_value=self.health) as send:
            self.client().connect()
        self.assertEqual(send.call_args.args[0], "http://127.0.0.1:15169")

    def test_port_80_normalization_matches_js(self):
        for options in ({"port": 80}, {"env": {"RSRS_RPC_PORT": "80"}}):
            with self.subTest(options=options):
                with patch.object(RuntimeClient, "_send", return_value=self.health) as send:
                    client = self.client(**options).connect()
                    client.recall({"query": "ordinary"})
                self.assertEqual(client.url, "http://127.0.0.1")
                self.assertEqual(len(send.call_args_list), 2)
                self.assertTrue(all(call.args[0] == client.url for call in send.call_args_list))

    def test_endpoint_urls_reject_empty_userinfo(self):
        for url in ("http://@127.0.0.1:1", "http://:@127.0.0.1:1",
                    "http:///@127.0.0.1:1", "http:///:@127.0.0.1:1"):
            with self.subTest(url=url):
                self.error("invalid_url", lambda: self.client(url=url))
                self.endpoint({"url": url})
                self.error("invalid_url", lambda: self.client().connect())
        self.assertEqual(self.calls, [])

    def test_explicit_targets_isolate_credentials_even_on_loopback(self):
        self.file("runtime/endpoint.json", "invalid JSON")
        self.file("runtime/token", LOCAL_TOKEN)
        options = {"env": {"RSRS_RPC_TOKEN": "environment-token", "RSRS_RPC_PORT": "1"}}
        self.client(url=self.url, token="remote-token", **options).connect()
        self.client(port=self.port, **options).connect()
        self.assertEqual(self.calls[0]["headers"]["Authorization"], "Bearer remote-token")
        self.assertIsNone(self.calls[1]["headers"].get("Authorization"))
        self.error("owner_required", lambda: self.client(url=self.url).query_log())
        self.assertTrue(all(c["path"] == "/v1/health" for c in self.calls))

    def test_endpoint_failures_are_not_hidden(self):
        options = {"env": {"RSRS_RPC_PORT": str(self.port)}}
        self.file("runtime/endpoint.json", "{")
        with self.assertRaises(ValueError):
            self.client(**options).connect()
        self.endpoint({"url": "https://example.invalid"})
        self.error("invalid_endpoint", lambda: self.client(**options).connect())
        self.assertEqual(len(self.calls), 0)
        self.endpoint({"url": self.url, "instance_id": "stale"})
        self.error("endpoint_mismatch", lambda: self.client(**options).connect())
        self.endpoint()
        self.respond = lambda call, reply, handler: (reply({}, 401), True)[1]
        error = self.error("http_error", lambda: self.client(**options).connect())
        self.assertEqual(error.status, 401)
        self.assertEqual(len(self.calls), 2)

    def test_scope_guard_and_large_unicode_write(self):
        self.endpoint()
        client = self.client()
        payload = {"content": "Unicode: \u4f60\u597d " + "x" * 110000, "operation_id": "op-1"}
        client.write(payload)
        self.assertEqual(self.calls[-1]["body"], dict(payload, expected_scope=IDENTITY))
        self.assertNotIn("expected_scope", payload)
        self.health["generation"] += 1
        self.error("scope_mismatch", lambda: client.write({"content": "next"}))
        self.error("scope_mismatch", lambda: client.write({"expected_scope": self.health, "content": "repin"}))
        self.assertEqual(sum(c["method"] == "POST" for c in self.calls), 1)

    def test_explicit_and_unavailable_scope(self):
        self.endpoint()
        self.error("scope_mismatch", lambda: self.client(expected_scope=dict(IDENTITY, generation=8)).connect())
        client = self.client(expected_scope=IDENTITY).connect()
        self.error("scope_mismatch", lambda: client.write({"expected_scope": dict(IDENTITY, account_id="other")}))
        del self.health["account_id"]
        self.error("scope_unavailable", lambda: self.client().write({"content": "data"}))
        self.assertTrue(all(c["method"] == "GET" for c in self.calls))

    def test_non_object_expected_scopes_reject_writes_before_submission(self):
        client = self.client(url=self.url).connect()
        for scope in (None, [], [IDENTITY], "", "invalid", 0, 1, False, True):
            with self.subTest(scope=scope):
                self.error("scope_unavailable", lambda: client.write({"content": "ordinary", "expected_scope": scope}))
                self.assertEqual(len(self.calls), 1)

    def test_optional_scope_fields(self):
        scope = dict(IDENTITY, space_id="test-space", data_dir="/test/profile")
        self.health.update(scope)
        for options in ({"expected_scope": scope}, {}):
            client = self.client(url=self.url, **options)
            client.write({"content": "from options or health"})
            self.assertEqual(self.calls[-1]["body"]["expected_scope"], scope)
            client.write({"content": "from payload", "expected_scope": scope})
            self.assertEqual(self.calls[-1]["body"]["expected_scope"], scope)
            client.write({"content": "partial scope", "expected_scope": IDENTITY})
            self.assertEqual(self.calls[-1]["body"]["expected_scope"], scope)
            for key in ("space_id", "data_dir"):
                self.error("scope_mismatch", lambda: client.write({"expected_scope": dict(scope, **{key: "other"})}))
                self.health[key] = "changed"
                self.error("scope_mismatch", lambda: client.write({"expected_scope": IDENTITY}))
                self.health[key] = scope[key]
        for key in ("space_id", "data_dir"):
            self.error("scope_mismatch", lambda: self.client(url=self.url, expected_scope=dict(scope, **{key: "other"})).connect())
            client = self.client(url=self.url, expected_scope=scope).connect()
            self.health[key] = "changed"
            self.error("scope_mismatch", lambda: client.write({"content": "stale"}))
            self.health[key] = scope[key]
        self.assertEqual(sum(c["method"] == "POST" for c in self.calls), 6)
        del self.health["space_id"]
        self.health["active_space_id"] = "active-space"
        client = self.client(url=self.url, expected_scope=scope)
        client.write({"content": "explicit space", "space_id": scope["space_id"], "expected_scope": IDENTITY})
        self.assertEqual(self.calls[-1]["body"]["expected_scope"], scope)
        self.error("scope_mismatch", lambda: client.write({"expected_scope": dict(scope, space_id="other")}))

    def test_query_log_mark_and_diary_search(self):
        def respond(call, reply, handler):
            if call["path"] == "/v1/query-log/mark":
                reply({}, 200 if set(call["body"]) <= {"request_id", "ids", "good", "source", "space_id"} else 400)
                return True
        self.respond = respond
        client = self.client(url=self.url)
        payload = {"request_id": "00000000-0000-4000-8000-000000000001",
                   "ids": ["memory-1"], "good": True, "source": "model", "space_id": "test-space"}
        client.request("POST", "/v1/query-log/mark", payload)
        self.assertEqual(self.calls[-1]["body"], payload)
        client.request("GET", "/v1/diary/search?query=ordinary")
        self.assertEqual(self.calls[-1]["method"], "GET")
        self.assertIsNone(self.calls[-1]["body"])

    def test_invalid_paths_precede_discovery(self):
        self.file("runtime/endpoint.json", "invalid discovery must not be read")
        for path in ("https://example.invalid/v1/memories", "//example.invalid/v1/memories",
                     "/v1/./memories", "/v1/../../other", "/v1/escape#fragment",
                     "/v1/../auth/handshake", "/v1/\\other"):
            self.error("invalid_path", lambda: self.client().request("POST", path, {"content": "ordinary"}))
        self.assertEqual(self.calls, [])

    def test_request_path_preserves_resolve_query(self):
        path = "/v1/memories/resolve?prefix=abc%20%26%2F%3F"
        self.assertEqual(_request_path(path), path)
        self.client(url=self.url).resolve("abc &/?")
        self.assertEqual(self.calls[-1]["path"], path)

    def test_transport_errors_preserve_causes(self):
        for cause in (OSError("fixture connection failed"), http.client.HTTPException("fixture protocol failed"),
                      TimeoutError("fixture deadline")):
            with patch("http.client.HTTPConnection.connect", side_effect=cause):
                code = "timeout" if isinstance(cause, TimeoutError) else "transport_error"
                error = self.error(code, lambda: self.client(url=self.url).connect())
            self.assertIs(error.__cause__, cause)

    def test_secret_preflight_precedes_discovery(self):
        credential = "sk-" + "a" * 24
        for value in (credential, {"api_key": "synthetic-value"}, ["-----BEGIN " + "PRIVATE KEY-----"],
                      "api_key=synthetic-value", {"nested": {"content": "Bearer fixture-credential"}}):
            self.assertTrue(contains_secret(value))
            error = self.error("contains_secret", lambda: self.client().write({"content": value}))
            self.assertNotIn(credential, str(error))
        self.assertFalse(contains_secret({"content": "ordinary note", "operation_id": "op-1", "secret": None}))
        self.assertTrue(contains_secret(({"api_key": "fixture"},)))
        self.error("contains_secret", lambda: self.client().write({"content": ({"api_key": "fixture"},)}))
        for text in ("token=x", "RSRS_RPC_TOKEN=x", "https://user:fixture@example.invalid",
                     "xoxb-" + "a" * 16, "\u5bc6\u7801\uFF1Ax"):
            self.assertTrue(contains_secret(text))
        self.assertEqual(self.calls, [])

    def test_resolve_receipt_and_http_errors(self):
        def respond(call, reply, handler):
            if "prefix=ambiguous" in call["path"]:
                reply({}, 409)
                return True
            if "/receipts/missing" in call["path"]:
                reply({}, 404)
                return True
        self.respond = respond
        client = self.client(url=self.url)
        client.resolve("abc &/?")
        client.receipt("op/with space")
        self.assertEqual(self.calls[1]["path"], "/v1/memories/resolve?prefix=abc%20%26%2F%3F")
        self.assertEqual(self.calls[2]["path"], "/v1/memories/receipts/op%2Fwith%20space")
        self.assertEqual(self.error("http_error", lambda: client.resolve("ambiguous")).status, 409)
        self.assertEqual(self.error("http_error", lambda: client.receipt("missing")).status, 404)

    def test_owner_proof_and_scoped_query_log(self):
        secret = bytes(range(48))
        proofs = []
        invalid_lease = False

        def respond(call, reply, handler):
            if call["path"] == "/v1/auth/handshake":
                self.assertIsNone(call["headers"].get("Authorization"))
                self.assertEqual(call["body"], {"scopes": ["query-log:read"]})
                proof = call["headers"]["X-Respire-Handshake-Proof"]
                self.assertRegex(proof, r"^rhp1_[a-f0-9]{146}$")
                raw = bytes.fromhex(proof[5:])
                self.assertEqual(raw[:16], secret[32:])
                self.assertLess(abs(time.time() * 1000 - int.from_bytes(raw[16:24], "big")), 5000)
                self.assertEqual(raw[40], 8)
                self.assertEqual(raw[41:], hmac.new(secret[:32], b"respire-local-owner-proof-v1\0" + raw[:41], hashlib.sha256).digest())
                proofs.append(proof)
                reply({"access_token": 123} if invalid_lease else
                      {"access_token": LEASE_TOKEN, "token_type": "Bearer", "expires_in": 30, "scopes": ["query-log:read"]})
                return True
            if call["path"] == "/v1/query-log":
                self.assertEqual(call["headers"]["Authorization"], "Bearer " + LEASE_TOKEN)
                self.assertIsNone(call["headers"].get("X-Respire-Handshake-Proof"))
        self.respond = respond
        self.endpoint()
        self.file("runtime/token", LOCAL_TOKEN)
        directory = self.root / "runtime" / (".owner-credentials-" + IDENTITY["instance_id"])
        directory.mkdir(mode=0o700)
        path = directory / "secret"
        path.write_bytes(secret)
        path.chmod(0o600)
        client = self.client()
        client.query_log()
        client.query_log()
        self.assertEqual(len(set(proofs)), 2)
        invalid_lease = True
        self.error("invalid_lease", client.query_log)
        self.assertEqual(sum(c["path"] == "/v1/query-log" for c in self.calls), 2)
        invalid_lease = False
        if os.name != "nt":
            path.chmod(0o644)
            self.error("owner_permissions", client.query_log)

    def test_missing_owner_capability_has_no_bearer_fallback(self):
        self.endpoint()
        self.health["capabilities"] = []
        self.error("owner_unavailable", self.client().query_log)
        self.assertTrue(all(c["path"] == "/v1/health" for c in self.calls))

    def test_timeout_tiers(self):
        self.assertEqual(TIMEOUTS, {"health": 3000, "recall": 18000, "write": 60000})
        slow_health = False

        def respond(call, reply, handler):
            if call["path"] != "/v1/health" or slow_health:
                time.sleep(0.1)
                reply({"ok": True})
                return True
        self.respond = respond
        options = {"url": self.url, "timeouts": {"health": 50, "recall": 50, "write": 500}}
        client = self.client(**options).connect()
        self.error("timeout", lambda: client.recall({"query": "text"}))
        client.candidates({"content": "text"})
        client.write({"content": "text"})
        slow_health = True
        self.error("timeout", lambda: self.client(**options).connect())

    def test_slow_response_headers_obey_the_whole_deadline(self):
        def respond(call, reply, handler):
            if call["path"] != "/v1/slow-headers":
                return
            try:
                handler.connection.sendall(b"HTTP/1.1 200 OK\r\nX-Fixture: ")
                for _ in range(20):
                    time.sleep(0.025)
                    handler.connection.sendall(b"x")
                handler.connection.sendall(b"\r\nContent-Length: 2\r\n\r\n{}")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return True
        self.respond = respond
        client = self.client(url=self.url, timeouts={"recall": 80}).connect()
        started = time.monotonic()
        self.error("timeout", lambda: client.request("GET", "/v1/slow-headers"))
        self.assertLess(time.monotonic() - started, 0.35)

    def test_endpoint_redirect_stops_discovery(self):
        self.endpoint()
        self.respond = lambda call, reply, handler: (reply({}, 302, {"Location": self.url + "/v1/health"}), True)[1]
        error = self.error("http_error", lambda: self.client(env={"RSRS_RPC_PORT": str(self.port)}).connect())
        self.assertEqual(error.status, 302)
        self.assertEqual(len(self.calls), 1)

    def test_redirects_json_and_path_errors(self):
        def respond(call, reply, handler):
            if call["path"] == "/v1/redirect":
                reply({}, 302, {"Location": self.url + "/v1/must-not-follow"})
                return True
            if call["path"] == "/v1/bad-json":
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(b"{")
                return True
        self.respond = respond
        client = self.client(url=self.url, token=LOCAL_TOKEN)
        self.assertEqual(self.error("http_error", lambda: client.request("GET", "/v1/redirect")).status, 302)
        self.assertFalse(any(c["path"] == "/v1/must-not-follow" for c in self.calls))
        self.error("invalid_json", lambda: client.request("GET", "/v1/bad-json"))
        for path in ("https://example.invalid/v1/memories", "/v1/../../other", "/v1/escape#fragment"):
            self.error("invalid_path", lambda: client.request("GET", path))
        self.error("invalid_port", lambda: self.client(port=0))
        self.error("invalid_target", lambda: self.client(url=self.url, port=self.port))
        self.error("invalid_url", lambda: self.client(url="https://user:synthetic@example.invalid"))

    def test_empty_delete_verifies_scope_without_body(self):
        def respond(call, reply, handler):
            if call["method"] == "DELETE" and call["path"] == "/v1/memories/00000000-0000-0000-0000-000000000001":
                handler.send_response(204)
                handler.end_headers()
                return True
        self.respond = respond
        client = self.client(url=self.url, token=LOCAL_TOKEN)
        self.assertIsNone(client.request("DELETE", "/v1/memories/00000000-0000-0000-0000-000000000001"))
        del_call = next(c for c in self.calls if c["method"] == "DELETE")
        self.assertIsNone(del_call["body"])

    def test_422_and_503_problem_details_and_m18_rules(self):
        from pathlib import Path
        import sys
        hooks_dir = str(Path(__file__).resolve().parents[1] / "hooks")
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import respire_runtime
        from respire import RULES
        for phrase in ("candidate_review_required", "exact_revision", "index_pending", "【Cause】", "【Action】", "【Result】", "query-log/mark"):
            self.assertIn(phrase, RULES)

        def respond(call, reply, handler):
            if call["method"] == "POST" and call["path"] == "/v1/memories":
                reply({"code": "candidate_review_required", "detail": "review candidates"}, 422)
                return True
        self.respond = respond
        client = self.client(url=self.url, token=LOCAL_TOKEN)
        with self.assertRaises(respire_runtime.RuntimeError) as ctx:
            client.write({"content": "x", "importance": "trivial"})
        self.assertEqual(ctx.exception.code, "candidate_review_required")
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.problem["code"], "candidate_review_required")


if __name__ == "__main__":
    unittest.main()
