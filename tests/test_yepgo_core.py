"""Pure-stdlib unit and regression tests for yepgo_core engine, transport, tools, policy, and session."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from yepgo_core.engine import AgentEngine, AgentStopped
from yepgo_core.policy import PolicyDenied, classify_shell_command, enforce_tool_policy, load_project_permission_rules
from yepgo_core.prompt import build_system_prompt, format_project_identity
from yepgo_core.session import COMPACTION_PREFIX, SessionStore, compact_messages_threshold
from yepgo_core.tools_core import CoreToolkit, READ_ONLY_TOOL_NAMES, safe_project_path
from yepgo_core.tools_registry import ToolRegistry, core_tool_schemas
from yepgo_core.transport import ConnectionPool, StreamTruncatedError, consume_stream_or_json, shared_ssl_context
from yepgo_run import CoreRuntime


class TransportTests(unittest.TestCase):
    def test_shared_ssl_context_is_singleton(self):
        self.assertIs(shared_ssl_context(), shared_ssl_context())

    def test_pool_reuses_connections_handles_stale_socket_and_blocks_redirects(self):
        ports = []
        drop_once = {"armed": False}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args): pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                ports.append(self.client_address[1])
                if drop_once["armed"]:
                    drop_once["armed"] = False
                    self.close_connection = True
                    self.connection.close()
                    return
                if self.path == "/redirect":
                    self.send_response(307)
                    self.send_header("Location", "/other")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                frame = b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n0\r\n\r\n")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"

        pool = ConnectionPool(idle_ttl=30.0, max_per_host=4)
        self.addCleanup(pool.close_all)
        req = Request(base + "/v1/chat/completions", data=b"{}", headers={"Content-Type": "application/json"})

        with pool.open(req, timeout=5.0) as (resp, reused1):
            msg, usage = consume_stream_or_json(resp, stream=True)
        self.assertFalse(reused1)
        self.assertEqual(msg["content"], "hi")
        self.assertIn("ttft_ms", usage)

        with pool.open(req, timeout=5.0) as (resp, reused2):
            msg2, _ = consume_stream_or_json(resp, stream=True)
        self.assertTrue(reused2)
        self.assertEqual(msg2["content"], "hi")
        self.assertEqual(ports[0], ports[1])

        drop_once["armed"] = True
        with pool.open(req, timeout=5.0) as (resp, reused3):
            msg3, _ = consume_stream_or_json(resp, stream=True)
        self.assertFalse(reused3)
        self.assertEqual(msg3["content"], "hi")

        redir = Request(base + "/redirect", data=b"{}", headers={"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as ctx:
            with pool.open(redir, timeout=5.0):
                self.fail("redirect was followed")
        self.assertEqual(ctx.exception.code, 307)

    def test_strict_sse_truncation_and_empty_args(self):
        class FakeResp:
            def __init__(self, lines):
                self._lines = iter(lines)
            def readline(self):
                return next(self._lines, b"")

        for lines in (
            [b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"partial"}}]}\n'],
            [
                b'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"id":"c1","index":0,"type":"function","function":{"name":"write_project_file","arguments":"{\\"path\\":\\"a.txt\\",\\"text\\":\\"half"}}]}}]}\n',
                b'data: [DONE]\n',
            ],
        ):
            with self.assertRaises(StreamTruncatedError):
                consume_stream_or_json(FakeResp(lines), stream=True, require_complete=True)

        empty_args_ok = [
            b'data: {"id":"1","choices":[{"index":0,"delta":{"tool_calls":[{"id":"c1","index":0,"type":"function","function":{"name":"list_project","arguments":""}}]},"finish_reason":"tool_calls"}]}\n',
            b'data: [DONE]\n',
        ]
        msg_ok, _ = consume_stream_or_json(FakeResp(empty_args_ok), stream=True, require_complete=True)
        self.assertEqual(msg_ok["tool_calls"][0]["function"]["name"], "list_project")

    def test_bounded_steering_drain(self):
        class SlowHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args): pass
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for i in range(60):
                        frame = f'data: {{"id":"s","choices":[{{"index":0,"delta":{{"content":"w{i} "}}}}]}}\n\n'.encode()
                        self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
                        self.wfile.flush()
                        time.sleep(0.03)
                except OSError:
                    pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        pool = ConnectionPool(idle_ttl=30.0, max_per_host=2)
        self.addCleanup(pool.close_all)
        tokens = []
        steered = {"done": False}
        with pool.open(Request(f"http://127.0.0.1:{srv.server_port}/s", data=b"{}", headers={"Content-Type": "application/json"}), timeout=5.0) as (resp, _):
            msg, _ = consume_stream_or_json(
                resp, stream=True, on_token=tokens.append,
                check_steer=lambda: (["stop"] if len(tokens) >= 2 and not steered.update(done=True) else []),
            )
            t_steer = time.monotonic()
        self.assertEqual(msg, {"steering": ["stop"]})
        self.assertLess(time.monotonic() - t_steer, 0.4)


class ToolkitAndPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.kit = CoreToolkit(self.root, mode="edit")
        self.addCleanup(self.kit.close)

    def test_sandbox_blocks_traversal_and_absolute_paths(self):
        for bad in ("../escape.txt", "/etc/passwd", "C:/Windows/win.ini", "a\x00b.txt"):
            with self.assertRaises(ValueError):
                safe_project_path(self.root, bad)

    def test_read_cache_dedup_alias_and_invalidation(self):
        (self.root / "app.py").write_bytes(b"x = 1\ny = 2\n")
        r1 = json.loads(self.kit.execute("read_project_file", '{"path":"./app.py"}', call_id="c1"))
        self.assertEqual(r1["text"], "x = 1\ny = 2\n")

        r2 = json.loads(self.kit.execute("read_project_file", '{"path":"app.py"}', call_id="c2"))
        self.assertEqual(r2["unchanged_since"], "c1")
        self.assertNotIn("text", r2)

        w_same = json.loads(self.kit.execute("write_project_file", json.dumps({"path": "app.py", "text": "x = 1\ny = 2\n"})))
        self.assertTrue(w_same["unchanged"])

        st0 = (self.root / "app.py").stat()
        w_new = json.loads(self.kit.execute("write_project_file", json.dumps({"path": "app.py", "text": "x = 9\ny = 2\n"})))
        self.assertNotIn("unchanged", w_new)
        os.utime(self.root / "app.py", ns=(st0.st_atime_ns, st0.st_mtime_ns))
        r3 = json.loads(self.kit.execute("read_project_file", '{"path":"./app.py"}', call_id="c3"))
        self.assertEqual(r3["text"], "x = 9\ny = 2\n")

        g = json.loads(self.kit.execute("glob_project_files", '{"pattern":"**/*.py"}'))
        self.assertIn("app.py", g["files"])
        (self.root / "crlf.py").write_bytes(b"a = 1\r\nb = 2\r\n")
        rep = json.loads(self.kit.execute("replace_project_text", json.dumps({"path": "crlf.py", "old": "a = 1\nb = 2", "new": "a = 10\nb = 20"})))
        self.assertEqual(rep["saved"], "crlf.py")
        self.assertEqual((self.root / "crlf.py").read_bytes(), b"a = 10\r\nb = 20\r\n")

    def test_permissions_patch_whitespace_and_high_risk_shell(self):
        self.assertEqual(classify_shell_command("rm -rf /"), "deny")
        self.assertEqual(classify_shell_command("git status"), "allow")
        for cmd in ("git push --force", "git reset --hard HEAD~1"):
            with self.assertRaises(PolicyDenied):
                enforce_tool_policy("run_project_shell", {"command": cmd}, mode="edit", read_only_tools=READ_ONLY_TOOL_NAMES, rules=())
            enforce_tool_policy("run_project_shell", {"command": cmd}, mode="edit", read_only_tools=READ_ONLY_TOOL_NAMES, rules=(), on_confirm=lambda t, r: True)

        (self.root / ".yepgo").mkdir()
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "token.txt").write_text("TOP_SECRET\n", encoding="utf-8")
        (self.root / ".yepgo" / "permissions.json").write_text(
            json.dumps([{"tool": "write_project_file", "resource": "secrets/*", "effect": "deny"}]),
            encoding="utf-8",
        )
        guarded = CoreToolkit(self.root, mode="edit", rules=load_project_permission_rules(self.root))
        self.addCleanup(guarded.close)
        reg = ToolRegistry(mode="edit", executor=guarded.execute, all_specs=[*core_tool_schemas("edit", include_extensions=False), *guarded.extended_schemas()])
        patch = "--- a/secrets/token.txt\n+++ b/secrets/token.txt\n@@ -1 +1 @@\n-TOP_SECRET\n+HACKED\n"
        self.assertTrue(json.loads(reg.dispatch("call_project_tool", json.dumps({"name": "apply_project_patch", "arguments": {"patch": patch}}))).get("denied"))
        self.assertTrue(json.loads(reg.dispatch("write_project_file", json.dumps({"path": " secrets/token.txt ", "text": "HACKED"}))).get("denied"))
        self.assertEqual((self.root / "secrets" / "token.txt").read_text(encoding="utf-8"), "TOP_SECRET\n")

    def test_subdir_instructions_and_static_plan_registry(self):
        sub = self.root / "pkg"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("Always use dataclasses.", encoding="utf-8")
        (sub / "mod.py").write_text("a = 1\n", encoding="utf-8")
        first = json.loads(self.kit.execute("read_project_file", '{"path":"pkg/mod.py"}', call_id="r1"))
        self.assertIn("Always use dataclasses.", first.get("directory_instructions", ""))
        (sub / "mod2.py").write_text("b = 2\n", encoding="utf-8")
        second = json.loads(self.kit.execute("read_project_file", '{"path":"pkg/mod2.py"}', call_id="r2"))
        self.assertNotIn("directory_instructions", second)

        plan_kit = CoreToolkit(self.root, mode="plan")
        self.addCleanup(plan_kit.close)
        reg = ToolRegistry(mode="plan", executor=plan_kit.execute, all_specs=[*core_tool_schemas("plan", include_extensions=False), *plan_kit.extended_schemas()])
        before = json.dumps(reg.static_tools)
        found = json.loads(reg.dispatch("find_project_tools", '{"query":"files"}'))
        self.assertIn("list_project", {t["name"] for t in found["tools"]})
        self.assertEqual(json.dumps(reg.static_tools), before)
        self.assertIn("error", json.loads(reg.dispatch("call_project_tool", json.dumps({"name": "write_project_file", "arguments": {"path": "x.txt", "text": "bad"}}))))


class SessionAndEngineTests(unittest.TestCase):
    def test_session_store_and_threshold_compaction(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = SessionStore(Path(tmp) / "hist.sqlite3")
            self.addCleanup(store.close)
            msgs = [
                {"role": "user", "content": "Read a.py"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_project_file", "arguments": '{"path":"a.py"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read_project_file", "content": '{"path":"a.py","text":"x=1"}'},
                {"role": "assistant", "content": "x is 1"},
            ]
            n1 = store.append("", msgs, {"total_input": 100})
            n2 = store.append(n1, [{"role": "user", "content": "Next"}, {"role": "assistant", "content": "Done"}], {"total_input": 150})
            loaded, usage = store.load_chain(n2)
            self.assertEqual(len(loaded), 6)
            self.assertEqual(loaded[2]["tool_call_id"], "c1")
            self.assertEqual(usage["total_input"], 150)

            big = [{"role": "system", "content": "sys"}]
            for i in range(12):
                big.append({"role": "user", "content": f"Turn {i} " + ("x" * 2000)})
                big.append({"role": "assistant", "content": f"Reply {i} " + ("y" * 2000)})
            compacted, did = compact_messages_threshold(big, context_window=4000, keep_recent_groups=4)
            self.assertTrue(did)
            self.assertTrue(compacted[1]["content"].startswith(COMPACTION_PREFIX))

    def test_engine_parallel_reads_overflow_redaction_and_failed_turn_cache(self):
        secret = "sk-UNITTEST-SECRET-9999"
        calls = {"n": 0}
        mode_box = {"kind": "parallel"}
        seen_bodies = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen_bodies.append(body)
                calls["n"] += 1
                k = mode_box["kind"]
                if k == "overflow" and calls["n"] == 1:
                    err = json.dumps({"error": {"message": "maximum context length context_length_exceeded"}}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if k == "parallel" and calls["n"] == 1:
                    msg = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "t1", "index": 0, "type": "function", "function": {"name": "read_project_file", "arguments": '{"path":"a.txt"}'}},
                        {"id": "t2", "index": 1, "type": "function", "function": {"name": "read_project_file", "arguments": '{"path":"b.txt"}'}},
                    ]}
                    finish = "tool_calls"
                elif k == "redact" and calls["n"] == 1:
                    msg = {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "tc1", "index": 0, "type": "function", "function": {"name": "search_project", "arguments": json.dumps({"query": secret})}},
                    ]}
                    finish = "tool_calls"
                elif k == "trunc_then_ok":
                    if calls["n"] in (1, 3):
                        cid = "lost_1" if calls["n"] == 1 else "ok_2"
                        msg = {"role": "assistant", "content": "", "tool_calls": [
                            {"id": cid, "index": 0, "type": "function", "function": {"name": "read_project_file", "arguments": '{"path":"a.txt"}'}},
                        ]}
                        finish = "tool_calls"
                    elif calls["n"] == 2:
                        out = b'data: {"id":"cut","choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(out)))
                        self.end_headers()
                        self.wfile.write(out)
                        return
                    else:
                        msg = {"role": "assistant", "content": "done"}
                        finish = "stop"
                else:
                    ans = f"found {secret}" if k == "redact" else ("OK_RECOVERED" if k == "overflow" else "alpha and beta")
                    msg = {"role": "assistant", "content": ans}
                    finish = "stop"
                chunk = json.dumps({"id": f"id_{calls['n']}", "model": body["model"],
                                    "choices": [{"index": 0, "delta": msg, "finish_reason": finish}],
                                    "usage": {"prompt_tokens": 50, "completion_tokens": 5, "prompt_cache_hit_tokens": 40}})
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
        url = f"http://127.0.0.1:{srv.server_port}/v1"

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text(f"alpha {secret}\n", encoding="utf-8")
            (root / "b.txt").write_text("beta\n", encoding="utf-8")
            kit = CoreToolkit(root, mode="edit")
            self.addCleanup(kit.close)
            reg = ToolRegistry(mode="edit", executor=kit.execute, all_specs=[*core_tool_schemas("edit", include_extensions=False), *kit.extended_schemas()])

            engine = AgentEngine()
            res = engine.run_turn(base_url=url, api_key="k", model="deepseek-flash", system_prompt=build_system_prompt("edit"),
                                  history=[], user_content=format_project_identity("demo") + "Read both.", registry=reg)
            self.assertEqual(res.answer, "alpha and beta")
            self.assertEqual(seen_bodies[0]["tools"], seen_bodies[1]["tools"])
            self.assertGreaterEqual(res.usage["reused_connections"], 1)

            # Overflow compaction keeps new_messages and populates compacted_history
            mode_box["kind"] = "overflow"
            calls["n"] = 0
            hist = [{"role": r, "content": f"old {r} {i}"} for i in range(10) for r in ("user", "assistant")]
            res_ov = engine.run_turn(base_url=url, api_key="k", model="m", system_prompt="sys", history=hist, user_content="now", registry=reg)
            self.assertEqual(res_ov.answer, "OK_RECOVERED")
            self.assertEqual(len(res_ov.new_messages), 2)
            self.assertIsNotNone(res_ov.compacted_history)

            # Redaction across answer, events, on_event, and new_messages
            mode_box["kind"] = "redact"
            calls["n"] = 0
            seen_ev = []
            res_r = engine.run_turn(base_url=url, api_key=secret, model="m", system_prompt="sys", history=[], user_content="search",
                                    registry=reg, on_event=lambda k, p: seen_ev.append((k, p)))
            self.assertNotIn(secret, json.dumps({"a": res_r.answer, "e": res_r.events, "m": res_r.new_messages, "ev": seen_ev}))

            # Failed turn invalidates read cache so next turn gets full content
            mode_box["kind"] = "trunc_then_ok"
            calls["n"] = 0
            rt = CoreRuntime(root, mode="plan")
            self.addCleanup(rt.close)
            r_fail = rt.run_turn(prompt="read", mode="plan", model="m", base_url=url, api_key="k")
            self.assertEqual(r_fail["status"], "failed")
            r_ok = rt.run_turn(prompt="read again", mode="plan", model="m", base_url=url, api_key="k")
            self.assertEqual(r_ok["status"], "completed")
            tool_msgs = [m for m in seen_bodies[-1]["messages"] if m.get("role") == "tool"]
            self.assertIn("alpha", tool_msgs[-1]["content"])

            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(AgentStopped):
                engine.run_turn(base_url=url, api_key="k", model="m", system_prompt="sys", history=[], user_content="stop", registry=reg, cancel_event=cancel)


if __name__ == "__main__":
    unittest.main()
