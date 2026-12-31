<h1 align="center">YepGo CLI</h1>

<p align="center">
  <strong>Ultra-lightweight, zero-dependency AI coding agent in pure Python 3.12+ standard library.</strong>
</p>

<p align="center">
  <strong>English</strong> ·
  <a href="./README.zh-CN.md">简体中文</a> ·
  <a href="./docs/i18n/README.ja.md">日本語</a> ·
  <a href="./docs/i18n/README.ko.md">한국어</a>
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB.svg" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen.svg" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/cold%20start-~140ms-orange.svg" alt="Cold Start ~140ms">
</p>

---

**YepGo CLI** is a fast, auditable, **zero-dependency** terminal coding agent built strictly on the Python 3.12+ standard library (**20 files, ~4,300 LOC, ~63 KB zipped**). It is engineered from first principles for low latency, prompt-cache efficiency, and strict local safety—without shipping a heavyweight runtime or hundreds of transitive packages.

## Highlights

- **Zero dependencies**: Runs directly under `python -I -S` (no `site-packages`, no pip install required).
- **140 ms cold start & ~30 MB RAM**: Subprocess cold start including a full tool round-trip completes in ~140 ms with ~3–7 ms local CPU overhead per turn.
- **Prompt-cache-first architecture**:
  - Frozen, ultra-compact system prompt & deterministically ordered immutable `tools[]` (~4.4 KB combined).
  - Zero-invalidation extension channel (`find_project_tools` + `call_project_tool`) keeps the KV-cache prefix intact when extra tools are discovered mid-session.
  - Append-only canonical trajectory (`tool_calls` + `tool`) with stat-validated file read deduplication (`FileReadCache`) and unchanged-write suppression.
  - Persistent `http.client` keep-alive connection pool + singleton `SSLContext`.
- **Fail-closed safety & sandbox**:
  - Strict project-root path sandbox blocking `..` traversal, absolute paths, and symlink / Windows directory junction escapes.
  - Project permission rules via `.yepgo/permissions.json` (covering reads, writes, renames, deletes, and multi-file unified diffs).
  - Shell safety classifier blocking destructive red-line commands and requiring explicit confirmation for high-risk commands (`git push --force`, `git reset --hard`, etc.).
  - Strict SSE completion checks (fail-closed on truncated streams or incomplete tool JSON), API key redaction across outputs/events, and bounded steering cancellation.
- **Multi-provider out of the box**: DeepSeek, OpenAI, Anthropic Claude, Gemini, Kimi, GLM, MiniMax, OpenRouter, or any OpenAI-compatible local/remote endpoint (`--base-url`).

## Quick Start

Requires **Python 3.12+**. No `pip install` needed.

### Option 1: Run directly from source (zero dependencies)

```bash
git clone https://github.com/OpenZao/yepgo-cli.git
cd yepgo-cli

# Interactive terminal mode
./yepgo connect --project .          # Linux / macOS
.\yepgo.cmd connect --project .      # Windows
```

### Option 2: Install as a global `yepgo` command

```bash
pip install git+https://github.com/OpenZao/yepgo-cli.git
# or with uv / pipx:
uv tool install git+https://github.com/OpenZao/yepgo-cli.git
```

### Option 3: One-shot automation (`yepgo run`)

```bash
# List built-in providers & their environment variable names
yepgo providers

# Run a single autonomous coding task (DeepSeek example)
export DEEPSEEK_API_KEY="sk-..."
yepgo run --provider deepseek --model deepseek-chat --project . --trust-project \
  "Find why test_invoice.py fails, fix the root cause, and run unittest to verify."

# JSON output for scripts / CI pipelines
yepgo run --base-url https://api.openai.com/v1 --model gpt-4.1-mini \
  --project . --mode plan --trust-project --json "Summarize the project architecture."
```

> **Windows PowerShell**: Use `$env:DEEPSEEK_API_KEY = "sk-..."` instead of `export`.

## Interactive Commands

Inside `yepgo connect` (or bare `yepgo` in a TTY):

| Shortcut / Command | Description |
|---|---|
| `@path` | Fuzzy file-path autocomplete inside the project |
| `Esc` | Interrupt the running turn cleanly without corrupting session state |
| Type while running + `Enter` | Mid-turn steering (inject a correction without waiting for completion) |
| `/mode`, `/plan`, `/edit` | Toggle between read-only `plan` mode and `edit` mode |
| `/diff`, `/undo` | Inspect file changes or roll back the previous turn's file edits |
| `/compact`, `/clear` | Compact older history into a checkpoint summary or clear context |
| `/resume`, `/fork`, `/tree` | Resume saved WAL SQLite sessions, branch, or inspect history tree |
| `/usage`, `/tools`, `/status` | Inspect token usage, cache hit ratio, loaded tools, and session state |
| `/provider`, `/model`, `/key` | Switch provider, model, or API key on the fly |

