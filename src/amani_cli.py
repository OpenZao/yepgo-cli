#!/usr/bin/env python3
"""YepGo local coding and desktop service commands."""
import argparse
import json
import getpass
from urllib.parse import urlsplit
import os
from pathlib import Path
import sys

if __name__ == "__main__" and sys.flags.safe_path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from yepgo_providers import PROVIDERS, valid_key_format


DEFAULT_URL = (os.environ.get("YEPGO_URL") or os.environ.get("AMANI_URL", "http://127.0.0.1:8765")).rstrip("/")


class Client:
    def __init__(self, url, token=None, *, health=False):
        self.url = url.rstrip("/")
        endpoint = urlsplit(self.url)
        if (endpoint.hostname not in {"127.0.0.1", "localhost"} or endpoint.scheme not in {"http", "https"}
                or endpoint.username or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment):
            raise ValueError("CLI 仅连接本机 YepGo 地址")
        self.token = token or os.environ.get("YEPGO_CLI_TOKEN") or os.environ.get("AMANI_CLI_TOKEN", "")
        if not health and not self.token:
            if not sys.stdin.isatty():
                raise ValueError(f"请在 {self.url}/console-cli 签发 CLI 凭据，或设置 YEPGO_CLI_TOKEN")
            self.token = getpass.getpass(f"请打开 {self.url}/console-cli 签发并输入 CLI 凭据：")
        info = self.request("/api/health" if health else "/api/cli/session")
        if not isinstance(info, dict) or info.get("service") != "amani":
            raise ValueError("此地址未返回 YepGo 服务信息")
        self.version = info["version"]

    def request(self, path, data=None):
        import urllib.error
        import urllib.request

        class LocalRedirectHandler(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                raise ValueError("本机 CLI 不跟随重定向")

        headers = {"Accept": "application/json"}
        if self.token:
            headers["X-Bot-Token"] = self.token
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data, ensure_ascii=False).encode()
        req = urllib.request.Request(self.url + path, data=body, headers=headers)
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), LocalRedirectHandler())
            with opener.open(req, timeout=120) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("error")
            except (ValueError, AttributeError):
                detail = None
            raise ValueError(detail or f"HTTP {exc.code} {path}") from exc

    def coding(self, route, **data):
        return self.request("/api/coding/" + route, data)


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def watch(client, session, turn=None, after=0):
    print(f"session={session}  {client.url}/?coding_session={session}", file=sys.stderr, flush=True)
    approvals = set()
    announced = False
    execution_error = False
    stream_cursor = -1
    draft = ""
    phase = None
    closed_draft = ""
    streaming = sys.stdout.isatty()
    while True:
        options = {"after_stream": stream_cursor} if streaming else {}
        state = client.coding("activity", session=session, turn=turn, after=after, wait=True, **options)
        if not turn:
            turn = state["turn"]
        if turn and not announced:
            print(f"turn={turn}", file=sys.stderr, flush=True)
            announced = True
        status = state["status"]
        text = state.get("stream_text", "") if status == "running" else state.get("reply", "")
        if "stream_version" in state:
            stream_cursor = state["stream_version"]
            if draft and not text.startswith(draft):
                print(flush=True)
                closed_draft, draft = draft, ""
            next_phase = state.get("reply_phase")
            if (status == "running" and next_phase != phase and not text
                    and next_phase in {"preparing", "thinking", "waiting"}):
                label = {"preparing": "正在准备", "thinking": "正在思考中", "waiting": "正在等待模型回复"}
                print(label[next_phase], file=sys.stderr, flush=True)
            phase = next_phase
        for event in state["events"]:
            if event["kind"] == "execution_error":
                execution_error = True
            if (event["kind"] == "model_commentary" and closed_draft
                    and closed_draft.strip() == event.get("detail", "").strip()):
                closed_draft = ""
                continue
            print(f"[{event['seq']}] {event['kind']} {event.get('phase', '')} {event.get('label', '')} {event.get('detail', '')}".rstrip(),
                  file=sys.stderr, flush=True)
        after = state["after"]
        for card in state["approvals"]:
            if card["id"] not in approvals:
                print(f"等待网页审批 · {card['operation']} · {card.get('detail', '')}", file=sys.stderr, flush=True)
                approvals.add(card["id"])
        if state["more"]:
            continue
        if status == "running":
            if "stream_version" in state and text != draft:
                print(text[len(draft):], end="", flush=True)
                draft = text
            continue
        if status == "waiting":
            question = state["question"] or {}
            print(question.get("text", "等待回答"), flush=True)
            for option in question.get("options", []):
                print("  " + option)
            print(f'yepgo answer {session} "你的回答"', file=sys.stderr)
            return 3
        if status == "failed" and execution_error:
            print("这次没能完成。请查看处理过程中的错误详情。")
        elif text:
            print(text[len(draft):] if text.startswith(draft) else text)
        if state.get("changes"):
            print(f"本轮涉及 {len(state['changes'])} 个候选文件。查看差异：yepgo diff {session}", file=sys.stderr)
        if status not in ("completed", "ready"):
            print(f"会话状态：{status}", file=sys.stderr)
            return 1
        return 0


