"""Persistent multi-provider HTTP/HTTPS pool, cached SSL context, and strict SSE consumer."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException, HTTPSConnection, RemoteDisconnected
from io import BytesIO
import json
import ssl
import threading
import time
from typing import Any, Callable
from urllib import request as urlrequest
from urllib.error import HTTPError
from urllib.parse import urlsplit


class StreamTruncatedError(RuntimeError):
    """Raised when an SSE stream closes without a terminal finish_reason or [DONE] marker."""


_SSL_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None


def shared_ssl_context() -> ssl.SSLContext:
    """Create and reuse one verified SSL context process-wide to avoid reloading OS cert stores."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_LOCK:
            if _SSL_CONTEXT is None:
                _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


def _compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class _NoRedirect(urlrequest.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _proxy_applies(scheme: str, hostname: str) -> bool:
    if hostname in {"127.0.0.1", "localhost", "::1"}:
        return False
    proxies = urlrequest.getproxies()
    if not proxies.get(scheme):
        return False
    return not urlrequest.proxy_bypass(hostname)


class ConnectionPool:
    """Thread-safe keep-alive HTTP/HTTPS connection pool shared across turns and providers."""

    def __init__(self, *, idle_ttl: float = 60.0, max_per_host: int = 8) -> None:
        self.idle_ttl = idle_ttl
        self.max_per_host = max(1, int(max_per_host))
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, str, int], deque[tuple[HTTPConnection, float]]] = {}

    def _checkout(self, key: tuple[str, str, int], timeout: float) -> tuple[HTTPConnection, bool]:
        now = time.monotonic()
        stale: list[HTTPConnection] = []
        chosen: HTTPConnection | None = None
        with self._lock:
            bucket = self._pools.get(key)
            if bucket:
                while bucket:
                    conn, ts = bucket.pop()
                    if now - ts <= self.idle_ttl and conn.sock is not None:
                        chosen = conn
                        break
                    stale.append(conn)
        for conn in stale:
            self._safe_close(conn)
        if chosen is not None:
            try:
                chosen.timeout = timeout
                if chosen.sock is not None:
                    chosen.sock.settimeout(timeout)
                return chosen, True
            except OSError:
                self._safe_close(chosen)
        scheme, host, port = key
        if scheme == "https":
            return HTTPSConnection(host, port, timeout=timeout, context=shared_ssl_context()), False
        return HTTPConnection(host, port, timeout=timeout), False

    def _checkin(self, key: tuple[str, str, int], conn: HTTPConnection) -> None:
        if conn.sock is None:
            self._safe_close(conn)
            return
        evicted: HTTPConnection | None = None
        with self._lock:
            bucket = self._pools.setdefault(key, deque())
            if len(bucket) >= self.max_per_host:
                evicted, _ = bucket.popleft()
            bucket.append((conn, time.monotonic()))
        if evicted is not None:
            self._safe_close(evicted)

    @staticmethod
    def _safe_close(conn: HTTPConnection | None) -> None:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._pools.values())
            self._pools.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                self._safe_close(conn)

    @contextmanager
    def open(self, req: urlrequest.Request, timeout: float = 120.0):
        parsed = urlsplit(req.full_url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Unsupported endpoint URL")
        if _proxy_applies(scheme, parsed.hostname):
            opener = urlrequest.build_opener(
                urlrequest.HTTPSHandler(context=shared_ssl_context()),
                _NoRedirect(),
            )
            with opener.open(req, timeout=timeout) as resp:
                yield resp, False
            return

        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, parsed.hostname, port)
        selector = parsed.path or "/"
        if parsed.query:
            selector = f"{selector}?{parsed.query}"
        headers = dict(req.header_items())
        headers.setdefault("Connection", "keep-alive")
        body = req.data

        conn, reused = self._checkout(key, timeout)
        response = None
        try:
            try:
                conn.request(req.get_method(), selector, body=body, headers=headers)
                response = conn.getresponse()
            except (RemoteDisconnected, BrokenPipeError, ConnectionResetError, HTTPException, OSError):
                self._safe_close(conn)
                if not reused:
                    raise
                # Transparently reconnect once when an idle pooled socket was closed by the peer.
                conn, reused = self._checkout(key, timeout)
                if reused:
                    self._safe_close(conn)
                    conn = (
                        HTTPSConnection(parsed.hostname, port, timeout=timeout, context=shared_ssl_context())
                        if scheme == "https"
                        else HTTPConnection(parsed.hostname, port, timeout=timeout)
                    )
                    reused = False
                conn.request(req.get_method(), selector, body=body, headers=headers)
                response = conn.getresponse()

            if not 200 <= response.status < 300:
                err_body = response.read(8192)
                err_headers = response.headers
                status, reason = response.status, response.reason
                response.close()
                self._safe_close(conn)
                raise HTTPError(req.full_url, status, reason, err_headers, BytesIO(err_body))

            keep = False
            try:
                yield response, reused
                if conn.sock is not None and not response.will_close:
                    if not response.isclosed():
                        # Drain only a small trailing chunk terminator (<=128B); close immediately if stream is active.
                        try:
                            conn.sock.settimeout(0.05)
                            drained = 0
                            while not response.isclosed() and drained < 128:
                                chunk = response.read(64)
                                if not chunk:
                                    break
                                drained += len(chunk)
                            conn.sock.settimeout(timeout)
                        except (OSError, HTTPException):
                            pass
                    keep = response.isclosed()
            finally:
                try:
                    response.close()
                except OSError:
                    pass
                if keep:
                    self._checkin(key, conn)
                else:
                    self._safe_close(conn)
        except BaseException:
            if response is not None:
                try:
                    response.close()
                except OSError:
                    pass
            self._safe_close(conn)
            raise


