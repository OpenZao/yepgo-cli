"""Messages and Responses wire formats and provider model catalogs for the built-in model loop."""
from io import BytesIO
import json
from urllib.parse import urlsplit
from urllib.request import Request


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


def endpoint(base):
    if urlsplit(base).path.endswith(("/messages", "/responses", "/chat/completions")):
        return base
    if base == "https://api.deepseek.com/anthropic":
        return base + "/v1/messages"
    return base + ("/messages" if urlsplit(base).hostname == "api.anthropic.com" else "/chat/completions")


def claude_headers(key):
    return {"anthropic-version": "2023-06-01", **({"x-api-key": key} if key else {})}


def catalog_request(base, key):
    url = endpoint(base)
    if url == "https://api.deepseek.com/anthropic/v1/messages":
        return Request("https://api.deepseek.com/models", headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    suffix = "/chat/completions" if url.endswith("/chat/completions") else "/" + url.split("/")[-1]
    auth = claude_headers(key) if suffix == "/messages" else {"Authorization": "Bearer " + key}
    return Request(url.removesuffix(suffix) + "/models", headers={**auth, "Accept": "application/json"})


def advertised(item):
    def nested(key):
        return item[key] if isinstance(item.get(key), dict) else {}
    limit, top, caps = nested("limit"), nested("top_provider"), nested("capabilities")
    out = {}
    for name, options in (
        ("context", (top.get("context_length"), item.get("context_length"), item.get("context_window"),
                     item.get("max_context_length"), item.get("max_model_len"), limit.get("context"))),
        ("input", (item.get("max_input_tokens"), item.get("inputTokenLimit"), limit.get("input"))),
        ("output", (top.get("max_completion_tokens"), item.get("max_output_tokens"), item.get("max_completion_tokens"),
                    item.get("outputTokenLimit"), limit.get("output"))),
    ):
        value = next((v for v in options if type(v) is int and (1 if name == "output" else 1024) <= v <= 100_000_000), None)
        if value:
            out[name] = value
    for name, keys in (("tools", ("tool_call", "supports_tools", "tools", "supports_function_calling")),
                       ("reasoning", ("reasoning", "supports_reasoning"))):
        for source in (item, caps):
            value = next((source[k] for k in keys if type(source.get(k)) is bool), None)
            if value is not None:
                out[name] = value
                break
    return out


def fetch(base, key):
    import urllib.error
    import urllib.request
    from yepgo_core.transport import _NoRedirect, shared_ssl_context

    request = catalog_request(base, key)
    try:
        opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=shared_ssl_context()), _NoRedirect())
        with opener.open(request, timeout=10) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise ValueError("模型目录超出读取上限")
        items = json.loads(payload)
    except urllib.error.HTTPError as exc:
        tip = "请核对 API Key" if exc.code in (401, 403) else "请核对 Base URL 和 /models 接口"
        raise ValueError(f"模型目录返回 HTTP {exc.code}，{tip}") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("无法读取模型目录，请检查 API 地址和网络") from exc
    rows = items.get("data") if isinstance(items, dict) else None
    if not isinstance(rows, list):
        raise ValueError("供应商没有返回 OpenAI 兼容的模型目录")
    models = {r["id"]: advertised(r) for r in rows if isinstance(r, dict)
              and isinstance(r.get("id"), str) and 0 < len(r["id"]) <= 200}
    if not models:
        raise ValueError("该密钥未返回可用模型")
    if len(models) > 3000:
        raise ValueError("模型目录超出读取上限")
    return models


def parts(text, claude):
    if isinstance(text, str):
        return [{"type": "text" if claude else "input_text", "text": text}] if text else []
    out = []
    for p in text:
        if p["type"] == "text":
            out.extend(parts(p["text"], claude))
        elif p["type"] == "image_url":
            url = p["image_url"]["url"]
            if claude:
                mime, _, data = url.partition(";base64,")
                if not mime.startswith("data:image/") or not data:
                    raise ValueError("Messages 图片需使用 Base64 数据")
                out.append(dict(type="image", source=dict(type="base64", media_type=mime[5:], data=data)))
            else:
                out.append(dict(type="input_image", image_url=url))
        else:
            raise ValueError("当前接口不支持此附件格式")
    return out


