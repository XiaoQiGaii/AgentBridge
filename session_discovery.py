#!/usr/bin/env python3
"""
Session Discovery — JSONL 快照-差分-时间窗发现

采纳 session-bridge 的三重去重模式：
1. pre_existing — spawn 前已有文件
2. assigned — 已分配给其他 task 的文件
3. st_ctime 时间窗 — 排除早于 spawn 时间的文件
"""

import json
import logging
import time
from pathlib import Path

_log = logging.getLogger("bridge.discovery")


class SessionDiscovery:
    """JSONL 快照-差分-时间窗发现引擎"""

    def __init__(self, jsonl_dir: Path, sessions_dir: Path):
        self.jsonl_dir = jsonl_dir
        self.sessions_dir = sessions_dir
        self._pre_existing: set[str] = set()        # spawn 前已有的 session ID (stem)
        self._assigned: dict[int, str] = {}          # task_id → session_id
        self._assigned_paths: dict[int, Path] = {}   # task_id → jsonl Path (缓存)

    # ── 快照 ──────────────────────────────────────────

    def snapshot(self):
        """记录当前所有 JSONL 文件 stem，在 spawn 前调用"""
        self._pre_existing.clear()
        if self.jsonl_dir.exists():
            for f in self.jsonl_dir.rglob("*.jsonl"):
                self._pre_existing.add(f.stem)
        _log.info(f"snapshot: {len(self._pre_existing)} pre-existing JSONL files")

    # ── 发现（三重去重）──────────────────────────────

    def discover(self, task_id: int, after_time: float,
                 max_wait: float = 30, poll_interval: float = 2) -> Path | None:
        """发现 spawn 后新产生的 JSONL 文件

        三重过滤：
        1. 排除 _pre_existing 中的（spawn 前已有）
        2. 排除 _assigned 中已分配给其他 task 的
        3. 排除 st_ctime < after_time - 2s 的（早于 spawn 时间）

        支持轮询等待（Claude CLI 启动需要几秒才创建 JSONL）
        """
        deadline = time.time() + max_wait

        while time.time() < deadline:
            candidate = self._scan_candidates(after_time)
            if candidate:
                session_id = candidate.stem
                self._assigned[task_id] = session_id
                self._assigned_paths[task_id] = candidate
                _log.info(f"discover: task {task_id} -> {session_id}")
                return candidate
            time.sleep(poll_interval)

        _log.warning(f"discover: task {task_id} no new JSONL found after {max_wait}s")
        return None

    def discover_nowait(self, task_id: int, after_time: float) -> Path | None:
        """非阻塞发现，不轮询"""
        candidate = self._scan_candidates(after_time)
        if candidate:
            session_id = candidate.stem
            self._assigned[task_id] = session_id
            self._assigned_paths[task_id] = candidate
            _log.info(f"discover_nowait: task {task_id} -> {session_id}")
            return candidate
        return None

    def _scan_candidates(self, after_time: float) -> Path | None:
        """扫描并返回最佳候选 JSONL（跨所有项目子目录）"""
        if not self.jsonl_dir.exists():
            return None

        assigned_ids = set(self._assigned.values())
        best: Path | None = None
        best_ctime: float = 0

        for f in self.jsonl_dir.rglob("*.jsonl"):
            stem = f.stem
            # 过滤 1: 排除 spawn 前已有
            if stem in self._pre_existing:
                continue
            # 过滤 2: 排除已分配给其他 task
            if stem in assigned_ids:
                continue
            # 过滤 3: 排除早于 spawn 时间
            try:
                stat = f.stat()
                ctime = stat.st_ctime
                if ctime < after_time - 2:
                    continue
                # 取最新创建的
                if ctime > best_ctime:
                    best = f
                    best_ctime = ctime
            except OSError:
                continue

        return best

    # ── PID 查找（保留，attach 用）────────────────────

    def discover_by_pid(self, pid: int) -> Path | None:
        """通过 PID→session JSON→JSONL 查找（attach 已有窗口用）"""
        session_file = self.sessions_dir / f"{pid}.json"
        if not session_file.exists():
            return None
        try:
            data = json.loads(session_file.read_text(encoding="utf-8"))
            session_id = data.get("sessionId")
            if not session_id:
                return None
            # 跨所有项目子目录搜索 sessionId.jsonl
            projects_dir = self.sessions_dir.parent / "projects"
            if projects_dir.exists():
                for d in projects_dir.iterdir():
                    if d.is_dir():
                        candidate = d / f"{session_id}.jsonl"
                        if candidate.exists():
                            _log.info(f"discover_by_pid: pid={pid} -> {candidate}")
                            return candidate
        except Exception:
            pass
        return None

    # ── /clear 重绑定 ─────────────────────────────────

    def rebind_after_clear(self, task_id: int):
        """Claude /clear 后重绑定：旧 session_id 加入 pre_existing，清除绑定"""
        old_sid = self._assigned.pop(task_id, None)
        self._assigned_paths.pop(task_id, None)
        if old_sid:
            self._pre_existing.add(old_sid)
            _log.info(f"rebind_after_clear: task {task_id}, old={old_sid} moved to pre_existing")
        else:
            _log.info(f"rebind_after_clear: task {task_id}, no previous binding")

    # ── 查询 ──────────────────────────────────────────

    def get_assigned(self, task_id: int) -> Path | None:
        """获取 task 绑定的 JSONL 路径"""
        path = self._assigned_paths.get(task_id)
        if path and path.exists():
            return path
        return None

    def get_session_id(self, task_id: int) -> str | None:
        """获取 task 绑定的 session ID"""
        return self._assigned.get(task_id)

    def assign_manual(self, task_id: int, jsonl_path: Path):
        """手动绑定（attach 流程用）"""
        self._assigned[task_id] = jsonl_path.stem
        self._assigned_paths[task_id] = jsonl_path
        _log.info(f"assign_manual: task {task_id} -> {jsonl_path.stem}")

    # ── 活跃 Claude PID ──────────────────────────────

    def get_active_pids(self) -> dict[int, dict]:
        """获取所有活跃的 Claude Code session PID 及其信息"""
        from bridge import is_process_alive
        result = {}
        if not self.sessions_dir.exists():
            return result
        for f in self.sessions_dir.glob("*.json"):
            try:
                pid = int(f.stem)
                if is_process_alive(pid):
                    data = json.loads(f.read_text(encoding="utf-8"))
                    result[pid] = data
            except (ValueError, json.JSONDecodeError, OSError):
                pass
        return result

    # ── 最新 JSONL（兜底）─────────────────────────────

    def find_newest(self, after_time: float = 0) -> Path | None:
        """查找最新修改的 JSONL 文件（不推荐，仅作兜底）"""
        if not self.jsonl_dir.exists():
            return None
        candidates = []
        for f in self.jsonl_dir.rglob("*.jsonl"):
            try:
                if f.stat().st_mtime > after_time:
                    candidates.append(f)
            except OSError:
                continue
        if not candidates:
            return None
        return max(candidates, key=lambda f: f.stat().st_mtime)
