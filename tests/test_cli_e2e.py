"""End-to-end pure-stdlib (-I -S) subprocess tests for YepGo CLI."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "src" / "amani_cli.py"


class StandaloneCliE2ETests(unittest.TestCase):
    def test_providers_and_run_with_tools_in_pure_stdlib(self):
        actions = [
            ("read_project_file", {"path": "hello.py"}),
            ("call_project_tool", {"name": "apply_project_patch", "arguments": {
                "patch": "--- a/hello.py\n+++ b/hello.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 42\n"
            }}),
        ]

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if actions:
                    name, args = actions.pop(0)
                    msg = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": f"c_{len(actions)}", "index": 0, "type": "function",
                         "function": {"name": name, "arguments": json.dumps(args)}}
                    ]}
                    finish = "tool_calls"
                else:
                    msg = {"role": "assistant", "content": "PATCHED_OK"}
                    finish = "stop"
                chunk = json.dumps({"id": "m1", "model": body["model"],
                                    "choices": [{"index": 0, "delta": msg, "finish_reason": finish}],
                                    "usage": {"prompt_tokens": 40, "completion_tokens": 6, "prompt_cache_hit_tokens": 32}})
                out = f"data: {chunk}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            (proj / "hello.py").write_text("VALUE = 1\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if k.upper() in {
                "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "SYSTEMDRIVE", "HOME",
            }}
            env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", HOME=tmp, USERPROFILE=tmp,
                       APPDATA=tmp, LOCALAPPDATA=tmp, YEPGO_API_KEY="sk-e2e-test-key")
            kwargs = dict(cwd=proj, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            p_prov = subprocess.run([sys.executable, "-I", "-S", "-B", "-X", "utf8", str(CLI_SCRIPT), "providers", "--json"], **kwargs)
            self.assertEqual(p_prov.returncode, 0, p_prov.stderr)
            providers = {row["id"] for row in json.loads(p_prov.stdout)}
            self.assertTrue({"deepseek", "openai", "claude", "gemini", "openrouter"}.issubset(providers))

            p_run = subprocess.run(
                [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(CLI_SCRIPT), "run",
                 "--project", str(proj), "--base-url", f"http://127.0.0.1:{srv.server_port}/v1",
                 "--model", "mock-model", "--trust-project", "--json", "Update VALUE to 42"],
                **kwargs,
            )
            self.assertEqual(p_run.returncode, 0, p_run.stderr)
            result = json.loads(p_run.stdout)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["answer"], "PATCHED_OK")
            self.assertEqual((proj / "hello.py").read_text(encoding="utf-8"), "VALUE = 42\n")


if __name__ == "__main__":
    unittest.main()
