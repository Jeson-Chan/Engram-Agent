/**
 * pi-sandbox-bridge — Pi extension 转发 8 工具到 Engram SpecialistMcpServer.
 *
 * 决策 1（设计文档 46 §10.5）：强制走 Engram SpecialistMcpServer。
 * pi --no-builtin-tools 禁用自带 read/write/edit/bash，
 * 此 extension 注册 8 个 engram_* 工具，全部通过持久 stdio MCP client 转发到
 * Engram SpecialistMcpServer（ENGRAM_SANDBOX_MCP_CMD_JSON / ENGRAM_SANDBOX_MCP_ENDPOINT）。
 *
 * 经过 PathTranslator + SecurityGuard（与 codex/claude 统一沙箱访问）。
 * 物理无隔离，pi 写的文件 lead agent 立即可见。
 *
 * 注意：此文件放在 Python 仓库（Engram）内，但运行时由 pi 用 jiti 加载。
 * jiti 跳过 tsc 类型检查，所以 // @ts-nocheck 不影响运行时。
 * 去掉 typebox 依赖（pi.registerTool 接受 plain JSON Schema object）。
 */

// @ts-nocheck — pi 用 jiti 加载，跳过 tsc 类型检查；Engram 仓库无 npm 依赖

// 8 个工具名 + 参数 schema（与 Engram SpecialistMcpServer._tool_definitions 1:1 对齐）
const ENGRAM_TOOLS = [
  {
    name: "bash",
    description: "Execute a bash command in the Engram sandbox (security-guarded).",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string", description: "The bash command to execute." },
      },
      required: ["command"],
    },
  },
  {
    name: "read_file",
    description: "Read the contents of a file from the Engram sandbox (security-guarded).",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to the file." },
      },
      required: ["path"],
    },
  },
  {
    name: "write_file",
    description: "Write content to a file in the Engram sandbox. Creates parent directories if needed.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to the file." },
        content: { type: "string", description: "Text content to write." },
        append: { type: "boolean", description: "Append if true, overwrite if false.", default: false },
      },
      required: ["path", "content"],
    },
  },
  {
    name: "list_dir",
    description: "List directory contents in tree format in the Engram sandbox.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to the directory." },
        max_depth: { type: "integer", description: "Maximum depth to traverse.", default: 2 },
      },
      required: ["path"],
    },
  },
  {
    name: "str_replace",
    description: "Replace text in a file in the Engram sandbox. Reads, replaces, writes back.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to the file." },
        old_str: { type: "string", description: "Text to find." },
        new_str: { type: "string", description: "Replacement text." },
        replace_all: { type: "boolean", description: "Replace all occurrences if true.", default: false },
      },
      required: ["path", "old_str", "new_str"],
    },
  },
  {
    name: "glob",
    description: "Find files matching a glob pattern in the Engram sandbox.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to search in." },
        pattern: { type: "string", description: "Glob pattern (e.g. **/*.py)." },
        include_dirs: { type: "boolean", description: "Include directories in results.", default: false },
        max_results: { type: "integer", description: "Maximum results.", default: 200 },
      },
      required: ["path", "pattern"],
    },
  },
  {
    name: "grep",
    description: "Search for pattern in files in the Engram sandbox.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to search in." },
        pattern: { type: "string", description: "Search pattern (regex unless literal=true)." },
        glob: { type: "string", description: "File pattern filter (e.g. *.py)." },
        literal: { type: "boolean", description: "Treat pattern as literal string.", default: false },
        case_sensitive: { type: "boolean", description: "Case-sensitive search.", default: false },
        max_results: { type: "integer", description: "Maximum results.", default: 100 },
      },
      required: ["path", "pattern"],
    },
  },
  {
    name: "download_file",
    description: "Download a file as bytes (decoded to text) from the Engram sandbox.",
    parameters: {
      type: "object",
      properties: {
        path: { type: "string", description: "Virtual path to the file." },
      },
      required: ["path"],
    },
  },
];

