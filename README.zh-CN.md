<h1 align="center">YepGo CLI</h1>

<p align="center">
  <strong>纯 Python 3.12+ 标准库、零第三方依赖打造的极速 AI 编程命令行智能体</strong>
</p>

<p align="center">
  <a href="./README.md">English</a> ·
  <strong>简体中文</strong> ·
  <a href="./docs/i18n/README.ja.md">日本語</a> ·
  <a href="./docs/i18n/README.ko.md">한국어</a>
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB.svg" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen.svg" alt="零依赖">
  <img src="https://img.shields.io/badge/cold%20start-~140ms-orange.svg" alt="冷启动 ~140ms">
</p>

---

**YepGo CLI** 是一款极致轻量、可审计、**零第三方依赖**的终端 AI 编程智能体，完全基于 Python 3.12+ 标准库构建（**仅 20 个 `.py` 文件、约 4,300 行代码、压缩包约 63 KB**）。它围绕 **低延迟、高 KV-Cache 命中率与工程级本地安全** 从底层设计，无需沉重运行时或上百个依赖包，克隆即跑。

## 核心特性

- **零第三方依赖**：可直接在 `python -I -S`（禁用全部 `site-packages`）环境下完整运行。
- **~140 ms 冷启动 & ~30 MB 内存**：包含一次完整工具调用的子进程冷启动仅约 140 ms，单轮本地 CPU 开销低至 3–7 ms。
- **Prompt Cache 优先设计**：
  - 会话级冻结极简 System Prompt + 确定性排序的不可变核心 `tools[]`（合计仅 ~4.4 KB，较旧架构降低 55%）。
  - **零缓存失效扩展工具通道**（`find_project_tools` + `call_project_tool`）：会话中途动态发现并调用补丁、列表、符号等扩展工具，不改变顶层 `tools[]`，KV Cache 零击穿。
  - 追加式规范多轮轨迹（完整保留 `tool_calls` 与 `tool` 回执）+ 基于文件 `stat` 校验的读缓存去重（`FileReadCache`）+ 同内容重复写入拦截。
  - 持久化 `http.client` 长连接池 + 进程级单例 `SSLContext`。
- **默认失败关闭（Fail-Closed）的安全与沙箱机制**：
  - 严格项目目录沙箱：拦截 `..` 路径穿越、绝对路径、符号链接及 Windows 目录联接逃逸。
  - 项目级细粒度权限：支持 `.yepgo/permissions.json`（覆盖读写、重命名、删除及多文件 unified diff 补丁）。
  - 高危 Shell 分级防护：硬红线命令直接拒绝，`git push --force`、`git reset --hard` 等高风险命令必须显式确认。
  - 严苛 SSE 完整性校验（断流或工具参数 JSON 截断立即中止）、全链路 API Key 脱敏、运行中随时中断与纠偏。
- **开箱支持主流大模型与本地端点**：原生内置 DeepSeek、OpenAI、Anthropic Claude、Gemini、Kimi、GLM、MiniMax、OpenRouter，并支持任意 OpenAI 兼容 `--base-url`（Ollama / vLLM / LiteLLM 等）。

## 快速开始

仅需 **Python 3.12+**，无需安装任何第三方包。

### 方式一：克隆源码直接运行（零依赖）

```bash
git clone https://github.com/OpenZao/yepgo-cli.git
cd yepgo-cli

# 启动交互式终端
./yepgo connect --project .          # Linux / macOS
.\yepgo.cmd connect --project .      # Windows
```

### 方式二：安装为全局 `yepgo` 命令

```bash
pip install git+https://github.com/OpenZao/yepgo-cli.git
# 或使用 uv：
uv tool install git+https://github.com/OpenZao/yepgo-cli.git
```

### 方式三：单次自动化执行（`yepgo run`）

```bash
# 查看内置服务商及对应环境变量
yepgo providers

# 使用 DeepSeek 执行单次编程修复任务（Linux/macOS）
export DEEPSEEK_API_KEY="sk-..."
yepgo run --provider deepseek --model deepseek-chat --project . --trust-project \
  "排查 test_invoice.py 失败原因并修复，然后运行 unittest 验证全部通过。"

# Windows PowerShell 示例
$env:DEEPSEEK_API_KEY = "sk-..."
.\yepgo.cmd run --provider deepseek --model deepseek-chat --project . --trust-project --json \
  "总结当前项目的模块结构"
```

## 交互式命令一览

在 `yepgo connect` 交互终端中支持：

| 快捷键 / 命令 | 说明 |
|---|---|
| `@路径` | 项目内相对路径模糊补全 |
| `Esc` | 随时安全中断当前轮次，不污染历史状态 |
| 运行中直接输入并回车 | **Steering 实时纠偏**：无需等当前轮结束即可补充指令 |
| `/mode`、`/plan`、`/edit` | 切换只读规划模式（`plan`）与编辑模式（`edit`） |
| `/diff`、`/undo` | 查看本轮文件改动，或一键撤销上一轮文件修改 |
| `/compact`、`/clear` | 压缩历史上下文为检查点摘要 / 清空当前上下文 |
| `/resume`、`/fork`、`/tree` | 恢复本地 WAL SQLite 会话、分支对话或查看历史树 |
| `/usage`、`/tools`、`/status` | 查看 Token 消耗、缓存命中率、工具清单与状态 |
| `/provider`、`/model`、`/key` | 随时切换模型服务商、模型 ID 或重新输入密钥 |

