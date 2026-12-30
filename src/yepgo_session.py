"""Private conversation history for the interactive CLI, partitioned by project and route."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from yepgo_core.session import SessionStore, compact_messages_threshold, model_context_window, sanitize_message


def clean(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def _folder(project):
    home = Path(os.getenv("YEPGO_CLI_HOME") or Path.home() / ".yepgo").expanduser().resolve()
    root = (home / "sessions").resolve()
    if home.is_relative_to(project) or root.is_relative_to(project):
        raise ValueError("会话目录不能位于工作项目内。请设置独立的 YEPGO_CLI_HOME。")
    return root


class Dialogue:
    def __init__(self, project, provider, model, account, green):
        self.project = Path(project).resolve()
        self.provider, self.model, self.green = provider, model, green
        binding = [os.path.normcase(str(self.project)), provider, model, account]
        self.scope = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
        self._store: SessionStore | None = None
        self.runtime = None
        self.new()

    def new(self):
        self.head = ""
        self.history = []
        self.usage = {}
        self.tools = []
        self.loaded = []
        self.skills = []
        self.tool_mode = None
        self.events = []
        self.checkpoint = None
        if self.runtime is not None:
            self.runtime.reset_session()

    def _get_store(self) -> SessionStore:
        root = _folder(self.project)
        path = root / (self.scope + ".sqlite3")
        if self._store is not None and self._store.db_path != path:
            self._store.close()
            self._store = None
        if self._store is None:
            self._store = SessionStore(path)
        return self._store

    def close(self):
        if self._store is not None:
            self._store.close()
            self._store = None
        if self.runtime is not None:
            self.runtime.close()
            self.runtime = None

    def remember(self, messages, usage, *, reset=False, label=""):
        cleaned = [m for m in (sanitize_message(row) for row in (messages or ())) if m is not None]
        if not cleaned:
            return
        if not self.head and self.history and not reset:
            cleaned = self.history + cleaned
            reset = True
        self.history = cleaned[:] if reset else self.history + cleaned
        self.usage = usage
        try:
            store = self._get_store()
            self.head = store.append(self.head, cleaned, usage, reset=reset, label=label)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.head = ""
            print(f"  会话仅保留在内存中，保存失败 · {clean(exc)}")

    def select(self, *, tree=False):
        store = self._get_store()
        rows = store.list_nodes(tree=tree, limit=100)
        if not rows:
            print("  当前项目、账号和模型暂无历史会话。")
            return
        for i, (node, parent, stamp, title) in enumerate(rows, 1):
            branch = f"{parent[:6] or '根'} → {node[:6]}  " if tree else ""
            date = time.strftime("%m-%d %H:%M", time.localtime(stamp))
            print(f"  {i:2}  {date}  {branch}{clean(title)}")
        answer = input("  选择会话编号，回车取消 > ").strip()
        if not answer.isdecimal() or len(answer) > 3 or not 1 <= int(answer) <= len(rows):
            return
        head = rows[int(answer) - 1][0]
        history, saved = store.load_chain(head)
        self.new()
        self.head, self.usage = head, saved
        self.history = history
        print(f"  已恢复 {len(self.history)} 条消息 · {head[:6]}")
        text_rows = [r for r in self.history if r.get("role") in ("user", "assistant") and isinstance(r.get("content"), str) and r["content"]]
        for row in text_rows[-2:]:
            print(f"  {row['role']}  {clean(row['content'])[:220]}")

    def compact(self):
        compacted, did = compact_messages_threshold(
            self.history, model_name=self.model, force=True, keep_recent_groups=4,
        )
        if not self.history or not did:
            print("  当前记录较短，无需压缩。")
            return
        self.remember(compacted, {}, reset=True, label="压缩后的会话")
        if self.runtime is not None:
            self.runtime.reset_session()
        print("  已压缩后续上下文，原记录可从 /tree 恢复。")


def usage_line(values, model):
    def count(key):
        value = values.get(key)
        return f"{value:,}" if isinstance(value, int) else "—"

    total = values.get("total_input")
    hits = values.get("total_cached_input")
    cache = f"{hits / total:.1%}" if total and hits is not None else "—"
    current = values.get("input")
    actual = current is not None
    if not actual:
        current = values.get("estimate")
    context = "—"
    if current is not None:
        limit = values.get("context_window") or model_context_window(model)
        context = f"{'' if actual else '约 '}{current:,} / {limit:,}（约 {current / limit:.1%}）"
    return (f"Token ↑ {count('total_input')}  ↓ {count('total_output')}  "
            f"缓存 {cache}  ·  上下文 {context}")
