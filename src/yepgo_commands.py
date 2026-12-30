"""Live slash commands for visible terminal prompts. Secrets and consent use native input."""
from contextlib import contextmanager
import os
import shutil
import sys
import unicodedata


_LABELS = {
    "/subscriptions": "本机订阅",
    "/provider": "选择 API 服务商",
    "/model": "切换模型",
    "/key": "重输密钥",
    "/exit": "退出",
    "/mode": "切换计划 / 编辑",
    "/plan": "只读规划",
    "/edit": "编辑模式",
    "/new": "新会话",
    "/resume": "恢复会话",
    "/status": "当前状态",
    "/usage": "Token 与缓存",
    "/tools": "查看工具",
    "/diff": "查看本次文件改动",
    "/review": "只读审查代码",
    "/undo": "撤销上一轮文件工具改动",
    "/fork": "从当前会话分支",
    "/tree": "查看会话分支与历史节点",
    "/compact": "压缩上下文",
    "/clear": "清空当前上下文",
    "/permissions": "查看与切换权限",
    "/skills": "查看技能",
    "/mcp": "查看 MCP 工具",
    "/agents": "子任务活动",
    "/tasks": "本轮执行记录",
    "/doctor": "环境诊断",
    "/help": "快捷帮助",
}
_PICKER = ("/subscriptions", "/provider", "/model", "/key", "/exit")
_SHORTCUTS = {"/q": "/exit", "/t": "/tree", "/u": "/undo", "/d": "/diff",
              "/c": "/compact", "/s": "/subscriptions", "/p": "/provider",
              "/m": "/model", "/r": "/resume", "/k": "/key", "/n": "/new", "/h": "/help"}


class Navigate(Exception):
    """Leave the current picker, including any selected model and credentials."""


def _matches(text, commands):
    if not text.startswith("/"):
        return []
    prefix = text.casefold()
    if prefix in _SHORTCUTS and _SHORTCUTS[prefix] in commands:
        return [_SHORTCUTS[prefix]]
    if prefix in commands:
        return [prefix]
    return [name for name in commands if name.startswith(prefix)]


@contextmanager
def _win_keyboard(*, poll=False):
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w

    # Read Unicode characters separately from navigation keys. getwch conflates à and the extended-key prefix.
    class InputRecord(c.Structure):
        _fields_ = [("kind", w.WORD), ("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD),
                    ("scan", w.WORD), ("char", w.WCHAR), ("state", w.DWORD)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    handle = w.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
    mode, count = w.DWORD(), w.DWORD()
    record = InputRecord()
    arrows = {0x26: "up", 0x28: "down", 0x25: "left", 0x27: "right", 0x2e: "delete",
              0x24: "home", 0x23: "end"}

    def keys():
        high = ""
        while True:
            if poll and kernel.WaitForSingleObject(handle, 60) == 258:
                yield None
                continue
            if not kernel.ReadConsoleInputW(handle, c.byref(record), 1, c.byref(count)):
                raise c.WinError(c.get_last_error())
            if record.kind != 1 or not (record.down or record.vk == 0x12):
                continue
            key = record.char if record.char != "\0" else arrows.get(record.vk)
            if not key:
                continue
            if "\ud800" <= key <= "\udbff":
                high = key
                continue
            if "\udc00" <= key <= "\udfff":
                key = (high + key).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
            high = ""
            for _ in range(max(1, record.repeat)):
                yield key

    if not kernel.GetConsoleMode(handle, c.byref(mode)) or not kernel.SetConsoleMode(handle, mode.value & ~7):
        raise c.WinError(c.get_last_error())
    try:
        yield keys().__next__
    finally:
        kernel.SetConsoleMode(handle, mode.value)


@contextmanager
def _unix_keyboard(*, poll=False):
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)

    def read():
        if poll and not select.select([fd], [], [], 0.06)[0]:
            return None
        head = os.read(fd, 1)
        if not head:
            raise EOFError
        if head == b"\x1b":
            seq = b""
            while len(seq) < 8 and select.select([fd], [], [], 0.04)[0]:
                seq += os.read(fd, 1)
                if seq not in (b"[", b"O") and (seq[-1:].isalpha() or seq.endswith(b"~")):
                    break
            return {b"": "\x1b", b"[A": "up", b"[B": "down", b"[C": "right", b"[D": "left",
                    b"[H": "home", b"[F": "end", b"[3~": "delete"}.get(seq, "")
        size = 4 if head[0] >= 240 else 3 if head[0] >= 224 else 2 if head[0] >= 192 else 1
        return (head + b"".join(os.read(fd, 1) for _ in range(size - 1))).decode("utf-8", "replace")

    try:
        tty.setcbreak(fd, termios.TCSANOW)
        yield read
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, previous)


def _width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _view(text, pos, space):
    start = pos
    used = 0
    while start and used + _width(text[start - 1]) <= space:
        start -= 1
        used += _width(text[start])
    cursor = used
    end = pos
    while end < len(text) and used + _width(text[end]) <= space:
        used += _width(text[end])
        end += 1
    return text[start:end], cursor


