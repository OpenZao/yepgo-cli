"""Interactive provider selection for the standalone CLI."""
from contextlib import contextmanager
import getpass
import os
from pathlib import Path
import shutil
import sys
import warnings

from yepgo_commands import Navigate, read_choice
from yepgo_providers import PROVIDERS, valid_key_format


WORDMARK = """  ▀█▄  ▄█▀  ▄▄▄▄  ▄▄▄▄▄  ▄█▀▀▀█▄  ▄▄▄▄
    ▀██▀   ██▄▄██ ██  ██ ██  ▄▄▄ ██  ██
     ██    ▀█▄▄▄▄ ██▄▄█▀ ▀█▄▄▄█▀ ▀█▄▄█▀
                  ██"""


@contextmanager
def _color():
    if os.getenv("TERM") == "dumb" or not sys.stdout.isatty():
        yield False
        return
    if os.name != "nt":
        yield "NO_COLOR" not in os.environ
        return
    import ctypes
    import msvcrt

    console = ctypes.windll.kernel32
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
    mode = ctypes.c_ulong()
    enabled = console.GetConsoleMode(handle, ctypes.byref(mode)) and console.SetConsoleMode(handle, mode.value | 4)
    try:
        yield bool(enabled) and "NO_COLOR" not in os.environ
    finally:
        if enabled:
            sys.stdout.flush()
            console.SetConsoleMode(handle, mode.value)


def _select(green):
    print("\n  " + green("YepGo CLI") + "   /   选择 API 服务商\n")
    for i, p in enumerate(PROVIDERS.values(), 1):
        address = p.url.split("/")[2] if shutil.get_terminal_size().columns >= 66 else ""
        print(f"  {green(f'{i:02}')}   {p.label:22} {address}".rstrip())
    print("\n  " + green("S") + "    本机订阅   ·   使用已登录账号")
    print("\n  输入编号或名称，" + green("/") + " 快捷菜单，q 退出")
    while True:
        name = read_choice(green).lower()
        if name == "s":
            return "subscriptions"
        if name == "chatgpt":
            name = "openai"
        for i, (slug, p) in enumerate(PROVIDERS.items(), 1):
            if name in (str(i), f"{i:02}", slug, p.label.lower()):
                return p
        print("  请输入列表中的服务商名称或编号。")