def answer(client, session, text, question_id=None):
    state = client.coding("activity", session=session)
    if not question_id:
        question_id = (state.get("question") or {}).get("id")
        if not question_id:
            raise ValueError("会话没有待回答的问题")
    while state["more"]:
        state = client.coding("activity", session=session, turn=state["turn"], after=state["after"])
    result = client.coding("answer", session=session, question_id=question_id, answer=text)
    turn = result.get("turn") or state["turn"]
    return watch(client, session, turn, state["after"] if turn == state["turn"] else 0)


def ask(client, args):
    session = args.session
    if session:
        state = client.coding("activity", session=session)
        if state["status"] == "waiting":
            if args.unattended or args.detach:
                raise ValueError("会话正在等待人工回答")
            return answer(client, session, args.prompt, state["question"]["id"])
    else:
        project = client.coding("project/open", project=str(Path(args.project or '.').resolve()))
        session = client.coding("create", project_id=project["id"], **({"workspace_mode":"local"} if args.local else {}))["id"]
    try:
        result = client.coding("start", session=session, prompt=args.prompt, mode=args.mode, executor=args.executor,
                               model=args.model, approval_mode=args.approval, unattended=args.unattended,
                               target_project=str(Path(args.project).resolve()) if args.session and args.project else None)
    except (ValueError, OSError):
        print(f"session={session}", file=sys.stderr)
        raise
    if args.detach:
        output({"session": session, "turn": result["turn"]})
        return 0
    return watch(client, session, result["turn"])


def diff(client, session, path):
    state = client.coding("status", session=session, path=path)
    print("工作目录 " + state["project"])
    changes = [change for change in state["changes"] if not path or change["path"] == path]
    if not changes:
        print("没有待采纳差异")
        return
    for change in changes:
        if "diff" not in change:
            detail = client.coding("status", session=session, path=change["path"])
            if detail["file_revision"] != state["file_revision"]:
                raise ValueError("差异已更新，请重新运行 diff")
            change = next(item for item in detail["changes"] if item["path"] == change["path"])
        print(f"\n{change['path']}  revision={state['file_revision']}  +{change['added']} -{change['removed']}")
        hunk = 0
        for line in change["diff"].splitlines():
            if line.startswith("@@ "):
                hunk += 1
                print(f"[块 {hunk}] {line}")
            else:
                print(line)
    print(f"\nyepgo apply {session} <文件> --hunk <块号> --revision {state['file_revision']}"
          " [--target-branch <本地分支>]")