function resolveMcpCommandParts() {
  const cmdJson = process.env.ENGRAM_SANDBOX_MCP_CMD_JSON;
  if (cmdJson && cmdJson.trim()) {
    const parsed = JSON.parse(cmdJson);
    if (Array.isArray(parsed) && parsed.length > 0) {
      return parsed.map((part) => String(part));
    }
  }
  const endpoint = process.env.ENGRAM_SANDBOX_MCP_ENDPOINT;
  if (endpoint && endpoint.trim()) {
    return endpoint.trim().split(/\s+/);
  }
  throw new Error(
    "ENGRAM_SANDBOX_MCP_ENDPOINT not set. PiRuntime._build_env should inject it."
  );
}

class PersistentMcpClient {
  constructor() {
    this.proc = null;
    this.stdoutBuffer = "";
    this.stderrBuffer = "";
    this.nextId = 2;
    this.pending = new Map();
    this.readyPromise = null;
  }

  _reset(reason) {
    const err = reason instanceof Error ? reason : new Error(String(reason || "MCP client closed"));
    for (const [, entry] of this.pending.entries()) {
      entry.reject(err);
    }
    this.pending.clear();
    this.proc = null;
    this.readyPromise = null;
    this.stdoutBuffer = "";
    this.stderrBuffer = "";
  }

  _handleStdoutChunk(chunk) {
    this.stdoutBuffer += chunk.toString("utf8");
    while (true) {
      const idx = this.stdoutBuffer.indexOf("\n");
      if (idx === -1) {
        break;
      }
      const line = this.stdoutBuffer.slice(0, idx).replace(/\r$/, "").trim();
      this.stdoutBuffer = this.stdoutBuffer.slice(idx + 1);
      if (!line) {
        continue;
      }
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      if (msg && msg.id !== undefined && msg.id !== null) {
        const entry = this.pending.get(msg.id);
        if (entry) {
          this.pending.delete(msg.id);
          entry.resolve(msg);
        }
      }
    }
  }

  _sendRaw(payload) {
    if (!this.proc || !this.proc.stdin || this.proc.stdin.destroyed) {
      throw new Error("SpecialistMcpServer stdin is not writable");
    }
    this.proc.stdin.write(JSON.stringify(payload) + "\n", "utf8");
  }

  _sendRequest(method, params, explicitId) {
    const id = explicitId !== undefined ? explicitId : this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      try {
        this._sendRaw({
          jsonrpc: "2.0",
          id,
          method,
          params: params || {},
        });
      } catch (err) {
        this.pending.delete(id);
        reject(err);
      }
    });
  }

  async ensureStarted() {
    if (this.readyPromise) {
      return this.readyPromise;
    }

    const cmdParts = resolveMcpCommandParts();
    const { spawn } = require("child_process");

    this.readyPromise = (async () => {
      const proc = spawn(cmdParts[0], cmdParts.slice(1), {
        stdio: ["pipe", "pipe", "pipe"],
      });
      this.proc = proc;
      this.stdoutBuffer = "";
      this.stderrBuffer = "";

      proc.stdout.on("data", (data) => {
        this._handleStdoutChunk(data);
      });

      proc.stderr.on("data", (data) => {
        this.stderrBuffer += data.toString("utf8");
        if (this.stderrBuffer.length > 4000) {
          this.stderrBuffer = this.stderrBuffer.slice(-4000);
        }
      });

      proc.on("error", (err) => {
        this._reset(new Error(`SpecialistMcpServer spawn failed: ${err.message}`));
      });

      proc.on("close", (code) => {
        const detail = this.stderrBuffer.trim();
        this._reset(
          new Error(
            `SpecialistMcpServer exited with code ${code}${detail ? `: ${detail}` : ""}`
          )
        );
      });

      const initResp = await this._sendRequest(
        "initialize",
        {
          protocolVersion: "2024-11-05",
          capabilities: {},
          clientInfo: { name: "pi-sandbox-bridge", version: "0.2.0" },
        },
        1
      );
      if (initResp && initResp.error) {
        throw new Error(
          `MCP initialize error: ${initResp.error.message || JSON.stringify(initResp.error)}`
        );
      }

      this._sendRaw({
        jsonrpc: "2.0",
        method: "notifications/initialized",
      });
    })().catch((err) => {
      this.close();
      throw err;
    });

    return this.readyPromise;
  }

  async callTool(tool, args) {
    await this.ensureStarted();
    const resp = await this._sendRequest("tools/call", {
      name: tool,
      arguments: args || {},
    });
    if (resp && resp.error) {
      throw new Error(`MCP error: ${resp.error.message || JSON.stringify(resp.error)}`);
    }
    const result = resp ? resp.result : null;
    if (result && Array.isArray(result.content)) {
      const textParts = result.content
        .filter((c) => c && c.type === "text")
        .map((c) => String(c.text || ""));
      const joined = textParts.join("\n") || "(empty result)";
      if (result.isError) {
        throw new Error(joined);
      }
      return joined;
    }
    return "(empty result)";
  }

  close() {
    const proc = this.proc;
    this._reset(new Error("MCP client shutdown"));
    if (proc) {
      try {
        if (proc.stdin && !proc.stdin.destroyed) {
          proc.stdin.end();
        }
      } catch {
        // ignore close errors
      }
      try {
        proc.kill();
      } catch {
        // ignore kill errors
      }
    }
  }
}

