# AgentBridge

**A communication bridge for one agent to orchestrate multiple sub-agents**
**一个 Agent 调度多个子 Agent 的通信桥梁**

---

## Overview / 简介

AgentBridge allows a master agent (A) to control multiple sub-agents (B, C, D…) running in terminal windows via HTTP API. The master agent can assign tasks, send instructions, query status, and wait for completion across multiple windows in parallel.

AgentBridge 让一个主 Agent（A）通过 HTTP API 控制多个运行在终端窗口里的子 Agent（B、C、D…），实现多窗口并行任务调度。

```
Agent A (Master)
    │  HTTP API
    ▼
AgentBridge
    ├─→ Agent B (Terminal Window 1)
    ├─→ Agent C (Terminal Window 2)
    └─→ Agent D (Terminal Window 3)
```

---

## Build / 构建

```bat
build.bat
```

Requirements / 依赖：

- [Python 3.11+](https://www.python.org/)
- [Windows Terminal](https://aka.ms/terminal)
- [Nushell](https://www.nushell.sh/) — required for `New Runner (WT+nu)` / 新建子 Agent 窗口所需
- PyInstaller + psutil

```bat
pip install pyinstaller psutil
```

---

## Quick Start / 快速启动

Double-click `BridgeGUI.exe` — no installation required. A startup dialog will appear to configure the port and project ID.

双击 `BridgeGUI.exe` 即可启动，无需安装。弹出配置对话框，设置端口和项目 ID 后点击启动。

---

## GUI

| Area | Function |
|------|----------|
| Select Window | Bind an existing terminal window as a sub-agent |
| New Runner | Open a new terminal window and auto-bind |
| Active Runners | View all sub-agents and their states |
| Runner Status | Current sub-agent state, PID, token usage |
| Task Files | Task-related files (prompt / result / bridge state) |
| Log | Live operation log + Claude JSONL event stream |
| Input | Inject text to sub-agent (only valid when IDLE) |

---

## HTTP API

Bridge listens on `http://localhost:{PORT}` (default `3121`) after startup.

### Health Check

```http
GET /health
→ {"ok": true, "service": "bridge"}
```

### Set Session Directory

```http
POST /set_session_dir
{"folder": "my-session-2026"}
→ {"ok": true}
```

Task files will be written to `{PROJECT_ROOT}/.claude/tasks/{folder}/`.

### Launch Sub-Agent Window

```http
POST /open_runner
{"task": 1}
```

Automatically opens a new Windows Terminal tab, starts Claude Code, and binds it.

```json
{
  "ok": true,
  "task_id": 1,
  "nu_pid": 12345,
  "wt_hwnd": 1185384
}
```

### Attach Existing Window

```http
POST /attach
{"task": 2, "hwnd": 1185384}
```

Or by PID:

```http
POST /attach
{"task": 2, "pid": 9999}
```

### Send Instruction

```http
POST /input
{"task": 1, "text": "Please implement the login feature"}
→ {"ok": true}
```

Supports any Unicode (Chinese, Emoji, etc.). Only valid when the sub-agent is IDLE.

### Wait for Idle

```http
POST /wait-idle
{"task": 1, "timeout": 120}
→ {"ok": true, "state": "idle", "waited": 45}
```

### Query Status

```http
GET /status?task=1
→ {
    "task_id": 1,
    "state": "idle",
    "pid": 12345,
    "jsonl_path": "..."
  }
```

| State | Meaning |
|-------|---------|
| `idle` | Waiting for input |
| `working` | Executing |
| `asking` | Waiting for user confirmation |
| `permission_waiting` | Waiting for permission (send `"2"` to allow) |
| `done` | Task complete |
| `error` | Error occurred |

### List All Sub-Agents

```http
GET /list
→ {
    "runners": [
      {"task_id": 1, "state": "idle"},
      {"task_id": 2, "state": "working"}
    ]
  }
```

### Abort Sub-Agent

```http
POST /abort
{"task": 1}
```

---

## Typical Orchestration Flow / 典型调度流程

```python
# Agent A pseudocode

# 1. Launch three sub-agents
for task_id in [1, 2, 3]:
    POST /open_runner  {"task": task_id}
    POST /wait-idle    {"task": task_id, "timeout": 30}

# 2. Assign tasks in parallel
POST /input {"task": 1, "text": "Implement the frontend login page"}
POST /input {"task": 2, "text": "Implement the backend login API"}
POST /input {"task": 3, "text": "Write login feature tests"}

# 3. Wait for all to finish
for task_id in [1, 2, 3]:
    POST /wait-idle {"task": task_id, "timeout": 300}

# 4. Read results from task_N_result.md written by each sub-agent
```

---

## Multiple Bridges / 多 Bridge 并行

Multiple Bridge instances can run simultaneously on the same machine, each bound to a different port and project:

```bat
:: Bridge 1
set BRIDGE_PORT=3121
set PROJECT_ID=project-a
start-bridge.bat

:: Bridge 2
set BRIDGE_PORT=3122
set PROJECT_ID=project-b
start-bridge.bat
```

Agent A simply switches ports to control different sub-agent clusters.

---

## Configuration / 配置

`bridge_config.json` (same directory as exe):

```json
{
  "language": "en",
  "runner_shell": "wt_nu",
  "show_console": false
}
```

| Field | Options | Description |
|-------|---------|-------------|
| `language` | `en` / `zh` | GUI language |
| `runner_shell` | `wt_nu` / `wt_pwsh` | Shell used for new sub-agent windows |
| `show_console` | `true` / `false` | Show console window (for debugging) |

---

## Files / 文件说明

| File | Description |
|------|-------------|
| `BridgeGUI.exe` | Main application |
| `bridge_config.json` | Config file, placed alongside the exe |
| `start-bridge.bat` | Launch Bridge in a new Windows Terminal tab |
| `kill-bridge.bat` | Force-close all Bridge instances |
| `build.bat` | Rebuild the exe from source |
