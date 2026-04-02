#!/usr/bin/env python3
"""
State Detector — 规则引擎状态检测 + 防重入

采纳 session-bridge 模式：
- 纯规则引擎，零 AI 开销
- 5 层防重入机制
- 报告哈希去重
"""

import json
import logging
import time
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

_log = logging.getLogger("bridge.detector")


class RunnerState(str, Enum):
    STARTING = "starting"
    WORKING = "working"
    IDLE = "idle"
    ASKING = "asking"
    PERMISSION_WAITING = "permission_waiting"  # 工具权限确认中
    COMPACT_DONE = "compact_done"
    ERROR = "error"
    STALLED = "stalled"
    DONE = "done"
    EXITED = "exited"
    UNKNOWN = "unknown"


@dataclass
class StateResult:
    state: RunnerState
    detail: str
    total_tokens: int = 0
    last_activity: float = 0
    suppressed: bool = False    # 被防重入机制抑制


class StateDetector:
    """规则引擎状态检测器"""

    # ── 配置 ──────────────────────────────────────────
    STALL_MINUTES = 20          # 无活动多久判定 STALLED
    COMPACT_TOKEN_DROP = 0.8    # token 下降 80% 判定 compact
    DISPATCH_GRACE_SEC = 5      # 注入后宽限期
    CLEAR_COOLDOWN_SEC = 10     # /clear 后冷却期
    PERMISSION_WAIT_SEC = 8     # tool_use 后无 tool_result 多久判定权限等待

    def __init__(self):
        # Guard 1: 防并发检测
        self._polling = False
        self._poll_lock = threading.Lock()

        # Guard 2: 报告哈希去重
        self._last_report_hash: dict[int, int] = {}

        # Guard 3: 注入后宽限期
        self._dispatch_grace: dict[int, float] = {}

        # Guard 4: /clear 后冷却期
        self._clear_cooldown: dict[int, float] = {}

        # Guard 5: 已处理事件计数
        self._processed_count: dict[int, int] = {}

    # ── 主检测入口 ────────────────────────────────────

    def detect(self, task_id: int, jsonl_path: Path | None,
               pid: int | None, result_file: Path,
               prev_tokens: int = 0) -> StateResult:
        """主检测入口，带完整防重入链"""

        # Guard 1: 防并发
        with self._poll_lock:
            if self._polling:
                return StateResult(RunnerState.UNKNOWN, "poll in progress", suppressed=True)
            self._polling = True

        try:
            return self._detect_inner(task_id, jsonl_path, pid, result_file, prev_tokens)
        finally:
            with self._poll_lock:
                self._polling = False

    def _detect_inner(self, task_id: int, jsonl_path: Path | None,
                      pid: int | None, result_file: Path,
                      prev_tokens: int) -> StateResult:
        """内部检测逻辑（规则链）"""
        from bridge import is_process_alive

        now = time.time()

        # Guard 3: 注入后宽限期 — 刚发送消息，跳过检测
        grace_until = self._dispatch_grace.get(task_id, 0)
        if now < grace_until:
            return StateResult(RunnerState.WORKING,
                               f"dispatch grace ({grace_until - now:.1f}s left)",
                               suppressed=True)

        # Guard 4: /clear 后冷却期 — 等待新 JSONL
        cooldown_until = self._clear_cooldown.get(task_id, 0)
        if now < cooldown_until:
            return StateResult(RunnerState.WORKING,
                               f"clear cooldown ({cooldown_until - now:.1f}s left)",
                               suppressed=True)

        # ── 规则 1: 进程不存在 ────────────────────────
        if pid and not is_process_alive(pid):
            if result_file.exists() and result_file.stat().st_size > 0:
                return StateResult(RunnerState.DONE, "process exited with result")
            return StateResult(RunnerState.EXITED, "process dead, no result")

        # ── 规则 2: result.md 存在 ────────────────────
        if result_file.exists() and result_file.stat().st_size > 0:
            return StateResult(RunnerState.DONE, "result.md exists")

        # ── 规则 3: 无 JSONL ──────────────────────────
        # JSONL 在第一条用户消息后才创建，进程活着但无 JSONL = 等待输入 = IDLE
        if not jsonl_path or not jsonl_path.exists():
            if pid and is_process_alive(pid):
                return StateResult(RunnerState.IDLE, "process alive, no jsonl yet (awaiting first input)")
            return StateResult(RunnerState.STARTING, "no jsonl found yet")

        # ── 规则 4-10: JSONL 分析 ─────────────────────
        events = self._tail_jsonl(jsonl_path, count=20)
        if not events:
            return StateResult(RunnerState.STARTING, "jsonl empty")

        return self._apply_rules(events, prev_tokens)

    def _apply_rules(self, events: list[dict], prev_tokens: int) -> StateResult:
        """对 JSONL 事件应用规则链"""

        last_assistant = None
        last_activity_time = 0
        total_tokens = 0

        for evt in reversed(events):
            # 解析时间戳
            ts = evt.get("timestamp", "")
            if ts:
                evt_time = self._parse_time(ts)
                if evt_time > 0:
                    last_activity_time = max(last_activity_time, evt_time)

            # 找最后的 assistant 消息
            if evt.get("type") == "assistant" and not last_assistant:
                last_assistant = evt

            # 累计 token
            usage = evt.get("message", {}).get("usage", {})
            if usage:
                total_tokens = max(total_tokens, usage.get("input_tokens", 0))

        # ── 规则 4: stop_reason=tool_use → WORKING 或 IDLE ────
        if last_assistant:
            msg = last_assistant.get("message", {})
            stop_reason = msg.get("stop_reason", "")

            if stop_reason == "tool_use":
                last_evt = events[-1] if events else {}
                last_evt_is_result = (
                    last_evt.get("type") == "user"
                    and any(b.get("type") == "tool_result"
                            for b in last_evt.get("message", {}).get("content", []))
                )

                if last_evt_is_result:
                    # tool_result 是最后事件 → 工具已返回，但无新 assistant
                    # 说明 Claude 已处理完毕，实际 idle
                    idx_last_assistant = None
                    for i in range(len(events) - 1, -1, -1):
                        if events[i].get("type") == "assistant":
                            idx_last_assistant = i
                            break
                    if idx_last_assistant is not None and idx_last_assistant < len(events) - 1:
                        return StateResult(RunnerState.IDLE,
                                           "tool_use completed: tool_result is last event",
                                           total_tokens=total_tokens,
                                           last_activity=last_activity_time)

                # tool_use 后无 tool_result → 工具正在执行中，直接判 WORKING
                # （PERMISSION_WAITING 已禁用，Runner 使用 --dangerously-skip-permissions）
                return StateResult(RunnerState.WORKING, "stop_reason=tool_use",
                                   total_tokens=total_tokens,
                                   last_activity=last_activity_time)

            if stop_reason == "end_turn":
                # ── 规则 5: token 骤降 → COMPACT_DONE ──
                if prev_tokens > 100000 and total_tokens > 0 and total_tokens < prev_tokens * (1 - self.COMPACT_TOKEN_DROP):
                    return StateResult(RunnerState.COMPACT_DONE,
                                       f"tokens dropped {prev_tokens} -> {total_tokens}",
                                       total_tokens=total_tokens,
                                       last_activity=last_activity_time)

                # ── 规则 6: AskUserQuestion → ASKING ───
                # 检查最后 assistant 的 content 中是否有 AskUserQuestion tool_use
                for block in msg.get("content", []):
                    if block.get("type") == "tool_use":
                        if block.get("name") == "AskUserQuestion":
                            return StateResult(RunnerState.ASKING,
                                               "AskUserQuestion tool call",
                                               total_tokens=total_tokens,
                                               last_activity=last_activity_time)

                # ── 规则 9: end_turn → IDLE ────────────
                return StateResult(RunnerState.IDLE, "stop_reason=end_turn",
                                   total_tokens=total_tokens,
                                   last_activity=last_activity_time)

        # ── 规则 7: 无活动超时 → STALLED ──────────────
        if last_activity_time > 0:
            idle_minutes = (time.time() - last_activity_time) / 60
            if idle_minutes > self.STALL_MINUTES:
                return StateResult(RunnerState.STALLED,
                                   f"no activity for {idle_minutes:.0f} min",
                                   total_tokens=total_tokens,
                                   last_activity=last_activity_time)

        # ── 规则 8: 系统错误 → ERROR ──────────────────
        for evt in reversed(events[-5:]):
            if evt.get("type") == "system":
                subtype = evt.get("subtype", "")
                if "error" in subtype.lower():
                    return StateResult(RunnerState.ERROR, subtype,
                                       total_tokens=total_tokens,
                                       last_activity=last_activity_time)

        # ── 规则 10: 默认 → WORKING ──────────────────
        return StateResult(RunnerState.WORKING, "default: assuming working",
                           total_tokens=total_tokens,
                           last_activity=last_activity_time)

    # ── 防重入标记 ────────────────────────────────────

    def mark_dispatched(self, task_id: int):
        """标记刚注入消息，设置宽限期"""
        self._dispatch_grace[task_id] = time.time() + self.DISPATCH_GRACE_SEC
        _log.debug(f"mark_dispatched: task {task_id}, grace {self.DISPATCH_GRACE_SEC}s")

    def mark_cleared(self, task_id: int):
        """标记刚 /clear，设置冷却期"""
        self._clear_cooldown[task_id] = time.time() + self.CLEAR_COOLDOWN_SEC
        _log.debug(f"mark_cleared: task {task_id}, cooldown {self.CLEAR_COOLDOWN_SEC}s")

    # ── 报告去重 ──────────────────────────────────────

    def should_report(self, task_id: int, result: StateResult) -> bool:
        """检查本次检测结果是否与上次不同（哈希去重）"""
        if result.suppressed:
            return False
        h = self._simple_hash(f"{result.state}|{result.detail}|{result.total_tokens}")
        prev = self._last_report_hash.get(task_id)
        if h == prev:
            return False
        self._last_report_hash[task_id] = h
        return True

    # ── JSONL 读取 ────────────────────────────────────

    @staticmethod
    def _tail_jsonl(jsonl_path: Path, count: int = 20) -> list[dict]:
        """读取 JSONL 文件最后 N 个事件"""
        if not jsonl_path.exists():
            return []
        try:
            with open(jsonl_path, 'r', encoding='utf-8', errors='replace') as f:
                f.seek(0, 2)
                file_size = f.tell()
                read_size = min(200_000, file_size)
                f.seek(max(0, file_size - read_size))
                lines = f.readlines()
                events = []
                for line in lines[-(count + 5):]:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
                return events[-count:]
        except Exception:
            return []

    # ── 工具函数 ──────────────────────────────────────

    @staticmethod
    def _parse_time(ts: str) -> float:
        """粗略解析 ISO 时间戳"""
        ts = ts.replace("Z", "+00:00")
        if "." in ts:
            plus_idx = ts.find("+", ts.index("."))
            if plus_idx > 0:
                ts = ts[:ts.index(".")] + ts[plus_idx:]
            else:
                ts = ts[:ts.index(".")]
        try:
            from datetime import datetime
            dt = datetime.fromisoformat(ts)
            return dt.timestamp()
        except Exception:
            return 0

    @staticmethod
    def _simple_hash(text: str) -> int:
        """简单字符串哈希（session-bridge 模式）"""
        h = 0
        for ch in text:
            h = ((h << 5) - h + ord(ch)) & 0xFFFFFFFF
        return h


# ── 兼容导出（bridge.py 迁移期间使用）─────────────────
# 让 bridge.py 可以 from state_detector import RunnerState, tail_jsonl
def tail_jsonl(jsonl_path: Path, count: int = 20) -> list[dict]:
    """兼容函数，委托给 StateDetector"""
    return StateDetector._tail_jsonl(jsonl_path, count)
