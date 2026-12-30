"""Project permissions, shell safety redlines, and layered AGENTS.md discovery."""
from __future__ import annotations

from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
from typing import Any, Callable


class PolicyDenied(PermissionError):
    """Raised when a tool call is blocked by project permissions or safety redlines."""


_DENY_SHELL_PATTERNS = (
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+(/|\*|[a-z]:\\)", re.I),
    re.compile(r"\bformat\s+[a-z]:", re.I),
    re.compile(r"\bshutdown\b|\bmkfs\b", re.I),
    re.compile(r"\bdel(?:\.exe)?(?:\s+|(?=/))/[sqf]+.*[a-z]:\\", re.I),
    re.compile(r"\bremove-item\b.*-recurse.*([a-z]:\\|/)", re.I),
    re.compile(r"\b(?:powershell|pwsh)(?:\.exe)?\b.*\s-(?:e|ec|en|enc|encodedcommand)\b", re.I),
    re.compile(r"\b(?:invoke-expression|iex)\b", re.I),
    re.compile(r"\b(?:curl|wget|irm|invoke-restmethod)\b[^|\r\n]*\|\s*(?:sh|bash|zsh|iex|invoke-expression|powershell|pwsh)\b", re.I),
    re.compile(r"\b(?:python|python3|py|node)(?:\.exe)?\b.*\s-(?:c|e)\b.*(?:shutil\.rmtree|os\.remove|os\.unlink|fs\.rmsync)", re.I),
)

_HIGH_RISK_SHELL_PATTERNS = (
    re.compile(r"\bgit\s+push\b", re.I),
    re.compile(r"\bgit\s+reset\s+--hard\b", re.I),
    re.compile(r"\brm\s+-rf\b", re.I),
    re.compile(r"\bdrop\s+table\b", re.I),
)


def _is_recursive_delete(command: str) -> bool:
    for segment in re.split(r"[;&|\r\n]", command.lower()):
        m = re.search(r"(?:^|[\s\\/\"'])(remove-item|rmdir|rd|ri|rm|del|erase)(?:\.exe)?[\"']?(?:\s+|(?=/))(.+)", segment)
        if not m:
            continue
        verb = m.group(1)
        for token in (v.strip("\"'") for v in m.group(2).split()):
            if token == "--recursive" or re.fullmatch(r"(?:/[a-z]+)*/s(?:/[a-z]+)*", token):
                return True
            if token.startswith("-r"):
                base, sep, val = token.partition(":")
                if "-recurse".startswith(base) and (not sep or val in {"$true", "true", "1"}):
                    return True
            if verb == "rm" and re.fullmatch(r"-[a-z]*r[a-z]*", token):
                return True
    return False


def classify_shell_command(command: str) -> str:
    """Return 'deny', 'high_risk', 'allow' (strict read-only), or 'ask'."""
    cmd = str(command or "").strip()
    if not cmd:
        return "deny"
    if _is_recursive_delete(cmd) or any(p.search(cmd) for p in _DENY_SHELL_PATTERNS):
        return "deny"
    if any(p.search(cmd) for p in _HIGH_RISK_SHELL_PATTERNS):
        return "high_risk"
    if cmd in {"python --version", "git status"}:
        return "allow"
    return "ask"


def _norm_rel(raw: Any) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    norm = posixpath.normpath(text)
    return "" if norm == "." else norm


def _extract_patch_targets(patch_text: Any) -> list[tuple[str, bool]]:
    lines = str(patch_text or "").splitlines()
    targets: list[tuple[str, bool]] = []
    i = 0
    while i + 1 < len(lines):
        if lines[i].startswith("--- ") and lines[i + 1].startswith("+++ "):
            old_hdr = lines[i][4:].split("\t", 1)[0].strip()
            new_hdr = lines[i + 1][4:].split("\t", 1)[0].strip()
            is_del = new_hdr == "/dev/null"
            rel = (old_hdr[2:] if old_hdr.startswith("a/") else old_hdr) if is_del else (new_hdr[2:] if new_hdr.startswith("b/") else new_hdr)
            norm = _norm_rel(rel)
            if norm:
                targets.append((norm, is_del))
            i += 2
            continue
        i += 1
    return targets


def _rule_resource(tool: str, args: dict[str, Any]) -> str:
    if tool == "run_project_shell":
        return str(args.get("command") or "").strip()
    if tool == "manage_project_shell":
        return str(args.get("text") or args.get("action") or "list").strip()
    if args.get("path") is not None:
        return _norm_rel(args["path"])
    return str(args.get("name") or args.get("query") or args.get("pattern") or "").strip()