def run_standalone(args):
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
    from yepgo_run import run_local_turn, subscription_paths

    if getattr(args, "subscription", None):
        home, data = subscription_paths(args.desktop_data)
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
    parser.add_argument("--url", default=DEFAULT_URL)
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
    sub.add_parser("health", help="检查 YepGo 服务身份和版本")
    sub.add_parser("projects", help="列出项目")
    rules = sub.add_parser("permissions", help="查询或更新项目工具规则，按顺序匹配，最后一条生效")
    rules.add_argument("-p", "--project", default=".")
    change = rules.add_mutually_exclusive_group()
    change.add_argument("--set", metavar="FILE", help="导入 JSON 数组，字段为 tool、resource、effect")
    change.add_argument("--clear", action="store_true")
    caps = sub.add_parser("capabilities", help="查看模型能力、刷新供应商目录或覆盖上限")
    caps.add_argument("--model", help="模型库 ID，省略时列出模型")
    caps.add_argument("--refresh", action="store_true")
    caps.add_argument("--reset", action="store_true", help="清除手动覆盖")
    for field in ("context", "input", "output"):
        caps.add_argument("--" + field, type=int)
    for field in ("tools", "reasoning"):
        caps.add_argument("--" + field, action=argparse.BooleanOptionalAction)
    sub.add_parser("executors", help="列出 AI 编程可用的执行器")
    team = sub.add_parser("team-start", help="在现有编程会话中派发项目团队任务")
    team.add_argument("session")
    team.add_argument("request", help="重试发送时沿用同一个请求编号")
    team.add_argument("prompt")
    team.add_argument("--target", action="append", help="成员 ID，可重复填写，默认交给主 Bot")
    team.add_argument("--executor", default="amani")
    team.add_argument("--mode", choices=("plan", "edit"), default="plan")
    roster = sub.add_parser("team-status", help="读取项目成员的执行状态和成果回执")
    roster.add_argument("session")
    roster.add_argument("request")
    market = sub.add_parser("market", help="搜索能力市场")
    market.add_argument("query", nargs="?", default="")
    run = sub.add_parser("ask", help="在项目中发起任务，或继续会话")
    run.add_argument("prompt")
    run.add_argument("-p", "--project", help="新会话所在目录，或续聊时指定本轮目标目录")
    run.add_argument("-s", "--session")
    run.add_argument("--mode", choices=("plan", "edit"), default="plan")
    run.add_argument("--executor", default="amani", help="执行器 ID，可用 yepgo executors 查看")
    run.add_argument("--approval", choices=("request", "auto", "full"), default="auto")
    run.add_argument("--model", default="")
    run.add_argument("--unattended", action="store_true", help="按控制台授予的项目范围执行，不等待审批")
    run.add_argument("--detach", action="store_true", help="发起任务后返回会话和轮次 ID")
    run.add_argument("--local", action="store_true", help="新会话直接在本地项目编辑，支持 undo 和 redo")
    follow = sub.add_parser("watch", help="从指定事件之后继续观察")
    follow.add_argument("session")
    follow.add_argument("--turn")
    follow.add_argument("--after", type=int, default=0)
    reply = sub.add_parser("answer", help="回答后继续观察原任务")
    reply.add_argument("session")
    reply.add_argument("text")
    reply.add_argument("--question-id")
    for action, label in (("undo", "撤销上轮对话和文件改动"), ("redo", "重做撤销的轮次")):
        command = sub.add_parser(action, help=label)
        command.add_argument("session")
    show = sub.add_parser("diff", help="显示带块号和版本的候选差异")
    show.add_argument("session")
    show.add_argument("path", nargs="?")
    apply = sub.add_parser("apply", help="按 diff 中的块号与版本采纳")
    apply.add_argument("session")
    apply.add_argument("path")
    apply.add_argument("--hunk", type=int, required=True, help="从 1 开始")
    apply.add_argument("--revision", type=int, required=True)
    apply.add_argument("--target-branch", help="指定已有本地分支。分离 HEAD 时，先在此工作树切换到该分支再采纳")
    argv = sys.argv[1:] if argv is None else argv
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["connect"]
    args = parser.parse_args(argv)
    try:
        if args.cmd == "providers":
            if args.json:
                output([dict(id=name, **p._asdict()) for name, p in PROVIDERS.items()])
            else:
                for name, p in PROVIDERS.items():
                    print(f"{name:12} {p.label:22} {p.key_env:21} {p.url}")
            return 0
        if args.cmd == "subscriptions":
            from yepgo_run import subscription_catalog
            from yepgo_terminal import list_subscriptions
            rows = subscription_catalog(args.desktop_data)
            if args.json:
                output([{k: v for k, v in row.items() if k != "revision"} for row in rows])
            else:
                list_subscriptions(rows)
            return 0
        if args.cmd == "connect":
            from yepgo_terminal import connect
            return connect(args, run_task)
        if args.cmd == "run":
            return run_standalone(args)
        client = Client(args.url, health=args.cmd == "health")
        if args.cmd == "ask":
            return ask(client, args)
        if args.cmd == "watch":
            return watch(client, args.session, args.turn, args.after)
        if args.cmd == "answer":
            return answer(client, args.session, args.text, args.question_id)
        if args.cmd in ("undo", "redo"):
            output(client.coding(args.cmd, session=args.session))
        elif args.cmd == "diff":
            diff(client, args.session, args.path)
        elif args.cmd == "apply":
            if args.hunk < 1:
                raise ValueError("块号从 1 开始")
            target = {"target_branch": args.target_branch, "checkout_target": True} if args.target_branch else {}
            output(client.coding("apply", session=args.session, path=args.path, hunk=args.hunk - 1,
                                 revision=args.revision, **target))
        elif args.cmd == "executors":
            output(client.coding("executors"))
        elif args.cmd == "team-start":
            output(client.coding("team/start", room=args.session, request=args.request, prompt=args.prompt,
                                 targets=args.target or ["@lead"], mode=args.mode, executor=args.executor))
        elif args.cmd == "team-status":
            output(client.coding("team/status", room=args.session, request=args.request))
        elif args.cmd == "permissions":
            change = {}
            if args.clear:
                change["rules"] = []
            elif args.set:
                with Path(args.set).open(encoding="utf-8-sig") as file:
                    content = file.read(150001)
                    if len(content) > 150000:
                        raise ValueError("项目权限文件过大")
                    change["rules"] = json.loads(content)
            output(client.coding("permissions", project=str(Path(args.project).resolve()), **change))
        elif args.cmd == "capabilities":
            fields = ("context", "input", "output", "tools", "reasoning")
            override = {k: getattr(args, k) for k in fields if getattr(args, k) is not None}
            output(client.coding("capabilities", model=args.model, refresh=args.refresh, reset=args.reset, override=override))
        elif args.cmd == "projects":
            rows = client.coding("projects")
            output([{k: row.get(k) for k in ("id", "name", "path")} for row in rows])
        elif args.cmd == "market":
            output(client.request("/api/market/search", {"query": args.query}))
        elif args.cmd == "health":
            output({"ok": True, "url": client.url, "version": client.version})
    except (ValueError, OSError) as exc:
        if args.cmd == "health":
            output({"ok": False, "url": args.url, "error": str(exc)})
        else:
            print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if args.cmd in ("connect", "run"):
            print("已中断本地任务。", file=sys.stderr)
            return 130
        print("已退出终端观察，可用 yepgo watch 重新连接。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
