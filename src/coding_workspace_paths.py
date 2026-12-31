"""Path and size policy shared by workcopy creation, review and terminal observation."""
import os
from pathlib import Path, PureWindowsPath
import stat

IGNORED = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", ".next"}
SECRET_SUFFIXES = {".pem", ".key", ".pfx", ".sqlite", ".sqlite3", ".db"}
FILE_LIMIT = 1024 * 1024


def is_reserved_path_name(name):
    if os.name != "nt":
        return False
    check = getattr(os.path, "isreserved", None)
    return check(name) if check else PureWindowsPath(name).is_reserved()


def excluded(name):
    low = name.lower()
    return (low in IGNORED or low.startswith((".env", ".ssh", ".git-", ".amani-"))
            or Path(low).suffix in SECRET_SUFFIXES)


def linked(path):
    if path.is_symlink():
        return True
    if os.name != "nt":
        return False
    try:
        return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except FileNotFoundError:
        return False


def safe_path(root, value):
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ValueError("请使用项目内的相对路径")
    parts = value.split("/")
    if any(part in ("", ".", "..") or part.casefold() == ".amani" or excluded(part)
           or part.endswith((" ", ".")) or is_reserved_path_name(part) for part in parts):
        raise ValueError("该文件不在编程会话的访问范围")
    path = root.joinpath(*parts)
    if not path.resolve().is_relative_to(root.resolve()) or any(
        linked(root.joinpath(*parts[:index])) for index in range(1, len(parts) + 1)
    ):
        raise ValueError("该文件不在编程会话的访问范围")
    return path
