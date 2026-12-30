"""Project references and session-local checkpoints for file tools."""
from contextlib import contextmanager
from difflib import unified_diff
import json
import os
from pathlib import Path
import stat
import tempfile

from coding_workspace_paths import FILE_LIMIT, excluded, linked, safe_path


def project_files(project):
    root = Path(project).resolve()
    paths = []
    for base, dirs, files in os.walk(root):
        here = Path(base)
        dirs[:] = sorted(d for d in dirs if not excluded(d) and not d.startswith(".")
                         and not linked(here / d) and d.isprintable())
        for name in sorted(files):
            if not name.isprintable() or excluded(name) or linked(here / name):
                continue
            paths.append((here / name).relative_to(root).as_posix())
            if len(paths) == 20000:
                return paths
    return paths


def _targets(name, raw):
    if name in ("write_project_file", "delete_project_file", "replace_project_text"):
        return [json.loads(raw)["path"]]
    if name == "rename_project_file":
        args = json.loads(raw)
        return [args["old_path"], args["new_path"]]
    if name == "apply_project_patch":
        lines = json.loads(raw)["patch"].splitlines()
        paths = []
        for old, new in zip(lines, lines[1:]):
            if old.startswith("--- ") and new.startswith("+++ "):
                target = new[4:].split("\t")[0].strip()
                if target == "/dev/null":
                    target = old[4:].split("\t")[0].strip().removeprefix("a/")
                else:
                    target = target.removeprefix("b/")
                paths.append(target)
        return paths
    return []


def _read(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > FILE_LIMIT or info.st_nlink > 1:
        raise ValueError("仅支持普通小文件")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _restore(path, version):
    if version is None:
        path.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        target = Path(tmp.name)
        tmp.write(version[0])
    try:
        target.chmod(version[1])
        target.replace(path)
    finally:
        target.unlink(missing_ok=True)


class Checkpoint:
    def __init__(self, project):
        self.root = project
        self.before, self.after = {}, {}
        self.conflict = False

    def read(self, names):
        snapshots = {}
        for rel in names:
            path = safe_path(self.root, rel)
            alias = next((p for p in self.after if os.path.normcase(p) == os.path.normcase(rel)), rel)
            snapshots[alias] = _read(path)
        return snapshots

    @contextmanager
    def track(self, name, raw):
        try:
            start = self.read(_targets(name, raw))
        except (KeyError, TypeError, ValueError, OSError):
            self.conflict = True
            start = {}
        try:
            yield
        finally:
            try:
                end = self.read(start)
                for path, version in start.items():
                    if end[path] == version:
                        continue
                    if path in self.after and self.after[path] != version:
                        self.conflict = True
                    self.before.setdefault(path, version)
                    self.after[path] = end[path]
                    if self.after[path] == self.before[path]:
                        del self.before[path], self.after[path]
            except (OSError, ValueError):
                self.conflict = True

    def diff(self):
        def lines(version):
            return version[0].decode("utf8", "replace").splitlines() if version else []

        for p in self.before:
            yield from unified_diff(lines(self.before[p]), lines(self.after[p]), "a/" + p, "b/" + p, lineterm="")

    def undo(self):
        if self.conflict or self.read(self.after) != self.after:
            raise ValueError("文件有其他改动或检查点不完整，已取消撤销。")
        restored = []
        try:
            for p, value in self.before.items():
                path = safe_path(self.root, p)
                if _read(path) != self.after[p]:
                    raise ValueError("文件已变化，取消撤销。")
                _restore(path, value)
                restored.append(p)
        except (OSError, ValueError):
            for p in reversed(restored):
                path = safe_path(self.root, p)
                if _read(path) == self.before[p]:
                    _restore(path, self.after[p])
            raise
