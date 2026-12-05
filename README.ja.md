<div align="center">

<p><img src="docs/assets/engram-logo.gif" alt="ENGRAM" width="640" /></p>

# Engram

あなたを覚えているリサーチアシスタント。ターミナルで直接動きます（TUI/CLI）：質問すると深く研究された回答とレポートを得られ、翌日戻ってきても何をしていたかを覚えています——サービスを再起動しても、高速キャッシュを消しても。すべてのクライアントは統一された Gateway-First FastAPI 実行基盤上で動作し、Bearer 認証とローカル自動ライフサイクル管理を備えています。

[![License: MIT](https://img.shields.io/badge/License-MIT-7c6ff0?style=for-the-badge)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-45c4b8?style=for-the-badge)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-web%20service-009488?style=for-the-badge)](https://fastapi.tiangolo.com/)
[![LangGraph](https://img.shields.io/badge/LangGraph-agent%201.x-5aa9e5?style=for-the-badge)](https://github.com/langchain-ai/langgraph)
[![Redis](https://img.shields.io/badge/Redis-hot%20cache-DC382D?style=for-the-badge)](https://redis.io/)
[![Postgres](https://img.shields.io/badge/Postgres-memory-4169E1?style=for-the-badge)](https://www.postgresql.org/)
[![Docker](https://img.shields.io/badge/Docker-compose-2496ED?style=for-the-badge)](https://www.docker.com/)

[简体中文](README.zh-CN.md) · [English](README.md) · 日本語

</div>

---

## 機能

- **リアルタイムチャット** —— 推論・検索・回答がその場で見える。読み込みアイコンを眺めなくていい
- **リサーチモード** —— ひとつの質問がストリーミングレポートになり、いつでも読み返せる
- **長期記憶** —— セッションは再起動に耐える。高速キャッシュを消しても何も失わない
- **ターミナルで動く** —— フルスクリーン TUI（`engram`）、スクロール CLI（`engram cli`）、単発実行（`engram run`）を同梱
- **Gateway-First 統一実行基盤** —— FastAPI ゲートウェイが実行・SSE ストリーミング（`Last-Event-ID` 再開）・セッション・記憶・MCP・Skill を統合提供（Swagger は `/docs`）

## Demo

## インストール

Python 3.12+ と DeepSeek の API キーが必要です（OpenAI 互換なら他社でも可）。

```bash
git clone https://github.com/Jeson-Chan/Engram-Agent.git
cd Engram-Agent
pip install -e ".[dev]"
```

## クイックスタート

```bash
engram init
engram doctor
engram
```

ローカルの初回起動時に API キーを尋ねます（先に `engram init` でも可）。`engram`（TUI）・`engram cli`・`engram run` はすべて FastAPI ゲートウェイ経由で実行されます。ローカルモードでは `GatewaySupervisor` がループバックゲートウェイ（`127.0.0.1:8000`）と 256-bit Bearer トークンを自動管理します。`engram doctor` で任意ヘルスチェック（能力マトリクス + 接続性）を実行できます。

リモートゲートウェイへ接続する場合（非ループバック URL、ローカル `.env` 不要）：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=your-secret-token
engram --gateway-url https://gateway.example.com:8000
```

コックピット内：

| キー | 操作 |
|---|---|
| `Ctrl+K` | セッション切替 / 新規セッション |
| `Ctrl+O` | Run タイムライン（履歴 + 永続イベント） |
| `Ctrl+G` | Memory パネル（hot/cold/forgotten カウント） |
| `Ctrl+U` | Inspector（モデル/モード/能力 + 実行環境） |
| `Esc` | オーバーレイを閉じる |

## ゲートウェイ（統一実行基盤）

すべての TUI・CLI・単発実行は FastAPI ゲートウェイ（`engram/backend/app/gateway/`）経由で動作し、実行/制御エンドポイント（`/sessions/{id}/chat`・`/research`・`/cancel`・`/steer`・`/report`・`/messages`・`Last-Event-ID` 再開対応 SSE `/runs/{run_id}/stream`）、セッション/ステータス（`/status`・`/capabilities`）、`/mcp/servers`、`/skills`、`/memory`（`DELETE /memory/traces` によるホット/コールド整合削除）を提供します。

**セキュリティ境界：** 非ループバック待受およびコンテナ環境は **Fail-closed** ポリシーを強制し、`GET /health` 以外の全エンドポイントで `Authorization: Bearer <token>` を必須とします（`ENGRAM_GATEWAY_AUTH_TOKEN` 未設定または不一致時は `401`）。

### ローカルバックエンド（自動管理または手動起動）

通常は `engram` / `engram cli` / `engram run` を実行するだけで `GatewaySupervisor` がループバックゲートウェイを自動管理します。手動起動する場合（Swagger は `/docs`）：

```bash
python -m engram.backend.app.gateway --port 8000
```

メモリはデフォルトで Markdown 単層；階層化するには Redis/PG を設定（TUI の `/guide` に案内ステップあり）。`.env` の変更はゲートウェイ再起動で反映されます。

### Docker バックエンド

コンテナは `0.0.0.0:8000` で待受（Fail-closed 認証）するため、起動前に `ENGRAM_GATEWAY_AUTH_TOKEN` を設定してください：

```bash
export ENGRAM_GATEWAY_AUTH_TOKEN=replace-with-strong-token
docker compose up -d
```

ホスト側の TUI/CLI から接続：

```bash
engram --gateway-url http://127.0.0.1:8000
```

メモリ階層（Redis ホット / Postgres コールド）は compose が注入——`.env` に DSN は不要です。設定を変えたらコンテナを再ビルド：

```bash
docker compose up -d --build
```

階層 DSN は常に compose が `.env` より優先されます。

## セキュリティ境界と既知の制限

- **Local サンドボックス方針：** `LocalSandboxProvider` は `LocalSecurityGuard`（Fail-closed コマンド許可リストとパス制限）を使用し、任意インタプリタや変数展開を遮断します。任意のシェル実行隔離には `DockerSandboxProvider` を推奨します。
- **MCP 認証情報のマスキング：** MCP 設定保存（`.engram/mcp_servers.yaml`）、ログ、LLM へ返すエラー内の機密情報は自動マスキングされます。
- **内蔵 Web 検索：** `web_search`（DuckDuckGo）はアウトバウンド接続が必要で、制限されたネットワークでは結果が空になります。リサーチフローはサンドボックスツールと既存メモリで動作します。

## ライセンス

[MIT](LICENSE)
