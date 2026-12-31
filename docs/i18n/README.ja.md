<h1 align="center">YepGo CLI</h1>

<p align="center">
  <strong>Python 3.12+ 標準ライブラリのみで構築された、完全依存ゼロの超軽量 AI コーディングエージェント</strong>
</p>

<p align="center">
  <a href="../../README.md">English</a> ·
  <a href="../../README.zh-CN.md">简体中文</a> ·
  <strong>日本語</strong> ·
  <a href="./README.ko.md">한국어</a>
</p>

<p align="center">
  <a href="../../LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB.svg" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen.svg" alt="依存ゼロ">
  <img src="https://img.shields.io/badge/cold%20start-~140ms-orange.svg" alt="起動 ~140ms">
</p>

---

**YepGo CLI** は、Python 3.12+ の標準ライブラリのみで動作する**完全依存ゼロ**のターミナル向け AI コーディングエージェントです（**全 20 ファイル・約 4,300 行・ZIP 約 63 KB**）。高速な起動、Prompt Cache 効率、そして安全なローカル実行にフォーカスして設計されています。

## 主な特徴

- **外部依存ゼロ**：`python -I -S`（サードパーティパッケージ完全無効）でもそのまま動作します。
- **約 140 ms の高速コールドスタート & 約 30 MB の省メモリ**：ツール呼び出しを含むフル起動でも約 140 ms、ローカル CPU 負荷は 1 ターンあたり約 3–7 ms。
- **KV Cache / Prompt Cache ファースト設計**：
  - セッション単位で固定される最小 System Prompt と決定的な不変 `tools[]`（合計約 4.4 KB）。
  - 拡張ツール呼び出しチャネル（`find_project_tools` + `call_project_tool`）により、セッション途中で追加ツールを使っても KV Cache を無効化しません。
  - `stat` 検証付きファイル読み込みキャッシュ（`FileReadCache`）、同一内容の上書き抑止、永続 HTTP/HTTPS コネクションプール + シングルトン `SSLContext`。
- **フェイルクローズな安全性**：
  - プロジェクト外へのパストラバーサル、シンボリックリンク／Windows ジャンクション脱出をブロック。
  - `.yepgo/permissions.json` によるツール・パス単位のアクセス制御（unified diff パッチの複数ファイル対象も検査）。
  - 破壊的コマンドの自動拒否、`git push --force` や `git reset --hard` などの高リスクコマンドに対する明示的承認ガード、SSE ストリーム欠損の厳格検知、API キーの自動マスク。
- **マルチプロバイダー対応**：DeepSeek / OpenAI / Anthropic Claude / Gemini / Kimi / GLM / MiniMax / OpenRouter、および任意の OpenAI 互換エンドポイント（Ollama・vLLM など）。

## クイックスタート

必要なのは **Python 3.12+** のみです。

```bash
git clone https://github.com/OpenZao/yepgo-cli.git
cd yepgo-cli

# インタラクティブモードを起動
./yepgo connect --project .          # Linux / macOS
.\yepgo.cmd connect --project .      # Windows
```

グローバルコマンドとしてインストールする場合：

```bash
pip install git+https://github.com/OpenZao/yepgo-cli.git
```

ワンショット自動化（`yepgo run`）：

```bash
yepgo providers

export DEEPSEEK_API_KEY="sk-..."
yepgo run --provider deepseek --model deepseek-chat --project . --trust-project \
  "テストが失敗する原因を特定して修正し、unittest で確認してください。"

# CI やスクリプト向けの JSON 出力
yepgo run --base-url https://api.openai.com/v1 --model gpt-4.1-mini \
  --project . --mode plan --trust-project --json "プロジェクト構成を要約してください。"
```

## インタラクティブ操作

- `@path`：プロジェクト内のファイルパス補完
- `Esc`：実行中のターンを安全に中断
- 実行中に入力して `Enter`：**Steering**（完了を待たずに追加指示・軌道修正を挿入）
- `/mode`・`/plan`・`/edit`：読み取り専用プランモードと編集モードの切り替え
- `/diff`・`/undo`：変更差分の確認および直前ターンの編集取り消し
- `/compact`・`/clear`・`/resume`・`/fork`・`/tree`：履歴の圧縮、WAL SQLite セッション再開・分岐
- `/usage`・`/tools`・`/provider`・`/model`：トークン・キャッシュ効率の確認やモデル切り替え

## 実測ベンチマーク（DeepSeek Flash・A/B 比較）

| 指標 | 旧モノリス構成 | YepGo CLI (`yepgo_core`) | 改善 |
|---|---:|---:|---:|
| コールドスタート（`run` + ツール実行・中央値 n=10） | 1,245.5 ms | **140.7 ms** | **8.85× 高速 (-88.7%)** |
| 1 ターンあたりローカル CPU（64 ターン） | 236.1 ms | **2.7 ms** | **87× 削減 (-98.9%)** |
| ピークメモリ（RSS） | 61.4 MB | **30.1 MB** | **-51.0%** |
| System Prompt + ツール定義サイズ | 9,791 B | **4,373 B** | **-55.3%** |
| 短セッション（4×8）入力トークン／コスト | 152,912 / $0.0080 | **103,976 / $0.0068** | **-32.0% / -15.0%** |
| 長セッション（64 ターン）平均応答／総時間 | 1.233 s / 78.9 s | **0.792 s / 50.7 s** | **-35.7% 短縮** |
| 長セッション（64 ターン）キャッシュヒット率 | 94.28% | **95.63%**（最大 **97.9%**） | **+1.35 pp** |

> **v0.2.0**：デスクトップ専用コードを分離し、起動時の import を削減しました。同一マシンで v0.1.0 と交互に A/B 計測した結果、ツール実行を含む `yepgo run` のコールドスタートは約 222 ms から約 153 ms（-31%）、`--help` は約 94 ms から約 69 ms に短縮され、動作は変わりません。絶対値はマシン負荷により変動します。

## テストの実行

```bash
python -I -S -B -X utf8 -m unittest discover -s tests -v
```

## ライセンス

MIT License — 詳細は [LICENSE](../../LICENSE) をご覧ください。内容に差異がある場合は英語版の [README.md](../../README.md) を正とします。
