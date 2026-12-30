"""Search, symbol outlining, references, repo map, and background shell management for CoreToolkit."""
from __future__ import annotations

import ast
from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import subprocess
import threading
from typing import Any, Callable
import uuid


def search_literal(
    root: Path,
    rg_path: str | None,
    iter_files: Callable[[], list[str]],
    query: str,
    glob_pat: str,
    file_limit: int,
) -> dict[str, Any]:
    if rg_path and not glob_pat.startswith("-"):
        cmd = [
            rg_path, "--hidden", "--line-number", "--no-heading", "--color", "never",
            "--fixed-strings", "--max-count", "51", "--glob", "!.git/**", "--glob", "!.yepgo-*",
        ]
        if glob_pat != "*":
            cmd.extend(["--glob", glob_pat])
        cmd.extend(["--", query, "."])
        try:
            proc = subprocess.run(
                cmd, cwd=str(root), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode in (0, 1):
                matches = []
                for row in proc.stdout.splitlines():
                    parts = row.split(":", 2)
                    if len(parts) != 3:
                        continue
                    rel = Path(parts[0]).as_posix()
                    try:
                        lineno = int(parts[1])
                    except ValueError:
                        continue
                    line = parts[2]
                    pos = line.find(query)
                    snip = line[max(0, pos - 60) : pos + 180] if pos >= 0 else line[:180]
                    matches.append({"path": rel, "line": lineno, "text": snip})
                    if len(matches) >= 50:
                        return {"matches": matches, "truncated": True}
                return {"matches": matches}
        except (OSError, subprocess.SubprocessError):
            pass
    bare_glob = glob_pat[3:] if glob_pat.startswith("**/") else None
    matches = []
    for rel in iter_files():
        if not (fnmatchcase(rel, glob_pat) or (bare_glob is not None and fnmatchcase(rel, bare_glob))):
            continue
        try:
            raw = (root / rel).read_bytes()
            if b"\x00" in raw or len(raw) > file_limit:
                continue
            lines = raw.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for idx, line in enumerate(lines, 1):
            pos = line.find(query)
            if pos >= 0:
                matches.append({"path": rel, "line": idx, "text": line[max(0, pos - 60) : pos + 180]})
                if len(matches) >= 50:
                    return {"matches": matches, "truncated": True}
    return {"matches": matches}


_JS_SYM_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:(class|interface|type|enum|struct|trait)\s+([A-Za-z_]\w*)|"
    r"(function|fn|func)\s+([A-Za-z_]\w*)|"
    r"(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)"
)


def code_symbols(target: Path, rel: str) -> dict[str, Any]:
    if not target.is_file():
        raise ValueError("文件不存在")
    text = target.read_text(encoding="utf-8", errors="replace")
    symbols: list[dict[str, Any]] = []
    if target.suffix.lower() == ".py":
        try:
            tree = ast.parse(text, filename=rel)
        except SyntaxError as exc:
            return {"path": rel, "symbols": [], "error": f"语法错误(第{exc.lineno}行): {exc.msg}"}
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append({
                    "name": node.name,
                    "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                    "line": node.lineno,
                    "end_line": getattr(node, "end_lineno", node.lineno),
                })
        symbols.sort(key=lambda s: (s["line"], s["name"]))
        return {"path": rel, "symbols": symbols[:200]}
    for lineno, line in enumerate(text.splitlines(), 1):
        m = _JS_SYM_RE.match(line)
        if not m:
            continue
        if m.group(2):
            symbols.append({"name": m.group(2), "kind": m.group(1), "line": lineno})
        elif m.group(4):
            symbols.append({"name": m.group(4), "kind": "function", "line": lineno})
        elif m.group(5):
            symbols.append({"name": m.group(5), "kind": "function", "line": lineno})
    return {"path": rel, "symbols": symbols[:200]}


