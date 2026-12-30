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
    if not key:
        return msg
    out = dict(msg)
    content = out.get("content")
    if isinstance(content, str):
        out["content"] = content.replace(key, "[redacted]")
    elif isinstance(content, list):
        out["content"] = [
            {**p, "text": p["text"].replace(key, "[redacted]")} if isinstance(p, dict) and isinstance(p.get("text"), str) else p
            for p in content
        ]
    if isinstance(out.get("tool_calls"), list):
        cleaned_tcs = []
        for tc in out["tool_calls"]:
            fn = tc.get("function") or {}
            args = fn.get("arguments")
            if isinstance(args, str) and key in args:
                tc = {**tc, "function": {**fn, "arguments": args.replace(key, "[redacted]")}}
            cleaned_tcs.append(tc)
        out["tool_calls"] = cleaned_tcs
    return out


class Turn:
    def __init__(self, dialogue):
        self.dialogue = dialogue
        self.updates = queue.SimpleQueue()
        self.pending = queue.SimpleQueue()
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self.service = self.state = self.stream = None
        self.question_id = self.last_usage = None
        self.last_tool = None
        self.start_index = len(dialogue.history)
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
            stats = {
                "total_input": payload.get("total_input"),
                "total_output": payload.get("total_output"),
                "total_cached_input": payload.get("total_cached_input"),
                "input": payload.get("input"),
                "output": payload.get("output"),
                "estimate": payload.get("estimate"),
                "context_window": model_context_window(self.dialogue.model),
            }
            if stats != self.last_usage and any(v is not None for v in stats.values()):
                self.last_usage = stats
                self.updates.put(("usage", stats))
        elif kind == "tool_start":
            label = clean(payload.get("name", ""))[:100]
            target = clean(payload.get("target", ""))[:140]
            self._core_events.append({"kind": "tool", "label": label, "phase": "running", "detail": target})
            self.updates.put(("line", f"执行中  {label}  {target}".rstrip()))
        elif kind == "tool_end":
            label = clean(payload.get("name", ""))[:100]
            target = clean(payload.get("target", ""))[:140]
            phase = payload.get("phase", "done")
            self._core_events.append({"kind": "tool", "label": label, "phase": phase, "detail": target})
            cn_phase = {"done": "完成", "failed": "失败", "waiting": "等待回答", "interrupted": "已中断"}.get(phase, phase)
            self.updates.put(("line", f"{cn_phase}  {label}  {target}".rstrip()))

    def ask_core(self, question, options):
        qid = uuid4().hex[:12]
        opts = [str(o) for o in options]
        with self._q_lock:
            self._q_active = qid
            self._q_reply = None
            self._q_event.clear()
        self.question_id = qid
        self.updates.put(("question", {"id": qid, "text": question, "options": opts}))
        while not self._q_event.wait(0.05):
            if self.cancelled.is_set():
                with self._q_lock:
                    self._q_active = None
                from yepgo_core.engine import AgentStopped
                raise AgentStopped()
        with self._q_lock:
            ans = self._q_reply
            self._q_active = None
        if ans is None or ans == "":
            return {"status": "skipped", "answer": ""}
        return {"status": "answered", "answer": ans}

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

    def attach(self, coding, state):
        from chat_stream import ChatStream
        from coding_user_question import attach
        from yepgo_changes import Checkpoint

        self.changes = Checkpoint(self.dialogue.project)
        self.service, self.state = coding, state
        self.stream = ChatStream(state["current_turn"]["id"])
        attach(coding, state, self.stream)
        coding.live = self
        coding.check_stopped(state)
        self.dialogue.tool_mode = state["current_turn"]["mode"]
        caps = getattr(coding.bot, "capabilities", None)
        if caps:
            self.dialogue.skills = sorted(row["name"] for row in caps.skills(("coding", "")))

    def inventory(self, options):
        def names(items):
            return [t["function"]["name"] for t in items]
        self.dialogue.tools = names(options.get("tools", []))
        catalog = options.get("tool_catalog")
        if catalog:
            def snapshot():
                tools = catalog()
                self.dialogue.loaded = names(tools)
                return tools
            options["tool_catalog"] = snapshot
        else:
            self.dialogue.loaded = self.dialogue.tools

    def observe(self, state):
        usage = state.get("usage") or {}
        stats = {key: usage.get(key) for key in ("total_input", "total_output", "total_cached_input",
                                                 "input", "output", "estimate", "context_window")}
        if stats != self.last_usage and any(v is not None for v in stats.values()):
            self.last_usage = stats
            self.updates.put(("usage", stats))
        question = state.get("question")
        if question and question["id"] != self.question_id:
            self.question_id = question["id"]
            self.updates.put(("question", question))
        if state.get("events"):
            entry = state["events"][-1]
            if entry["kind"] in ("tool", "command", "provider_tool"):
                marker = (entry.get("seq"), entry.get("phase"), entry.get("label"))
                if self.last_tool != marker:
                    self.last_tool = marker
                    label = clean(entry["label"])[:100]
                    phase = entry.get("phase", "")
                    phase = {"running": "执行中", "done": "完成", "failed": "失败",
                             "waiting": "等待回答", "interrupted": "已中断"}.get(phase, phase)
                    path = clean(entry.get("detail", ""))[:140] if entry["kind"] == "tool" else ""
                    self.updates.put(("line", f"{phase}  {label}  {path}".rstrip()))

    def send(self, text):
        token = uuid4().hex
        self.sent.add(token)
        self.pending.put((token, text))
        if self.service:
            stream = self.service.subscription_streams.get(self.state["id"])
            if stream:
                stream.input_ready.set()

    def drain_input(self, state, close):
        receipts = state["current_turn"].setdefault("steer_receipts", {})
        while not self.pending.empty():
            token, text = self.pending.get()
            receipts[token] = dict(prompt=text, delivery="pending", created_at=time.time())
        if close:
            for receipt in receipts.values():
                if receipt["delivery"] in ("pending", "delivering"):
                    receipt["delivery"] = "uncertain"

    def answer(self, question, text):
        choices = question["options"]
        if text.isdecimal() and len(text) <= 2 and 1 <= int(text) <= len(choices):
            text = choices[int(text) - 1]
        if self._core_runtime is not None:
            with self._q_lock:
                if self._q_active != question["id"]:
                    return False
                self._q_reply = text
                self._q_event.set()
            return True
        with self.service.lock:
            stream = self.service.subscription_streams.get(self.state["id"], self.stream)
            return stream.coding_question.answer(question["id"], text, not text)

    def stop(self):
        self.cancelled.set()
        self._q_event.set()
        if self._core_runtime is not None:
            self._core_runtime.toolkit.close()
            return
        if not self.stream or self.done.is_set():
            return
        service, sid = self.service, self.state["id"]
        service.stopping.add(sid)
        for stream in (self.stream, service.subscription_streams.get(sid)):
            if stream:
                try:
                    stream.stop()
                except ValueError:
                    pass
                if question := getattr(stream, "coding_question", None):
                    question.signal.set()
        service.shells.cleanup(sid)

    def control(self, text):
        if text == "/stop":
            raise KeyboardInterrupt
        if text in ("/status", "/usage"):
            print("\n  " + usage_line(self.last_usage or {}, self.dialogue.model))
        elif text == "/tools":
            print("\n  " + ", ".join(map(clean, self.dialogue.loaded)))
        elif text in ("/tasks", "/agents"):
            print()
            ev_list = self._core_events if self._core_runtime is not None else (self.state or {}).get("events", [])
            for entry in ev_list[-16:]:
                label = clean(entry["label"])
                if text == "/tasks" or "subagent" in label:
                    print("  " + clean(entry.get("phase", "")) + "  " + label)
        elif text.startswith("/") and "/" not in text[1:].split(" ", 1)[0]:
            print("\n  运行中可用 /usage  /tools  /tasks  /agents  /stop")
        else:
            self.send(text)
            print("\n  补充已排队，等待模型接收。")

    def finish(self, state, redact, key):
        dialogue = self.dialogue
        dialogue.usage = self.last_usage or {}
        if self.changes.after:
            dialogue.checkpoint = self.changes
        receipts = state["current_turn"].get("steer_receipts", {})
        delivered = {k for k, row in receipts.items() if row["delivery"] == "steered"}
        if delivered:
            self.updates.put(("line", f"已接收 {len(delivered)} 条补充指令。"))
        if self.sent - delivered:
            self.updates.put(("line", "有补充指令未送达，请在下一轮重新输入。"))
        if state["status"] != "completed" or self.cancelled.is_set():
            return
        messages = []
        for row in state["turns"][self.start_index:]:
            if row["role"] in ("user", "assistant") and row.get("content"):
                text = redact(row["content"])
                if key:
                    text = text.replace(key, "[redacted]")
                messages.append({"role": row["role"], "content": text})
        dialogue.remember(messages, dialogue.usage)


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