_GLOBAL_POOL = ConnectionPool()


def get_connection_pool() -> ConnectionPool:
    return _GLOBAL_POOL


def _convert_claude_request(payload: dict[str, Any]) -> dict[str, Any]:
    from model_protocol import parts as model_parts

    system, messages = [], []
    for item in payload["messages"]:
        role, text = item["role"], item.get("content") or ""
        if role == "system":
            system.append(text)
            continue
        if role == "tool":
            role = "user"
            parts = [{"type": "tool_result", "tool_use_id": item["tool_call_id"], "content": text}]
        else:
            parts = model_parts(text, True)
            for call in item.get("tool_calls") or ():
                fn = call["function"]
                parts.append({
                    "type": "tool_use",
                    "id": call["id"],
                    "name": fn["name"],
                    "input": json.loads(fn["arguments"] or "{}"),
                })
        if parts:
            if messages and messages[-1]["role"] == role:
                messages[-1]["content"].extend(parts)
            else:
                messages.append({"role": role, "content": parts})
    body: dict[str, Any] = {
        "model": payload["model"],
        "messages": messages,
        "max_tokens": payload.get("max_completion_tokens") or payload["max_tokens"],
        "stream": payload.get("stream", False),
    }
    if system:
        body["system"] = "\n".join(system)
    if payload.get("tools"):
        body["tools"] = [
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
            }
            for fn in (entry["function"] for entry in payload["tools"])
        ]
    return body


