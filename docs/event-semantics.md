# 流事件语义（Gateway-First SSE 消费契约）

本文档固化 Engram 流式执行的 SSE 事件语义——Gateway FastAPI 执行面（`POST /sessions/{session_id}/chat`、`POST /sessions/{session_id}/research`、`GET /runs/{run_id}/stream`）发出事件帧，TUI（`engram`）、传统 CLI（`engram cli`）与 `engram run` 统一通过 `AsyncGatewayClient` / `GatewayClient` 消费并映射为规范化 `StreamEvent` 序列。本文是事件语义的**唯一权威来源**。后端契约测试（`engram/backend/tests/v1/unit/gateway/test_event_semantics.py`）从本文 §4 的 `sse` 示例代码块提取样例帧做机器校验——修改事件语义时必须同步更新本文并保证测试通过。

## 1. 传输与帧格式

- 执行流端点（`POST /sessions/{session_id}/chat`、`POST /sessions/{session_id}/research`、`GET /runs/{run_id}/stream`）返回 `text/event-stream`，并在响应头携带 `X-Run-Id: <run_id>`、`Cache-Control: no-cache`、`Connection: keep-alive`。
- 网关以标准 SSE 帧格式编码（`id:` + `event:` + `data:` + 空行收尾）。网关运行时每帧形如：

```
id: run_abc123:7
event: answer
data: {"seq": 7, "run_id": "run_abc123", "type": "answer", "content": "...", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": "..."}

```

- `id:` 行格式为 `<run_id>:<seq>`（其中 `seq` 为**每 run 单调递增序号**，从 `1` 起；解析器亦兼容纯整数 `<seq>`）；`data:` 为单行 JSON。控制帧（如 `buffer_truncated`）不占用单调序号 `seq`，不带 `id:` 行。
- §4 的机器可读示例块保留规范化的整数 `id:`（`1..N`）与公共字段，用于契约测试对公共字段和终态结构做确定性校验。
- 帧以**空行**结尾；无新事件产出超过 **`15s`**（`DEFAULT_SSE_HEARTBEAT_SECONDS = 15.0`）时，网关发送标准 SSE 注释心跳帧 `: keepalive\n\n` 保活；客户端解析器跳过注释行与空行，且必须容忍 `\r\n` 与 `\n` 两种换行。

## 2. 事件类型与字段参考

### 2.1 事件类型总表（21 种）

