"""Self-contained sandboxed project tools with file read cache and write deduplication."""
from __future__ import annotations

import ast
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import threading
import time
from typing import Any, Callable
import uuid

from .policy import PolicyDenied, SubdirInstructionTracker, enforce_tool_policy
from .tools_ops import ShellManager, code_symbols, find_references, repo_map, search_literal
from .tools_registry import CURRENT_CALL_ID

FILE_LIMIT = 2 * 1024 * 1024
IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", ".tox", "dist", "build", ".next", ".nuxt", ".amani",
})
READ_ONLY_TOOL_NAMES = frozenset({
    "read_project_file", "read_project_lines", "search_project", "glob_project_files",
    "code_symbols", "list_project", "find_references", "repo_map",
    "ask_project_question", "find_project_tools", "load_project_tools",
})


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        if os.name == "nt" and path.exists():
            return bool(os.lstat(path).st_file_attributes & 0x400)
    except OSError:
        return True
    return False


def safe_project_path(root: Path, rel: str) -> Path:
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        raise ValueError("无效的相对路径")
    cleaned = rel.strip().replace("\\", "/")
    if cleaned.startswith("/") or re.match(r"^[a-zA-Z]:", cleaned):
        raise ValueError("仅允许使用项目内的相对路径")
    root_res = root.resolve()
    parts = Path(cleaned).parts
    if any(p == ".." for p in parts):
        raise ValueError("路径不能越出项目目录")
    cur = root_res
    for part in parts:
        cur = cur / part
        if _is_link(cur):
            raise ValueError("禁止跟随符号链接或目录联接")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_res):
        raise ValueError("路径越出项目目录")
    return resolved


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".yepgo-{uuid.uuid4().hex}")
    try:
        tmp.write_bytes(data)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


class FileReadCache:
    """In-session stat-validated file read cache with canonical relative-path keys."""

    def __init__(self, max_entries: int = 128) -> None:
        self._lock = threading.Lock()
        self._max = max_entries
        # (norm_rel, start, limit) -> (mtime_ns, size, call_id, summary)
        self._entries: dict[tuple[str, int, int], tuple[int, int, str, dict[str, Any]]] = {}

    @staticmethod
    def _norm(rel: str) -> str:
        s = str(rel or "").strip().replace("\\", "/")
        return os.path.normcase(posixpath.normpath(s)) if s else ""

    def lookup(self, rel: str, start: int, limit: int, st: os.stat_result) -> tuple[str, dict[str, Any]] | None:
        key = (self._norm(rel), start, limit)
        with self._lock:
            row = self._entries.get(key)
            if row and row[0] == st.st_mtime_ns and row[1] == st.st_size:
                return row[2], row[3]
        return None

    def record(self, rel: str, start: int, limit: int, st: os.stat_result, call_id: str, meta: dict[str, Any]) -> None:
        key = (self._norm(rel), start, limit)
        with self._lock:
            if len(self._entries) >= self._max:
                self._entries.pop(next(iter(self._entries)))
            self._entries[key] = (st.st_mtime_ns, st.st_size, call_id, meta)

    def invalidate(self, rel: str | None = None) -> None:
        with self._lock:
            if rel is None:
                self._entries.clear()
                return
            norm = self._norm(rel)
            for key in [k for k in self._entries if k[0] == norm]:
                del self._entries[key]


def _apply_replace_edits(source_text: str, args: dict[str, Any]) -> str:
    edits = args.get("edits")
    if isinstance(edits, str) and edits.strip():
        edits = json.loads(edits)
    if edits is None or edits == "":
        edits = [args]
    elif args.get("old") or args.get("new"):
        raise ValueError("请仅使用 edits 数组或单组 old/new")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 64:
        raise ValueError("edits 须为 1 至 64 组替换")
    spans: list[tuple[int, int, str, int]] = []
    for idx, item in enumerate(edits, 1):
        if not isinstance(item, dict) or not isinstance(item.get("old"), str) or not item["old"] or not isinstance(item.get("new"), str):
            raise ValueError(f"第 {idx} 处缺少非空 old 或字符串 new")
        old = item["old"]
        pos = source_text.find(old)
        if pos < 0 or source_text.find(old, pos + 1) >= 0:
            reason = "未匹配到原文" if pos < 0 else "原文有多处匹配，请补充上下文"
            raise ValueError(f"第 {idx} 处{reason}，未写入任何改动")
        spans.append((pos, pos + len(old), item["new"], idx))
    parts: list[str] = []
    cursor = 0
    for start, end, rep, _ in sorted(spans):
        if start < cursor:
            raise ValueError("替换区间重叠，请合并后重试")
        parts.extend((source_text[cursor:start], rep))
        cursor = end
    parts.append(source_text[cursor:])
    return "".join(parts)


