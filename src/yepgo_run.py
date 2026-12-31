"""Run local CLI turns on the shared yepgo_core engine (zero desktop monolith on API path)."""
from __future__ import annotations

from pathlib import Path
import time

LITE_ONLY = "当前精简版 CLI 仅支持 API 模式；如需本机桌面订阅账号，请使用完整版 CLI 包。"


def desktop_module():
    try:
        import yepgo_desktop_turn
    except ModuleNotFoundError as exc:
        if exc.name != "yepgo_desktop_turn":
            raise
        raise ValueError(LITE_ONLY) from exc
    return yepgo_desktop_turn


class CoreRuntime:
    """Persistent lightweight runtime for standalone CLI API turns, backed by yepgo_core."""

    def __init__(self, project_dir: Path, *, mode: str = "edit") -> None:
        from yepgo_core.engine import AgentEngine
        from yepgo_core.policy import load_project_permission_rules
        from yepgo_core.tools_core import CoreToolkit, FileReadCache

        self.project_dir = project_dir.resolve()
        self.engine = AgentEngine()
        self.read_cache = FileReadCache()
        self.rules = load_project_permission_rules(self.project_dir)
        self.toolkit = CoreToolkit(self.project_dir, mode=mode, rules=self.rules, read_cache=self.read_cache)
        self._registry = None
        self._registry_key = None
        self._frozen_systems: dict[tuple[str, bool, str], str] = {}

    def reset_session(self) -> None:
        self.read_cache.invalidate()
        self._frozen_systems.clear()

    def close(self) -> None:
        self.toolkit.close()

    def _build_registry(self, mode: str, *, interactive=None):
        from yepgo_core.tools_registry import ToolRegistry, core_tool_schemas

        self.toolkit.mode = mode
        if interactive is None and self._registry is not None and self._registry_key == mode:
            return self._registry
        executor = self.toolkit.execute
        if interactive is not None:
            def executor(name: str, raw_args: str) -> str:
                with interactive.changes.track(name, raw_args):
                    return self.toolkit.execute(name, raw_args)
        specs = [*core_tool_schemas(mode, include_extensions=False), *self.toolkit.extended_schemas()]
        reg = ToolRegistry(mode=mode, executor=executor, all_specs=specs)
        if interactive is None:
            self._registry, self._registry_key = reg, mode
        return reg

    def _system_prompt(self, mode: str, prompt: str) -> str:
        from yepgo_core.policy import load_root_instructions
        from yepgo_core.prompt import build_system_prompt

        want_map = "「项目上下文：代码库地图」" in prompt
        root_rules = load_root_instructions(self.project_dir)
        cache_key = (mode, want_map, root_rules)
        if cache_key in self._frozen_systems:
            return self._frozen_systems[cache_key]
        extras = [root_rules] if root_rules else []
        if want_map:
            from yepgo_core.tools_core import iter_project_files
            from yepgo_core.tools_ops import repo_map
            rmap = repo_map(self.project_dir, lambda limit=5000: iter_project_files(self.project_dir, limit))
            if rmap.get("map"):
                extras.append("代码库地图：\n" + rmap["map"])
        text = build_system_prompt(mode, local_workspace=True, extra_sections=extras)
        self._frozen_systems[cache_key] = text
        return text

    def run_turn(self, *, prompt: str, mode: str, model: str, base_url: str, api_key: str,
                 reasoning_effort: str = "", interactive=None) -> dict:
        from yepgo_core.engine import AgentFault, AgentStopped
        from yepgo_core.prompt import format_project_identity
        from yepgo_core.transport import StreamTruncatedError

        started = time.monotonic()
        self.toolkit.changed_files.clear()
        self.toolkit.on_ask = interactive.ask_core if interactive is not None else None
        reg = self._build_registry(mode, interactive=interactive)
        if interactive is not None:
            interactive.attach_core(self, mode, reg.all_tool_names(), [t["function"]["name"] for t in reg.static_tools])
            if interactive.cancelled.is_set():
                return self._format_result("stopped", model, base_url, started, "", {}, [], [])

        system = self._system_prompt(mode, prompt)
        prefix = format_project_identity(self.project_dir.name)
        history = [dict(m) for m in interactive.dialogue.history] if interactive is not None else []
        user_content = prompt
        if not history:
            user_content = prefix + prompt
        elif history[0].get("role") == "user" and isinstance(history[0].get("content"), str) \
                and not history[0]["content"].startswith(prefix):
            history[0] = {**history[0], "content": prefix + history[0]["content"]}

        def strip_prefix(messages):
            # The project identity is transient; persist the canonical trajectory without it.
            if messages and messages[0].get("role") == "user" and isinstance(messages[0].get("content"), str) \
                    and messages[0]["content"].startswith(prefix):
                messages[0] = {**messages[0], "content": messages[0]["content"][len(prefix):]}

        status, answer, usage, events, result = "completed", "", {}, [], None
        try:
            result = self.engine.run_turn(
                base_url=base_url, api_key=api_key, model=model, system_prompt=system, history=history,
                user_content=user_content, registry=reg, stream=True, reasoning_effort=reasoning_effort,
                cancel_event=interactive.cancelled if interactive is not None else None,
                check_steer=interactive.drain_core_steer if interactive is not None else None,
                on_event=interactive.handle_core_event if interactive is not None else None,
                on_compacted=self.read_cache.invalidate,
            )
            answer, usage, events = result.answer, result.usage, list(result.events)
            strip_prefix(result.new_messages)
            strip_prefix(result.compacted_history)
        except AgentStopped:
            status = "stopped"
            events.append({"kind": "stopped", "label": "stopped", "phase": "interrupted", "detail": ""})
        except (AgentFault, StreamTruncatedError, ValueError, OSError) as exc:
            status = "failed"
            detail = str(exc).replace(api_key, "[redacted]") if api_key else str(exc)
            events.append({"kind": "execution_error", "label": "error", "phase": "failed", "detail": detail[:2000]})
        finally:
            if status != "completed" or (interactive is not None and interactive.cancelled.is_set()):
                self.read_cache.invalidate()
            if interactive is not None:
                interactive.finish_core(status, result, api_key)
        return self._format_result(status, model, base_url, started, answer, usage,
                                   list(self.toolkit.changed_files), events)

    @staticmethod
    def _format_result(status, model, base_url, started, answer, usage, changed, events):
        return {
            "status": status,
            "model": model,
            "subscription_instance": "",
            "base_url": base_url,
            "elapsed_s": round(time.monotonic() - started, 3),
            "answer": answer,
            "usage": {
                "input_tokens": int(usage.get("total_input") or 0),
                "output_tokens": int(usage.get("total_output") or 0),
                "cached_input_tokens": int(usage.get("total_cached_input") or 0),
                **({"ttft_ms": usage["ttft_ms"]} if usage.get("ttft_ms") is not None else {}),
                **({"reused_connections": int(usage["reused_connections"])} if "reused_connections" in usage else {}),
            },
            "changed_files": changed,
            "events": [dict(kind=e["kind"], label=e.get("label") or "", phase=e.get("phase") or "",
                            detail=(e.get("detail") or "")[:2000]) for e in events],
        }


