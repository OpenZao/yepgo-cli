"""Append-only canonical session trajectory store and threshold immutable compaction."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from uuid import uuid4


COMPACTION_PREFIX = "[Context Checkpoint Summary]"


def model_context_window(model_name: str | None) -> int:
    n = str(model_name or "").strip().lower()
    if not n:
        return 64000
    if "gemini" in n:
        return 200000
    if "claude" in n or any(t in n for t in ("gpt-5", "gpt-4.1", "o3", "o4")):
        return 180000
    if any(t in n for t in ("gpt-4o", "gpt-4-turbo", "o1")):
        return 120000
    if any(t in n for t in ("qwen", "glm", "kimi", "minimax", "deepseek")):
        return 96000 if "deepseek" not in n else 64000
    return 64000


def _str_tokens(text: str) -> int:
    if not text:
        return 0
    if text.isascii():
        return (len(text) + 3) // 4
    non_ascii = len(text) - len(text.encode("ascii", "ignore"))
    return non_ascii + (len(text) - non_ascii + 3) // 4


def estimate_message_tokens(msg: dict[str, Any]) -> int:
    content = msg.get("content")
    total = 6
    if isinstance(content, str):
        total += _str_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                total += _str_tokens(str(part.get("text") or "")) + (256 if part.get("type") == "image_url" else 8)
    for tc in msg.get("tool_calls") or ():
        fn = tc.get("function") or {}
        total += _str_tokens(str(fn.get("name") or "")) + _str_tokens(str(fn.get("arguments") or "")) + 10
    return total


def estimate_tokens(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int:
    total = sum(estimate_message_tokens(m) for m in messages)
    if tools:
        total += _str_tokens(json.dumps(tools, ensure_ascii=False, separators=(",", ":")))
    return total


def _group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            grp = [msg]
            i += 1
            while i < n and messages[i].get("role") == "tool":
                grp.append(messages[i])
                i += 1
            groups.append(grp)
        else:
            groups.append([msg])
            i += 1
    return groups


def summarize_message_groups(groups: list[list[dict[str, Any]]], *, max_chars: int = 4000) -> str:
    """Create a structured, deterministic checkpoint summary for older trajectory groups."""
    lines = [COMPACTION_PREFIX]
    reads: list[str] = []
    writes: list[str] = []
    notes: list[str] = []
    for grp in groups:
        head = grp[0]
        role = head.get("role")
        content = head.get("content")
        text = content if isinstance(content, str) else ""
        if role == "user" and text:
            notes.append("U: " + " ".join(text.split())[:220])
        elif role == "assistant":
            if text and not text.startswith(COMPACTION_PREFIX):
                notes.append("A: " + " ".join(text.split())[:220])
            by_id = {str(m.get("tool_call_id") or ""): str(m.get("content") or "") for m in grp[1:]}
            for tc in head.get("tool_calls") or ():
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "")
                try:
                    targs = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    targs = {}
                path = str(targs.get("path") or targs.get("pattern") or targs.get("query") or "")
                res_txt = by_id.get(str(tc.get("id") or ""), "")[:140]
                if tname in ("write_project_file", "replace_project_text", "apply_project_patch", "delete_project_file", "rename_project_file"):
                    writes.append(f"{tname}({path})")
                elif tname in ("read_project_file", "read_project_lines", "code_symbols", "search_project", "glob_project_files"):
                    reads.append(f"{tname}({path})")
                else:
                    notes.append(f"T {tname}({path}): {res_txt}")
    if writes:
        lines.append("Modified: " + ", ".join(dict.fromkeys(writes))[:800])
    if reads:
        lines.append("Inspected: " + ", ".join(dict.fromkeys(reads))[:800])
    if notes:
        lines.append("Exchanges:\n" + "\n".join(notes[-24:]))
    joined = "\n".join(lines)
    return joined[:max_chars] if len(joined) > max_chars else joined


def compact_messages_threshold(
    messages: list[dict[str, Any]],
    *,
    model_name: str = "",
    context_window: int | None = None,
    tools: list[dict[str, Any]] | None = None,
    threshold_ratio: float = 0.68,
    keep_recent_groups: int = 6,
    force: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Compact older messages ONLY when crossing context threshold, preserving append-only prefix below threshold."""
    window = context_window or model_context_window(model_name)
    threshold = max(2000, int(window * threshold_ratio))
    total = estimate_tokens(messages, tools)
    if not force and total < threshold:
        return messages, False
    if not messages:
        return messages, False
    has_sys = messages[0].get("role") == "system"
    sys_msg = [messages[0]] if has_sys else []
    body = messages[1:] if has_sys else messages
    groups = _group_turns(body)
    if len(groups) <= keep_recent_groups:
        return messages, False
    older, kept = groups[:-keep_recent_groups], groups[-keep_recent_groups:]
    summary = summarize_message_groups(older)
    kept_flat = [m for g in kept for m in g]
    compacted = [*sys_msg, {"role": "assistant", "content": summary}, *kept_flat]
    if not force and estimate_tokens(compacted, tools) >= total:
        return messages, False
    return compacted, True