def _draw(prompt, green, text, pos, matches, selected, previous, files=False):
    cols, lines = shutil.get_terminal_size()
    visible, cursor = _view(text, pos, max(1, cols - len(prompt) - 2))
    panel = []
    if matches:
        count = min(len(matches), 10, max(1, lines - 3))
        offset = max(0, selected - count + 1)
        for i, name in enumerate(matches[offset:offset + count], offset):
            shortcut = next((k[1].upper() for k, v in _SHORTCUTS.items() if v == name), " ")
            title = name if files else f"{name:16} {shortcut}  {_LABELS[name]}"
            label = f"  {'>' if i == selected else ' '} {title}"
            row = _view(label, 0, cols - 1)[0]
            panel.append(green(row) if i == selected else row)
        if cols >= 38 and lines >= 4:
            hint = f"{selected+1}/{len(matches)}  ↑↓ 选择   Tab 补全   Enter 确定   Esc 取消"
            panel.append(_view("    " + hint, 0, cols - 1)[0])
    height = max(len(panel), previous)
    out = "\r\033[2K" + green(prompt) + visible
    if height:
        out += "".join("\n\033[2K" + line for line in panel + [""] * (height - len(panel)))
        out += f"\033[{height}A"
    sys.stdout.write(out + f"\r\033[{len(prompt) + cursor}C")
    sys.stdout.flush()
    return len(panel)


def _edit(prompt, green, commands, read, project=None):
    text = ""
    pos = selected = previous = 0
    paths = None
    try:
        while True:
            matches = _matches(text, commands)
            at = text.rfind("@", 0, pos)
            files = project and at >= 0 and (not at or text[at-1].isspace()) and not any(
                c.isspace() for c in text[at+1:pos])
            if files:
                if paths is None:
                    from yepgo_changes import project_files
                    paths = project_files(project)
                term = text[at+1:pos].casefold()
                matches = [p for p in paths if term in p.casefold()][:100]
            previous = _draw(prompt, green, text, pos, matches, selected, previous, files)
            key = read()
            if files and key in ("\r", "\n", "\t") and matches:
                path = matches[selected]
                if " " in path:
                    path = f'"{path}"'
                prefix = text[:at] + path + " "
                text, pos, selected = prefix + text[pos:], len(prefix), 0
                continue
            if files and key == "\x1b":
                text, pos, selected = text[:at] + text[pos:], at, 0
                continue
            if key in ("\r", "\n"):
                if matches:
                    text = matches[selected]
                return text
            if key in ("up", "down", "\t") and matches:
                if key == "\t":
                    text = matches[selected]
                    pos, selected = len(text), 0
                else:
                    selected = (selected + (1 if key == "down" else -1)) % len(matches)
                continue
            selected = 0
            if key == "\x03":
                raise KeyboardInterrupt
            if key in ("\x04", "\x1a") and not text:
                raise EOFError
            if key in ("\x1b", "\x15"):
                text, pos = "", 0
            elif key in ("\x08", "\x7f") and pos:
                text = text[:pos - 1] + text[pos:]
                pos -= 1
            elif key == "delete":
                text = text[:pos] + text[pos + 1:]
            elif key == "left":
                pos = max(0, pos - 1)
            elif key == "right":
                pos = min(len(text), pos + 1)
            elif key in ("home", "\x01"):
                pos = 0
            elif key in ("end", "\x05"):
                pos = len(text)
            elif len(key) == 1 and key.isprintable():
                text = text[:pos] + key + text[pos:]
                pos += 1
    finally:
        _draw(prompt, green, text, len(text), [], 0, previous)
        print(flush=True)


def live_input():
    try:
        return (os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno())
                and os.getenv("TERM") != "dumb" and shutil.get_terminal_size().columns >= 24)
    except (AttributeError, OSError, ValueError):
        return False


def keyboard(*, poll=False):
    return (_win_keyboard if os.name == "nt" else _unix_keyboard)(poll=poll)


def read_choice(green, *, prompt="  > ", model=False, key=False, project=None):
    commands = [name for name in (_LABELS if project else _PICKER)
                if (model or name != "/model") and (key or name != "/key")]
    live = live_input()
    while True:
        if live:
            with keyboard() as read:
                value = _edit(prompt, green, commands, read, project).strip()
        else:
            value = input(green(prompt)).strip()
        if value == "/":
            for name in commands:
                print(f"  {green(name)}  {_LABELS[name]}")
            continue
        if value.casefold() == "q":
            raise EOFError
        matches = _matches(value, commands)
        if matches:
            command = matches[0]
            if command == "/exit":
                raise EOFError
            if command in ("/subscriptions", "/provider"):
                raise Navigate(command)
            return command
        if value.startswith("/") and "/" not in value[1:].split(" ", 1)[0]:
            print("  此处没有这个命令。输入 / 查看可用命令。")
            continue
        return value
