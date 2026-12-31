"""Keyboard control and progress for one interactive turn on the shared coding engine."""
from contextlib import nullcontext
import queue
import sys
import threading
import time
from uuid import uuid4

from yepgo_commands import keyboard, live_input, _view
from yepgo_core.session import model_context_window
from yepgo_session import clean, usage_line


def _redact_message(msg, key):
    # Tool calls and replies are redacted by the engine; user-typed content still needs the key scrubbed.
    content = msg.get("content")
    if not key:
        return msg
    if isinstance(content, str):
        return {**msg, "content": content.replace(key, "[redacted]")}
    if isinstance(content, list):
        return {**msg, "content": [{**p, "text": p["text"].replace(key, "[redacted]")}
                                   if isinstance(p, dict) and isinstance(p.get("text"), str) else p for p in content]}
    return msg


def _choice(question, text):
    choices = question["options"]
    if text.isdecimal() and len(text) <= 2 and 1 <= int(text) <= len(choices):
        return choices[int(text) - 1]
    return text


class Turn:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.updates = queue.SimpleQueue()
        self.pending = queue.SimpleQueue()
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.question_id = self.last_usage = None
        self.sent = set()
        self.changes = None
        self._core_runtime = None
        self._core_events = []
        self._core_delivered = set()
        self._q_lock = threading.Lock()
        self._q_active = None
        self._q_event = threading.Event()
        self._q_reply = None

    def attach_core(self, runtime, mode, all_tools, static_tools):
        from yepgo_changes import Checkpoint

        self.changes = Checkpoint(self.dialogue.project)
        self._core_runtime = runtime
        self._core_events = []
        self._core_delivered = set()
        self.dialogue.tool_mode = mode
        self.dialogue.tools = list(all_tools)
        self.dialogue.loaded = list(static_tools)
        self.dialogue.skills = []

    def handle_core_event(self, kind, payload):
        if kind == "usage":
            stats = {key: payload.get(key) for key in ("total_input", "total_output", "total_cached_input",
                                                       "input", "output", "estimate")}
            stats["context_window"] = model_context_window(self.dialogue.model)
            if stats != self.last_usage:
                self.last_usage = stats
                self.updates.put(("usage", stats))
        elif kind in ("tool_start", "tool_end"):
            label = clean(payload.get("name", ""))[:100]
            target = clean(payload.get("target", ""))[:140]
            phase = payload.get("phase", "done") if kind == "tool_end" else "running"
            self._core_events.append({"kind": "tool", "label": label, "phase": phase, "detail": target})
            title = {"running": "执行中", "done": "完成", "failed": "失败", "waiting": "等待回答",
                     "interrupted": "已中断"}.get(phase, phase)
            self.updates.put(("line", f"{title}  {label}  {target}".rstrip()))

    def ask_core(self, question, options):
        qid = uuid4().hex[:12]
        with self._q_lock:
            self._q_active, self._q_reply = qid, None
            self._q_event.clear()
        self.question_id = qid
        self.updates.put(("question", {"id": qid, "text": question, "options": [str(o) for o in options]}))
        while not self._q_event.wait(0.05):
            if self.cancelled.is_set():
                with self._q_lock:
                    self._q_active = None
                from yepgo_core.engine import AgentStopped
                raise AgentStopped()
        with self._q_lock:
            ans, self._q_active = self._q_reply, None
        return {"status": "answered", "answer": ans} if ans else {"status": "skipped", "answer": ""}

    def drain_core_steer(self):
        steers = []
        while not self.pending.empty():
            token, text = self.pending.get()
            self._core_delivered.add(token)
            steers.append(text)
        return steers

    def finish_core(self, status, result, api_key):
        dialogue = self.dialogue
        dialogue.usage = self.last_usage or (result.usage if result else {})
        if self.changes and self.changes.after:
            dialogue.checkpoint = self.changes
        if self._core_delivered:
            self.updates.put(("line", f"已接收 {len(self._core_delivered)} 条补充指令。"))
        if self.sent - self._core_delivered:
            self.updates.put(("line", "有补充指令未送达，请在下一轮重新输入。"))
        if status != "completed" or self.cancelled.is_set() or result is None:
            return
        new_msgs = [_redact_message(m, api_key) for m in result.new_messages]
        if result.compacted_history is not None:
            base = [_redact_message(m, api_key) for m in result.compacted_history]
            dialogue.remember([*base, *new_msgs], dialogue.usage, reset=True)
        else:
            dialogue.remember(new_msgs, dialogue.usage)

    def _events(self):
        return self._core_events

    def send(self, text):
        token = uuid4().hex
        self.sent.add(token)
        self.pending.put((token, text))

    def answer(self, question, text):
        text = _choice(question, text)
        with self._q_lock:
            if self._q_active != question["id"]:
                return False
            self._q_reply = text
            self._q_event.set()
        return True

    def stop(self):
        self.cancelled.set()
        self._q_event.set()
        if self._core_runtime is not None:
            self._core_runtime.toolkit.close()

    def control(self, text):
        if text == "/stop":
            raise KeyboardInterrupt
        if text in ("/status", "/usage"):
            print("\n  " + usage_line(self.last_usage or {}, self.dialogue.model))
        elif text == "/tools":
            print("\n  " + ", ".join(map(clean, self.dialogue.loaded)))
        elif text in ("/tasks", "/agents"):
            print()
            for entry in self._events()[-16:]:
                label = clean(entry["label"])
                if text == "/tasks" or "subagent" in label:
                    print("  " + clean(entry.get("phase", "")) + "  " + label)
        elif text.startswith("/") and "/" not in text[1:].split(" ", 1)[0]:
            print("\n  运行中可用 /usage  /tools  /tasks  /agents  /stop")
        else:
            self.send(text)
            print("\n  补充已排队，等待模型接收。")


