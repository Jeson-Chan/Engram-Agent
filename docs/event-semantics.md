# 流事件语义（Gateway-First SSE 消费契约）

本文档固化 Engram 流式执行的 SSE 事件语义——Gateway FastAPI 执行面（`POST /sessions/{session_id}/chat`、`POST /sessions/{session_id}/research`、`GET /runs/{run_id}/stream`）发出事件帧，TUI（`engram`）、传统 CLI（`engram cli`）与 `engram run` 统一通过 `AsyncGatewayClient` / `GatewayClient` 消费并映射为规范化 `StreamEvent` 序列。本文是事件语义的**唯一权威来源**。后端契约测试（`engram/backend/tests/v1/unit/gateway/test_event_semantics.py`）从本文 §4 的 `sse` 示例代码块提取样例帧做机器校验——修改事件语义时必须同步更新本文并保证测试通过。

## 1. 传输与帧格式

- 网关以标准 SSE 帧格式编码（`id:` + `event:` + `data:` + 空行收尾）。网关运行时每帧形如：

```
id: run_abc123:7
event: answer
data: {"seq": 7, "run_id": "run_abc123", "type": "answer", "content": "...", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": "..."}

```

- `id:` 行格式为 `<run_id>:<seq>`（其中 `seq` 为**每 run 单调递增序号**，从 `1` 起；解析器亦兼容纯整数 `<seq>`）；`data:` 为单行 JSON。控制帧（如 `buffer_truncated`）不占用单调序号 `seq`，可不带 `id:` 行。
- §4 的机器可读示例块保留规范化的整数 `id:`（`1..N`）与公共字段，用于契约测试对公共字段和终态结构做确定性校验。
- 帧以**空行**结尾；心跳/空行由传输层处理，客户端解析器必须容忍 `\r\n` 与 `\n` 两种换行。

## 2. 事件类型

`data` JSON 的公共语义字段：`type`、`content`、`tool_name`、`tool_args`、`tool_result`、`msg_id`（可选 `budget`、`seq`、`run_id`、`reason`）。未用字段在标准帧中为 `null`（不省略）。

| type | 语义 | 关键字段 | 出现于 |
|---|---|---|---|
| `run_started` | run 启动元信息（`seq=1`） | `session_id`、`thread_id`、`events_path`、`expert_mode`、`provider`、`model` | chat/research 首帧 |
| `thinking` | 推理 token 增量（reasoning delta） | `content` | chat/research（即对话流） |
| `answer` | 回答 token 增量，界面按 delta 追加渲染 | `content`、`msg_id` | chat/research（即对话流） |
| `tool_start` | 工具调用开始 | `tool_name`、`tool_args` | chat/research（即对话流） |
| `tool_end` | 工具调用结束（成功/失败都发） | `tool_name`、`tool_result` | chat/research（即对话流） |
| `skill_active` | 本轮激活的 skill | `content`（skill 名列表 JSON） | chat/research（即对话流） |
| `budget_update` | 上下文预算快照 | `budget: {total, fraction, window}` | chat/research（即对话流） |
| `sandbox_update` | 沙箱活动（文件/bash） | `content` | 有沙箱工具时 |
| `steer_injected` | 运行中通过 `POST /sessions/{id}/steer` 注入的引导指令已生效 | `content` | 触发运行中 steer 时 |
| `error` | 流内错误或顶层未捕获异常终态（脱敏异常类型/原因） | `content` 或 `error`（客户端统一归一化到 `content`） | chat/research（即对话流） |
| `cancelled` | run 已被用户/网关取消并锁定不可逆终态（`POST /sessions/{id}/cancel`） | `reason`（可选） | run 被取消终止时 |
| `done` | 流正常终止标志；客户端不得仅凭连接关闭判定完成 | `content`（正常网关终态可含 `final_report`、`events_path`、`report_path`；契约基础帧为 `""`） | 正常收尾的最后一帧 |
| `buffer_truncated` | 控制帧：续传位点早于缓冲下界，要求回查快照 | `min_available_seq`、`action: "reload_from_snapshot"` | `Last-Event-ID` / `after_seq` 缺口超限 |

