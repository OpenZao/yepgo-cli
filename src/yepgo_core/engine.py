"""Shared ReAct agent execution engine for YepGo CLI and Desktop."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
from http.client import HTTPException
import json
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

from .session import compact_messages_threshold, estimate_tokens
from .tools_registry import PARALLEL_SAFE_READS, ToolRegistry
from .transport import ConnectionPool, StreamTruncatedError, consume_stream_or_json, get_connection_pool, open_pooled_model


class AgentFault(ValueError):
    """User-facing model or execution loop failure."""


class AgentStopped(Exception):
    """Raised when the user explicitly cancels the running turn."""


@dataclass
class TurnResult:
    answer: str
    new_messages: list[dict[str, Any]]
    usage: dict[str, Any]
    events: list[dict[str, Any]] = field(default_factory=list)
    compacted_history: list[dict[str, Any]] | None = None


def _is_context_overflow(exc: HTTPError) -> bool:
    if exc.code not in (400, 413, 422):
        return False
    try:
        detail = exc.read(16384).decode("utf-8", "replace").lower()
    except OSError:
        return False
    return any(tok in detail for tok in (
        "context_length_exceeded", "context_window_exceeded", "maximum context length",
        "prompt is too long", "prompt too long", "exceeds the context window", "input is too long",
    ))


def _resolve_endpoint(base_url: str) -> str:
    base = base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.path.endswith(("/chat/completions", "/messages", "/responses")):
        return base
    if base == "https://api.deepseek.com/anthropic":
        return base + "/v1/messages"
    return base + ("/messages" if parsed.hostname == "api.anthropic.com" else "/chat/completions")


def _extract_cached(usage: dict[str, Any]) -> int | None:
    if "prompt_cache_hit_tokens" in usage and usage["prompt_cache_hit_tokens"] is not None:
        return int(usage["prompt_cache_hit_tokens"])
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return int(details["cached_tokens"])
    if usage.get("cache_read_input_tokens") is not None:
        return int(usage["cache_read_input_tokens"])
    return None


def _compact_json(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class AgentEngine:
    """Stateless, cache-preserving ReAct loop with parallel read tools and strict SSE safety."""

    def __init__(self, *, pool: ConnectionPool | None = None) -> None:
        self.pool = pool or get_connection_pool()

    def run_turn(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        history: list[dict[str, Any]],
        user_content: str | list[dict[str, Any]],
        registry: ToolRegistry,
        headers_extra: dict[str, str] | None = None,
        temperature: float = 0.2,
        max_tokens: int = 8192,
        max_rounds: int = 40,
        stream: bool = True,
        reasoning_effort: str = "",
        context_window: int | None = None,
        cancel_event: threading.Event | None = None,
        check_steer: Callable[[], list[str]] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_compacted: Callable[[], None] | None = None,
        redact: Callable[[str], str] | None = None,
        request_hook: Callable[[dict[str, Any]], None] | None = None,
        before_http: Callable[[Request, float], Any] | None = None,
    ) -> TurnResult:
        endpoint = _resolve_endpoint(base_url)
        host = urlsplit(endpoint).hostname or ""
        timeout = 180.0 if host in {"127.0.0.1", "localhost", "::1"} or registry.static_tools else 60.0
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if headers_extra:
            headers.update(headers_extra)

        def _check_cancel() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise AgentStopped()

        def _redact(text: str) -> str:
            out = redact(text) if redact else text
            return out.replace(api_key, "[redacted]") if api_key else out

        base_messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}, *history]
        base_messages, compacted = compact_messages_threshold(
            base_messages, model_name=model, context_window=context_window, tools=registry.static_tools,
        )
        if compacted and on_compacted:
            on_compacted()
        turn_state: dict[str, Any] = {
            "start_idx": len(base_messages),
            "compacted_prefix": base_messages[1:] if compacted else None,
        }
        messages: list[dict[str, Any]] = [*base_messages, {"role": "user", "content": user_content}]

        def _compact_on_overflow() -> bool:
            start = turn_state["start_idx"]
            prefix = messages[:start]
            current = messages[start:]
            for keep in (2, 1):
                comp_prefix, did_prefix = compact_messages_threshold(prefix, force=True, keep_recent_groups=keep)
                if did_prefix:
                    messages[:] = [*comp_prefix, *current]
                    turn_state["start_idx"] = len(comp_prefix)
                    turn_state["compacted_prefix"] = list(comp_prefix[1:])
                    if on_compacted:
                        on_compacted()
                    return True
            comp_all, did_all = compact_messages_threshold(messages, force=True, keep_recent_groups=2)
            if did_all:
                messages[:] = comp_all
                turn_state["start_idx"] = 1
                turn_state["compacted_prefix"] = []
                if on_compacted:
                    on_compacted()
                return True
            return False

        total_in = total_out = total_cached = 0
        cached_known = True
        calls = 0
        reused_count = 0
        first_ttft: float | None = None
        events: list[dict[str, Any]] = []
        fail_counts: dict[bytes, int] = {}
        read_counts: dict[bytes, int] = {}

        for round_idx in range(max_rounds):
            _check_cancel()
            if check_steer:
                additions = check_steer()
                if additions:
                    messages.extend({"role": "user", "content": line} for line in additions)

            is_last = round_idx >= max_rounds - 1
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": float(temperature),
                "max_tokens": int(max_tokens),
                "stream": bool(stream),
            }
            if registry.static_tools and not is_last:
                payload["tools"] = registry.static_tools
            if stream:
                payload["stream_options"] = {"include_usage": True}
            if reasoning_effort:
                if reasoning_effort == "none" and "deepseek" in host:
                    payload["thinking"] = {"type": "disabled"}
                elif reasoning_effort in {"low", "medium", "high"}:
                    payload["reasoning_effort"] = reasoning_effort
            if request_hook:
                request_hook(payload)

            body = _compact_json(payload)
            if on_event:
                on_event("request", {"round": round_idx + 1, "model": model, "estimate": estimate_tokens(messages, payload.get("tools"))})

            msg, usage = self._call_model(
                endpoint=endpoint,
                body=body,
                headers=headers,
                timeout=timeout,
                stream=stream,
                messages=messages,
                payload=payload,
                check_cancel=_check_cancel,
                check_steer=check_steer,
                on_event=on_event,
                compact_overflow=_compact_on_overflow,
                redact_fn=_redact,
                before_http=before_http,
                reused_acc=lambda r: None,
            )
            calls += 1
            if usage.pop("_reused", False):
                reused_count += 1
            if first_ttft is None and usage.get("ttft_ms") is not None:
                first_ttft = float(usage["ttft_ms"])

            if msg.get("steering"):
                messages.extend({"role": "user", "content": line} for line in msg["steering"])
                if on_event:
                    on_event("stream_replace", {"text": ""})
                continue

            pt = usage.get("prompt_tokens")
            ct = usage.get("completion_tokens")
            if isinstance(pt, int):
                total_in += pt
            if isinstance(ct, int):
                total_out += ct
            ch = _extract_cached(usage)
            if ch is None or not isinstance(pt, int) or ch > pt:
                cached_known = False
            elif cached_known:
                total_cached += ch

            if on_event:
                on_event("usage", {
                    "input": pt,
                    "output": ct,
                    "cached_input": ch,
                    "total_input": total_in,
                    "total_output": total_out,
                    "total_cached_input": total_cached if cached_known else None,
                    "ttft_ms": usage.get("ttft_ms"),
                })

            tool_calls = msg.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls and not is_last:
                if on_event and msg.get("content"):
                    on_event("stream_replace", {"text": ""})
                stored_tcs = [
                    {**tc, "function": {**(tc.get("function") or {}), "arguments": _redact(str((tc.get("function") or {}).get("arguments") or "{}"))}}
                    if isinstance(tc, dict) else tc
                    for tc in tool_calls
                ]
                messages.append({"role": "assistant", "content": _redact(str(msg.get("content") or "")), "tool_calls": stored_tcs})
                if check_steer:
                    steered = check_steer()
                    if steered:
                        for tc in tool_calls:
                            fn = tc.get("function") or {}
                            messages.append({
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or ""),
                                "name": str(fn.get("name") or ""),
                                "content": json.dumps({"status": "skipped", "reason": "收到用户补充指令"}, ensure_ascii=False, separators=(",", ":")),
                            })
                        messages.extend({"role": "user", "content": line} for line in steered)
                        continue

                outputs = self._execute_tool_batch(tool_calls, registry, round_idx + 1, on_event, events, _check_cancel, _redact)
                for tc, out_str in zip(tool_calls, outputs):
                    fn = tc.get("function") or {}
                    tname = str(fn.get("name") or "")
                    targs = _redact(str(fn.get("arguments") or "{}"))
                    redacted_out = _redact(out_str)
                    self._guard_stall(tname, targs, redacted_out, fail_counts, read_counts)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "name": tname,
                        "content": redacted_out,
                    })
                continue

            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                raise AgentFault("模型未返回有效正文")
            final_text = _redact(content.strip())
            messages.append({"role": "assistant", "content": final_text})
            summary_usage = {
                "total_input": total_in,
                "total_output": total_out,
                "total_cached_input": total_cached if cached_known else None,
                "calls": calls,
                "reused_connections": reused_count,
                "ttft_ms": first_ttft,
            }
            return TurnResult(
                answer=final_text,
                new_messages=messages[turn_state["start_idx"]:],
                usage=summary_usage,
                events=events,
                compacted_history=turn_state["compacted_prefix"],
            )

        raise AgentFault("达到单轮最大工具调用次数，未获得最终结论")

    def _call_model(
        self,
        *,
        endpoint: str,
        body: bytes,
        headers: dict[str, str],
        timeout: float,
        stream: bool,
        messages: list[dict[str, Any]],
        payload: dict[str, Any],
        check_cancel: Callable[[], None],
        check_steer: Callable[[], list[str]] | None,
        on_event: Callable[[str, dict[str, Any]], None] | None,
        compact_overflow: Callable[[], bool],
        redact_fn: Callable[[str], str],
        before_http: Callable[[Request, float], Any] | None,
        reused_acc: Callable[[bool], None],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        attempts = 2
        for attempt in range(1, attempts + 1):
            check_cancel()
            req = Request(endpoint, data=body, headers=headers)
            streamed_any = False

            def _emit_token(delta: str) -> None:
                nonlocal streamed_any
                streamed_any = True
                if on_event:
                    on_event("token", {"delta": redact_fn(delta)})

            reused_flag: list[bool] = []
            t0 = time.monotonic()
            try:
                ctx = before_http(req, timeout) if before_http else open_pooled_model(req, timeout, pool=self.pool, reused_out=reused_flag)
                with ctx as resp:
                    msg, usage = consume_stream_or_json(
                        resp,
                        stream=stream,
                        on_token=_emit_token if (on_event and stream) else None,
                        check_cancel=check_cancel,
                        check_steer=check_steer,
                        require_complete=True,
                        started_mono=t0,
                    )
                usage["_reused"] = bool(reused_flag and reused_flag[0])
                return msg, usage
            except HTTPError as exc:
                if _is_context_overflow(exc) and attempt == 1 and not streamed_any:
                    if compact_overflow():
                        payload["messages"] = messages
                        body = _compact_json(payload)
                        continue
                    raise AgentFault("上下文超出模型限制，请缩短输入或压缩会话") from exc
                if attempt < attempts and not streamed_any and (exc.code >= 500 or exc.code == 429):
                    time.sleep(attempt)
                    continue
                raise AgentFault(f"模型接口返回 HTTP {exc.code}") from exc
            except StreamTruncatedError:
                raise
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                if attempt < attempts and not streamed_any:
                    time.sleep(attempt)
                    continue
                raise AgentFault(f"模型连接失败或超时 ({type(exc).__name__})") from exc
        raise AgentFault("模型请求失败")

    def _execute_tool_batch(
        self,
        tool_calls: list[dict[str, Any]],
        registry: ToolRegistry,
        round_no: int,
        on_event: Callable[[str, dict[str, Any]], None] | None,
        events: list[dict[str, Any]],
        check_cancel: Callable[[], None],
        redact_fn: Callable[[str], str],
    ) -> list[str]:
        parallel_prefix: list[int] = []
        for idx, tc in enumerate(tool_calls):
            name = str((tc.get("function") or {}).get("name") or "")
            if name in PARALLEL_SAFE_READS:
                parallel_prefix.append(idx)
            else:
                break

        precomputed: dict[int, str] = {}
        if len(parallel_prefix) >= 2:
            def _run_one(tc_item: dict[str, Any]) -> str:
                fn = tc_item.get("function") or {}
                return registry.dispatch(
                    str(fn.get("name") or ""),
                    str(fn.get("arguments") or "{}"),
                    call_id=str(tc_item.get("id") or ""),
                )

            with ThreadPoolExecutor(max_workers=min(4, len(parallel_prefix))) as ex:
                futs = {idx: ex.submit(_run_one, tool_calls[idx]) for idx in parallel_prefix}
                for idx, fut in futs.items():
                    precomputed[idx] = fut.result()

        results: list[str] = []
        for idx, tc in enumerate(tool_calls):
            check_cancel()
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            targs = str(fn.get("arguments") or "{}")
            call_id = str(tc.get("id") or "")
            detail = ""
            try:
                parsed = json.loads(targs)
                if isinstance(parsed, dict):
                    detail = str(parsed.get("path") or parsed.get("query") or parsed.get("pattern") or parsed.get("name") or "")[:120]
            except ValueError:
                pass
            detail = redact_fn(detail)[:120]
            if on_event:
                on_event("tool_start", {"round": round_no, "name": tname, "call_id": call_id, "target": detail})
            out = precomputed[idx] if idx in precomputed else registry.dispatch(tname, targs, call_id=call_id)
            phase = "done"
            try:
                obj = json.loads(out)
                if isinstance(obj, dict) and (obj.get("error") or obj.get("denied")):
                    phase = "failed"
            except ValueError:
                pass
            ev = {"kind": "tool", "label": tname, "phase": phase, "detail": detail}
            events.append(ev)
            if on_event:
                on_event("tool_end", {"round": round_no, "name": tname, "call_id": call_id, "target": detail, "phase": phase})
            results.append(out)
        return results

    @staticmethod
    def _guard_stall(
        name: str,
        raw_args: str,
        raw_out: str,
        fail_counts: dict[bytes, int],
        read_counts: dict[bytes, int],
    ) -> None:
        try:
            data = json.loads(raw_out)
        except ValueError:
            data = None
        failed = isinstance(data, dict) and bool(data.get("error") or data.get("denied") or data.get("ok") is False)
        sig = hashlib.sha256(f"{name}\n{raw_args}\n{raw_out[:500]}".encode("utf-8", "replace")).digest()
        if failed:
            fail_counts[sig] = fail_counts.get(sig, 0) + 1
            if fail_counts[sig] >= 3:
                raise AgentFault(f"{name} 连续失败 3 次，已停止重试")
            return
        fail_counts.clear()
        if name in PARALLEL_SAFE_READS:
            read_counts[sig] = read_counts.get(sig, 0) + 1
            if read_counts[sig] >= 6:
                raise AgentFault(f"{name} 相同读取重复 6 次无新进展，已停止")
        else:
            read_counts.clear()
