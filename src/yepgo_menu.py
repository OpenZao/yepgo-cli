"""Local commands never issue a provider request without explicit turn consent."""
import sqlite3

from yepgo_session import clean, usage_line


def _catalog(session, command, mode):
    if command == "/skills":
        print("  上一轮可用技能" if session.tool_mode else "  执行任务后可查看该连接的技能。")
        for skill in session.skills:
            print("   " + clean(skill))
        if session.tool_mode and not session.skills:
            print("  未启用技能。")
        return
    if command == "/mcp":
        entries = [t for t in session.tools if t.startswith("mcp__")]
        print("  上一轮 MCP 工具" if entries else "  尚无已登记的 MCP 工具记录。")
        for name in entries:
            print("   " + clean(name))
        return
    from yepgo_core.tools_registry import core_tool_schemas, tool_group
    if not session.tools or session.tool_mode != mode:
        tools = [t["function"]["name"] for t in core_tool_schemas(mode, include_extensions=False)]
        print("  核心工具预览 · 以运行时权限为准")
    else:
        tools = session.tools
        print("  最近一轮 · 已加载 " + ", ".join(map(clean, session.loaded)))
    groups = {}
    for name in tools:
        groups.setdefault(tool_group(name), []).append(clean(name))
    for group, names in groups.items():
        print(f"  {group:10} " + ", ".join(names))


def _changes(session, command, mode):
    change = session.checkpoint
    if not change:
        print("  当前会话暂无文件工具检查点。Shell 和外部修改不在撤销范围内。")
        return
    print("  最近一次文件工具改动，不含 Shell 或外部修改。")
    for line in change.diff():
        print(clean(line))
    if command == "/undo":
        if mode != "edit":
            print("  只读模式不可撤销，请先选择 /edit。")
        elif input("  确认撤销以上文件改动？[y/N] ").strip().lower() in ("y", "yes"):
            change.undo()
            session.checkpoint = None
            if session.runtime is not None:
                session.runtime.read_cache.invalidate()
            print("  已撤销。")


def handle(prompt, args, plan_only):
    session = args.dialogue
    if not prompt.startswith("/"):
        return prompt
    try:
        if prompt == "/permissions":
            print(f"  {session.project}  ·  {args.mode}  ·  逐轮确认")
            print("  /plan 只读  ·  /edit 允许文件修改和以当前用户权限运行命令")
        elif prompt in ("/mode", "/edit", "/plan"):
            mode = "edit" if args.mode == "plan" else "plan"
            if prompt != "/mode":
                mode = prompt[1:]
            if plan_only and mode == "edit":
                print("  此账号仅支持 plan 模式。")
                return
            args.mode = mode
            print("  " + session.green(mode) + ("  只读规划" if mode == "plan" else "  允许修改和执行命令"))
        elif prompt in ("/new", "/clear"):
            session.new()
            print("  已新建空白会话，原记录可通过 /resume 恢复。")
        elif prompt in ("/resume", "/tree"):
            session.select(tree=prompt == "/tree")
        elif prompt == "/fork":
            if session.history:
                session.remember(session.history, session.usage, reset=True, label="会话分支")
                session.checkpoint = None
                print("  已创建分支，/tree 可返回原节点。")
            else:
                print("  当前暂无可分支的消息。")
        elif prompt == "/compact":
            session.compact()
        elif prompt in ("/tools", "/mcp", "/skills"):
            _catalog(session, prompt, args.mode)
        elif prompt in ("/diff", "/undo"):
            _changes(session, prompt, args.mode)
        elif prompt == "/review":
            args.mode = "plan"
            print("  已切换为只读审查。")
            files = list(session.checkpoint.after) if session.checkpoint else []
            return ("只读审查项目中的代码。优先列出可以复现的问题、文件位置和影响，说明未验证项。"
                    + ("重点检查这些文件 " + ", ".join(files) if files else ""))
        elif prompt in ("/agents", "/tasks"):
            entries = [e for e in session.events if prompt == "/tasks" or "subagent" in e["label"]]
            if not entries:
                print("  暂无相关活动。")
            for event in entries:
                print("  " + clean(event["phase"]) + "  " + clean(event["label"]))
        elif prompt == "/doctor":
            import shutil
            import sys
            print(f"  Python {sys.version.split()[0]} · 项目 {session.project}")
            for program in ("git", "rg", "node"):
                print(f"  {program:6} {shutil.which(program) or '未找到'}")
        elif prompt == "/help":
            from yepgo_commands import _LABELS
            for name, title in _LABELS.items():
                if name != "/key" or not args.subscription:
                    print(f"  {name:16} {title}")
            print("  @ 搜索项目文件 · 运行时回车补充指令 · Esc 中断")
        elif prompt in ("/status", "/usage"):
            print(f"  {session.model} · {args.mode} · {len(session.history)} 条消息 · {session.head[:6] or '新会话'}")
            print("  最近一轮 · " + usage_line(session.usage, session.model))
        else:
            return prompt
    except (OSError, ValueError, sqlite3.Error) as exc:
        print("  " + clean(exc))