终态语义：
- 正常完成以 `done` 收尾；流内非致命异常事件（由流层产出）先发 `error` 再发 `done`，而网关顶层未捕获异常直接以终态 `error` 帧（携带 `error` 字段并由 `AsyncGatewayClient` 归一化为 `content`）关闭流、不再追加 `done`；用户或客户端中断取消时通过 per-run 终态原子锁锁定 `cancelled` 并发出 `cancelled` 终态事件（先入终态者胜出，不被后续收尾覆写）。
- 客户端不得以底层 TCP/HTTP 连接关闭判定运行完成；必须显式收到 `done`、`error` 或 `cancelled` 终态事件。

## 3. 断线续传与降级回查（Gateway-First）

Gateway 为每个活跃及近期完成的 run 维护内存环形事件缓冲（`RunStreamBuffer`，默认容量 `2000` 帧/run，完成后保留 TTL `300s`），支持 at-least-once 断线续传：

- 客户端持有最后收到的 `id`（形如 `<run_id>:<seq>`），重连 `GET /runs/{run_id}/stream` 时携带请求头 `Last-Event-ID: <run_id>:<seq>`（或查询参数 `?after_seq=<seq>`）；对同会话携带匹配 `idempotency_key` 重发 `POST /sessions/{id}/chat` 或 `/research` 也会幂等附着同一活跃 run。
- 当 `after_seq >= min_available_seq - 1` 时，网关先顺序补发缓冲中 `seq > after_seq` 的事件（at-least-once，客户端按 `seq` 幂等去重），再无缝衔接实时流直至终态。
- 当请求位点早于缓冲区已被裁剪的下界（`after_seq < min_available_seq - 1`），或网关重启导致内存缓冲丢失时：
  - 网关首帧发送控制帧 `event: buffer_truncated`（携带 `run_id`、`requested_after_seq`、`min_available_seq`、`action: "reload_from_snapshot"`）；
  - 客户端收到 `buffer_truncated` 后不得静默拼接或盲目按旧游标继续续传，必须回查持久层快照（`GET /sessions/{session_id}`、`GET /sessions/{session_id}/messages`、`GET /sessions/{session_id}/runs`、`GET /runs/{run_id}/events` 或 `GET /runs/{run_id}/report`）重建一致视图并明确提示用户；
  - 历史/外部 SSE 规范中的 `X-Engram-Events-Dropped: true` 与 `error`（`content: "resume gap exceeded buffer capacity"`）语义在 Gateway-First 协议中统一由上述 `buffer_truncated` + `reload_from_snapshot` 机制承载。

## 4. 示例帧（机器可读）

以下 `sse` 代码块是**逐字节合法**的帧序列，供后端契约测试提取解析。每块模拟一次完整流。

```sse
id: 1
event: skill_active
data: {"type": "skill_active", "content": "[\"find-skills\"]", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

id: 2
event: thinking
data: {"type": "thinking", "content": "用户想要…", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

id: 3
event: tool_start
data: {"type": "tool_start", "content": "", "tool_name": "bash", "tool_args": {"command": "echo hi"}, "tool_result": null, "msg_id": null}

id: 4
event: tool_end
data: {"type": "tool_end", "content": "", "tool_name": "bash", "tool_args": null, "tool_result": "hi", "msg_id": null}

id: 5
event: budget_update
data: {"type": "budget_update", "content": "", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null, "budget": {"total": 120000, "fraction": 0.25, "window": "recent"}}

id: 6
event: answer
data: {"type": "answer", "content": "命令输出是 hi", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": "run1-msg2"}

id: 7
event: done
data: {"type": "done", "content": "", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

```

```sse
id: 1
event: answer
data: {"type": "answer", "content": "部分回答…", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

id: 2
event: error
data: {"type": "error", "content": "ProviderError", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

id: 3
event: done
data: {"type": "done", "content": "", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": null}

```