def match_permission_rules(rules: list[dict[str, Any]], tool: str, args: dict[str, Any]) -> tuple[str, str | None]:
    """Evaluate ordered project permission rules (last match wins)."""
    resource = _rule_resource(tool, args)
    if not rules:
        return resource, None
    checks: list[tuple[str, str]] = [(tool, resource)]
    if tool == "rename_project_file":
        src = _norm_rel(args.get("old_path"))
        dst = _norm_rel(args.get("new_path"))
        resource = f"{src} -> {dst}"
        checks = [(tool, src), (tool, dst), ("delete_project_file", src),
                  ("write_project_file", src), ("write_project_file", dst)]
    elif tool == "apply_project_patch":
        targets = _extract_patch_targets(args.get("patch"))
        if targets:
            resource = ", ".join(t[0] for t in targets)
            checks = []
            for rel, is_del in targets:
                checks.extend([(tool, rel), ("write_project_file", rel)])
                if is_del:
                    checks.append(("delete_project_file", rel))
    elif tool in {"replace_project_text", "delete_project_file"}:
        checks.append(("write_project_file", resource))

    def _one(t: str, res: str) -> str | None:
        for rule in reversed(rules):
            if not fnmatchcase(t, str(rule.get("tool", ""))):
                continue
            pat = str(rule.get("resource", "")).strip()
            eff = str(rule.get("effect", ""))
            if t == "run_project_shell" and eff == "allow":
                if res == pat:
                    return "allow"
            else:
                norm_pat = pat.replace("\\", "/").removeprefix("./")
                if fnmatchcase(os.path.normcase(res), os.path.normcase(norm_pat)):
                    return eff
        return None

    effects = [(r, _one(t, r)) for t, r in checks]
    for priority in ("deny", "ask"):
        for res_item, eff in effects:
            if eff == priority:
                return res_item or resource, priority
    return resource, effects[0][1] if effects else None


def load_project_permission_rules(project_dir: Path, *, rules_dir: Path | None = None) -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    if rules_dir is not None:
        key = hashlib.sha256(os.path.normcase(os.path.normpath(str(project_dir.resolve()))).encode()).hexdigest()[:32]
        path = rules_dir / f"{key}.json"
        if path.is_file() and not path.is_symlink():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    rules.extend(r for r in data if isinstance(r, dict))
            except (OSError, ValueError):
                pass
    local_rules = project_dir.resolve() / ".yepgo" / "permissions.json"
    if local_rules.is_file() and not local_rules.is_symlink():
        try:
            data = json.loads(local_rules.read_text(encoding="utf-8"))
            if isinstance(data, list):
                # Project-local rules may only restrict (deny/ask), never weaken host policy with allow.
                rules.extend(r for r in data if isinstance(r, dict) and r.get("effect") in ("deny", "ask"))
        except (OSError, ValueError):
            pass
    return rules


def enforce_tool_policy(
    tool: str,
    args: dict[str, Any],
    *,
    mode: str,
    read_only_tools: frozenset[str],
    rules: list[dict[str, Any]] = (),
    on_confirm: Callable[[str, str], bool] | None = None,
) -> None:
    """Enforce mode boundary, shell redlines, and project permission rules."""
    if mode == "plan" and tool not in read_only_tools:
        raise PolicyDenied(f"只读模式禁止执行 {tool}")
    if tool == "run_project_shell":
        cmd_str = str(args.get("command") or "").strip()
        verdict = classify_shell_command(cmd_str)
        if verdict == "deny":
            raise PolicyDenied("命令触碰安全红线，禁止执行")
        if verdict == "high_risk":
            if on_confirm is None or not on_confirm(tool, cmd_str):
                raise PolicyDenied(f"高风险命令未获批准，禁止执行 ({cmd_str[:80]})")
    resource, effect = match_permission_rules(list(rules), tool, args)
    if effect == "deny":
        raise PolicyDenied(f"项目权限禁止执行 {tool} ({resource})")
    if effect == "ask":
        if on_confirm is None or not on_confirm(tool, resource):
            raise PolicyDenied(f"用户未批准执行 {tool} ({resource})")


def load_root_instructions(project_dir: Path, *, max_chars: int = 6000) -> str:
    """Load root AGENTS.override.md or AGENTS.md once per session (frozen in system prompt)."""
    root = project_dir.resolve()
    for filename in ("AGENTS.override.md", "AGENTS.md"):
        candidate = root / filename
        if candidate.is_file() and not candidate.is_symlink():
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                clipped = text[:max_chars]
                return f"[Repository Instructions: {filename}]\n{clipped}"
    return ""


class SubdirInstructionTracker:
    """Lazily deliver unseen subdir AGENTS.md rules inside tool results (never mutating system prompt)."""

    def __init__(self, project_dir: Path, *, max_file_chars: int = 4000) -> None:
        self.root = project_dir.resolve()
        self.max_file_chars = max_file_chars
        self.delivered: set[str] = set()

    def check_path(self, rel_path: str) -> str:
        if not rel_path:
            return ""
        rel = Path(rel_path)
        parts = rel.parts[:-1] if (self.root / rel).is_file() or "." in rel.name else rel.parts
        collected: list[str] = []
        current = self.root
        for part in parts:
            current = current / part
            if current == self.root or not current.is_dir():
                continue
            for filename in ("AGENTS.override.md", "AGENTS.md"):
                cand = current / filename
                if not cand.is_file() or cand.is_symlink():
                    continue
                key = cand.relative_to(self.root).as_posix()
                if key in self.delivered:
                    break
                self.delivered.add(key)
                try:
                    text = cand.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    break
                if text:
                    collected.append(f"[{key}]\n{text[:self.max_file_chars]}")
                break
        return "\n\n".join(collected)
