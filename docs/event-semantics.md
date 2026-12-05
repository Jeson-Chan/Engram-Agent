# 流事件语义（CLI / TUI 消费契约）

本文档固化 Engram 流式回答的 StreamEvent 事件语义——CLI/TUI 进程内消费 `EngramStreamClient.stream` 的规范化事件序列，是**唯一权威来源**。后端契约测试（`engram/backend/tests/v1/unit/gateway/test_event_semantics.py`）从本文的 `sse` 示例代码块提取样例帧做验证——修改事件语义时必须同步更新本文并保证测试通过。SSE 帧格式（§1）保留为外部消费方对接网关时的帧编码参考。

## 1. 传输与帧格式

- 事件以 SSE 帧格式编码（`event:` + `data:` + 空行收尾）——进程内消费方直接读取规范化事件对象，外部消费方按 SSE 帧解析。每帧形如：

```
id: 7
event: answer
data: {"type": "answer", "content": "...", "tool_name": null, "tool_args": null, "tool_result": null, "msg_id": "..."}

```

- `id:` 行是**每会话独立递增序号**（从 1 起）；`data` 是单行 JSON。
- 帧以**空行**结尾；`id:` 行在缓冲开启时存在（见 §3）。
- 心跳/空行由传输层处理，客户端解析器必须容忍 `\r\n` 与 `\n` 两种换行。

## 2. 事件类型

`data` JSON 的公共字段：`type`、`content`、`tool_name`、`tool_args`、`tool_result`、`msg_id`（可选 `budget`）。未用字段为 `null`，不省略。

| type | 语义 | 关键字段 | 出现于 |
|---|---|---|---|
| `thinking` | 推理 token 增量（deepseek reasoning delta） | `content` | chat/research（即对话流） |
| `answer` | 回答 token 增量，界面按 delta 追加渲染 | `content`、`msg_id` | chat/research（即对话流） |
| `tool_start` | 工具调用开始 | `tool_name`、`tool_args` | chat/research（即对话流） |
| `tool_end` | 工具调用结束（成功/失败都发） | `tool_name`、`tool_result` | chat/research（即对话流） |
| `skill_active` | 本轮激活的 skill | `content`（skill 名列表 JSON） | chat/research（即对话流） |
| `budget_update` | 上下文预算快照 | `budget: {total, fraction, window}` | chat/research（即对话流） |
| `sandbox_update` | 沙箱活动（文件/bash） | `content` | 有沙箱工具时 |
| `error` | 流内错误（异常类型，非详情） | `content` | chat/research（即对话流） |
| `done` | 流终止标志；**客户端统一以 done 判定结束** | `content: ""` | chat/research（最后一帧，即对话流终止） |

终态语义：正常结束以 `done` 收尾；流内错误先发 `error` 再发 `done`。客户端不得以连接关闭判定完成。

## 3. 断线续传（历史机制，随 Web 前端移除）

网关 SSE 流式端点与断线续传缓冲已随 Web 前端移除（remove-web-workbench 变更）。本节保留为历史语义参考——若未来重建外部流式消费方，按同款 at-least-once + `Last-Event-ID` 语义设计：

- 客户端持有最后收到的 `id`，重连同一端点时带请求头 `Last-Event-ID: <id>`。
- 服务端先补发缓冲中 `id` 之后的事件（at-least-once，可能重复——客户端按 id 幂等去重），再继续新流。
- 缺口超出缓冲容量（默认 500 帧/会话）时：
  - 响应头 `X-Engram-Events-Dropped: true`；
  - 流内先发一帧 `error`（`content: "resume gap exceeded buffer capacity"`）。
  客户端必须**明确告知用户**（提示重开会话），不得静默拼接。
- 网关重启后缓冲丢失：`Last-Event-ID` 之后的缺口无法补，同样走 dropped 语义。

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
