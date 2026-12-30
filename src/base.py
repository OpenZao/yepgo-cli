"""共享常量与纯函数：拆出来是为了让其余模块不必互相 import。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import PureWindowsPath

TZ = timezone(timedelta(hours=8))
VERSION = "0.4.59"
KINDS = {"brief": "项目简报", "inventory": "资料目录清单", "draft": "文档草稿",
         "analyze": "结构化分析", "research": "联网检索", "manual": "人工待办", "reminder": "定时提醒"}
STATUSES = {"pending", "running", "done", "deferred", "blocked", "cancelled"}
JEV_SCOPES = ("artifact_review", "retrieval_rerank", "memory_gate", "project_gate", "group_review", "outbound_precheck", "desktop_vision", "proactive_filter")
JEV_PROJECT_MODES = ("inherit", "off", "advisory", "gating")
DEFAULTS = {"enabled": True, "interval_minutes": 30, "mode": "rules", "base_url": "",
            "lan_access": {"enabled": True},
            "model": "", "daily_review_hour": 21,
            "weekly_review_day": 6, "weekly_review_hour": 18, "next_check_at": "",
            "daily_interrupt_budget": 1, "work_hours": [9, 18], "sleep_hours": [0, 7],
            "brief_at": ["07:30", "18:30"], "judge_model": "", "jev_model": "typesafe/jev-1.14",
            "jev_base_url": "https://openrouter.ai/api/alpha/decisions",
            "jev_enabled": True,
            "jev_scopes": {"artifact_review": True, "retrieval_rerank": True, "memory_gate": True,
                           "project_gate": True, "group_review": False, "outbound_precheck": True, "desktop_vision": False,
                           "proactive_filter": False},
            "web_model": "deepseek-flash", "worker_model": "", "watch_dir": "", "watch_glob": "*.json",
            "sample_rate": 10, "active_ui_plugin": "grok_void",
            "data_root": "", "shared_workspace_enabled": True,
            "harness_evo_enabled": True, "harness_evo_specs_dir": "",
            "harness_evo_auto_idle": True, "harness_evo_daily_budget_usd": 2.00,
            "creativity_engine_enabled": True,
            "chat_motion": "full",
            "active_retrieval_policy": {}, "prev_retrieval_policy": {},
            "fal_image_model": "fal-ai/flux/dev",
            "fal_video_model": "fal-ai/kling-video/v1.6/standard/image-to-video",
            "live_desktop_provider": "local_fast",
            "live_desktop_mode": "background",
            "gemini_live_model": "gemini-4-live",
            "openai_realtime_model": "gpt-realtime",
            "openai_realtime_base_url": "",
            "qwen_omni_model": "qwen3.8-omni-flash-realtime",
            "glm_realtime_model": "glm-realtime",
            "notify_push_enabled": True, "telegram_chat_id": "", "notify_webhook_url": "",
            "wecom_approval_url": "", "due_reminder_enabled": True, "due_reminder_lead_hours": 24,
            "email_imap_host": "", "email_smtp_host": "", "email_username": "",
            "email_imap_port": 993, "email_smtp_port": 465, "email_smtp_ssl": True,
            "sandbox_tier": "auto", "sandbox_image": "python:3.12-slim-bookworm",
            "local_tool_permission": "full",
            "vault_auto_fill_upload": True,
            "vault_auto_harvest": True,
            "vault_clean_harvested_file": False,
            "vault_project_inject": True,
            "proactive_auto_execute": True,
            "auto_provision_tools": True,
            "retrieval_head_weights": "",
            "routing_explore_mode": "ucb", "routing_explore_weight": 0.15}


class BusyError(Exception):
    pass


class ClosingConnection(sqlite3.Connection):
    _on_write = None

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            if self._on_write is not None and self.total_changes > 0:
                try:
                    self._on_write()
                except Exception:
                    pass
            self.close()


def now():
    return datetime.now(TZ)


def stamp(dt=None):
    return (dt or now()).isoformat(timespec="seconds")


def ident():
    return uuid.uuid4().hex[:16]


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


def parse_date(value):
    if not value:
        return None
    dt = datetime.fromisoformat(str(value))
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt.astimezone(TZ)


def text_field(value, name, limit=1000, required=False):
    if not isinstance(value, str):
        raise ValueError(name + "必须是文字")
    value = value.strip()
    if required and not value:
        raise ValueError("请填写" + name)
    if len(value) > limit:
        raise ValueError(f"{name}过长（上限 {limit} 字）")
    return value


def log_error(exc):
    """界面上仍只给一句话，但终端里留完整堆栈——否则「跑不起来」时无从下手。"""
    sys.stderr.write("\n[%s] %s: %s\n" % (stamp(), type(exc).__name__, exc))
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
    sys.stderr.flush()


def is_reserved_path_name(name):
    if os.name != "nt":
        return False
    check = getattr(os.path, "isreserved", None)
    return check(name) if check else PureWindowsPath(name).is_reserved()


def get_python_exe():
    """解析当前环境中有效可调用的 Python 可执行文件路径（兼容嵌入式分发版本）。"""
    import os, shutil
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    if sys.executable:
        cand = os.path.join(os.path.dirname(sys.executable), "python.exe")
        if os.path.isfile(cand):
            return cand
    cand = shutil.which("python")
    return cand or sys.executable
