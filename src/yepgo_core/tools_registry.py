"""Static, cache-stable core tool schemas and zero-invalidation extended tool dispatch."""
from __future__ import annotations

from contextvars import ContextVar
import json
from typing import Any, Callable


CURRENT_CALL_ID: ContextVar[str] = ContextVar("yepgo_current_call_id", default="")


CORE_READ_NAMES = frozenset({
    "read_project_file",
    "search_project",
    "glob_project_files",
    "code_symbols",
    "ask_project_question",
})

CORE_EDIT_NAMES = frozenset({
    "write_project_file",
    "replace_project_text",
    "run_project_shell",
})

PARALLEL_SAFE_READS = frozenset({
    "read_project_file",
    "read_project_lines",
    "search_project",
    "glob_project_files",
    "code_symbols",
    "list_project",
    "find_references",
    "repo_map",
    "kb_search",
    "kb_toc",
    "kb_read",
    "web_search",
    "fetch_url_content",
    "find_project_tools",
})

_GROUPS = {
    "files": ("list_project", "read_project_lines", "apply_project_patch", "rename_project_file", "delete_project_file"),
    "code": ("repo_map", "find_references", "query_project_semantics"),
    "tests": ("run_project_tests", "manage_project_shell", "verify_page_replay"),
    "web": ("web_search", "fetch_url_content"),
    "knowledge": ("kb_read", "kb_search", "kb_toc", "read_project_memory", "update_project_memory",
                  "read_session_history", "search_project_history"),
    "skills": ("invoke_skill", "read_installed_skill", "read_team_project_skill"),
    "plans": ("update_project_todos", "create_coding_goal", "update_coding_goal_status"),
    "media": ("inspect_media", "generate_image", "generate_coding_media"),
}
_GROUP_BY_NAME = {name: grp for grp, names in _GROUPS.items() for name in names}


def tool_group(name: str) -> str:
    if name.startswith("mcp__"):
        return "mcp"
    if "subagent" in name or name == "run_project_dag":
        return "agents"
    return _GROUP_BY_NAME.get(name, "core" if name in (CORE_READ_NAMES | CORE_EDIT_NAMES) else "other")