@contextmanager
def open_pooled_model(
    req: urlrequest.Request,
    timeout: float,
    redirect=None,
    *,
    pool: ConnectionPool | None = None,
    reused_out: list[bool] | None = None,
):
    """Open an OpenAI-compatible, Anthropic Messages, or OpenAI Responses request via the shared pool."""
    url = urlsplit(req.full_url)
    local = url.hostname == "127.0.0.1"
    ccswitch = (
        local
        and url.path == "/claude/v1/chat/completions"
        and req.get_header("Authorization", "").startswith("Bearer yepgo-ccswitch-")
    )
    claude = url.path.endswith("/messages")
    native = claude or url.path.endswith("/responses")

    if native or ccswitch:
        from model_protocol import claude_headers, converted, responses

        original = json.loads(req.data)
        if native:
            payload = _convert_claude_request(original) if claude else responses(original)
            key = req.get_header("Authorization", "").removeprefix("Bearer ")
            auth = claude_headers(key) if claude else dict(req.header_items())
            req = urlrequest.Request(
                req.full_url,
                data=_compact_json(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", **auth},
            )
        else:
            payload = _convert_claude_request({**original, "stream": False})
            req = urlrequest.Request(
                f"{url.scheme}://{url.netloc}/claude/v1/messages",
                data=_compact_json(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "anthropic-version": "2023-06-01"},
            )
        active_pool = pool or _GLOBAL_POOL
        with active_pool.open(req, timeout=timeout) as (resp, reused):
            if reused_out is not None:
                reused_out.append(reused)
            yield converted(resp, ccswitch or claude)
        return

    active_pool = pool or _GLOBAL_POOL
    with active_pool.open(req, timeout=timeout) as (resp, reused):
        if reused_out is not None:
            reused_out.append(reused)
        yield resp


def consume_stream_or_json(
    resp,
    *,
    stream: bool,
    on_token: Callable[[str], None] | None = None,
    check_cancel: Callable[[], None] | None = None,
    check_steer: Callable[[], list[str]] | None = None,
    require_complete: bool = True,
    max_json_bytes: int = 2_000_000,
    started_mono: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Parse SSE stream or JSON response with TTFT capture and strict truncation detection."""
    t0 = started_mono if started_mono is not None else time.monotonic()
    if not stream:
        raw = resp.read(max_json_bytes + 1)
        if len(raw) > max_json_bytes:
            raise ValueError("模型响应过大")
        ttft_ms = round((time.monotonic() - t0) * 1000, 2)
        data = json.loads(raw)
        usage = {**(data.get("usage") or {}), "completion_id": data.get("id"), "ttft_ms": ttft_ms}
        return data["choices"][0]["message"], usage

    content_parts: list[str] = []
    tc_acc: dict[int, dict[str, Any]] = {}
    usage: dict[str, Any] = {}
    first_non_empty: str | None = None
    finished = False
    saw_done = False
    ttft_ms: float | None = None

    while True:
        if check_cancel:
            check_cancel()
        raw_line = resp.readline()
        if check_steer:
            steers = check_steer()
            if steers:
                return {"steering": steers}, usage
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        if first_non_empty is None:
            first_non_empty = line
            if line.startswith("{"):
                rest = resp.read(max_json_bytes).decode("utf-8", errors="replace")
                ttft_ms = round((time.monotonic() - t0) * 1000, 2)
                data = json.loads(line + rest)
                msg = data["choices"][0]["message"]
                if on_token and msg.get("content") and not msg.get("tool_calls"):
                    on_token(msg["content"])
                return msg, {**(data.get("usage") or {}), "completion_id": data.get("id"), "ttft_ms": ttft_ms}
        if not line.startswith("data:"):
            continue
        payload_str = line[5:].strip()
        if payload_str == "[DONE]":
            saw_done = True
            break
        try:
            chunk = json.loads(payload_str)
        except ValueError as exc:
            if require_complete:
                raise StreamTruncatedError("模型流式响应解析失败，连接可能已中断") from exc
            continue
        if chunk.get("id"):
            usage["completion_id"] = chunk["id"]
        if chunk.get("usage"):
            usage.update(chunk["usage"])
        choices = chunk.get("choices") or []
        if not choices:
            continue
        if choices[0].get("finish_reason"):
            finished = True
        delta = choices[0].get("delta") or {}
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            if ttft_ms is None:
                ttft_ms = round((time.monotonic() - t0) * 1000, 2)
            content_parts.append(piece)
            if on_token:
                on_token(piece)
        for tc_d in delta.get("tool_calls") or ():
            if ttft_ms is None:
                ttft_ms = round((time.monotonic() - t0) * 1000, 2)
            idx = int(tc_d.get("index", 0))
            entry = tc_acc.setdefault(idx, {
                "id": "",
                "type": "function",
                "function": {"name": "", "arguments": ""},
            })
            if tc_d.get("id"):
                entry["id"] = str(tc_d["id"])
            fn_d = tc_d.get("function") or {}
            if fn_d.get("name"):
                entry["function"]["name"] += str(fn_d["name"])
            if fn_d.get("arguments"):
                entry["function"]["arguments"] += str(fn_d["arguments"])

    if require_complete:
        if not (finished or saw_done):
            raise StreamTruncatedError("模型流式连接中断，未收到完整结束标记")
        if tc_acc:
            if not finished:
                raise StreamTruncatedError("模型工具调用流未收到结束标记，可能已截断")
            for entry in tc_acc.values():
                raw_a = ((entry.get("function") or {}).get("arguments") or "").strip() or "{}"
                try:
                    parsed_a = json.loads(raw_a)
                    if not isinstance(parsed_a, dict):
                        raise ValueError("not object")
                except ValueError as exc:
                    raise StreamTruncatedError("模型工具调用参数 JSON 不完整，已中止执行") from exc
    if ttft_ms is not None:
        usage["ttft_ms"] = ttft_ms
    msg: dict[str, Any] = {"content": "".join(content_parts)}
    if tc_acc:
        msg["tool_calls"] = [tc_acc[k] for k in sorted(tc_acc)]
    return msg, usage
