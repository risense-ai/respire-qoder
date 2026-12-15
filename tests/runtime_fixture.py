"""Isolated loopback Runtime contract fixture shared by the hook integration tests."""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hooks"))
import respire as R
from respire_runtime import RuntimeClient

ID = "12345678-1234-1234-1234-123456789012"
PARENT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
LAUNCHER = '''import os, pathlib, runpy, sys
def audit(event, args):
    if event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn'):
        raise SystemExit('hook attempted to launch a process')
    if event == 'socket.connect' and args[1] != ('127.0.0.1', int(os.environ['TEST_PORT'])):
        raise SystemExit('hook attempted an unexpected network connection')
    if event == 'open' and str(args[0]).endswith('agent.json'):
        raise SystemExit('hook attempted to read agent.json')
sys.addaudithook(audit)
sys.path.insert(0, str(pathlib.Path(os.environ['TEST_HOOK']).parent))
sys.argv = [os.environ['TEST_HOOK']] + sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="qoder-runtime-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.health = {"status": "ready", "account_id": "fixture-account",
                       "instance_id": "fixture-instance", "generation": 1,
                       "data_dir": str(self.root), "capabilities": ["auth.handshake.v1"]}
        self.calls = []
        self.memories = {PARENT: {"id": PARENT, "title": "parent", "content": "placement"}}
        self.hits = [{"memory": {"id": ID, "title": "spy", "content": "fact"}, "score": .9}]
        self.due = []
        self.counter = {"count": 0, "threshold": 30}
        self.audit = {key: [] for key in ("orphans", "cycles", "invalid_importance", "duplicate_titles")}
        self.overrides = {}
        self.owner_secret = bytes(range(48))
        case = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def handle_request(self):
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
                auth = self.headers.get("Authorization")
                case.calls.append((self.command, self.path, body, auth))
                path = parsed.path
                if (self.command, path) in case.overrides:
                    status, doc = case.overrides[self.command, path]
                elif path == "/v1/auth/handshake":
                    proof = self.headers.get("X-Respire-Handshake-Proof", "")
                    raw = bytes.fromhex(proof.removeprefix("rhp1_"))
                    expected = hmac.new(case.owner_secret[:32], b"respire-local-owner-proof-v1\0" + raw[:-32], hashlib.sha256).digest()
                    valid = (auth is None and body == {"scopes": ["query-log:read"]}
                             and raw[:16] == case.owner_secret[32:] and hmac.compare_digest(raw[-32:], expected))
                    status, doc = (200, {"access_token": "fixture-owner-lease", "token_type": "Bearer",
                                         "expires_in": 30, "scopes": ["query-log:read"]}) if valid else (401, {})
                elif path == "/v1/query-log":
                    status = 200 if auth == "Bearer fixture-owner-lease" else 401
                    doc = {"items": [], "stats": {"total": 5, "with_adopted": 2,
                            "empty_candidates": 0, "good_total": 2, "bad_total": 0}}
                elif auth != "Bearer fixture-local":
                    status, doc = 401, {}
                elif path == "/v1/health":
                    status, doc = 200, case.health
                elif self.command == "POST" and path == "/v1/memories/recall":
                    status, doc = 200, {"hits": case.hits[:body["top_k"]]}
                elif path == "/v1/reviews/due":
                    status, doc = 200, {"due": case.due}
                elif path == "/v1/organize/resort-status":
                    status, doc = 200, case.counter
                elif path == "/v1/organize/audit":
                    status, doc = 200, case.audit
                elif path == "/v1/models/progress":
                    status, doc = 200, {"active": False}
                elif path == "/v1/prompt":
                    status, doc = 200, {"instructions": "fixture policy"}
                elif path == "/v1/agent-config":
                    status, doc = 200, {"mode": "active"}
                elif path == "/v1/memories/resolve":
                    matches = [key for key in case.memories if key.startswith(parse_qs(parsed.query)["prefix"][0])]
                    status, doc = (200, {"id": matches[0]}) if len(matches) == 1 else (409, {})
                elif self.command == "GET" and path == "/v1/memories":
                    status, doc = 200, {"items": list(case.memories.values())}
                elif self.command == "GET" and path.startswith("/v1/memories/"):
                    doc = case.memories.get(path.rsplit("/", 1)[1])
                    status = 200 if doc is not None else 404
                elif self.command in ("POST", "PATCH") and path.startswith("/v1/memories"):
                    scope = body["expected_scope"]
                    valid = all(scope.get(key) == case.health[key] for key in ("account_id", "instance_id", "generation"))
                    status, doc = (201, dict(body, id=ID)) if valid else (409, {})
                    if valid:
                        case.memories[ID] = doc
                else:
                    status, doc = 404, {}
                encoded = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        runtime_dir = self.root / "runtime"
        runtime_dir.mkdir()
        (runtime_dir / "endpoint.json").write_text(json.dumps({"url": self.url, "instance_id": self.health["instance_id"]}), encoding="utf-8")
        (runtime_dir / "token").write_text("fixture-local", encoding="utf-8")
        credentials = runtime_dir / ".owner-credentials-fixture-instance"
        credentials.mkdir(mode=0o700)
        (credentials / "secret").write_bytes(self.owner_secret)
        (credentials / "secret").chmod(0o600)
        self.config = dict(R.DEFAULTS, store_nudge_every=1, due_check=False, consolidate_check=False, skip_prefixes=["Recap:"])
        self.config_path = self.root / "config.json"
        self.launcher = self.root / "launcher.py"
        self.launcher.write_text(LAUNCHER, encoding="utf-8")
        self.env = {key: value for key, value in os.environ.items()
                    if key.upper() in {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATHEXT", "TEMP", "TMP", "COMSPEC"}}
        self.env.update(RSRS_DATA_DIR=str(self.root), RESPITE_CONFIG=str(self.config_path),
                        QODER_PLUGIN_DATA=str(self.root / "plugin-data"), RESPITE_LOG=str(self.root / "hook.log"),
                        RESPITE_NUDGE_STATE=str(self.root / "counter"), RESPITE_TURN_STATE=str(self.root / "turns"),
                        RESPITE_SELFNOTE_STATE=str(self.root / "selfnote.json"),
                        TEST_HOOK=str(ROOT / "hooks/respire.py"), TEST_PORT=str(self.server.server_port),
                        HOME=str(self.root / "home"), USERPROFILE=str(self.root / "home"),
                        PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def client(self):
        return RuntimeClient(main_data_dir=self.root, env={}, timeouts={"health": 500, "recall": 1000, "write": 1000})

    def invoke(self, *args, data=None):
        self.config_path.write_text(json.dumps(self.config), encoding="utf-8")
        return subprocess.run([sys.executable, str(self.launcher), *args], input=json.dumps(data or {}),
                              capture_output=True, text=True, encoding="utf-8", env=self.env,
                              cwd=self.root, timeout=15)

    def call(self, event="UserPromptSubmit", prompt="store: 42", session="A", active=False):
        result = self.invoke(event, data={"hook_event_name": event, "prompt": prompt,
                            "session_id": session, "stop_hook_active": active})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def events(self):
        path = self.root / "hook.log"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