const mcpClient = new PersistentMcpClient();
let exitHookRegistered = false;

function registerProcessExitHook() {
  if (exitHookRegistered) {
    return;
  }
  exitHookRegistered = true;
  process.on("exit", () => {
    mcpClient.close();
  });
}

/**
 * Extension entry point.
 *
 * pi 加载此 extension 后，agent 看到 engram_bash / engram_read_file / engram_write_file 等 8 个工具。
 * 所有工具通过持久 stdio MCP client 调 Engram SpecialistMcpServer。
 */
export default function (pi) {
  registerProcessExitHook();
  pi.on?.("session_shutdown", () => {
    mcpClient.close();
  });

  for (const toolDef of ENGRAM_TOOLS) {
    const toolName = toolDef.name;
    const engramToolName = `engram_${toolName}`;
    pi.registerTool({
      name: engramToolName,
      label: `Engram ${toolName}`,
      description: toolDef.description,
      parameters: toolDef.parameters,
      execute: async (_toolCallId, params) => {
        const result = await callEngramMcp(toolName, params);
        return {
          content: [{ type: "text", text: result }],
          details: {},
        };
      },
    });
  }
}

/**
 * 通过进程内 HTTP MCP Bridge（优先）或持久 stdio MCP client 调 Engram SpecialistMcpServer.
 */
async function callEngramMcp(tool, args) {
  const httpUrl = (process.env.ENGRAM_SANDBOX_MCP_HTTP_URL || "").trim();
  if (httpUrl) {
    const headers = {
      "Content-Type": "application/json",
    };
    const token = (process.env.ENGRAM_SANDBOX_MCP_TOKEN || "").trim();
    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }
    const sandboxId = (process.env.ENGRAM_SANDBOX_ID || "").trim();
    if (sandboxId) {
      headers["X-Engram-Sandbox-Id"] = sandboxId;
    }
    const writeRoot = (process.env.ENGRAM_SANDBOX_WRITE_ROOT || "").trim();
    if (writeRoot) {
      headers["X-Engram-Write-Root"] = writeRoot;
    }
    const response = await fetch(httpUrl, {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: Date.now(),
        method: "tools/call",
        params: {
          name: tool,
          arguments: args || {},
        },
      }),
    });
    if (!response.ok) {
      throw new Error(`HTTP MCP error (${response.status}): ${await response.text()}`);
    }
    const resp = await response.json();
    if (resp && resp.error) {
      throw new Error(`MCP error: ${resp.error.message || JSON.stringify(resp.error)}`);
    }
    const result = resp ? resp.result : null;
    if (result && Array.isArray(result.content)) {
      const textParts = result.content
        .filter((c) => c && c.type === "text")
        .map((c) => String(c.text || ""));
      const joined = textParts.join("\n") || "(empty result)";
      if (result.isError) {
        throw new Error(joined);
      }
      return joined;
    }
    return "(empty result)";
  }
  return mcpClient.callTool(tool, args);
}