def run_local_turn(*, project_dir, prompt, model="", base_url="", api_key="", mode="edit",
                   reasoning_effort="", interactive=None, **desktop_route) -> dict:
    target = Path(project_dir).resolve()
    if not target.is_dir():
        raise ValueError(f"Project directory does not exist: {target}")
    if not prompt.strip():
        raise ValueError("Missing task instruction")
    if mode not in ("plan", "edit"):
        raise ValueError("Expected plan or edit mode")
    if desktop_route.get("subscription_instance") or desktop_route.get("bot_factory") is not None:
        return desktop_module().run_desktop_turn(target, prompt, mode, reasoning_effort, interactive, model=model,
                                                 base_url=base_url, api_key=api_key, **desktop_route)
    if not (base_url and model and api_key):
        raise ValueError("An explicit API endpoint, model and key are required")
    if interactive is not None:
        rt = interactive.dialogue.runtime
        if rt is None or rt.project_dir != target:
            if rt is not None:
                rt.close()
            rt = interactive.dialogue.runtime = CoreRuntime(target, mode=mode)
        return rt.run_turn(prompt=prompt, mode=mode, model=model, base_url=base_url, api_key=api_key,
                           reasoning_effort=reasoning_effort, interactive=interactive)
    rt = CoreRuntime(target, mode=mode)
    try:
        return rt.run_turn(prompt=prompt, mode=mode, model=model, base_url=base_url, api_key=api_key,
                           reasoning_effort=reasoning_effort)
    finally:
        rt.close()
