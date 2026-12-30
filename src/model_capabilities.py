"""Provider-advertised limits and explicit overrides belong to one model record."""
import json
import urllib.error
import urllib.request

from model_protocol import catalog_request
from yepgo_core.session import model_context_window
from yepgo_core.transport import _NoRedirect, shared_ssl_context


def migrate(db, ensure):
    ensure(db, "models", [("capabilities", "TEXT NOT NULL DEFAULT '{}'")])
    db.execute("""CREATE TRIGGER IF NOT EXISTS reset_model_capabilities
        AFTER UPDATE OF base_url,model_id,api_key,route_id ON models
        WHEN NEW.base_url IS NOT OLD.base_url OR NEW.model_id IS NOT OLD.model_id
          OR NEW.api_key IS NOT OLD.api_key OR NEW.route_id IS NOT OLD.route_id
        BEGIN UPDATE models SET capabilities='{}' WHERE id=NEW.id; END""")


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


def resolved(row):
    profile = json.loads(row.get("capabilities") or "{}")
    reported, manual = profile.get("provider", {}), profile.get("override", {})
    values = {**reported, **manual}
    sources = {k: "override" if k in manual else "provider" for k in values}
    if "context" not in values:
        values["context"] = values.get("input") or model_context_window(row["model_id"])
        sources["context"] = "input_bound" if "input" in values else "estimated"
    return {**values, "sources": sources}


def budget(attributes, max_tokens):
    output = int(max_tokens or 4096)
    output = min(output, attributes.get("output", output))
    window = attributes.get("context")
    if window:
        if attributes["sources"]["context"] in ("provider", "override"):
            output = min(output, max(1, window // 2))
            window -= output
        window = min(window, attributes.get("input", window))
    return output, window


def fetch(base, key):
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


def request(bot, data):
    mid = str(data.get("model") or "").removeprefix("pool:")
    if not mid:
        if any(data.get(k) for k in ("refresh", "reset", "override")):
            raise ValueError("修改前请指定模型库 ID")
        return [{"id": "pool:" + r["id"], "name": r["name"], "model": r["model_id"], **resolved(dict(r))}
                for r in bot.query("SELECT id,name,model_id,capabilities FROM models ORDER BY name,id")]
    row = bot.model_get(mid)
    if not row:
        raise ValueError("模型不存在")
    metadata = json.loads(row["capabilities"])
    if data.get("refresh"):
        if row["route_id"] and bot.query("SELECT 1 FROM local_router_catalog WHERE route_id=?", (row["route_id"],)):
            raise ValueError("本地路由请使用路由自身的同步功能")
        models = fetch(bot.validate_url(row["base_url"]), row["api_key"])
        if row["model_id"] not in models:
            raise ValueError("该账号目录中没有此模型，已保留原配置")
        metadata["provider"] = models[row["model_id"]]
    if data.get("reset"):
        metadata.pop("override", None)
    if edits := data.get("override"):
        if not isinstance(edits, dict) or edits.keys() - {"context", "input", "output", "tools", "reasoning"}:
            raise ValueError("无效的模型能力字段")
        for key, v in edits.items():
            if key in ("tools", "reasoning"):
                if type(v) is not bool:
                    raise ValueError("请使用布尔值")
            elif type(v) is not int or not (1 if key == "output" else 1024) <= v <= 100_000_000:
                raise ValueError("无效的 token 上限")
        metadata.setdefault("override", {}).update(edits)
    if metadata != json.loads(row["capabilities"]):
        packed = json.dumps(metadata)
        with bot.db() as db:
            if not db.execute("UPDATE models SET capabilities=?,revision=revision+1 WHERE id=? AND revision=?",
                              (packed, mid, row["revision"])).rowcount:
                raise ValueError("模型配置已变化，请重新读取")
        row["capabilities"] = packed
    return {"id": "pool:" + mid, "model": row["model_id"], **resolved(row)}