def responses(payload):
    items = []
    for m in payload["messages"]:
        role, text = m["role"], m.get("content")
        if role == "tool":
            items.append(dict(type="function_call_output", call_id=m["tool_call_id"], output=text))
            continue
        if text:
            items.append(dict(role=role, content=text if isinstance(text, str) else parts(text, False)))
        for call in m.get("tool_calls") or ():
            fn = call["function"]
            items.append(dict(type="function_call", call_id=call["id"], name=fn["name"], arguments=fn["arguments"]))
    body = dict(model=payload["model"], input=items, store=False, stream=payload.get("stream", False),
                max_output_tokens=payload.get("max_completion_tokens") or payload["max_tokens"])
    if payload.get("reasoning_effort"):
        body["reasoning"] = {"effort": payload["reasoning_effort"]}
    if payload.get("tools"):
        body["tools"] = [{**t["function"], "type": "function", "strict": False} for t in payload["tools"]]
    return body


def usage(data, claude):
    u = data.get("usage") or {}
    inp = u.get("input_tokens")
    cached = u.get("cache_read_input_tokens") if claude else (u.get("input_tokens_details") or {}).get("cached_tokens")
    if claude and isinstance(inp, int):
        inp += (cached or 0) + (u.get("cache_creation_input_tokens") or 0)
    out = {"prompt_tokens": inp, "completion_tokens": u.get("output_tokens")}
    if not claude and isinstance(u.get("output_tokens_details"), dict):
        out["completion_tokens_details"] = u["output_tokens_details"]
    if cached is not None:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return {k: v for k, v in out.items() if v is not None}


def normalized(data, claude):
    if data.get("error") or data.get("status") in ("failed", "incomplete", "cancelled") or data.get("stop_reason") == "max_tokens":
        raise ValueError("模型未返回完整结果")
    texts, calls = [], []
    for b in data.get("content" if claude else "output") or ():
        if b["type"] == ("tool_use" if claude else "function_call"):
            args = dumps(b["input"]) if claude else b["arguments"]
            calls.append(dict(id=b["id" if claude else "call_id"], type="function", function=dict(name=b["name"], arguments=args)))
        elif claude and b["type"] == "text":
            texts.append(b["text"])
        elif not claude and b["type"] == "message":
            texts.extend(p["text"] for p in b["content"] if p["type"] == "output_text")
    if not texts and not calls:
        raise ValueError("模型未返回有效的正文或工具调用")
    msg = dict(role="assistant", content="".join(texts))
    if calls:
        msg["tool_calls"] = calls
    return dict(id=data.get("id"), choices=[{"message": msg}], usage=usage(data, claude))


def stream(resp, claude):
    message, blocks, args, emitted = {}, {}, {}, False
    for raw in resp:
        if not raw.startswith(b"data:"):
            continue
        body = raw[5:].strip()
        if body == b"[DONE]":
            break
        data = json.loads(body)
        kind, delta = data.get("type"), data.get("delta")
        if kind in {"error", "response.failed", "response.incomplete"}:
            raise ValueError("模型流式响应失败或超出限制")
        if kind == "message_start":
            message = data["message"]
        elif kind == "message_delta":
            message.update(delta)
            message.setdefault("usage", {}).update(data.get("usage") or {})
        elif kind == "content_block_start":
            blocks[data["index"]] = data["content_block"]
        elif kind == "content_block_delta" and delta["type"] == "input_json_delta":
            i = data["index"]
            args[i] = args.get(i, "") + delta["partial_json"]
        elif kind == "response.output_text.delta" or kind == "content_block_delta" and delta["type"] == "text_delta":
            text = delta["text"] if claude else delta
            if claude:
                blocks[data["index"]]["text"] += text
            emitted = True
            yield {"choices": [{"delta": {"content": text}}]}
        elif kind == ("message_stop" if claude else "response.completed"):
            if claude:
                for i, arg in args.items():
                    blocks[i]["input"] = json.loads(arg)
                message["content"] = list(blocks.values())
            else:
                message = data["response"]
            final = normalized(message, claude)
            choice = final["choices"][0]
            msg = choice.pop("message")
            tools = msg.get("tool_calls") or []
            out = {"tool_calls": [dict(call, index=i) for i, call in enumerate(tools)]} if tools else {}
            if not emitted and msg["content"]:
                out["content"] = msg["content"]
            choice.update(delta=out, finish_reason="tool_calls" if tools else "stop")
            yield final
            return
    raise ValueError("模型连接中断，未收到完整回执")


class EventStream:
    def __init__(self, resp, claude):
        self.headers = resp.headers
        self.events = stream(resp, claude)

    def readline(self):
        item = next(self.events, None)
        return ("data: " + dumps(item) + "\n").encode() if item else b""


def converted(resp, claude):
    if "text/event-stream" in resp.headers.get("Content-Type", ""):
        return EventStream(resp, claude)
    raw = resp.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("模型响应过大")
    result = BytesIO(dumps(normalized(json.loads(raw), claude)).encode())
    result.headers = resp.headers
    return result
