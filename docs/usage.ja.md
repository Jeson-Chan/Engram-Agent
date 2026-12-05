# Engram 使用ガイド

> Engramのインストール、設定、操作の完全ガイド。
>
> **言語：** [English](usage.md) · [简体中文](usage.zh-CN.md) · [日本語](usage.ja.md)

---

## 目次

- [要件](#要件)
- [インストール](#インストール)
- [設定](#設定)
- [起動モード](#起動モード)
- [コマンド](#コマンド)
- [Skillシステム](#skillシステム)
- [長期記憶](#長期記憶)
- [マルチエージェント](#マルチエージェント)
- [Sandbox](#sandbox)
- [MCPツール](#mcpツール)
- [モデル・プロバイダー切替](#モデルプロバイダー切替)
- [Docker デプロイ](#docker-デプロイ)
- [設定シナリオ](#設定シナリオ)
- [使用ヒント](#使用ヒント)
- [TUIガイド](#tuiガイド)
- [トラブルシューティング](#トラブルシューティング)
- [FAQ](#faq)

---

## 要件

| 項目 | 要件 |
|------|------|
| Python | 3.12+ |
| OS | Windows / Linux / macOS |
| LLM API Key | DeepSeek（デフォルト）/ OpenAI / Qwen のいずれか一つ |
| Docker | Docker Sandboxモードのみ |
| Node.js | MCP stdioサーバー（freeweb-mcp等）のみ |

---

## インストール

### 1. クローン

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
```

### 2. 仮想環境

**Windows (PowerShell):**
```powershell
python -m venv .venv
.venv\Scripts\activate
```

**Linux / macOS:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

> condaも可：`conda create -n engram python=3.12 && conda activate engram`

### 3. インストール

```bash
# 基本 + 開発ツール（pytest）
pip install -e ".[dev]"

# Docker Sandbox対応
pip install -e ".[docker]"
```

### 4. 設定

```bash
cp .env.example .env
```

`.env`を編集 — 少なくとも一つのAPI Keyを入力：

```env
DEEPSEEK_API_KEY=sk-your-key-here
```

### 5. 確認

```bash
engram
```

EngramのASCIIロゴとウェルカム画面が表示されれば成功。

---

## 設定

完全で常にコードと一致する変数リスト（変数名・デフォルト・読み取りモジュール・用途）は
スキャナーが生成します：**[configuration.md](configuration.md)**。
ドキュメントまたは `.env.example` がコードと乖離すると CI が失敗します。

```bash
engram init     # ホストを調査し、キー + MCP/サンドボックス同意を質問して .env を生成
engram doctor   # 能力マトリクス（on / off / broken）+ 接続性チェック
```

`engram init` は LLM キー、任意の Tavily キー、2 つの権限付与スイッチ
（MCP、サンドボックス）を質問します。同意しない限り両方は**オフ**のままです。
読み取り専用機能（メモリ、Skill）は調査結果に基づいて有効になります。
Docker compose がすべての DSN（`ENGRAM_CHECKPOINT_DSN`、`ENGRAM_REDIS_URL`、
`ENGRAM_MEMORY_PG_DSN`）を注入するため、
`.env` には書きません。

### サンドボックスを有効化（権限付与）

**Local Sandbox（ホストプロセス、分離なし）:**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

**Docker Sandbox（コンテナ分離）:**
```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
```

> Dockerモード：最初にイメージをプル — `docker pull all-in-one-sandbox:latest`
>
> Windows + WSL2：`ENGRAM_SANDBOX_EXECUTOR=wsl`を設定

### MCPを有効化（権限付与）

```env
ENGRAM_MCP_ENABLED=true
```

Server は `.engram/mcp_servers.yaml` で宣言します（[MCPツール](#mcpツール)参照）。
スイッチがオンでファイルが無い場合、`engram doctor` は MCP を `broken` と表示し
不足パスを示します。

---

## 起動モード

すべての起動モード（`engram`・`engram cli`・`engram run`）は **Gateway-First** 統一実行基盤（`engram/backend/app/gateway/`）経由で動作します：
- **ローカルモード**（ループバック URL、デフォルト `http://127.0.0.1:8000`）：`GatewaySupervisor` がローカルゲートウェイと 256-bit Bearer トークン（`.engram/gateway.runtime.json`）を自動起動・ヘルスチェック・管理し、全クライアント終了時に停止します。
- **リモートモード**（`--gateway-url <url>` または `ENGRAM_GATEWAY_URL` に非ループバック先、例：`https://gateway.example.com:8000` やコンテナ内 `http://gateway:8000` を指定）：`ENGRAM_GATEWAY_AUTH_TOKEN`（`Authorization: Bearer <token>`）で直接接続し、ローカル `.env` や初回ウィザードは不要です（ホストから `127.0.0.1:8000` にマップしたコンテナゲートウェイへ接続する場合はループバック扱いとして外部ゲートウェイを再利用します）。非ループバックおよびコンテナ環境では **Fail-closed** 認証が強制され、トークン未設定または不一致の場合は `GET /health` 以外すべて `401` を返します。

主なゲートウェイエンドポイント：
- 実行・SSE：`POST /sessions/{id}/chat`・`/research`・`/cancel`・`/steer`・`/report`、`GET /sessions/{id}/messages`、`GET /runs/{run_id}/report`、`GET /runs/{run_id}/stream`（`Last-Event-ID` 再開対応）
- セッション・ステータス：`/sessions`・`/sessions/{id}/runs`・`/runs/{run_id}/events`・`/status`・`/capabilities`・`/health`
- MCP・Skill・記憶：`/mcp/servers`（`GET`/`POST`）・`DELETE /mcp/servers/{name}`・`POST /mcp/reload`・`/skills`・`/skills/info`・`/skills/{name}/info`・`/skills/evolve`・`/memory/stats`・`/memory/traces`（`GET`/`DELETE`）

### 1. TUIフルスクリーン（デフォルト）

```bash
engram
```

| キー | アクション |
|------|-----------|
| `Ctrl+N` | MCPパネル |
| `Ctrl+L` | 画面クリア |
| `Ctrl+C` | 終了 |
| `Enter` | 送信 |
| `Shift+ドラッグ` | コピー選択 |

### 2. CLIスクロール

```bash
engram cli
```

### 3. 単発リサーチ（非対話）

```bash
engram run "2026年のAIエージェントフレームワーク動向を分析"
engram run "質問" --thread-id my-thread --run-id my-run
engram run "簡単な質問" --no-expert
engram run "質問" --no-artifact
engram run "質問" --gateway-url http://127.0.0.1:8000
```

---

## コマンド

### 基本

| コマンド | 説明 |
|---------|------|
| `/help` | 全コマンド表示 |
| `/guide` | ステップごとに機能を有効化する設定ガイド |
| `/expand` | 前ラウンドのThought + ツール結果を展開 |
| `/thinking on\|off` | Thought折りたたみ表示切替 |

### モード

| コマンド | 説明 |
|---------|------|
| `/expert` | expertモード（ディープリサーチ）に切替 |
| `/default` | defaultモード（ライト会話）に切替 |
| `/report [topic]` | 現在のスレッドからレポート生成 |

### モデル・ツール

| コマンド | 説明 |
|---------|------|
| `/model` | 現在のモデル表示 |
| `/model <provider>` | プロバイダー切替 |
| `/model <provider> <model>` | プロバイダー + モデル指定切替 |
| `/tools` | 利用可能ツール一覧 |
| `/thread` | スレッド情報表示 |

### Skill

| コマンド | 説明 |
|---------|------|
| `/skill` `/skill list` | アクティブSkill一覧 |
| `/skill search <query>` | builtin Skill検索 |
| `/skill <name>` | Skill強制使用（override） |
| `/skill off` | overrideクリア |
| `/skill enable/disable <name>` | Skill有効化/無効化 |
| `/skill install <path> [name]` | 外部Skillインストール |
| `/skill evolve <name>` | 手動進化トリガー |
| `/skill capture <pattern> <name>` | 新規Skillキャプチャ |
| `/skill history <name>` | Skillバージョン履歴 |
| `/skill health [name]` | Skillヘルスレポート（Layer 3） |
| `/skill eval-history <name>` | SkillJudgment履歴（Layer 3） |

### MCP

| コマンド | 説明 |
|---------|------|
| `/mcp` `/mcp list` | MCPサーバー・ツール一覧 |
| `/mcp reload` | MCP設定リロード |

---

## Skillシステム

Skillは**リサーチプロセス知識バンドル**です — promptレベル注入であり、実行可能な関数ではありません。「情報源の検証方法」はSkill、「Web検索の実行」はツールです。

### 三層アーキテクチャ

**Layer 1（ベース）:**
- `SQLiteSkillStore` — ストレージ + バージョンDAG + 4カウンター
- `SkillSelector` — 品質フィルター + LLMハイブリッド選択
- `SkillInjectionMiddleware` — `before_model`注入
- `SkillMetricsMiddleware` — `wrap_tool_call`適用マーキング + `after_agent`アトリビューション

**Layer 2（進化）:**
- `MetricMonitor` — effective_rateが閾値未満でトリガー
- `IVEFocuser` — 5問診断 + 偏差エビデンス
- `LLMMutator` — LLMによるSkillテキスト変異
- `ScoreDeltaGate` — 変異前後スコアゲート
- `GitRatchet` — ラチェット：劣化時にロールバック

**Layer 3（評価）:**
- `SkillJudgmentAnalyzer` — per-skill per-task LLM判定
- `TaskQualityJudge` — 4次元スコアリング（accuracy 0.50 / completeness 0.35 / efficiency 0.05 / depth 0.10）
- `ResponseContractChecker` — 契約対応ルールチェック
- `RuntimeTracker` — applied_rateトレンド + `degraded_skills()`ロールバックシグナル

### Skill有効化

```env
ENGRAM_SKILL_ENABLED=true
```

BuiltinコアSkillは起動時に自動ロード。ユーザーSkillは`skills/`ディレクトリに配置。

### Skillファイル形式

```markdown
---
name: source-verification
description: 情報源の信頼性を検証
allowed_tools:
  - web_search
  - browse_page
---

# Source Verification Skill

## 使用タイミング
情報源の信頼性を検証する必要がある時...

## 方法
1. ソースの権威性を確認
2. 複数ソースで交差検証
3. ...
```

### Builtin Skills

Engramは5カテゴリ36個のbuiltin Skillを同梱：

| カテゴリ | 数 | 例 |
|---------|-----|-----|
| core | 12 | deep-research, source-verification, plan, spike, skill-creator, test-driven-development |
| research | 11 | arxiv, osint-investigation, systematic-literature-review, research-paper-writing |
| software-development | 7 | github-code-review, github-pr-workflow, node-inspect-debugger, python-debugpy |
| creative | 3 | architecture-diagram, chart-visualization, frontend-design |
| productivity | 2 | code-documentation, ppt-generation |

> Coreカテゴリは自動ロード。その他は`/skill search <query>`で発見。

---

## 長期記憶

Engramは5層の長期記憶システムを実装しています。記憶トレースはMarkdown（`traces.md`）に保存 — truth source — BM25検索とエビングハウス忘却曲線を組み合わせています。

### 有効化

```env
ENGRAM_MEMORY_USE=default
```

### 設定

| 変数 | 説明 | デフォルト |
|------|------|-----------|
| `ENGRAM_MEMORY_USE` | 記憶プロバイダー（空=無効、`default`=有効） | 空 |
| `ENGRAM_MEMORY_STORAGE_PATH` | Markdown truth source ディレクトリ | `.engram/memory` |
| `ENGRAM_MEMORY_ENABLE_RECALL` | before_model リコール注入 | `true` |
| `ENGRAM_MEMORY_TOKEN_BUDGET` | リコール注入トークン予算 | `2000` |
| `ENGRAM_MEMORY_PHASE2_ENABLED` | L5 自動統合ワーカー | `false` |
| `ENGRAM_MEMORY_PHASE2_TURNS` | Nターンごとに統合トリガー | `10` |

### 仕組み

1. **リコール（L4）** — 各 `before_model` で、MemoryMiddleware が BM25 で関連記憶を検索し、per-call HumanMessage として注入（プロンプトキャッシュを保護）。
2. **統合（L5）** — Nターンごとに、MemoryConsolidationMiddleware が非ブロッキングで統合キューにタスクを送信：
   - **Redis（`ENGRAM_REDIS_URL`）設定時**：Redis Stream コンシューマーグループ（`consolidators`、`consolidation_worker` が消費）へ発行し、クラッシュ再起動後の自動回収（`reclaim_pending`）と最大リトライ超過時のデッドレター監査に対応します。
   - **Redis 未設定時（プロセス内 `MemoryWorker`）**：正常終了時は `shutdown(timeout=...)` で排出し、異常終了時はメモリ内未処理タスクが失われます。耐障害性が必要な場合は `ENGRAM_REDIS_URL` を設定してください。
3. **永続化** — 全トレースは `.engram/memory/traces.md` に保存。
4. **忘却・整合削除** — エビングハウス式を取得時に遅延計算（忘却トレースは `metadata.forgotten=True` でマークし retriever が除外）。`DELETE /memory/traces`（`trace_id`、`user_id`+`thread_id`、または `user_id`、`preview=true` 対応）によりホット（Redis）・コールド（Postgres）・Markdown 層を一貫して削除できます。

---

## マルチエージェント

Engramはサブタスクを外部コーディングエージェント（specialist）と内部自己コピー（subagent）に委譲できます。

### 有効化

```env
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=pi,codex,claude,subagent
```

### 設定

| 変数 | 説明 | デフォルト |
|------|------|-----------|
| `ENGRAM_MULTIAGENT_ENABLED` | マルチエージェントマスタースイッチ | `true` |
| `ENGRAM_MULTIAGENT_SPECIALISTS` | specialistリスト（カンマ区切り） | `pi,codex,claude,subagent` |
| `ENGRAM_MULTIAGENT_AUTO_APPROVE` | specialist呼び出し自動承認 | `true` |
| `ENGRAM_MULTIAGENT_L2_ENABLED` | L2 進化レイヤー | `false` |
| `ENGRAM_MULTIAGENT_L3_ENABLED` | L3 評価レイヤー | `false` |

### Pi Specialist（独自APIキー、ログイン不要）

Pi は複数プロバイダーをサポート — 既存の DeepSeek キーがそのまま使えます：

```env
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-your-deepseek-key
```

Pi CLI インストール: `npm install -g @earendil-works/pi-coding-agent --ignore-scripts`

### 共有サンドボックス

- **Subagent**: SandboxMiddleware.abefore_model が state["sandbox"] から ContextVar を復元 — 親の sandbox_id を再利用
- **Specialist**: MCP コマンドに `--sandbox-url` を含む — specialist が HTTP でリードの Docker コンテナに接続

---

## Sandbox

### Local Sandbox

ホストプロセス実行ですが、`LocalSecurityGuard` による Fail-closed コマンド許可リストとワークスペースパス制限が適用され、任意インタプリタ・シェル変数展開・ディレクトリ脱出は遮断されます。完全な任意シェル実行の隔離には `DockerSandboxProvider` を使用してください（必要に応じて `ENGRAM_SANDBOX_ALLOW_HOST_BASH=false` でホスト bash を無効化できます）。

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
```

### Docker Sandbox

```env
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_IMAGE=all-in-one-sandbox:latest
```

```bash
docker pull all-in-one-sandbox:latest
```

### Windows + WSL2

```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

---

## MCPツール

```env
ENGRAM_MCP_ENABLED=true
```

設定ファイル`.engram/mcp_servers.yaml`：

```yaml
servers:
  freeweb:
    transport: stdio
    command: npx
    args: ["-y", "freeweb-mcp@latest"]
    enabled: true
    timeout: 300
    tools:
      include: []
      exclude: ["search_and_browse"]

fallback_chains:
  web_search:
    - freeweb:web_search
    - builtin:ddg_search

core_tools:
  - web_search
  - browse_page
```

変更後 `/mcp reload` でゲートウェイ（`/mcp/servers`・`/mcp/reload`）経由でリロードします。`CredentialSanitizer` が `.engram/mcp_servers.yaml` 保存時・ログ出力・LLM へのエラー返却前に機密認証情報を自動マスキングします。

---

## モデル・プロバイダー切替

### ルーティングチェーン

```
researcher: [openai, qwen] → deepseek（フォールバック尾部）
reporter:   [openai, qwen] → deepseek（フォールバック尾部）
```

### 起動時指定

```bash
engram --provider openai
engram --provider qwen --model qwen-max
```

### 実行時切替

```
/model                    # 現在のモデル表示
/model openai             # 切替
/model openai gpt-4.1     # 切替 + モデル指定
```

### 対応プロバイダー

| プロバイダー | デフォルトモデル | ウィンドウ |
|------------|----------------|-----------|
| deepseek | deepseek-v4-flash | 200K |
| openai | gpt-4.1-mini | — |
| qwen | qwen-plus | — |

---

## Docker デプロイ

Engram は Dockerfile + docker-compose でワンコマンドデプロイに対応しています。

### クイックスタート

```bash
# 1. 設定コピー
cp .env.example .env
# .env 編集 — DEEPSEEK_API_KEY=sk-xxx と ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token を入力

# 2. Gateway + Postgres + Redis + 統合ワーカーを起動
docker compose up -d

# 3. ホストの TUI/CLI から接続（ENGRAM_GATEWAY_AUTH_TOKEN による Bearer 認証）
engram --gateway-url http://127.0.0.1:8000

# 4. またはコンテナ内の対話型 agent を直接起動
docker compose run --rm agent
docker compose run --rm agent run "AIエージェントトレンド 2026"
```

> 注意：`gateway` コンテナは Fail-closed 認証で `0.0.0.0:8000` を待受けるため、`ENGRAM_GATEWAY_AUTH_TOKEN` が未設定の場合 `GET /health` 以外はすべて `401` を返します。

### イメージ内容

- Python 3.12 + 全依存関係（pyyaml、langchain 等）
- Node.js 20（MCP stdio server + pi coding agent）
- デフォルト有効：`ENGRAM_MEMORY_USE=default`、`ENGRAM_MULTIAGENT_ENABLED=true`
- デフォルト Local sandbox（DinD 不要）

### コンテナ内 Sandbox

**デフォルト（Local sandbox）** — agent は Engram コンテナ内でコマンド実行。DinD 不要。

**Docker 隔離 sandbox** — agent は独立 sandbox コンテナで実行。docker.sock マウントが必要：

```yaml
# docker-compose.yml — コメント解除：
volumes:
  - /var/run/docker.sock:/var/run/docker.sock
```

```env
# .env：
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=local
```

### データ永続化

| ホストパス | コンテナパス | 内容 |
|-----------|-------------|------|
| `./.engram/` | `/app/.engram/` | DB、ログ、artifact、memory、MCP 設定 |
| `./skills/` | `/app/skills/` | ユーザー skill |
| `./.env` | `/app/.env` | 環境設定（Ctrl+B パネルで書き戻し可能） |

---

## 設定シナリオ

### シナリオ 1：ライトweight チャット（最小構成）

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
ENGRAM_MEMORY_USE=
ENGRAM_MULTIAGENT_ENABLED=false
```

`/default` でライトモードへ。sandbox / skill / memory なし — 純粋な LLM チャット。

### シナリオ 2：フル機能（全フィーチャー有効）

```env
DEEPSEEK_API_KEY=sk-xxx

# 記憶（L4 リコール + L5 自動統合）
ENGRAM_MEMORY_USE=default
ENGRAM_MEMORY_PHASE2_ENABLED=true
ENGRAM_MEMORY_PHASE2_TURNS=10

# Skill（L1 + L2 進化 + L3 評価）
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_EVOLVE_ENABLED=true
ENGRAM_SKILL_EVAL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15

# マルチエージェント（specialist + L2/L3）
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_L2_ENABLED=true
ENGRAM_MULTIAGENT_L3_ENABLED=true

# Pi specialist（DeepSeek キー使用、ログイン不要）
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# Docker sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider
ENGRAM_SANDBOX_EXECUTOR=wsl

# MCP ツール
ENGRAM_MCP_ENABLED=true
```

### シナリオ 3：開発モード（Local sandbox、Docker なし）

```env
DEEPSEEK_API_KEY=sk-xxx
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.local.local_sandbox_provider:LocalSandboxProvider
ENGRAM_SKILL_ENABLED=true
ENGRAM_MEMORY_USE=default
ENGRAM_MULTIAGENT_ENABLED=true
```

### シナリオ 4：コーディング Agent（pi specialist 重視）

```env
DEEPSEEK_API_KEY=sk-xxx

# Pi specialist + DeepSeek
ENGRAM_MULTIAGENT_ENABLED=true
ENGRAM_MULTIAGENT_SPECIALISTS=pi,subagent
ENGRAM_MULTIAGENT_PI_PROVIDER=deepseek
ENGRAM_MULTIAGENT_PI_API_KEY=sk-xxx

# コード実行 sandbox
ENGRAM_SANDBOX_USE=engram.backend.agents.sandbox.docker.docker_sandbox_provider:DockerSandboxProvider

# コーディング skill
ENGRAM_SKILL_ENABLED=true
ENGRAM_SKILL_MAX_INJECT=15
```

---

## 使用ヒント

### 記憶システム

**記憶の動作確認：**
- `.engram/memory/traces.md` — 全記憶トレース（truth source、人間可読 Markdown）
- Journal イベント：`.engram/logs/threads/<thread_id>/runs/<run_id>/events.jsonl` — `memory.encode`、`memory.consolidate`
- Worker actor：`worker:{thread_id}:{turn_count}`

**統合頻度の調整：**
```env
ENGRAM_MEMORY_PHASE2_TURNS=5   # より頻繁（LLM コスト増）
ENGRAM_MEMORY_PHASE2_TURNS=20  # より省コスト
```

### マルチエージェント

**Pi specialist が表示されない？**
1. `pi` CLI インストール確認：`pi --version`
2. API key 確認：`.env` に `DEEPSEEK_API_KEY`
3. 起動ログの `[PiSpecialist]` メッセージを確認

### Skill システム

**core skill しかロードされない？**
- 設計通り：起動時に `builtin_skills/core/` のみロード（12 個）
- その他は `/skill search <query>` で検索
- `skill_search` は英語キーワードで検索してください

### Sandbox

**Windows + WSL2 Docker：**
```env
ENGRAM_SANDBOX_EXECUTOR=wsl
ENGRAM_SANDBOX_WSL_DISTRO=Ubuntu
```

**Sandbox ディレクトリが空？**
- Agent は `/mnt/engram/user-data/` に書き込む必要あり（DockerPathGuard が強制）
- マウントエリア外のファイルは `--rm` で消失

---

## TUIガイド

- **ウェルカム画面**：中央ロゴ + 入力ボックス、最初の入力で会話画面に切替
- **会話画面**：左側会話エリア + 下部入力ボックス + ステータスバー、ワイド画面では右側情報パネル
- **Gateway-First 操作**：会話ストリーム・実行中の steer 注入（`/sessions/{id}/steer`）・`Esc` によるキャンセル（`/sessions/{id}/cancel`）・MCP パネルおよびコックピットショートカット（`Ctrl+K` / `Ctrl+O` / `Ctrl+G` / `Ctrl+U` / `Ctrl+N`）はすべてゲートウェイ経由で実行されます（`Ctrl+B` 設定画面と `/guide` はホスト側のローカル `.env` 専用で、リモートゲートウェイには書き込みません）
- **Thought折りたたみ**：`+ Thought: 120ms`、`/expand`で全文展開、`/thinking off`で非表示
- **コピー**：`Shift`を押しながらドラッグで選択

---

## トラブルシューティング

### `api_key is empty for provider: deepseek`

`.env`のAPI Keyが空です。少なくとも一つのプロバイダーを設定してください。

### Skillモジュールがロードされない

1. `ENGRAM_SKILL_ENABLED=true`
2. `skills/`ディレクトリが存在
3. プロジェクトルートから起動

### MCPツールが表示されない

1. `ENGRAM_MCP_ENABLED=true`
2. server `enabled: true`
3. `command`が実行可能
4. `/mcp list`で状態確認、`/mcp reload`で再試行

### Docker Sandbox起動失敗

1. Dockerデーモンが実行中
2. イメージがプル済み
3. Windows + WSL2：`ENGRAM_SANDBOX_EXECUTOR=wsl`

---

## FAQ

**Q: DeepSeekを使わなければなりませんか？**

A: いいえ。DeepSeekはデフォルトかつフォールバック尾部です。OpenAIやQwenのみでも使用可能ですが、DeepSeekをフォールバックとして設定を推奨します。

**Q: SkillとMCPツールの違いは？**

A: Skillは「リサーチプロセス知識」（know how）— prompt注入、実行不可。MCPツールは「外部能力」（do something）— function call、実行可能。

**Q: Skill進化はSkillファイルを変更しますか？**

A: はい。Layer 2有効時、`LLMMutator`がSkillテキストを変異し新バージョンを作成します。`GitRatchet`が劣化時にロールバックします。`/skill history <name>`で履歴確認。

**Q: 高度な機能を全て無効にしてシンプルな会話をするには？**

A:
```env
ENGRAM_SKILL_ENABLED=false
ENGRAM_MCP_ENABLED=false
ENGRAM_SANDBOX_USE=
```
その後`/default`でライトモードに。

**Q: 独自Skillの書き方は？**

A: `skills/`下にサブディレクトリを作成し、`SKILL.md`（frontmatter + 本文）を配置。再起動または`/skill list`で確認。

**Q: テストの実行方法は？**

A:
```bash
python -m pytest engram/backend/tests/ -q
python -m pytest engram/backend/tests/v1/unit/skill/ -q
```

---

<div align="center">

<sub>質問はIssueへ。</sub>

</div>