def find_references(
    root: Path,
    iter_files: Callable[[], list[str]],
    symbol: str,
    glob_pat: str,
    file_limit: int,
) -> dict[str, Any]:
    word_re = re.compile(r"\b" + re.escape(symbol) + r"\b")
    bare_glob = glob_pat[3:] if glob_pat.startswith("**/") else None
    refs = []
    for rel in iter_files():
        if not (fnmatchcase(rel, glob_pat) or (bare_glob is not None and fnmatchcase(rel, bare_glob))):
            continue
        try:
            raw = (root / rel).read_bytes()
            if b"\x00" in raw or len(raw) > file_limit:
                continue
            lines = raw.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for idx, line in enumerate(lines, 1):
            if word_re.search(line):
                refs.append({"path": rel, "line": idx, "text": line.strip()[:160]})
                if len(refs) >= 80:
                    return {"symbol": symbol, "references": refs, "truncated": True}
    return {"symbol": symbol, "references": refs}


def repo_map(
    root: Path,
    iter_files: Callable[[int], list[str]],
    *,
    max_files: int = 40,
    max_chars: int = 2400,
) -> dict[str, Any]:
    code_exts = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs"}
    all_files = iter_files(500)
    lines: list[str] = []
    used = 0
    for rel in [f for f in all_files if Path(f).suffix.lower() in code_exts][:max_files]:
        sym = code_symbols(root / rel, rel)
        names = [f"{s['name']}:{s['line']}" for s in (sym.get("symbols") or [])[:10]]
        row = f"{rel} -> {', '.join(names)}" if names else rel
        if used + len(row) + 1 > max_chars:
            break
        lines.append(row)
        used += len(row) + 1
    if not lines:
        lines = all_files[:20]
    return {"map": "\n".join(lines), "total_files": len(all_files)}


class ShellManager:
    """Windowless foreground/background shell manager with read-cache invalidation."""

    def __init__(self, root: Path, on_complete: Callable[[], None]) -> None:
        self.root = root
        self._on_complete = on_complete
        self._shells: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def run(self, command: str, background: str = "false") -> dict[str, Any]:
        bg = background.strip().lower() in {"true", "1", "yes"}
        argv = (
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
            if os.name == "nt"
            else ["sh", "-c", command]
        )
        proc = subprocess.Popen(
            argv, cwd=str(self.root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        sid = uuid.uuid4().hex[:10]
        entry: dict[str, Any] = {"proc": proc, "command": command, "output": [], "done": False, "exit_code": None}

        def _drain() -> None:
            assert proc.stdout is not None
            for chunk in iter(lambda: proc.stdout.read(4096), ""):
                entry["output"].append(chunk)
            proc.wait()
            entry["exit_code"] = proc.returncode
            entry["done"] = True
            self._on_complete()

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()
        with self._lock:
            self._shells[sid] = entry
        if not bg:
            reader.join(timeout=15.0)
        out_text = "".join(entry["output"])
        if len(out_text) > 12000:
            out_text = out_text[:6000] + "\n...[truncated]...\n" + out_text[-5500:]
        if entry["done"]:
            return {"shell_id": sid, "status": "completed", "exit_code": entry["exit_code"], "output": out_text}
        return {"shell_id": sid, "status": "running", "output": out_text}

    def manage(self, action: str, shell_id: str) -> dict[str, Any]:
        act = action.strip().lower()
        with self._lock:
            if act == "list":
                return {"shells": [
                    {"shell_id": k, "command": v["command"][:120],
                     "status": "completed" if v["done"] else "running", "exit_code": v["exit_code"]}
                    for k, v in self._shells.items()
                ]}
            entry = self._shells.get(shell_id)
            if not entry:
                raise ValueError(f"找不到终端任务: {shell_id}")
            if act == "kill":
                if not entry["done"]:
                    entry["proc"].terminate()
                return {"shell_id": shell_id, "status": "killed"}
            if act == "read":
                text = "".join(entry["output"])[-12000:]
                return {"shell_id": shell_id, "status": "completed" if entry["done"] else "running",
                        "exit_code": entry["exit_code"], "output": text}
        raise ValueError("action 仅支持 list、read 或 kill")

    def close(self) -> None:
        with self._lock:
            entries = list(self._shells.values())
            self._shells.clear()
        for entry in entries:
            if not entry["done"]:
                try:
                    entry["proc"].terminate()
                except OSError:
                    pass