def _fn(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


def core_tool_schemas(mode: str, *, include_extensions: bool = True, include_ask: bool = True) -> list[dict[str, Any]]:
    """Return deterministically ordered, ultra-compact static tool schemas."""
    tools: list[dict[str, Any]] = [
        _fn("code_symbols", "List classes and functions with line numbers in a source file.",
            {"path": {"type": "string"}}, ["path"]),
        _fn("glob_project_files", "Find project files matching a glob pattern.",
            {"pattern": {"type": "string"}}, ["pattern"]),
        _fn("read_project_file", "Read UTF-8 file lines (1-based start, max 400 lines).",
            {"path": {"type": "string"},
             "start": {"type": "integer", "minimum": 1},
             "limit": {"type": "integer", "minimum": 1, "maximum": 400}},
            ["path"]),
        _fn("search_project", "Find literal text across project files.",
            {"query": {"type": "string"}, "glob": {"type": "string"}}, ["query"]),
    ]
    if mode == "edit":
        edit_pair = {"old": {"type": "string"}, "new": {"type": "string"}}
        tools.extend([
            _fn("replace_project_text", "Exact atomic replacement(s) in one file; use old/new or edits array.",
                {"path": {"type": "string"}, **edit_pair,
                 "edits": {"type": "array", "minItems": 1, "maxItems": 64,
                           "items": {"type": "object", "properties": edit_pair,
                                     "required": ["old", "new"], "additionalProperties": False}}},
                ["path"]),
            _fn("run_project_shell", "Run a shell command in the project directory.",
                {"command": {"type": "string"}, "background": {"type": "string"}}, ["command"]),
            _fn("write_project_file", "Create or overwrite a UTF-8 file.",
                {"path": {"type": "string"}, "text": {"type": "string"}}, ["path", "text"]),
        ])
    if include_ask:
        tools.append(
            _fn("ask_project_question", "Ask the user to decide; options is a JSON array of up to 4 choices or [].",
                {"question": {"type": "string"}, "options": {"type": "string"}}, ["question", "options"])
        )
    if include_extensions:
        tools.extend([
            _fn("call_project_tool", "Invoke an extended tool discovered via find_project_tools.",
                {"name": {"type": "string"}, "arguments": {"type": "object"}}, ["name", "arguments"]),
            _fn("find_project_tools", "Discover unlisted extra tools by keyword/group (files,code,tests,web,skills,mcp,agents,plans,knowledge,media); skip if already listed.",
                {"query": {"type": "string"}}, ["query"]),
        ])
    tools.sort(key=lambda t: t["function"]["name"])
    return tools


def _compact_schema(spec: dict[str, Any]) -> dict[str, Any]:
    fn = spec.get("function") or {}
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    return {
        "name": fn.get("name", ""),
        "group": tool_group(str(fn.get("name", ""))),
        "description": str(fn.get("description") or "")[:90],
        "required": list(params.get("required") or ()),
        "properties": {k: v.get("type", "string") for k, v in props.items() if isinstance(v, dict)},
    }


_CN_GROUP_ALIASES = (
    ("代码", "code"), ("符号", "code"), ("文件", "files"), ("补丁", "files"), ("目录", "files"),
    ("测试", "tests"), ("终端", "tests"), ("网页", "web"), ("搜索", "web"), ("技能", "skills"),
    ("知识", "knowledge"), ("记忆", "knowledge"), ("代理", "agents"), ("计划", "plans"), ("媒体", "media"),
)


class ToolRegistry:
    """Keeps top-level LLM tools[] immutable while serving all authorized core and extended tools."""

    def __init__(
        self,
        *,
        mode: str,
        executor: Callable[[str, str], str],
        all_specs: list[dict[str, Any]] | None = None,
        include_ask: bool = True,
        extra_schemas: list[dict[str, Any]] | None = None,
    ) -> None:
        self.mode = mode
        self._executor = executor
        self._all_by_name: dict[str, dict[str, Any]] = {}
        for spec in all_specs or ():
            name = str((spec.get("function") or {}).get("name") or "")
            if name:
                self._all_by_name[name] = spec

        core_allowed = set(CORE_READ_NAMES)
        if not include_ask:
            core_allowed.discard("ask_project_question")
        if mode == "edit":
            core_allowed |= set(CORE_EDIT_NAMES)

        self._extended: dict[str, dict[str, Any]] = {
            name: spec for name, spec in sorted(self._all_by_name.items()) if name not in core_allowed
        }
        has_ext = bool(self._extended)
        self.static_tools = core_tool_schemas(mode, include_extensions=has_ext, include_ask=include_ask)
        if self._all_by_name:
            # Respect host-filtered subsets (e.g. unattended scope) when explicit specs were passed.
            allowed_core = set(self._all_by_name) | {"find_project_tools", "call_project_tool"}
            self.static_tools = [t for t in self.static_tools if t["function"]["name"] in allowed_core]
        if extra_schemas:
            seen = {t["function"]["name"] for t in self.static_tools}
            for spec in extra_schemas:
                name = str((spec.get("function") or {}).get("name") or "")
                if name and name not in seen:
                    self.static_tools.append(spec)
                    seen.add(name)
            self.static_tools.sort(key=lambda t: t["function"]["name"])

        self.core_names = {t["function"]["name"] for t in self.static_tools}
        self.authorized_names = self.core_names | set(self._extended)

    def all_tool_names(self) -> list[str]:
        return sorted(self.authorized_names - {"find_project_tools", "call_project_tool"})

    def find(self, query: str) -> dict[str, Any]:
        q = str(query or "").strip().lower()
        terms = [t for t in q.replace(",", " ").split() if t]
        for cn, en in _CN_GROUP_ALIASES:
            if cn in q and en not in terms:
                terms.append(en)
        matches: list[dict[str, Any]] = []
        for name, spec in sorted(self._extended.items()):
            grp = tool_group(name)
            desc = str((spec.get("function") or {}).get("description") or "").lower()
            hay = f"{name.lower()} {grp} {desc}"
            if not terms or q in ("*", "all") or any(term in hay for term in terms):
                matches.append(_compact_schema(spec))
        groups = sorted({tool_group(name) for name in self._extended})
        return {
            "tools": matches[:12],
            "total": len(matches),
            "groups": groups,
            "note": "Invoke any listed tool via call_project_tool(name, arguments).",
        }

    def dispatch(self, name: str, raw_args: str, *, call_id: str = "") -> str:
        token = CURRENT_CALL_ID.set(call_id)
        try:
            return self._dispatch_inner(name, raw_args)
        finally:
            CURRENT_CALL_ID.reset(token)

    def _dispatch_inner(self, name: str, raw_args: str) -> str:
        if name == "find_project_tools":
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except ValueError:
                args = {}
            q = args.get("query", "") if isinstance(args, dict) else ""
            return json.dumps(self.find(str(q)), ensure_ascii=False, separators=(",", ":"))

        if name == "load_project_tools":
            # Graceful zero-mutation compatibility: never alter tools[] or break KV cache.
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except ValueError:
                args = {}
            q = ""
            if isinstance(args, dict):
                q = str(args.get("tool") or args.get("group") or "")
            info = self.find(q)
            available = sorted(self.core_names - {"find_project_tools", "call_project_tool"})
            info["core_ready"] = available
            return json.dumps(info, ensure_ascii=False, separators=(",", ":"))

        if name == "call_project_tool":
            try:
                parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except ValueError as exc:
                return json.dumps({"error": f"参数 JSON 无效: {exc}"}, ensure_ascii=False, separators=(",", ":"))
            if not isinstance(parsed, dict) or not isinstance(parsed.get("name"), str):
                return json.dumps({"error": "call_project_tool 需要 name(string) 和 arguments(object)"}, ensure_ascii=False, separators=(",", ":"))
            target_name = parsed["name"].strip()
            target_args = parsed.get("arguments")
            if isinstance(target_args, str):
                target_raw = target_args
            elif isinstance(target_args, dict):
                target_raw = json.dumps(target_args, ensure_ascii=False, separators=(",", ":"))
            elif target_args is None:
                target_raw = "{}"
            else:
                return json.dumps({"error": "arguments 必须是 JSON 对象"}, ensure_ascii=False, separators=(",", ":"))
            if target_name in {"call_project_tool", "find_project_tools", "load_project_tools"}:
                return json.dumps({"error": "不能递归调用元工具"}, ensure_ascii=False, separators=(",", ":"))
            if target_name not in self.authorized_names:
                return json.dumps({"error": f"当前模式或权限未授权工具: {target_name}"}, ensure_ascii=False, separators=(",", ":"))
            return self._executor(target_name, target_raw)

        if name not in self.authorized_names:
            return json.dumps({"error": f"本轮未授权调用工具: {name}"}, ensure_ascii=False, separators=(",", ":"))
        return self._executor(name, raw_args)