| `type` | 语义 | 关键扩展字段 | 触发时机 / 来源 |
|---|---|---|---|
| `run_started` | run 启动元信息（`seq=1`） | `session_id`、`thread_id`、`events_path`、`expert_mode`、`provider`、`model`、`max_loop_steps` | 每次新建 run 的首帧（`execution_api`） |
| `round_start` | 当前 ReAct 轮次开始 | `round`、`max_rounds` | 每轮 `before_model`（`RoundBudgetMiddleware`） |
| `thinking` | 推理 token 增量（reasoning delta） | `content`、`msg_id` | 模型输出 `reasoning_content` 时 |
| `answer` | 回答 token 增量，界面按 delta 追加渲染 | `content`、`msg_id` | 模型输出正文或直派结果时 |
| `tool_start` | 工具调用开始 | `tool_name`、`tool_args`、`msg_id`（即 `tool_call_id`） | 模型发起工具调用时 |
| `tool_end` | 工具调用结束（成功/失败均发送） | `tool_name`、`tool_result`、`msg_id` | 工具返回 `ToolMessage` 时 |
| `skill_active` | 本轮注入激活的 Skill 列表 | `skills`（名称列表）或 `content`（契约兼容 JSON） | `SkillInjectionMiddleware` 注入后 |
| `budget_update` | 上下文预算快照 | `budget: {total, fraction, window}` | 状态快照 `governance.default.budget` 更新（`window > 0`） |
| `sandbox_update` | 沙箱实例活动状态 | `content`（`sandbox_id`） | 获取或更新 `sandbox_id` 时 |
| `memory_recall` | L4 记忆召回命中明细 | `content`、`memories`（含 `id`/`type`/`score`/`similarity`/`strength`/`content`） | `MemoryMiddleware` 注入召回记忆时 |
| `steer_injected` | 运行中引导指令已注入 | `content`（注入文本） | `POST /sessions/{id}/steer` 入队消息被 `SteerMiddleware` 消费时 |
| `subagent_start` | 子代理或 Pi Specialist 开始执行 | `subagent_id`、`goal`、`status`、`step`、`duration_seconds`、可选 `specialist`/`parent_subagent_id` | `SubagentRuntime` / `PiRuntime` 启动时 |
| `subagent_progress` | 子代理或 Pi Specialist 执行进度 | `subagent_id`、`goal`、`status`、`step`、`tool_name`、`duration_seconds`、可选 `specialist`/`parent_subagent_id` | 子代理/Pi 执行思考或工具调用步进时 |
| `subagent_end` | 子代理或 Pi Specialist 执行结束 | `subagent_id`、`goal`、`status`（`completed`/`cancelled`/`failed`）、`step`、`duration_seconds`、`content`、`summary_preview`、可选 `specialist`/`parent_subagent_id` | 子代理/Pi 完成、取消或异常退出时 |
| `compaction_start` | 上下文治理压缩触发 | `tool_name`（阶段：`P1`/`P3`/`P4`/`P5`）、`fraction`、阶段统计字段（如 `obs_limit`/`obs_total`/`pending`/`window`/`action`） | `DefaultStrategy` 触发压缩阶段时 |
| `compaction_progress` | 上下文治理压缩阶段信息/跳过 | `tool_name`（阶段）、`fraction`、`reason` | `DefaultStrategy` 跳过或推进阶段时（如 `skipped`） |
| `compaction_end` | 上下文治理压缩完成 | `tool_name`（阶段）、`fraction_after`、可选 `externalized_count`/`content` | `DefaultStrategy` 完成压缩阶段时 |
| `error` | 流内非致命错误或顶层未捕获异常终态 | `content` 或 `error`（客户端统一归一化到 `content`） | 工具/流内异常或 Gateway 顶层异常终态 |
| `cancelled` | run 已被用户/网关取消并锁定不可逆终态 | `reason`（如 `"cancelled"`、`"user_cancelled"`） | `POST /sessions/{id}/cancel` 或任务被取消时 |
| `done` | 流正常终止标志；客户端不得仅凭连接关闭判定完成 | `content`、`final_report`、`events_path`、`report_path`（契约基础帧 `content` 为 `""`） | 正常收尾的最后一帧 |
| `buffer_truncated` | 控制帧：续传位点早于缓冲下界，要求回查快照 | `run_id`、`requested_after_seq`、`min_available_seq`、`status`（若来自已过期缓冲）、`action: "reload_from_snapshot"` | `Last-Event-ID` / `after_seq` 缺口超限或内存缓冲已回收 |

### 2.2 字段参考表

#### 公共字段（`data` JSON）

| 字段 | 类型 | 说明 |
|---|---|---|
| `seq` | `int`（仅网关运行时数据帧） | 每 run 单调递增序号，从 `1` 起；控制帧 `buffer_truncated` 不含此字段 |
| `run_id` | `string`（仅网关运行时数据帧与控制帧） | 所属 run 的唯一标识 |
| `type` | `string` | 事件类型，与 SSE `event:` 行一致 |
| `content` | `string` | 文本负载或摘要（`thinking`/`answer`/`sandbox_update`/`steer_injected`/`memory_recall`/`subagent_end`/`error`/`done` 等使用，未用时为 `""` 或 `null`） |
| `tool_name` | `string \| null` | 工具名（`tool_start`/`tool_end`/`subagent_progress`）或压缩阶段名（`compaction_*`） |
| `tool_args` | `object \| null` | 工具入参字典（`tool_start`） |
| `tool_result` | `string \| null` | 工具输出截断文本（`tool_end`；客户端亦会为 `subagent_end` 映射结果） |
| `msg_id` | `string \| null` | 消息 ID 或 `tool_call_id` |