## Built-in Providers

| Provider ID | Default Base URL | API Key Env Var |
|---|---|---|
| `deepseek` | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |
| `openai` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `claude` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai` | `GEMINI_API_KEY` |
| `kimi` | `https://api.moonshot.cn/v1` | `MOONSHOT_API_KEY` |
| `glm` | `https://open.bigmodel.cn/api/paas/v4` | `ZHIPUAI_API_KEY` |
| `minimax` | `https://api.minimax.cn/v1` | `MINIMAX_API_KEY` |
| `openrouter` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |

For custom or local OpenAI-compatible servers (e.g., Ollama, vLLM, LiteLLM), pass `--base-url http://localhost:11434/v1` with `YEPGO_API_KEY`.

## Project Permissions & `AGENTS.md`

- **Repository instructions**: Root `AGENTS.md` (or `AGENTS.override.md`) is loaded once into the frozen system prompt; subdirectory `AGENTS.md` files are lazily attached once inside tool results when files in that directory are accessed (preserving prompt cache).
- **Fine-grained permissions**: Create `.yepgo/permissions.json` inside your project to restrict tools or paths (rules match in order, last match wins; project-local rules can only add `deny`/`ask` restrictions and cannot override host denies):

```json
[
  {"tool": "write_project_file", "resource": "secrets/*", "effect": "deny"},
  {"tool": "read_project_file", "resource": ".env*", "effect": "deny"}
]
```

## Benchmarks (DeepSeek Flash, Real A/B)

Measured on Windows 11 with Python 3.12 against DeepSeek Flash API (interleaved A/B against legacy monolithic architecture):

| Metric | Legacy Monolith | YepGo CLI (`yepgo_core`) | Improvement |
|---|---:|---:|---:|
| Subprocess cold start (`run` + tool call, median n=10) | 1,245.5 ms | **140.7 ms** | **8.85× faster (-88.7%)** |
| Local CPU per turn (64-turn session) | 236.1 ms | **2.7 ms** | **87× less CPU (-98.9%)** |
| Peak memory (RSS) | 61.4 MB | **30.1 MB** | **-51.0%** |
| System prompt + tool schema size | 9,791 B | **4,373 B** | **-55.3%** |
| Short session (4×8 turns) input tokens / cost | 152,912 / $0.0080 | **103,976 / $0.0068** | **-32.0% tokens / -15.0% cost** |
| Long session (64 turns) avg latency / total time | 1.233 s / 78.9 s | **0.792 s / 50.7 s** | **-35.7% faster** |
| Long session (64 turns) cache hit rate | 94.28% | **95.63%** (peak **97.9%**) | **+1.35 pp** (miss tokens **-4.8%**) |
| Task & tool execution accuracy (64-turn CLI) | 64/64 · 48/48 | **64/64 · 48/48** | **100%** |

## Architecture (`src/yepgo_core/`)

The core engine lives in 9 focused, stdlib-only modules (~2,500 LOC total):

```text
src/
├── amani_cli.py            # CLI argument parser & entrypoint (`yepgo`)
├── yepgo_run.py            # Lightweight CoreRuntime (API path)
├── yepgo_live.py           # Interactive turn hooks, steering, undo checkpoints
├── yepgo_session.py        # Session dialogue persistence & resume
├── yepgo_terminal.py       # Interactive TTY loop, pickers & status UI
├── yepgo_commands.py       # Raw keyboard handler (Windows/POSIX) & slash commands
└── yepgo_core/             # Reusable zero-dependency agent engine
    ├── engine.py           # Stateless ReAct loop, parallel reads, overflow compaction
    ├── transport.py        # Pooled HTTP/HTTPS keep-alive, singleton SSL, strict SSE
    ├── tools_registry.py   # Static core tools[] + find/call extension channel
    ├── tools_core.py       # Sandboxed file/search/shell tools & FileReadCache
    ├── tools_ops.py        # Unified diff patcher, symbol indexer, repo map, shell mgr
    ├── policy.py           # Path permissions, high-risk shell guard, AGENTS.md loader
    ├── prompt.py           # Lean frozen system prompt builder
    └── session.py          # WAL SQLite session store & threshold compactor
```

> **v0.2.0**: desktop-only code was split out and startup imports were trimmed. In an interleaved local A/B against v0.1.0 on the same machine, `yepgo run` cold start (with one tool round) dropped from ~222 ms to ~153 ms (-31%) and `--help` from ~94 ms to ~69 ms, with identical behavior. Absolute timings vary with machine load.

## Running Tests

Run the full test suite in strict pure-stdlib mode (`-I -S`, no third-party packages):

```bash
python -I -S -B -X utf8 -m unittest discover -s tests -v
```

## License

MIT License — see [LICENSE](./LICENSE).