def _credential(provider, *, use_env=True):
    key = os.getenv(provider.key_env, "").strip() if use_env else ""
    if valid_key_format(key):
        print(f"  使用 {provider.key_env}")
        return key
    if key:
        print(f"  {provider.key_env} 格式有误，已忽略。请在下方重新输入。")
    print(f"  {provider.key_env} · 输入时隐藏，仅本次使用。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        while True:
            try:
                key = getpass.getpass("  API Key（直接回车返回）> ").strip()
            except getpass.GetPassWarning:
                print(f"  此终端不能隐藏密钥，请设置 {provider.key_env} 后再试。")
                return ""
            if not key or key.lower() in ("/provider", "/p"):
                return ""
            if key.lower() in ("/subscriptions", "/s"):
                raise Navigate("/subscriptions")
            if key.lower() in ("q", "/q", "/exit"):
                raise EOFError
            if valid_key_format(key):
                return key
            if "\x16" in key:
                print("  未收到完整的粘贴内容。请用终端的粘贴功能重新输入。")
            else:
                print("  密钥含空格、非英文字符或控制符。请只粘贴密钥本身，或直接回车返回。")


def _model(provider, key, green):
    print("  输入模型 ID，回车读取列表，/ 快捷菜单，/key 重输密钥，q 退出")
    models = []
    while True:
        choice = read_choice(green, prompt="  Model > ", key=True)
        if choice == "/key":
            return choice
        if not choice:
            from model_capabilities import fetch
            models = []
            try:
                models = sorted(m for m in fetch(provider.url, key) if m.isprintable())
            except ValueError as exc:
                print(f"  {exc}。输入 /key 更换密钥，或直接输入模型 ID。")
                continue
            if not models:
                print("  目录没有可显示的模型，请手动输入模型 ID。")
                continue
            matches = list(enumerate(models, 1))
        elif choice.startswith("?"):
            term = choice[1:].casefold()
            matches = [(i, m) for i, m in enumerate(models, 1) if term in m.casefold()]
            if not matches:
                print("  没有匹配项，回车获取完整目录或直接输入模型 ID。")
                continue
        elif models and choice.isdecimal():
            if len(choice) <= 5 and 1 <= int(choice) <= len(models):
                return models[int(choice) - 1]
            print("  请输入列表中的编号。")
            continue
        elif choice.isprintable() and len(choice) <= 200 and not choice.startswith("/"):
            return choice
        else:
            print("  模型 ID 无效。")
            continue
        for i, name in matches[:12]:
            print(f"  {green(str(i).rjust(3))}  {name}")
        print(f"  显示 {min(12, len(matches))}/{len(matches)} 项。输入编号、模型 ID 或 ?关键词 筛选。")


def _status(row):
    if row["status"] == "driver_missing":
        return "需要 Playwright 和 Node.js"
    if row["status"] == "login_required":
        return "请在桌面版重新授权"
    if not row["models"]:
        return "暂无可用模型"
    return f'{len(row["models"])} 个模型' + (" · 仅 plan" if row.get("plan_only") else "")


def list_subscriptions(rows, green=str, *, compact=False):
    if not rows:
        print("  未发现本机已登记的订阅账号。")
    for i, row in enumerate(rows, 1):
        name = row["label"] if row["label"] == row["id"] else f'{row["label"]}  ({row["id"]})'
        print(f"  {green(str(i).zfill(2))}   {name}   ·   {_status(row)}")
        if not compact:
            for m in row["models"]:
                print("       " + m["id"])


def _pick(items, green, *, models=False):
    matches = list(enumerate(items, 1))
    while True:
        if models:
            for i, m in matches[:12]:
                print(f"  {green(str(i).rjust(3))}  {m['id']}")
            print(f"  显示 {min(12, len(matches))}/{len(matches)} 项。输入编号、模型 ID 或 ?关键词，回车返回。")
        else:
            print("  输入订阅账号编号或 ID，回车返回。")
        name = read_choice(green)
        if not name:
            return None
        if models and name.startswith("?"):
            term = name[1:].casefold()
            matches = [(i, m) for i, m in enumerate(items, 1) if term in (m["id"] + " " + m["label"]).casefold()]
            continue
        for i, item in enumerate(items, 1):
            if name in (str(i), f"{i:02}", item["id"]):
                return item
        print("  请选择列表中的一项。")


def _task(args, label, model, green, run_task, *, api=None, plan_only=False):
    from yepgo_menu import handle
    from yepgo_session import Dialogue

    args.model = model
    account = api[1] if api else [args.subscription, args.subscription_revision]
    args.dialogue = Dialogue(args.project, api[0] if api else label, model, account, green)
    print(f"\n  {green(label)}  /  {model}  /  {args.mode}")
    print(f"  项目  {args.project}")
    print("  / 快捷菜单  ·  @ 引用文件  ·  /mode 切换模式  ·  /r 恢复本机记录")
    print("  对话保存在本机，同一会话的后续请求会携带历史。/new 新建会话。")
    try:
        while True:
            prompt = read_choice(green, prompt=f"  {args.mode} > ", model=True, key=bool(api),
                                 project=args.dialogue.project)
            if not prompt or prompt in ("/key", "/model"):
                return prompt or "/model"
            prompt = handle(prompt, args, plan_only)
            if not prompt:
                continue
            print("  将向所选服务发送任务和相关项目内容，可能消耗额度或产生费用。")
            if args.mode == "edit":
                print("  编辑模式允许修改文件及以当前用户权限运行项目命令。")
            if input("  信任此项目并执行一次？[y/N] ").strip().lower() not in ("y", "yes"):
                print("  已取消。")
                continue
            args.prompt = prompt
            try:
                result = run_task(args, *api) if api else run_task(args)
            except (OSError, ValueError) as exc:
                print(f"  {exc}", file=sys.stderr)
                result = 1
            if result == 1:
                print("  任务未完成。" + ("可输入 /key 更换密钥，或 " if api else "") + "/provider 返回。")
    finally:
        args.dialogue.close()


def _subscription(args, green, run_task):
    from yepgo_run import subscription_catalog

    print("\n  正在读取本机订阅…")
    rows = subscription_catalog(args.desktop_data)
    while rows:
        list_subscriptions(rows, green, compact=True)
        row = _pick(rows, green)
        if not row:
            return
        if not row["models"]:
            print("  " + _status(row))
            continue
        if row.get("plan_only") and args.mode != "plan":
            print("  此账号仅支持 plan 模式，已切换为只读。")
            args.mode = "plan"
        while model := _pick(row["models"], green, models=True):
            args.subscription, args.subscription_revision = row["id"], row["revision"]
            _task(args, row["label"], model["id"], green, run_task, plan_only=row.get("plan_only"))
    print("  未发现本机已登记的订阅账号。")


def _api(provider, args, green, run_task):
    print(f"\n  {green(provider.label)}   {provider.url}")
    if provider is PROVIDERS["openai"]:
        print("  这里使用 OpenAI API Key。使用 ChatGPT 订阅请返回并输入 s。")
    key = _credential(provider)
    while key and (model := _model(provider, key, green)):
        action = "/key" if model == "/key" else _task(args, provider.label, model, green, run_task, api=(provider.url, key))
        if action == "/key":
            key = _credential(provider, use_env=False)


def connect(args, run_task):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("请在交互终端中选择服务商。脚本请使用 yepgo run --provider、--subscription 或 --base-url。")
    project = Path(args.project).resolve()
    if not project.is_dir():
        raise ValueError("项目目录不存在")
    args.project = str(project)
    args.json = False
    with _color() as color:
        def green(text):
            return f"\033[38;2;210;250;0m{text}\033[0m" if color else text

        size = shutil.get_terminal_size()
        if size.columns >= 40 and size.lines >= 20:
            print("\n" + green(WORDMARK))
        page = "/provider"
        while True:
            args.subscription = args.subscription_revision = None
            try:
                provider = "subscriptions" if page == "/subscriptions" else _select(green)
                if provider == "subscriptions":
                    try:
                        result = _subscription(args, green, run_task)
                    except (OSError, ValueError) as exc:
                        print(f"  {exc}", file=sys.stderr)
                        result = None
                else:
                    result = _api(provider, args, green, run_task)
                if result == 0:
                    return 0
                page = "/provider"
            except Navigate as jump:
                page = str(jump)
            except EOFError:
                print()
                return 0