> 契约约束：§4 机器可读示例帧及 `EngramStreamClient` 产出的标准 `StreamEvent` 始终显式保留 `type`、`content`、`tool_name`、`tool_args`、`tool_result`、`msg_id` 6 个公共字段（未用置 `null` 或 `""`）；网关直接追加的部分内部事件（如 `run_started`、`subagent_*`）由客户端 `sse_frame_to_stream_event` 统一补齐缺省公共字段。

#### 事件专有扩展字段

| 字段 | 类型 | 所属事件 | 说明 |
|---|---|---|---|
| `session_id` | `string` | `run_started` | 所属会话 ID |
| `thread_id` | `string` | `run_started` | 所属 LangGraph thread ID |
| `events_path` | `string` | `run_started`、`done` | 持久化 `events.jsonl` 路径 |
| `expert_mode` | `bool \| null` | `run_started` | 本次 run 是否处于 Expert 模式 |
| `provider` | `string \| null` | `run_started` | 请求指定的 Provider |
| `model` | `string \| null` | `run_started` | 请求指定的模型名 |
| `max_loop_steps` | `int` | `run_started` | 本次 run 生效的最大循环步数 |
| `round` | `int` | `round_start` | 当前轮次（从 `1` 起） |
| `max_rounds` | `int` | `round_start` | 当前 run 轮次预算上限 |
| `skills` | `list[string]` | `skill_active` | 本轮激活的 Skill 名称列表 |
| `budget` | `object` (`{total, fraction, window}`) | `budget_update` | 上下文 token 用量、占比（`0.0..1.0`）与窗口大小 |
| `memories` | `list[object]` | `memory_recall` | 召回记忆条目数组，每项含 `id`、`type`、`score`、`similarity`、`strength`、`content` |
| `subagent_id` | `string` | `subagent_start` / `progress` / `end` | 子代理或 Pi 实例 ID（`sub-xxxxxxxx` / `pi-xxxxxxxx`） |
| `specialist` | `string` | `subagent_start` / `progress` / `end` | 外部 Specialist 类型（如 `"pi"`），内部 Subagent 可省略 |
| `parent_subagent_id` | `string` | `subagent_start` / `progress` / `end` | 嵌套调用 Pi 时的父 Subagent ID |
| `goal` | `string` | `subagent_start` / `progress` / `end` | 委派任务目标描述 |
| `status` | `string` | `subagent_*`、`buffer_truncated` | 子代理状态（`running`/`completed`/`cancelled`/`failed`）或过期 run 终态 |
| `step` | `int` | `subagent_start` / `progress` / `end` | 子代理当前/最终步数 |
| `duration_seconds` | `float` | `subagent_start` / `progress` / `end` | 子代理已耗时/总耗时（秒） |
| `summary_preview` | `string` | `subagent_end` | 子代理输出前 240 字预览 |
| `reason` | `string` | `cancelled`、`compaction_progress` | 取消原因（如 `"user_cancelled"`）或压缩跳过原因 |
| `final_report` | `string` | `done` | 网关运行完成时的最终完整回答文本 |
| `report_path` | `string \| null` | `done` | 若保存产物则为 `final_report.md` 路径 |
| `requested_after_seq` | `int` | `buffer_truncated` | 客户端请求续传的游标序号 |
| `min_available_seq` | `int \| null` | `buffer_truncated` | 内存缓冲当前保留的最小序号（缓冲已过期销毁时为 `null`） |
| `action` | `string` | `buffer_truncated` | 固定为 `"reload_from_snapshot"`，指示客户端回查持久快照 |

### 2.3 终态语义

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