def _apply_unified_patch(root: Path, patch_text: str) -> list[tuple[str, bytes | None]]:
    lines = str(patch_text or "").splitlines()
    file_patches = []
    i = 0
    while i < len(lines):
        if lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            old_hdr = lines[i][4:].split("\t", 1)[0].strip()
            new_hdr = lines[i + 1][4:].split("\t", 1)[0].strip()
            rel = new_hdr[2:] if new_hdr.startswith("b/") else new_hdr
            if rel == "/dev/null":
                rel = old_hdr[2:] if old_hdr.startswith("a/") else old_hdr
            i += 2
            hunks = []
            while i < len(lines) and lines[i].startswith("@@ "):
                m = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[i])
                if not m:
                    raise ValueError("无效的 unified diff hunk 头")
                old_start = int(m.group(1))
                i += 1
                hunk_lines = []
                while i < len(lines) and not lines[i].startswith(("@@ ", "--- ", "diff --git ")):
                    if lines[i].startswith("\\ No newline"):
                        i += 1
                        continue
                    if lines[i] == "":
                        hunk_lines.append((" ", ""))
                        i += 1
                        continue
                    if lines[i][0] not in (" ", "+", "-"):
                        break
                    hunk_lines.append((lines[i][0], lines[i][1:]))
                    i += 1
                hunks.append((old_start, hunk_lines))
            file_patches.append((rel, old_hdr == "/dev/null", new_hdr == "/dev/null", hunks))
        else:
            i += 1
    if not file_patches:
        raise ValueError("未解析到有效的 unified diff")

    staged: list[tuple[str, bytes | None]] = []
    for rel, is_new, is_del, hunks in file_patches:
        target = safe_project_path(root, rel)
        if is_del:
            staged.append((rel, None))
            continue
        src_lines = [] if (is_new and not target.exists()) else target.read_text(encoding="utf-8").splitlines()
        out: list[str] = []
        cursor = 0
        for old_start, hunk_lines in hunks:
            idx = max(cursor, old_start - 1)
            def _match(pos_s: int) -> bool:
                pos = pos_s
                for tag, body in hunk_lines:
                    if tag in (" ", "-"):
                        if pos >= len(src_lines) or src_lines[pos] != body:
                            return False
                        pos += 1
                return True
            if not _match(idx):
                found = next((cand for d in range(1, 31) for cand in (idx - d, idx + d)
                              if cursor <= cand <= len(src_lines) and _match(cand)), None)
                if found is not None:
                    idx = found
            out.extend(src_lines[cursor:idx])
            pos = idx
            for tag, body in hunk_lines:
                if tag == " ":
                    if pos >= len(src_lines) or src_lines[pos] != body:
                        raise ValueError(f"补丁上下文不匹配: {rel}")
                    out.append(src_lines[pos]); pos += 1
                elif tag == "-":
                    if pos >= len(src_lines) or src_lines[pos] != body:
                        raise ValueError(f"补丁删除行不匹配: {rel}")
                    pos += 1
                elif tag == "+":
                    out.append(body)
            cursor = pos
        out.extend(src_lines[cursor:])
        staged.append((rel, ("\n".join(out) + ("\n" if out else "")).encode("utf-8")))
    return staged


def _syntax_diag(rel: str, text: str) -> list[dict[str, Any]]:
    suffix = Path(rel).suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(text, filename=rel)
        except SyntaxError as exc:
            return [{"path": rel, "line": exc.lineno or 1, "message": exc.msg or "SyntaxError"}]
    elif suffix == ".json":
        try:
            json.loads(text)
        except ValueError as exc:
            return [{"path": rel, "line": getattr(exc, "lineno", 1) or 1, "message": str(exc)}]
    return []