def sanitize_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and normalize a canonical OpenAI-style chat message for append-only storage."""
    if not isinstance(msg, dict):
        return None
    role = msg.get("role")
    if role == "tool":
        tid = msg.get("tool_call_id")
        content = msg.get("content")
        if not isinstance(tid, str) or not isinstance(content, str):
            return None
        out = {"role": "tool", "tool_call_id": tid, "content": content}
        if isinstance(msg.get("name"), str) and msg["name"]:
            out["name"] = msg["name"]
        return out
    if role == "assistant":
        content = msg.get("content")
        tcs = msg.get("tool_calls")
        out_a: dict[str, Any] = {"role": "assistant", "content": content if isinstance(content, str) else ""}
        if isinstance(tcs, list) and tcs:
            out_a["tool_calls"] = tcs
        elif not out_a["content"]:
            return None
        return out_a
    if role == "user":
        content = msg.get("content")
        if isinstance(content, str) and content:
            return {"role": "user", "content": content}
        if isinstance(content, list) and content:
            return {"role": "user", "content": content}
    return None


class SessionStore:
    """Persistent WAL SQLite append-only tree store with connection reuse across turns."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _open(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.db_path.resolve() != self.db_path or (self.db_path.exists() and self.db_path.stat().st_nlink != 1):
            raise ValueError("无法安全地打开会话历史数据库。")
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS turns ("
            "id TEXT PRIMARY KEY, parent TEXT, stamp REAL, label TEXT, messages TEXT, usage TEXT, reset INT)"
        )
        conn.commit()
        self._conn = conn
        return conn

    def append(self, parent: str, messages: list[dict[str, Any]], usage: dict[str, Any], *, reset: bool = False, label: str = "") -> str:
        node = uuid4().hex
        clean_msgs = [m for m in (sanitize_message(x) for x in messages) if m is not None]
        if not clean_msgs:
            return parent
        first_text = ""
        for m in clean_msgs:
            if isinstance(m.get("content"), str) and m["content"]:
                first_text = m["content"]
                break
        title = "".join(c if c.isprintable() else " " for c in (label or first_text))[:64]
        with self._lock:
            db = self._open()
            db.execute(
                "INSERT INTO turns VALUES (?,?,?,?,?,?,?)",
                (node, parent, time.time(), title,
                 json.dumps(clean_msgs, ensure_ascii=False, separators=(",", ":")),
                 json.dumps(usage, ensure_ascii=False, separators=(",", ":")),
                 int(reset)),
            )
            db.commit()
        return node

    def list_nodes(self, *, tree: bool = False, limit: int = 100) -> list[tuple[str, str, float, str]]:
        with self._lock:
            db = self._open()
            query = "SELECT id,parent,stamp,label FROM turns"
            if not tree:
                query += " WHERE id NOT IN (SELECT parent FROM turns)"
            return list(db.execute(query + " ORDER BY stamp DESC LIMIT ?", (limit,)))

    def load_chain(self, head: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        chain: list[list[dict[str, Any]]] = []
        seen: set[str] = set()
        saved_usage: dict[str, Any] = {}
        node = head
        with self._lock:
            db = self._open()
            while node:
                if node in seen:
                    raise ValueError("会话历史存在循环，无法恢复。")
                seen.add(node)
                row = db.execute("SELECT parent,messages,usage,reset FROM turns WHERE id=?", (node,)).fetchone()
                if not row:
                    raise ValueError("会话记录不完整。")
                parent, raw_msgs, raw_usage, reset = row
                if node == head:
                    parsed_u = json.loads(raw_usage)
                    if not isinstance(parsed_u, dict):
                        raise ValueError("无效的会话用量记录。")
                    saved_usage = parsed_u
                batch = json.loads(raw_msgs)
                if not isinstance(batch, list):
                    raise ValueError("无效的会话消息列表。")
                cleaned = []
                for item in batch:
                    s = sanitize_message(item)
                    if s is None:
                        raise ValueError("无效的会话消息。")
                    cleaned.append(s)
                chain.append(cleaned)
                node = "" if reset else parent
        return [m for chunk in reversed(chain) for m in chunk], saved_usage

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                self._conn = None