def _monitor(turn):
    import shutil

    live = live_input()
    green = turn.dialogue.green
    text, question, draft = "", None, ""
    refresh = True
    with keyboard(poll=True) if live else nullcontext(None) as read:
        while not turn.done.is_set() or not turn.updates.empty():
            try:
                while not turn.updates.empty():
                    kind, value = turn.updates.get()
                    if live:
                        print("\r\033[2K", end="")
                    if kind == "question":
                        question, draft, text = value, text, ""
                        print(green("  ? ") + clean(question["text"]))
                        for i, title in enumerate(question["options"], 1):
                            print(f"    {i}. {clean(title)}")
                    elif kind == "usage":
                        print("  " + usage_line(value, turn.dialogue.model))
                    else:
                        print("  " + value)
                    refresh = True
                if turn.done.is_set():
                    break
                if not live:
                    if question:
                        turn.answer(question, input("  回答（回车跳过）> ").strip())
                        question = None
                    turn.done.wait(0.05)
                    continue
                label = "回答（回车跳过）" if question else "补充指令"
                if refresh:
                    visible = _view(text, len(text), max(1, shutil.get_terminal_size().columns - 24))[0]
                    print("\r\033[2K  " + green(label + " > ") + visible, end="", flush=True)
                    refresh = False
                key = read()
                if key in ("\x03", "\x1b", "\x04", "\x1a"):
                    raise KeyboardInterrupt
                if not key:
                    continue
                if key in ("\r", "\n"):
                    if question:
                        if not turn.answer(question, text.strip()):
                            print("\n  问题已失效。")
                        question, text, draft = None, draft, ""
                    elif text.strip():
                        turn.control(text.strip())
                        text = ""
                elif key in ("\x08", "\x7f"):
                    text = text[:-1]
                elif len(key) == 1 and key.isprintable():
                    text += key
                refresh = True
            except (KeyboardInterrupt, EOFError):
                turn.stop()
                print("\n  已请求停止，正在结束当前操作…", flush=True)
                question = None
    if live:
        print("\r\033[2K", end="", flush=True)
    if text or draft:
        print("  输入未发送。")


def run_interactive(dialogue, run, prompt, mode, route):
    if route.get("subscription_instance") or route.get("bot_factory") is not None:
        from yepgo_run import desktop_module
        turn = desktop_module().DesktopTurn(dialogue)
    else:
        turn = Turn(dialogue)
    dialogue.events = []
    dialogue.tools = dialogue.loaded = []
    result = {}
    errors = []

    def worker():
        try:
            result.update(run(project_dir=dialogue.project, prompt=prompt, mode=mode, interactive=turn, **route))
        except Exception as exc:
            errors.append(exc)
        finally:
            turn.done.set()

    print("  执行中 · 输入补充指令后回车 · /tasks 进度 · Esc 停止", flush=True)
    start = time.monotonic()
    thread = threading.Thread(target=worker, name="yepgo-turn")
    thread.start()
    try:
        _monitor(turn)
    finally:
        if not turn.done.is_set():
            turn.stop()
        thread.join()
    dialogue.events = result.get("events", [])
    if turn.cancelled.is_set() or result.get("status") == "stopped":
        print("  已停止。已写入的文件保留，可用 /diff 查看。")
        return 130
    if errors:
        raise errors[0]
    if result.get("status") != "completed":
        detail = next((e["detail"] for e in reversed(dialogue.events)
                       if e.get("detail") and e["kind"] in ("execution_error", "failed")), "")
        print(clean(detail or result.get("answer") or result.get("status")), file=sys.stderr)
        return 1
    print(result["answer"])
    print(f"  {dialogue.green(mode)}  ·  {usage_line(dialogue.usage, dialogue.model)}  ·  {time.monotonic()-start:.1f}s")
    return 0