class CoreToolkit:
    """Fast, standalone project toolkit shared by CLI and Desktop coding sessions."""

    def __init__(
        self,
        project_dir: Path,
        *,
        mode: str = "edit",
        rules: list[dict[str, Any]] = (),
        on_confirm: Callable[[str, str], bool] | None = None,
        on_ask: Callable[[str, list[str]], dict[str, Any]] | None = None,
        read_cache: FileReadCache | None = None,
    ) -> None:
        self.root = project_dir.resolve()
        self.mode = mode
        self.rules = list(rules)
        self.on_confirm = on_confirm
        self.on_ask = on_ask
        self.read_cache = read_cache or FileReadCache()
        self.subdir_rules = SubdirInstructionTracker(self.root)
        self.changed_files: list[str] = []
        self._shells = ShellManager(self.root, self.read_cache.invalidate)
        self._rg = shutil.which("rg")

    def extended_schemas(self) -> list[dict[str, Any]]:
        def _s(name: str, desc: str, *req: str) -> dict[str, Any]:
            return {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": {
                        "type": "object",
                        "properties": {k: {"type": "string"} for k in req},
                        "required": list(req),
                        "additionalProperties": False,
                    },
                },
            }
        read_ext = [
            _s("list_project", "List relative file paths in the project."),
            _s("read_project_lines", "Read lines from a file starting at 1-based start.", "path", "start"),
            _s("find_references", "Find whole-word references to a symbol across project files.", "symbol", "glob"),
            _s("repo_map", "Outline classes and functions across key project source files."),
        ]
        edit_ext = [
            _s("apply_project_patch", "Apply a multi-file unified diff patch atomically.", "patch"),
            _s("delete_project_file", "Delete a file in the project.", "path"),
            _s("rename_project_file", "Rename or move a file in the project.", "old_path", "new_path"),
            _s("manage_project_shell", "Inspect or control background shells (list/read/kill).", "action", "shell_id"),
        ]
        return [*read_ext, *(edit_ext if self.mode == "edit" else [])]

    def _iter_files(self, limit: int = 5000) -> list[str]:
        found: list[str] = []
        for dirpath, dirs, files in os.walk(self.root, followlinks=False):
            here = Path(dirpath)
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not _is_link(here / d))
            for fn in sorted(files):
                if fn.startswith(".yepgo-") or fn.startswith(".amani-"):
                    continue
                p = here / fn
                if _is_link(p):
                    continue
                found.append(p.relative_to(self.root).as_posix())
                if len(found) >= limit:
                    return found
        return found

    def _record_changed(self, rel: str) -> None:
        if rel not in self.changed_files:
            self.changed_files.append(rel)

    def execute(self, name: str, raw_args: str, *, call_id: str = "") -> str:
        effective_id = call_id or CURRENT_CALL_ID.get()
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            if not isinstance(args, dict):
                raise ValueError("工具参数必须是 JSON 对象")
            enforce_tool_policy(
                name, args, mode=self.mode, read_only_tools=READ_ONLY_TOOL_NAMES,
                rules=self.rules, on_confirm=self.on_confirm,
            )
            result = self._dispatch(name, args, call_id=effective_id)
            return json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        except PolicyDenied as exc:
            return json.dumps({"error": str(exc), "denied": True}, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False, separators=(",", ":"))

    def _dispatch(self, name: str, args: dict[str, Any], *, call_id: str = "") -> Any:
        if name == "ask_project_question":
            question = str(args.get("question") or "").strip()
            raw_opts = args.get("options", "[]")
            options = json.loads(raw_opts) if isinstance(raw_opts, str) else raw_opts
            if not question or not isinstance(options, list) or len(options) > 4:
                raise ValueError("请提供有效问题和最多四个选项")
            if self.on_ask is None:
                raise ValueError("当前非交互环境，无法向用户提问")
            return self.on_ask(question, [str(x) for x in options])

        if name == "list_project":
            return {"files": self._iter_files(1000)}

        if name == "glob_project_files":
            pat = str(args.get("pattern") or "*").strip()
            if not pat or len(pat) > 160:
                raise ValueError("无效的 glob 模式")
            bare = pat[3:] if pat.startswith("**/") else None
            matched = [f for f in self._iter_files() if fnmatchcase(f, pat) or (bare is not None and fnmatchcase(f, bare))]
            out: dict[str, Any] = {"files": matched[:200]}
            if len(matched) > 200:
                out.update(total=len(matched), truncated=True)
            return out

        if name in ("read_project_file", "read_project_lines"):
            rel = str(args["path"])
            target = safe_project_path(self.root, rel)
            if not target.is_file():
                raise ValueError("文件不存在")
            st = target.stat()
            if st.st_size > FILE_LIMIT:
                raise ValueError("文件超过读取上限")
            start = max(1, int(args.get("start") or 1))
            default_lim = 80 if name == "read_project_lines" else 240
            limit = min(400, max(1, int(args.get("limit") or default_lim)))
            cached = self.read_cache.lookup(rel, start, limit, st)
            if cached is not None:
                prev_id, meta = cached
                return {"path": rel, "unchanged_since": prev_id, **meta}
            text = target.read_text(encoding="utf-8")
            lines = text.splitlines(keepends=True)
            if start > max(1, len(lines)):
                raise ValueError(f"起始行超出文件范围，共 {len(lines)} 行")
            seg = "".join(lines[start - 1 : start - 1 + limit])
            chunk = seg[:24000]
            actual = chunk.splitlines()
            end = start - 1 + len(actual)
            truncated = start > 1 or end < len(lines) or len(chunk) < len(seg)
            res: dict[str, Any] = {"path": rel, "text": chunk}
            meta: dict[str, Any] = {}
            if truncated:
                res.update(start=start, end=end, total_lines=len(lines), truncated=True)
                if end < len(lines):
                    res["next_start"] = end + 1
                meta = {"start": start, "end": end, "total_lines": len(lines)}
            else:
                meta = {"total_lines": len(lines)}
            if call_id:
                self.read_cache.record(rel, start, limit, st, call_id, meta)
            if extra_rules := self.subdir_rules.check_path(rel):
                res["directory_instructions"] = extra_rules
            return res

        if name == "search_project":
            query = str(args.get("query") or "")
            glob_pat = str(args.get("glob") or "*").strip() or "*"
            if not query.strip() or len(query) > 200 or "\n" in query:
                raise ValueError("请输入 1–200 字符的单行搜索词")
            return search_literal(self.root, self._rg, self._iter_files, query, glob_pat, FILE_LIMIT)

        if name == "code_symbols":
            rel = str(args["path"])
            return code_symbols(safe_project_path(self.root, rel), rel)

        if name == "find_references":
            sym = str(args.get("symbol") or "").strip()
            glob_pat = str(args.get("glob") or "*").strip() or "*"
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,119}", sym):
                raise ValueError("请输入有效的符号名称")
            return find_references(self.root, self._iter_files, sym, glob_pat, FILE_LIMIT)

        if name == "repo_map":
            return repo_map(self.root, self._iter_files)

        if name in ("write_project_file", "replace_project_text"):
            rel = str(args["path"])
            target = safe_project_path(self.root, rel)
            old_bytes = target.read_bytes() if target.is_file() else None
            if name == "replace_project_text":
                uses_crlf = b"\r\n" in (old_bytes or b"")
                old_text = (old_bytes.decode("utf-8", errors="replace") if old_bytes is not None else "").replace("\r\n", "\n")
                new_text = _apply_replace_edits(old_text, args)
                new_bytes = (new_text.replace("\n", "\r\n") if uses_crlf else new_text).encode("utf-8")
            else:
                new_text = str(args["text"])
                new_bytes = new_text.encode("utf-8")
            if len(new_bytes) > FILE_LIMIT:
                raise ValueError("文件超过写入上限")
            if old_bytes == new_bytes:
                return {"saved": rel, "unchanged": True}
            atomic_write_bytes(target, new_bytes)
            self.read_cache.invalidate(rel)
            self._record_changed(rel)
            res: dict[str, Any] = {"saved": rel}
            if diags := _syntax_diag(rel, new_text):
                res["diagnostics"] = diags
            return res

        if name == "delete_project_file":
            rel = str(args["path"])
            target = safe_project_path(self.root, rel)
            if not target.is_file():
                raise ValueError("文件不存在")
            target.unlink()
            self.read_cache.invalidate(rel)
            self._record_changed(rel)
            return {"deleted": rel}

        if name == "rename_project_file":
            old_rel, new_rel = str(args["old_path"]), str(args["new_path"])
            old_p, new_p = safe_project_path(self.root, old_rel), safe_project_path(self.root, new_rel)
            if not old_p.is_file():
                raise ValueError("源文件不存在")
            if new_p.exists():
                raise ValueError("目标路径已存在")
            new_p.parent.mkdir(parents=True, exist_ok=True)
            os.replace(old_p, new_p)
            self.read_cache.invalidate(old_rel)
            self.read_cache.invalidate(new_rel)
            self._record_changed(old_rel)
            self._record_changed(new_rel)
            return {"renamed": [old_rel, new_rel]}

        if name == "apply_project_patch":
            staged = _apply_unified_patch(self.root, str(args["patch"]))
            patched: list[str] = []
            for rel, data in staged:
                target = safe_project_path(self.root, rel)
                if data is None:
                    if target.is_file():
                        target.unlink()
                else:
                    atomic_write_bytes(target, data)
                self.read_cache.invalidate(rel)
                self._record_changed(rel)
                patched.append(rel)
            return {"patched": patched}

        if name == "run_project_shell":
            return self._shells.run(str(args.get("command") or ""), str(args.get("background") or "false"))

        if name == "manage_project_shell":
            return self._shells.manage(str(args.get("action") or "list"), str(args.get("shell_id") or ""))

        raise ValueError(f"未知工具: {name}")

    def close(self) -> None:
        self._shells.close()
