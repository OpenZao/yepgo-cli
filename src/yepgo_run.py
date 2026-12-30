"""Run local CLI turns on the shared yepgo_core engine (zero desktop monolith on API path)."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
from uuid import uuid4

from yepgo_providers import PROVIDERS


_ENV_LOCK = threading.Lock()
_ENV_NAMES = ("SELFDRIVE_SUBSCRIPTION_HOME", "BOT_API_KEY", "BOT_API_BASE_URL",
              "YEPGO_API_KEY", "YEPGO_BENCH_API_KEY", *(p.key_env for p in PROVIDERS.values()))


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

    def _build_registry(self, mode: str, *, include_ask: bool, interactive=None):
        from yepgo_core.tools_registry import ToolRegistry, core_tool_schemas

        self.toolkit.mode = mode
        if interactive is not None:
            def _tracked(name: str, raw_args: str) -> str:
                with interactive.changes.track(name, raw_args):
                    return self.toolkit.execute(name, raw_args)
            executor = _tracked
        else:
            executor = self.toolkit.execute
        all_specs = [
            *core_tool_schemas(mode, include_extensions=False, include_ask=include_ask),
            *self.toolkit.extended_schemas(),
        ]
        if interactive is None and self._registry is not None and self._registry_key == (mode, include_ask):
            return self._registry
        reg = ToolRegistry(mode=mode, executor=executor, all_specs=all_specs, include_ask=include_ask)
        if interactive is None:
            self._registry = reg
            self._registry_key = (mode, include_ask)
        return reg

    def _system_prompt(self, mode: str, prompt: str) -> str:
        from yepgo_core.policy import load_root_instructions
        from yepgo_core.prompt import build_system_prompt
        from yepgo_core.tools_ops import repo_map

        want_map = "「项目上下文：代码库地图」" in prompt
        root_rules = load_root_instructions(self.project_dir)
        cache_key = (mode, want_map, root_rules)
        if cache_key in self._frozen_systems:
            return self._frozen_systems[cache_key]
        extras = []
        if root_rules:
            extras.append(root_rules)
        if want_map:
            rmap = repo_map(self.project_dir, self.toolkit._iter_files)
            if rmap.get("map"):
                extras.append("代码库地图：\n" + rmap["map"])
        text = build_system_prompt(mode, local_workspace=True, extra_sections=extras)
        self._frozen_systems[cache_key] = text
        return text

    def run_turn(
        self,
        *,
        prompt: str,
        mode: str,
        model: str,
        base_url: str,
        api_key: str,
        reasoning_effort: str = "",
        interactive=None,
    ) -> dict[str, Any]:
        from yepgo_core.engine import AgentFault, AgentStopped
        from yepgo_core.prompt import format_project_identity
        from yepgo_core.transport import StreamTruncatedError

        started = time.monotonic()
        self.toolkit.changed_files.clear()
        self.toolkit.on_ask = interactive.ask_core if interactive is not None else None
        reg = self._build_registry(mode, include_ask=True, interactive=interactive)
        if interactive is not None:
            interactive.attach_core(
                self,
                mode,
                reg.all_tool_names(),
                [t["function"]["name"] for t in reg.static_tools],
            )
            if interactive.cancelled.is_set():
                return self._format_result("stopped", model, base_url, started, "", {}, [], [])

        system = self._system_prompt(mode, prompt)
        raw_history = list(interactive.dialogue.history) if interactive is not None else []
        project_prefix = format_project_identity(self.project_dir.name)
        send_history = [dict(m) for m in raw_history]
        user_content: str = prompt
        if send_history and send_history[0].get("role") == "user" and isinstance(send_history[0].get("content"), str):
            if not send_history[0]["content"].startswith(project_prefix):
                send_history[0] = {**send_history[0], "content": project_prefix + send_history[0]["content"]}
        elif not send_history:
            user_content = project_prefix + prompt

        status = "completed"
        answer = ""
        usage: dict[str, Any] = {}
        events: list[dict[str, Any]] = []
        result = None
        try:
            result = self.engine.run_turn(
                base_url=base_url,
                api_key=api_key,
                model=model,
                system_prompt=system,
                history=send_history,
                user_content=user_content,
                registry=reg,
                stream=True,
                reasoning_effort=reasoning_effort,
                cancel_event=interactive.cancelled if interactive is not None else None,
                check_steer=interactive.drain_core_steer if interactive is not None else None,
                on_event=interactive.handle_core_event if interactive is not None else None,
                on_compacted=self.read_cache.invalidate,
            )
            answer = result.answer
            usage = result.usage
            events = list(result.events)
            # Strip transient project identity prefix before persisting canonical trajectory to session history.
            if result.new_messages and result.new_messages[0].get("role") == "user":
                c0 = result.new_messages[0].get("content")
                if isinstance(c0, str) and c0.startswith(project_prefix):
                    result.new_messages[0] = {**result.new_messages[0], "content": c0[len(project_prefix):]}
            if result.compacted_history and result.compacted_history[0].get("role") == "user":
                c0 = result.compacted_history[0].get("content")
                if isinstance(c0, str) and c0.startswith(project_prefix):
                    result.compacted_history[0] = {**result.compacted_history[0], "content": c0[len(project_prefix):]}
        except AgentStopped:
            status = "stopped"
            events.append({"kind": "stopped", "label": "stopped", "phase": "interrupted", "detail": ""})
        except (AgentFault, StreamTruncatedError, ValueError, OSError) as exc:
            status = "failed"
            detail = str(exc)
            if api_key:
                detail = detail.replace(api_key, "[redacted]")
            events.append({"kind": "execution_error", "label": "error", "phase": "failed", "detail": detail[:2000]})
        finally:
            if status != "completed" or (interactive is not None and interactive.cancelled.is_set()):
                self.read_cache.invalidate()
            if interactive is not None:
                interactive.finish_core(status, result, api_key)

        return self._format_result(
            status, model, base_url, started, answer, usage, list(self.toolkit.changed_files), events,
        )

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
            "events": [
                dict(kind=e["kind"], label=e.get("label") or "", phase=e.get("phase") or "",
                     detail=(e.get("detail") or "")[:2000])
                for e in events
            ],
        }


@contextmanager
def _profile(home, base_url):
    saved = {key: os.environ.get(key) for key in (*_ENV_NAMES, "PLAYWRIGHT_NODEJS_PATH")}
    try:
        for key in _ENV_NAMES:
            os.environ.pop(key, None)
        os.environ["SELFDRIVE_SUBSCRIPTION_HOME"] = str(home)
        if base_url:
            os.environ["BOT_API_BASE_URL"] = base_url
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def subscription_paths(desktop_data=None):
    if not desktop_data and (home := os.getenv("SELFDRIVE_SUBSCRIPTION_HOME")):
        return Path(home).expanduser().resolve(), None
    data = desktop_data or os.getenv("YEPGO_DESKTOP_DATA")
    source = Path(__file__).resolve().parent
    if not data and (source.parent / ".git").exists() and (source / "data").is_dir():
        data = source / "data"
    if not data or not (data := Path(data).expanduser().resolve()).is_dir():
        raise ValueError("请用 --desktop-data 指定本机 YepGo 数据目录，或设置 SELFDRIVE_SUBSCRIPTION_HOME。")
    if any((folder / ".git").exists() for folder in (data, *data.parents)):
        import hashlib
        local = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local" / "share")
        installation = hashlib.sha256(os.path.normcase(str(data)).encode()).hexdigest()[:16]
        return local / "SelfDrive" / "subscription-service" / installation, data
    return data / "subscription-service", data


def _today_driver():
    from importlib.util import find_spec

    package = find_spec("playwright")
    if not package or not package.origin:
        return False
    exe = "node.exe" if os.name == "nt" else "node"
    if configured := os.getenv("PLAYWRIGHT_NODEJS_PATH"):
        node = Path(configured)
        return node.is_absolute() and node.is_file() and os.access(node, os.X_OK)
    bundled = Path(package.origin).parent / "driver" / exe
    if bundled.is_file() and os.access(bundled, os.X_OK):
        return True
    # YepGo's bundled Python ships the Playwright driver without its own Node binary.
    for folder in os.get_exec_path():
        node = Path(folder) / exe
        if node.is_absolute() and node.is_file() and os.access(node, os.X_OK):
            os.environ["PLAYWRIGHT_NODEJS_PATH"] = str(node)
            return True
    return False


def subscription_catalog(desktop_data=None):
    try:
        from catalog_snapshot import configured_catalog
        from core import Bot
        from today_quota import TodayQuota
    except ModuleNotFoundError as exc:
        raise ValueError("当前精简版 CLI 仅支持 API 模式；如需本机桌面订阅账号，请使用完整版 CLI 包。") from exc

    home, data = subscription_paths(desktop_data)
    rows = []
    with _ENV_LOCK, tempfile.TemporaryDirectory(prefix="yepgo-list-", ignore_cleanup_errors=True) as tmp:
        with _profile(home, ""), closing(Bot(Path(tmp) / "data")) as bot:
            bridge = bot.subscription_runtime
            for saved in configured_catalog(bridge.suppliers):
                instance = saved["providerInstanceId"]
                row = saved
                if not saved.get("models") and not saved.get("catalog_status"):
                    try:
                        catalog = bridge.public_catalog(instance=instance, include_unavailable=True)
                    except (OSError, ValueError):
                        catalog = []
                    row = next((p for p in catalog if p["providerInstanceId"] == instance), {})
                models = [{"id": m["id"], "label": m.get("label") or m["id"]} for m in row.get("models", [])
                          if m.get("id") and not m.get("disabled")]
                status = row.get("catalog_status") or ("ready" if models else "unavailable")
                rows.append(dict(id=instance, label=saved["displayName"], status=status, revision=saved["revision"],
                                 models=models if status == "ready" else []))
            if data:
                today = TodayQuota(data)
                for instance, (revision, _) in today.relay_accounts().items():
                    available = _today_driver()
                    usage = today.quota(instance) if available else {}
                    models = [{"id": m["id"], "label": m["name"]} for m in usage.get("models") or [] if m["enabled"]]
                    status = "login_required" if usage.get("state") == "connect" else "unavailable"
                    if not available:
                        status = "driver_missing"
                    number = instance.removeprefix("today-local").lstrip("-") or "1"
                    rows.append(dict(id=instance, label=f"Today CN {number}", status="ready" if models else status,
                                     models=models, plan_only=True, revision=revision))
    return rows


def _resolve_subscription_selection(bot, instance, model, revision=None):
    bridge = bot.subscription_runtime
    catalog = bridge.public_catalog(instance=instance, include_unavailable=True)
    provider = next((p for p in catalog if p.get("providerInstanceId") == instance), None)
    if not provider:
        raise ValueError("未找到指定的订阅账号，请运行 yepgo subscriptions 核对账号 ID。")
    if provider.get("catalog_status") == "login_required":
        raise ValueError("请在 YepGo 桌面版重新登录该订阅。")
    if provider.get("catalog_status") == "unavailable":
        raise ValueError("该订阅暂时无法加载模型列表。")
    if revision is not None:
        from catalog_snapshot import configured_catalog
        rows = configured_catalog(bridge.suppliers, instance)
        if not rows or rows[0]["revision"] != revision:
            raise ValueError("订阅账号已变化，请重新选择。")
    chosen = next((m for m in provider["models"] if m["id"] == model and not m.get("disabled")), None)
    if not chosen:
        raise ValueError("该订阅没有此可用模型，请核对账号和模型 ID。")
    return {
        "instance": instance, "model": model, "label": provider.get("displayName") or instance,
        "model_label": chosen.get("label") or model, "epoch": bridge.connection()["epoch"],
        "local_tools": True, "native": True,
    }


def _execute(coding, project, prompt, mode, effort, selection, interactive=None):
    sid = coding.create({"project": str(project), "workspace_mode": "local", "reasoning_effort": effort})["id"]
    state = coding.load(sid)
    turn = dict(id="local_" + uuid4().hex[:12], prompt=prompt, mode=mode, executor="amani",
                approval_mode="full", reasoning_effort=effort, started_at=time.time())
    if selection:
        turn["subscription"] = selection
    if interactive:
        state["turns"].extend(interactive.dialogue.history)
    state["turns"].append({"role": "user", "content": prompt})
    state.update(current_turn=turn, approval_mode="full", status="running")
    if interactive:
        interactive.attach(coding, state)
    coding.add_event(state, "started", "start")
    coding.running.add(sid)
    coding.save(state)
    coding.run(state, prompt, mode)
    return coding.load(sid)


def run_local_turn(*, project_dir: str | Path, prompt: str, model="", base_url="", api_key="",
                   subscription_instance="", subscription_model="", subscription_home="",
                   today_data=None, subscription_revision=None,
                   mode="edit", reasoning_effort="", bot_factory=None, interactive=None) -> dict[str, Any]:
    target = Path(project_dir).resolve()
    if not target.is_dir():
        raise ValueError(f"Project directory does not exist: {target}")
    if not prompt.strip():
        raise ValueError("Missing task instruction")
    if mode not in ("plan", "edit"):
        raise ValueError("Expected plan or edit mode")

    if not subscription_instance and bot_factory is None:
        if not (base_url and model and api_key):
            raise ValueError("An explicit API endpoint, model and key are required")
        if interactive is not None:
            rt = interactive.dialogue.runtime
            if rt is None or rt.project_dir != target:
                if rt is not None:
                    rt.close()
                rt = CoreRuntime(target, mode=mode)
                interactive.dialogue.runtime = rt
            return rt.run_turn(
                prompt=prompt, mode=mode, model=model, base_url=base_url,
                api_key=api_key, reasoning_effort=reasoning_effort, interactive=interactive,
            )
        rt = CoreRuntime(target, mode=mode)
        try:
            return rt.run_turn(
                prompt=prompt, mode=mode, model=model, base_url=base_url,
                api_key=api_key, reasoning_effort=reasoning_effort,
            )
        finally:
            rt.close()

    today = subscription_instance == "today-local" or subscription_instance.startswith("today-local-")
    if subscription_instance:
        if today and (mode != "plan" or not today_data):
            raise ValueError("Today CN 仅支持 --mode plan，需指定 YepGo 桌面数据目录。")
        if not subscription_model:
            raise ValueError("subscription_model is required when subscription_instance is set")
        if not subscription_home or (not today and not Path(subscription_home).is_dir()):
            raise ValueError("未找到 YepGo 订阅目录，请核对账号配置。")
        try:
            from coding_space import CodingSpace as Space
            from core import Bot
        except ModuleNotFoundError as exc:
            raise ValueError("当前精简版 CLI 仅支持 API 模式；如需本机桌面订阅账号，请使用完整版 CLI 包。") from exc
        model, base_url = subscription_model, ""
    else:
        if not (base_url and model and api_key):
            raise ValueError("An explicit API endpoint, model and key are required")
        from yepgo_runtime import LocalBot as Bot, LocalSpace as Space
        if interactive:
            from yepgo_runtime import InteractiveBot as Bot

    started = time.monotonic()
    with _ENV_LOCK, tempfile.TemporaryDirectory(prefix="yepgo-turn-", ignore_cleanup_errors=True) as tmp:
        home = Path(subscription_home).resolve() if subscription_instance else Path(tmp) / "subs"
        with _profile(home, base_url), closing((bot_factory or Bot)(Path(tmp) / "data")) as bot:
            selection = None
            if today:
                from today_quota import TodayQuota
                bot.today_quota = TodayQuota(today_data)
                account = bot.today_quota.relay_accounts().get(subscription_instance)
                if not account or (subscription_revision is not None and account[0] != subscription_revision):
                    raise ValueError("Today CN 账号已变化或未连接，请重新选择。")
                if not _today_driver():
                    raise ValueError("Today CN 需要 Playwright 和 Node.js。")
            elif subscription_instance:
                selection = _resolve_subscription_selection(bot, subscription_instance, model, subscription_revision)
            else:
                bot.set_values({"mode": "api", "base_url": base_url, "model": model})
                bot.api_key = api_key
            if interactive:
                from yepgo_runtime import InteractiveSpace as Space
            bot.coding = Space(bot)
            with closing(bot.coding.shells), bot.request_db():
                if today:
                    selection = bot.coding.selected_model("today:" + json.dumps([subscription_instance, model]))
                state = _execute(bot.coding, target, prompt, mode, reasoning_effort, selection, interactive)
                if interactive:
                    interactive.finish(state, bot.owner_vault.redact, api_key)
            usage = state.get("usage") or {}
            replies = state["turns"][interactive.start_index:] if interactive else state["turns"]
            events = {"tool", "execution_error", "failed", "completed", "stopped", "question"}
            return {
                "status": state.get("status", "unknown"), "model": model,
                "subscription_instance": subscription_instance, "base_url": base_url,
                "elapsed_s": round(time.monotonic() - started, 3),
                "answer": next((t.get("content", "") for t in reversed(replies) if t["role"] == "assistant"), ""),
                "usage": {
                    "input_tokens": int(usage.get("total_input") or 0),
                    "output_tokens": int(usage.get("total_output") or 0),
                    "cached_input_tokens": int(usage.get("total_cached_input") or usage.get("cached_input") or 0),
                },
                "changed_files": list(state.get("changed") or []),
                "events": [dict(kind=e["kind"], label=e.get("label") or "", phase=e.get("phase") or "",
                                detail=(e.get("detail") or "")[:2000])
                           for e in state.get("events", []) if e.get("kind") in events],
            }
