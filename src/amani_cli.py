#!/usr/bin/env python3
"""YepGo standalone coding CLI; desktop service commands load only when that module ships."""
import argparse
import os
import sys

if __name__ == "__main__" and sys.flags.safe_path:
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from yepgo_providers import PROVIDERS, valid_key_format


def output(value):
    import json
    print(json.dumps(value, ensure_ascii=False, indent=2))


def run_standalone(args):
    from urllib.parse import urlsplit

    if not args.trust_project:
        raise ValueError("独立任务可能运行项目命令，请仅对可信项目指定 --trust-project")
    if args.subscription is not None:
        if not args.subscription.strip() or not (args.model or "").strip():
            raise ValueError("请同时指定 --subscription 账号 ID 和 --model 模型 ID。")
        return run_task(args)
    if args.desktop_data:
        raise ValueError("--desktop-data 只用于订阅任务，请指定 --subscription。")
    if args.provider:
        provider = PROVIDERS[args.provider]
        key = os.environ.get(provider.key_env, "").strip()
        if not valid_key_format(key) or not (args.model or "").strip():
            raise ValueError(f"请为 {provider.label} 指定 --model 并设置 {provider.key_env}")
        return run_task(args, provider.url, key)
    base = args.base_url if args.base_url is not None else os.environ.get("YEPGO_BASE_URL", "")
    args.model = args.model if args.model is not None else os.environ.get("YEPGO_MODEL", "")
    endpoint = urlsplit(base)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.query or endpoint.fragment):
        raise ValueError("请提供有效的 API 地址")
    key = os.environ.get("YEPGO_API_KEY", "").strip()
    if not key and base.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}:
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key or not args.model.strip():
        raise ValueError("请指定 --model 并设置对应的 YEPGO_API_KEY")
    return run_task(args, base.rstrip("/"), key)


def run_task(args, base="", key=""):
    from yepgo_run import desktop_module, run_local_turn

    if getattr(args, "subscription", None):
        home, data = desktop_module().subscription_paths(args.desktop_data)
        route = dict(subscription_instance=args.subscription, subscription_model=args.model,
                     subscription_home=home, today_data=data,
                     subscription_revision=getattr(args, "subscription_revision", None))
    else:
        route = dict(model=args.model, api_key=key, base_url=base)
    dialogue = getattr(args, "dialogue", None)
    if dialogue:
        from yepgo_live import run_interactive
        return run_interactive(dialogue, run_local_turn, args.prompt, args.mode, route)
    result = run_local_turn(project_dir=args.project, prompt=args.prompt, mode=args.mode, **route)
    if args.json:
        output(result)
    elif result["status"] == "completed":
        print(result["answer"])
    else:
        print(result["status"], result["events"][-1:] or result["answer"], file=sys.stderr)
    return 0 if result["status"] == "completed" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="yepgo", description="独立运行编程任务或连接 YepGo 本地服务")
    sub = parser.add_subparsers(dest="cmd", required=True)
    providers = sub.add_parser("providers", help="列出独立 CLI 的 API 服务商")
    providers.add_argument("--json", action="store_true")
    subscriptions = sub.add_parser("subscriptions", help="列出本机已登记的订阅账号和模型")
    subscriptions.add_argument("--json", action="store_true")
    connect = sub.add_parser("connect", help="在终端选择 API 或订阅账号及模型")
    connect.add_argument("--project", default=".")
    connect.add_argument("--mode", choices=("plan", "edit"), default="plan")
    task = sub.add_parser("run", help="独立执行一次任务，无需桌面服务")
    for command in (subscriptions, connect, task):
        command.add_argument("--desktop-data", help="本机可信的 YepGo 桌面数据目录")
    task.add_argument("prompt")
    task.add_argument("--project", default=".")
    task.add_argument("--mode", choices=("edit", "plan"), default="edit")
    task.add_argument("--model", help="模型 ID，指定服务商或订阅时必填")
    route = task.add_mutually_exclusive_group()
    route.add_argument("--base-url")
    route.add_argument("--subscription", metavar="ACCOUNT", help="只使用此订阅账号，账号 ID 见 subscriptions")
    route.add_argument("--provider", choices=PROVIDERS, type=str.lower, help="使用指定服务商的地址和专属密钥")
    task.add_argument("--trust-project", action="store_true", help="允许在可信项目中以当前用户权限运行工具")
    task.add_argument("--json", action="store_true")
    try:
        import yepgo_desktop_client as desktop
    except ModuleNotFoundError as exc:
        if exc.name != "yepgo_desktop_client":
            raise
        desktop = None
    if desktop:
        desktop.add_commands(parser, sub)
    argv = sys.argv[1:] if argv is None else argv
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["connect"]
    args = parser.parse_args(argv)
    if desktop and args.cmd not in ("providers", "subscriptions", "connect", "run"):
        return desktop.run(args)
    try:
        if args.cmd == "providers":
            if args.json:
                output([dict(id=name, **p._asdict()) for name, p in PROVIDERS.items()])
            else:
                for name, p in PROVIDERS.items():
                    print(f"{name:12} {p.label:22} {p.key_env:21} {p.url}")
        elif args.cmd == "subscriptions":
            from yepgo_run import desktop_module
            turns = desktop_module()
            rows = turns.subscription_catalog(args.desktop_data)
            if args.json:
                output([{k: v for k, v in row.items() if k != "revision"} for row in rows])
            else:
                turns.list_subscriptions(rows)
        elif args.cmd == "connect":
            from yepgo_terminal import connect
            return connect(args, run_task)
        else:
            return run_standalone(args)
    except ModuleNotFoundError as exc:
        print(f"缺少依赖 {exc.name}，完整版请先运行 python -m pip install -r requirements.txt", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断本地任务。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