## 内置 API 服务商

| 服务商 ID | 默认接口地址 | 密钥环境变量 |
|---|---|---|
| `deepseek` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |
| `openai` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `claude` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` |
| `kimi` | `https://api.moonshot.cn/v1` | `MOONSHOT_API_KEY` |
| `glm` | `https://open.bigmodel.cn/api/paas/v4` | `ZHIPUAI_API_KEY` |
| `minimax` | `https://api.minimax.cn/v1` | `MINIMAX_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |

接入自定义中转或本地模型（Ollama / vLLM 等）时，使用 `--base-url` 并设置环境变量 `YEPGO_API_KEY` 即可。

## 项目权限与 `AGENTS.md`

- **项目规范自动加载**：根目录 `AGENTS.md`（或 `AGENTS.override.md`）在会话启动时一次性注入冻结系统提示；子目录 `AGENTS.md` 仅在首次访问该目录文件时通过工具返回附带一次，不破坏 Prompt Cache。
- **细粒度权限管控**：在项目中创建 `.yepgo/permissions.json` 限制特定路径或工具（按顺序匹配，最后一条生效；项目内规则只能收紧 `deny`/`ask`，不可越权放行）：

```json
[
  {"tool": "write_project_file", "resource": "secrets/*", "effect": "deny"},
  {"tool": "read_project_file", "resource": ".env*", "effect": "deny"}
]
```

## 实测性能基准（DeepSeek Flash 同环境 A/B）

在 Windows 11 + Python 3.12 环境下使用 DeepSeek Flash API 交替 A/B 实测（对比重构前单体架构）：

| 指标 | 重构前单体架构 | YepGo CLI (`yepgo_core`) | 提升幅度 |
|---|---:|---:|---:|
| 子进程冷启动（`run` 含完整工具轮，n=10 中位数） | 1,245.5 ms | **140.7 ms** | **提速 8.85× (-88.7%)** |
| 单轮本地 CPU 占用（64 轮会话） | 236.1 ms | **2.7 ms** | **降低 87× (-98.9%)** |
| 峰值内存占用（RSS） | 61.4 MB | **30.1 MB** | **-51.0%** |
| System Prompt + 工具 Schema 字节 | 9,791 B | **4,373 B** | **-55.3%** |
| 短会话（4×8 轮）输入 Token / 费用 | 152,912 / $0.0080 | **103,976 / $0.0068** | **输入 -32.0% / 费用 -15.0%** |
| 长会话（64 轮）平均耗时 / 总耗时 | 1.233 s / 78.9 s | **0.792 s / 50.7 s** | **提速 35.7%** |
| 长会话（64 轮）综合缓存命中率 | 94.28% | **95.63%**（峰值 **97.9%**） | **+1.35 pp**（未命中 Token **-4.8%**） |
| 64 轮任务成功率 / 工具调用准确率 | 64/64 · 48/48 | **64/64 · 48/48** | **100%** |

## 核心架构（`src/yepgo_core/`）

整个可复用 Agent 核心由 9 个职责单一的纯标准库模块构成（约 2,500 行），方便二次开发或直接嵌入自有系统：

```text
src/
├── amani_cli.py            # 命令行参数解析与统一入口 (`yepgo`)
├── yepgo_run.py            # 轻量级 CoreRuntime（API 执行路径）
├── yepgo_live.py           # 交互式轮次钩子、Steering 纠偏与回滚检查点
├── yepgo_session.py        # 会话历史持久化与断点恢复
├── yepgo_terminal.py       # 终端交互主循环、菜单选择器与状态展示
├── yepgo_commands.py       # 跨平台底层键盘输入（Windows/POSIX）与斜杠命令
└── yepgo_core/             # 零依赖可复用 Agent 核心引擎
    ├── engine.py           # 无状态 ReAct 循环、并行只读工具、溢出压缩
    ├── transport.py        # HTTP/HTTPS 长连接池、单例 SSL、严苛 SSE 解析
    ├── tools_registry.py   # 不可变核心工具表 + 零缓存失效扩展工具调度
    ├── tools_core.py       # 沙箱文件/检索/Shell 工具与 FileReadCache
    ├── tools_ops.py        # Unified diff 补丁、符号索引、仓库地图与后台 Shell
    ├── policy.py           # 路径权限、高风险命令守卫与 AGENTS.md 加载
    ├── prompt.py           # 极简冻结系统提示构建器
    └── session.py          # WAL SQLite 会话存储与阈值压缩器
```

> **v0.2.0**：拆出桌面专属代码并精简启动导入。同一台机器交替 A/B 实测（对比 v0.1.0），`yepgo run` 含一次工具调用的冷启动从约 222 ms 降至约 153 ms（-31%），`--help` 从约 94 ms 降至约 69 ms，功能不变。绝对耗时随机器负载波动。

## 运行测试

在纯标准库隔离模式（`-I -S`，零第三方依赖）下运行全部单元测试与端到端测试：

```bash
python -I -S -B -X utf8 -m unittest discover -s tests -v
```

## 开源许可

本项目采用 [MIT License](./LICENSE) 开源。如存在表述差异，请以英文 [README.md](./README.md) 为准。
