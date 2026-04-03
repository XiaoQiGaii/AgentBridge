#!/usr/bin/env python3
"""
Window Bridge - Planner↔Runner 双向通信桥梁

常驻服务模式:
  python bridge.py serve                          # 启动 HTTP 服务 (port 3121)

CLI 模式:
  python bridge.py launch    --task N             # 启动 Runner + 发送初始 prompt
  python bridge.py status    --task N             # 查询 Runner 状态
  python bridge.py input     --task N "消息内容"  # IDLE 时注入键盘输入
  python bridge.py wait-idle --task N [--timeout] # 阻塞等待 IDLE
  python bridge.py abort     --task N             # Ctrl+C 终止
  python bridge.py list                           # 列出活跃 Runner

HTTP API (serve 模式):
  POST /launch    {"task": N}
  POST /input     {"task": N, "text": "..."}
  GET  /status    ?task=N
  POST /wait-idle {"task": N, "timeout": 300}
  POST /abort     {"task": N}
  GET  /list
  GET  /info      返回 bridge_root, task_dir, docs_dir, version
  GET  /health    健康检查 + 路径信息
"""

import ctypes
import ctypes.wintypes
import json
import sys
import os
import subprocess
import time
import argparse
import threading
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from urllib.request import Request, urlopen
from enum import Enum

# ── 配置 ──────────────────────────────────────────────
BRIDGE_PORT       = int(os.environ.get("BRIDGE_PORT", 3121))
DASHBOARD_URL     = os.environ.get("DASHBOARD_URL", "http://localhost:3120")
PROJECT_ID        = os.environ.get("PROJECT_ID", "default")
MAX_MESSAGES_PER_RUNNER = int(os.environ.get("MAX_MESSAGES_PER_RUNNER", 10))
# WT_NEW_WINDOW=1 时每次 open_runner 强制开新 WT 窗口（多 Bridge 并行必须开启，默认 True）
WT_NEW_WINDOW = os.environ.get("WT_NEW_WINDOW", "1").strip() not in ("0", "false", "no")

# Bridge 根目录 = bridge.py 所在目录（位置无关，只放代码）
BRIDGE_ROOT = Path(__file__).resolve().parent

# 项目配置（环境变量可覆盖）
PROJECT_ROOT = Path(os.environ.get("PROJECT_ROOT", "D:/5StarCitizen"))
CLAUDE_DIR = Path(os.environ.get("CLAUDE_DIR", "C:/Users/admin/.claude"))
JSONL_DIR = CLAUDE_DIR / "projects"   # 父目录，discovery 会 rglob 所有子项目
SESSIONS_DIR = CLAUDE_DIR / "sessions"

# Task/Docs 目录放在项目的 .claude/ 下（跟项目走，不跟 bridge 走）
PROJECT_CLAUDE_DIR = PROJECT_ROOT / ".claude"
TASK_DIR = PROJECT_CLAUDE_DIR / "tasks"
TASK_DIR.mkdir(parents=True, exist_ok=True)
DOCS_DIR = PROJECT_CLAUDE_DIR / "Docs"
DOCS_DIR.mkdir(parents=True, exist_ok=True)
SESSION_DIR_FILE = TASK_DIR / f"active_session_{BRIDGE_PORT}.txt"  # 按端口隔离，多 Bridge 互不干扰
# REPO_MAP: 内置默认 + 环境变量扩展
# 格式: REPO_MAP_EXTRA="key1=path1,key2=path2"
REPO_MAP = {
    "freelifeclient": PROJECT_ROOT / "freelifeclient",
    "P1GoServer": PROJECT_ROOT / "P1GoServer",
}
_extra = os.environ.get("REPO_MAP_EXTRA", "")
if _extra:
    for _item in _extra.split(","):
        if "=" in _item:
            _k, _v = _item.split("=", 1)
            REPO_MAP[_k.strip()] = Path(_v.strip())

# ── 从新模块导入 ──────────────────────────────────────
from state_detector import RunnerState, StateDetector, tail_jsonl
from session_discovery import SessionDiscovery

# 模块级单例
_discovery = SessionDiscovery(JSONL_DIR, SESSIONS_DIR)
_detector = StateDetector()

# ── Win32 常量与结构 ──────────────────────────────────
kernel32 = ctypes.windll.kernel32
user32 = ctypes.windll.user32

# 64-bit 指针返回类型声明（不声明会截断为 32-bit int）
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
user32.SetClipboardData.argtypes = [ctypes.wintypes.UINT, ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p

PROCESS_QUERY_INFORMATION = 0x0400
VK_RETURN = 0x0D
VK_CONTROL = 0x11

# 剪贴板 + SendInput 用
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.wintypes.LONG),
        ("dy", ctypes.wintypes.LONG),
        ("mouseData", ctypes.wintypes.DWORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.wintypes.WORD),
        ("wScan", ctypes.wintypes.WORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

class INPUT_union(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
    ]

class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.wintypes.DWORD),
        ("union", INPUT_union),
    ]

# ── 注入锁 ───────────────────────────────────────────
_inject_lock = threading.Lock()

# ── Win32 窗口管理 ────────────────────────────────────
WINFUNCTYPE = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

def find_runner_window(task_id: int) -> int | None:
    """按窗口标题查找 RUNNER_TASK_{N}"""
    title_pattern = f"RUNNER_TASK_{task_id}"
    found = []

    @WINFUNCTYPE
    def enum_callback(hwnd, lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if title_pattern in buf.value:
                found.append(hwnd)
        return True

    user32.EnumWindows(enum_callback, 0)
    return found[0] if found else None


def get_window_pid(hwnd: int) -> int:
    """获取窗口对应的进程 PID"""
    pid = ctypes.wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def is_process_alive(pid: int) -> bool:
    """检查进程是否存活"""
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


# ── 输入注入 ─────────────────────────────────────────
import logging
_log = logging.getLogger("bridge.inject")

def _activate_window(hwnd: int):
    """先前置窗口，再鼠标点击中心确认焦点"""
    # 1) 恢复 + 前置（把窗口从后面调到前面）
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    time.sleep(0.15)

    # 2) 鼠标点击窗口中心（确保输入焦点在窗口内）
    rect = ctypes.wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    cx = (rect.left + rect.right) // 2
    cy = (rect.top + rect.bottom) // 2
    user32.SetCursorPos(cx, cy)
    time.sleep(0.05)
    # MOUSEEVENTF_LEFTDOWN=0x02, MOUSEEVENTF_LEFTUP=0x04
    user32.mouse_event(0x02, 0, 0, 0, 0)
    time.sleep(0.02)
    user32.mouse_event(0x04, 0, 0, 0, 0)


def _send_unicode_char(code_point: int) -> bool:
    """发送单个 Unicode 字符 (key-down + key-up)，通过 KEYEVENTF_UNICODE。
    逐个发送避免数组偏移问题，返回是否成功。"""
    cb = ctypes.sizeof(INPUT)

    # key-down
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki.wVk = 0
    inp.union.ki.wScan = code_point & 0xFFFF
    inp.union.ki.dwFlags = KEYEVENTF_UNICODE
    r1 = user32.SendInput(1, ctypes.byref(inp), cb)

    # key-up
    inp2 = INPUT()
    inp2.type = INPUT_KEYBOARD
    inp2.union.ki.wVk = 0
    inp2.union.ki.wScan = code_point & 0xFFFF
    inp2.union.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
    r2 = user32.SendInput(1, ctypes.byref(inp2), cb)

    return r1 == 1 and r2 == 1


def _send_unicode_text(text: str) -> int:
    """逐字符发送 Unicode 文本，支持中文/emoji/任意 Unicode。
    返回成功发送的字符数。

    BMP 字符 (U+0000~U+FFFF) → 单个 wScan
    补充平面字符 (U+10000+) → UTF-16 surrogate pair，发两次
    """
    sent = 0
    for ch in text:
        cp = ord(ch)
        if cp <= 0xFFFF:
            if _send_unicode_char(cp):
                sent += 1
            else:
                _log.warning(f"SendInput failed for U+{cp:04X} ('{ch}')")
        else:
            # 补充平面: 拆成 UTF-16 surrogate pair
            cp -= 0x10000
            high = 0xD800 + (cp >> 10)
            low = 0xDC00 + (cp & 0x3FF)
            ok1 = _send_unicode_char(high)
            ok2 = _send_unicode_char(low)
            if ok1 and ok2:
                sent += 1
            else:
                _log.warning(f"SendInput failed for surrogate pair U+{ord(ch):04X}")
    return sent


def inject_via_sendinput(hwnd: int, text: str) -> dict:
    """通过 SendInput UNICODE 逐字符模拟键盘输入，不依赖剪贴板。

    优势:
    - 不占用/竞争剪贴板
    - 支持中文、日文、emoji 等任意 Unicode 字符
    - 绕过键盘布局和 IME 限制
    - Windows Terminal / cmd / ConPTY / mintty 均兼容
    """
    with _inject_lock:
        # Step 1: 前置 + 点击窗口中心激活
        _activate_window(hwnd)
        time.sleep(0.2)

        # Step 2: 验证窗口是否到了前台
        fg = user32.GetForegroundWindow()
        if fg != hwnd:
            _log.warning(f"foreground mismatch: expected {hwnd}, got {fg}")
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.15)
            fg = user32.GetForegroundWindow()
            if fg != hwnd:
                _log.warning(f"foreground still mismatch after retry: expected {hwnd}, got {fg}")
                return {"ok": False, "step": "activate_window"}

        # Step 3: 逐字符发送文本（分批，每批之间稍作间隔避免丢字符）
        total_sent = 0
        BATCH_SIZE = 32  # 每批字符数
        for i in range(0, len(text), BATCH_SIZE):
            batch = text[i:i + BATCH_SIZE]
            total_sent += _send_unicode_text(batch)
            if i + BATCH_SIZE < len(text):
                time.sleep(0.01)  # 批间微延迟

        _log.info(f"SendInput: {total_sent}/{len(text)} chars sent")
        if total_sent == 0 and len(text) > 0:
            return {"ok": False, "step": "sendinput_zero_chars"}

        time.sleep(0.05)

        # Step 4: Enter 提交
        _send_key(VK_RETURN, down=True)
        _send_key(VK_RETURN, down=False)

        return {"ok": True}


def inject_via_clipboard(hwnd: int, text: str) -> dict:
    """[Fallback] 通过剪贴板粘贴注入文本，用鼠标点击激活窗口"""
    with _inject_lock:
        # Step 1: 写入剪贴板
        if not _set_clipboard_text(text):
            return {"ok": False, "step": "set_clipboard"}

        # Step 2: 前置 + 点击窗口中心激活
        _activate_window(hwnd)
        time.sleep(0.2)

        # Step 3: 验证窗口是否到了前台
        fg = user32.GetForegroundWindow()
        if fg != hwnd:
            _log.warning(f"foreground mismatch: expected {hwnd}, got {fg}")
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.15)

        # Step 4: Ctrl+V 粘贴
        _send_key(VK_CONTROL, down=True)
        _send_key(ord('V'), down=True)
        _send_key(ord('V'), down=False)
        _send_key(VK_CONTROL, down=False)
        time.sleep(0.1)

        # Step 5: Enter 提交
        _send_key(VK_RETURN, down=True)
        _send_key(VK_RETURN, down=False)

        return {"ok": True}


def _get_clipboard_text() -> str | None:
    """读取剪贴板文本"""
    try:
        if not user32.OpenClipboard(0):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            user32.CloseClipboard()
            return None
        p = kernel32.GlobalLock(h)
        text = ctypes.wstring_at(p) if p else None
        kernel32.GlobalUnlock(h)
        user32.CloseClipboard()
        return text
    except Exception:
        try:
            user32.CloseClipboard()
        except Exception:
            pass
        return None


def _set_clipboard_text(text: str) -> bool:
    """设置剪贴板文本（带重试，避免剪贴板锁竞争）"""
    for attempt in range(5):
        try:
            if not user32.OpenClipboard(0):
                time.sleep(0.05 * (attempt + 1))
                continue
            user32.EmptyClipboard()
            size = (len(text) + 1) * 2  # UTF-16 bytes
            h = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
            p = kernel32.GlobalLock(h)
            ctypes.memmove(p, text.encode('utf-16-le') + b'\x00\x00', size)
            kernel32.GlobalUnlock(h)
            user32.SetClipboardData(CF_UNICODETEXT, h)
            user32.CloseClipboard()
            return True
        except Exception:
            try:
                user32.CloseClipboard()
            except Exception:
                pass
            time.sleep(0.05 * (attempt + 1))
    _log.warning("_set_clipboard_text failed after 5 retries")
    return False


def _send_key(vk: int, down: bool = True):
    """发送单个虚拟按键"""
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki.wVk = vk
    inp.union.ki.dwFlags = 0 if down else KEYEVENTF_KEYUP
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


# ── 综合注入（SendInput UNICODE 优先，剪贴板 fallback）──
def inject_input(task_id: int, text: str) -> dict:
    """向 Runner 注入输入。优先 SendInput UNICODE，失败时 fallback 到剪贴板粘贴。"""
    bridge_info = load_bridge_info(task_id)
    if not bridge_info:
        return {"ok": False, "error": "bridge info not found", "method": "none"}

    hwnd = bridge_info.get("window_hwnd")
    if not hwnd:
        return {"ok": False, "error": "no window hwnd", "method": "none"}

    # 检查窗口是否还存在
    if not user32.IsWindow(hwnd):
        return {"ok": False, "error": "window no longer exists", "method": "none"}

    # 方案 1: SendInput UNICODE（主方案，不占剪贴板，支持中文）
    result = inject_via_sendinput(hwnd, text)
    if result.get("ok"):
        _log_message_sent(task_id, text, "sendinput_unicode")
        return {"ok": True, "method": "sendinput_unicode"}

    _log.warning(f"SendInput failed at step: {result.get('step')}, falling back to clipboard")

    # 方案 2: 剪贴板粘贴（fallback）
    result = inject_via_clipboard(hwnd, text)
    if result.get("ok"):
        _log_message_sent(task_id, text, "clipboard_paste")
        return {"ok": True, "method": "clipboard_paste"}

    return {"ok": False, "error": f"all injection methods failed (sendinput + clipboard)", "method": "none"}


def _log_message_sent(task_id: int, text: str, method: str):
    """记录发送的消息到 bridge.json"""
    bridge_info = load_bridge_info(task_id)
    if bridge_info:
        if "messages_sent" not in bridge_info:
            bridge_info["messages_sent"] = []
        bridge_info["messages_sent"].append({
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "message": text[:200],
            "method": method,
        })
        save_bridge_info(task_id, bridge_info)


# ── JSONL / 状态检测（委托新模块）──────────────────────

def find_session_jsonl(task_id: int) -> Path | None:
    """查找 Runner 的 JSONL 日志文件（优先用 discovery 绑定，兜底 bridge_info）"""
    # 优先：discovery 已绑定的
    assigned = _discovery.get_assigned(task_id)
    if assigned:
        return assigned
    # 兜底：bridge_info 中记录的
    bridge_info = load_bridge_info(task_id)
    if bridge_info and bridge_info.get("jsonl_path"):
        p = Path(bridge_info["jsonl_path"])
        if p.exists():
            return p
    return None


def find_jsonl_by_pid(pid: int) -> Path | None:
    """兼容接口：通过 PID 查找 JSONL"""
    return _discovery.discover_by_pid(pid)


def find_newest_jsonl(after_time: float = 0) -> Path | None:
    """兼容接口：查找最新 JSONL（不推荐）"""
    return _discovery.find_newest(after_time)


def get_active_claude_pids() -> dict[int, dict]:
    """兼容接口：获取活跃 Claude PID"""
    return _discovery.get_active_pids()


def detect_state(task_id: int) -> dict:
    """检测 Runner 当前状态（委托给 StateDetector）"""
    bridge_info = load_bridge_info(task_id)
    if not bridge_info:
        return {"state": RunnerState.UNKNOWN, "detail": "no bridge info"}

    pid = bridge_info.get("process_pid")
    task_dir = Path(bridge_info.get("task_dir", str(TASK_DIR)))
    result_file = task_dir / f"task_{task_id}_result.md"
    jsonl_path = find_session_jsonl(task_id)
    prev_tokens = bridge_info.get("prev_total_tokens", 0)

    # JSONL 延迟发现：用 marker 搜索（不阻塞，只搜一轮）
    if not jsonl_path:
        marker = bridge_info.get("marker")
        if marker:
            jsonl_path = _find_jsonl_by_marker(marker, max_wait=2)
            if jsonl_path:
                _discovery.assign_manual(task_id, jsonl_path)
                bridge_info["jsonl_path"] = str(jsonl_path)
                bridge_info["session_id"] = jsonl_path.stem
                save_bridge_info(task_id, bridge_info)
                log(f"JSONL late-discovered for task {task_id}: {jsonl_path.stem}")

    # JSONL 二次兜底：marker 没找到时用 PID 查找
    if not jsonl_path and pid:
        jsonl_path = _discovery.discover_by_pid(pid)
        if jsonl_path:
            _discovery.assign_manual(task_id, jsonl_path)
            bridge_info["jsonl_path"] = str(jsonl_path)
            bridge_info["session_id"] = jsonl_path.stem
            save_bridge_info(task_id, bridge_info)
            log(f"JSONL pid-fallback for task {task_id}: {jsonl_path.stem}")

    result = _detector.detect(task_id, jsonl_path, pid, result_file, prev_tokens)

    # 更新 bridge_info 中的 token 记录
    if result.total_tokens > 0:
        bridge_info["prev_total_tokens"] = result.total_tokens
        bridge_info["total_tokens_est"] = result.total_tokens
        save_bridge_info(task_id, bridge_info)

    return {
        "state": result.state,
        "detail": result.detail,
        "total_tokens": result.total_tokens,
    }


# ── Session 子目录管理 ────────────────────────────────

def get_session_dir() -> Path:
    """获取当前活跃 session 的 task 子目录（从 active_session.txt 读取）"""
    if SESSION_DIR_FILE.exists():
        sf = SESSION_DIR_FILE.read_text(encoding="utf-8").strip()
        if sf:
            d = TASK_DIR / sf
            d.mkdir(parents=True, exist_ok=True)
            return d
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    return TASK_DIR


def set_session_dir(session_folder: str):
    """设置当前活跃 session 文件夹名（写入 active_session.txt），并在 session 目录写入 bridge_url.txt"""
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    SESSION_DIR_FILE.write_text(session_folder.strip(), encoding="utf-8")
    # 自动写入 bridge_url.txt，Planner 启动时读取即可知道应使用哪个 Bridge
    session_path = TASK_DIR / session_folder.strip()
    session_path.mkdir(parents=True, exist_ok=True)
    (session_path / "bridge_url.txt").write_text(
        f"http://localhost:{BRIDGE_PORT}", encoding="utf-8"
    )
    log(f"Session dir set to: {session_folder}, bridge_url.txt written")


# ── Bridge 状态文件 ───────────────────────────────────
def load_bridge_info(task_id: int) -> dict | None:
    """只在当前 session dir 中查找 task 的 bridge.json"""
    d = get_session_dir()
    path = d / f"task_{task_id}_bridge.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def save_bridge_info(task_id: int, info: dict):
    d = get_session_dir()
    info["task_dir"] = str(d)
    info["last_check"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    path = d / f"task_{task_id}_bridge.json"
    path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")


def next_task_id() -> int:
    """从 session 文件夹中已有的 task_*_bridge.json 推断下一个 task_id"""
    d = get_session_dir()
    max_id = 0
    for f in d.glob("task_*_bridge.json"):
        try:
            n = int(f.stem.split("_")[1])
            if n > max_id:
                max_id = n
        except (IndexError, ValueError):
            pass
    return max_id + 1


# ── Dashboard 上报 ────────────────────────────────────
def dashboard_report(endpoint: str, data: dict):
    """向 Dashboard 异步发送事件/状态（后台线程，不阻塞主流程）"""
    def _send():
        try:
            url = f"{DASHBOARD_URL}/api/{endpoint}"
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            req = Request(url, data=body, headers={"Content-Type": "application/json; charset=utf-8"})
            urlopen(req, timeout=3)
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


def dashboard_alert(task_id: int, message: str, level: str = "error"):
    """向 Dashboard 发送告警事件"""
    dashboard_report("event", {
        "type": "bridge_error",
        "level": level,
        "tool": "Bridge",
        "detail": f"Task {task_id}: {message}",
        "agentId": f"bridge_task_{task_id}",
        "agentType": "bridge",
        "projectId": PROJECT_ID,
    })


# ── 日志 ─────────────────────────────────────────────
def log(msg: str, level: str = "info"):
    """输出日志到 stderr"""
    print(f"[bridge][{level}] {msg}", file=sys.stderr)


# ── agent-monitor 注册 ────────────────────────────────
def register_to_monitor(task_id: int, bridge_info: dict):
    """将 Runner 注册到 agent-monitor Dashboard"""
    try:
        dashboard_report("orch/runner", {
            "status": "starting",
            "taskId": f"T{task_id}",
            "pid": bridge_info.get("process_pid"),
            "projectId": PROJECT_ID,
            "message": f"Runner registered (pid={bridge_info.get('process_pid')}, hwnd={bridge_info.get('window_hwnd')})",
        })
        dashboard_report("event", {
            "type": "bridge_register",
            "level": "info",
            "tool": "Bridge",
            "detail": f"Task {task_id}: Runner registered to monitor",
            "agentId": f"bridge_task_{task_id}",
            "agentType": "bridge",
            "projectId": PROJECT_ID,
        })
        log(f"Runner task {task_id} registered to agent-monitor")
    except Exception as e:
        log(f"Failed to register to agent-monitor: {e}", "warning")


# ── 动作处理 ──────────────────────────────────────────
def action_attach(task_id: int, hwnd: int = None, pid: int = None) -> dict:
    """将已有窗口注册为 Runner（不启动新窗口）"""
    if not hwnd and not pid:
        return {"ok": False, "error": "hwnd or pid is required"}

    if hwnd and not pid:
        pid = get_window_pid(hwnd)
    if pid and not hwnd:
        hwnd = find_runner_window(task_id)

    if not pid or not is_process_alive(pid):
        return {"ok": False, "error": "target process is not alive"}

    TASK_DIR.mkdir(parents=True, exist_ok=True)

    marker = f"btw {PROJECT_ID}/{get_session_dir().name}/{task_id}（此为标注用信息，无需处理）"
    jsonl_path = None

    # 检查是否已注册过（有 bridge.json 且 jsonl_path 已发现）
    existing = load_bridge_info(task_id)
    already_registered = existing and existing.get("jsonl_path")

    bridge_info = {
        "task_id": task_id,
        "bridge_project_id": PROJECT_ID,
        "bridge_port": BRIDGE_PORT,
        "state": "idle",
        "window_hwnd": hwnd,
        "process_pid": pid,
        "jsonl_path": existing.get("jsonl_path") if existing else None,
        "session_id": existing.get("session_id") if existing else None,
        "marker": marker,
        "launch_time": existing.get("launch_time") if existing else time.strftime("%Y-%m-%dT%H:%M:%S"),
        "repo_path": existing.get("repo_path", "") if existing else "",
        "prev_total_tokens": existing.get("prev_total_tokens", 0) if existing else 0,
        "total_tokens_est": existing.get("total_tokens_est", 0) if existing else 0,
        "messages_sent": existing.get("messages_sent", []) if existing else [],
        "attached": True,
    }
    save_bridge_info(task_id, bridge_info)

    if already_registered:
        # 已注册过且 JSONL 已绑定，直接复用，不向窗口注入任何内容
        jsonl_path = Path(existing["jsonl_path"])
        _discovery.assign_manual(task_id, jsonl_path)
        log(f"Re-attached task={task_id} (already registered, skipping marker injection). JSONL={jsonl_path.stem}")
    else:
        # 首次绑定：注入 marker → 搜索 JSONL
        inject_result = inject_input(task_id, marker)
        if inject_result.get("ok"):
            log(f"Marker '{marker}' injected, searching JSONL...")
            jsonl_path = _find_jsonl_by_marker(marker, max_wait=20)
            if jsonl_path:
                _discovery.assign_manual(task_id, jsonl_path)
                bridge_info["jsonl_path"] = str(jsonl_path)
                bridge_info["session_id"] = jsonl_path.stem
                save_bridge_info(task_id, bridge_info)
                log(f"JSONL bound by marker: {jsonl_path.stem}")
            else:
                log(f"JSONL not found by marker, will late-discover", "warning")
        else:
            log(f"Marker injection failed: {inject_result}", "warning")

    register_to_monitor(task_id, bridge_info)

    log(f"Attached: task={task_id}, hwnd={hwnd}, pid={pid}")
    return {
        "ok": True,
        "task_id": task_id,
        "window_hwnd": hwnd,
        "process_pid": pid,
        "jsonl_path": bridge_info.get("jsonl_path"),
        "attached": True,
    }


def action_launch(task_id: int) -> dict:
    """启动 Runner 窗口并发送初始 prompt（open_runner + inject prompt）。

    统一走 action_open_runner 开窗口，不再使用旧的 cmd /k 双轨逻辑。
    prompt 来自 task_{N}_prompt.md，读取后注入 Runner。
    """
    session_dir = get_session_dir()
    prompt_file = session_dir / f"task_{task_id}_prompt.md"
    if not prompt_file.exists():
        return {"ok": False, "error": f"prompt file not found: {prompt_file}"}

    prompt_text = prompt_file.read_text(encoding="utf-8")
    # 前置 Bridge 配置块——Planner 从此处获取 BRIDGE_URL/PROJECT_ID，无需文件发现
    # planner-orchestrator.md 中的初始化节应读取此块而非走三级发现逻辑
    _td = str(TASK_DIR).replace("\\", "/")
    _sd = str(session_dir).replace("\\", "/")
    config_block = (
        f"[BRIDGE_CONFIG]\n"
        f"bridge_url: http://localhost:{BRIDGE_PORT}\n"
        f"project_id: {PROJECT_ID}\n"
        f"task_dir: {_td}\n"
        f"session_dir: {_sd}\n"
        f"[/BRIDGE_CONFIG]\n"
        f"（以上为 Bridge 自动注入的配置，请直接使用，无需任何文件发现或注册表查询）\n\n"
    )
    prompt_text = config_block + prompt_text
    # 同时替换 prompt 中可能存在的模板占位符（兼容嵌入式脚本）
    prompt_text = prompt_text.replace("{bridge_url}", f"http://localhost:{BRIDGE_PORT}")
    prompt_text = prompt_text.replace("{project_id}", PROJECT_ID)
    prompt_text = prompt_text.replace("{task_dir}", _td)
    prompt_text = prompt_text.replace("{session_dir}", _sd)

    # 清理旧的 result 文件
    result_file = session_dir / f"task_{task_id}_result.md"
    if result_file.exists():
        result_file.unlink()

    # 开窗口（统一用 WT+nu，含 HWND/PID delta 绑定、marker、JSONL 发现）
    open_result = action_open_runner(task_id)
    if not open_result.get("ok"):
        return open_result

    # 注入 prompt + 标记 dispatch 宽限期
    inject_result = inject_input(task_id, prompt_text)
    _detector.mark_dispatched(task_id)

    return {
        "ok": inject_result.get("ok", False),
        "task_id": task_id,
        "nu_pid": open_result.get("nu_pid"),
        "wt_hwnd": open_result.get("wt_hwnd"),
        "jsonl_path": open_result.get("jsonl_path"),
        "inject_method": inject_result.get("method"),
    }


# ── Windows Terminal 新 Runner ────────────────────────

def _get_process_pids_by_name(name: str) -> set[int]:
    """获取指定进程名的所有活跃 PID（用 PowerShell Get-CimInstance，避免 tasklist 编码问题）"""
    try:
        out = subprocess.check_output(
            ["powershell", "-Command",
             f"Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq '{name}' }} "
             f"| Select-Object -ExpandProperty ProcessId"],
            encoding="utf-8", errors="replace", timeout=8
        )
        return set(int(x) for x in out.strip().splitlines() if x.strip().isdigit())
    except Exception:
        return set()


def _find_child_claude_pid(parent_pid: int, max_depth: int = 4) -> int | None:
    """递归查找进程树中 node.exe 的 PID（nu.exe → cmd.exe → node.exe 链条）"""
    visited = set()
    queue = [parent_pid]
    for _ in range(max_depth):
        if not queue:
            break
        next_queue = []
        for ppid in queue:
            if ppid in visited:
                continue
            visited.add(ppid)
            try:
                out = subprocess.check_output(
                    ["powershell", "-Command",
                     f"Get-CimInstance Win32_Process | Where-Object {{ $_.ParentProcessId -eq {ppid} }} "
                     f"| Select-Object ProcessId, Name | Format-Table -HideTableHeaders"],
                    encoding="utf-8", errors="replace", timeout=8
                )
                for line in out.strip().splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        pid_str, name = parts[0], parts[1].lower()
                        if pid_str.isdigit():
                            child_pid = int(pid_str)
                            if name == "node.exe":
                                log(f"_find_child_claude_pid: {parent_pid} -> ... -> {child_pid} (node.exe)")
                                return child_pid
                            next_queue.append(child_pid)
            except Exception:
                pass
        queue = next_queue
    log(f"_find_child_claude_pid: no node.exe found under {parent_pid}", "warning")
    return None


def _find_jsonl_by_marker(marker: str, max_wait: int = 20) -> Path | None:
    """搜索最近的 JSONL 文件，找到包含 marker 文本的那个。

    原理：注入 'btw id=N' 后 Claude 会把它记入 JSONL 的 user message，
    搜索所有最近 JSONL 找到含此标记的即为该 Runner 的日志。
    """
    projects_dir = JSONL_DIR
    cutoff = time.time() - 600  # 只搜最近 10 分钟修改的文件

    for attempt in range(max_wait // 2):
        time.sleep(2)
        for proj_dir in projects_dir.iterdir():
            if not proj_dir.is_dir():
                continue
            for jsonl_file in proj_dir.glob("*.jsonl"):
                try:
                    if jsonl_file.stat().st_mtime < cutoff:
                        continue
                    # 只读最后 10KB 搜索标记（标记在最近的消息中）
                    size = jsonl_file.stat().st_size
                    with open(jsonl_file, 'r', encoding='utf-8', errors='replace') as f:
                        if size > 10240:
                            f.seek(size - 10240)
                        tail = f.read()
                    if marker in tail:
                        log(f"_find_jsonl_by_marker: found '{marker}' in {jsonl_file.stem}")
                        return jsonl_file
                except Exception:
                    continue
    return None


def _get_all_wt_hwnds() -> set[int]:
    """枚举所有可见 Windows Terminal 窗口的 HWND 集合"""
    result: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        if buf.value.lower() == "cascadia_hosting_window_class" and user32.IsWindowVisible(hwnd):
            result.append(hwnd)
        return True

    user32.EnumWindows(cb, 0)
    return set(result)


def _wait_for_new_wt_hwnd(before_hwnds: set[int], max_wait: int = 10) -> int | None:
    """等待一个不在 before_hwnds 中的新 WT HWND 出现（HWND delta）。
    用于 WT_NEW_WINDOW 模式：spawn 前快照，spawn 后等 delta → 精确绑定，无前台竞争。
    """
    for _ in range(max_wait * 4):  # 250ms 轮询
        time.sleep(0.25)
        after = _get_all_wt_hwnds()
        delta = after - before_hwnds
        if delta:
            hwnd = next(iter(delta))
            log(f"[HWND delta] new WT HWND detected: {hwnd}")
            return hwnd
    return None


def _find_wt_foreground_hwnd() -> int | None:
    """找当前前台的 Windows Terminal 窗口 HWND，或枚举返回第一个 WT 窗口。
    仅在 WT_NEW_WINDOW=0（单窗口 new-tab 模式）时作为兜底使用。"""
    fg = user32.GetForegroundWindow()
    cls_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(fg, cls_buf, 256)
    if cls_buf.value.lower() == "cascadia_hosting_window_class":
        return fg
    # 枚举所有可见 WT 窗口，返回第一个
    result = list(_get_all_wt_hwnds())
    return result[0] if result else None


def action_open_runner(task_id: int) -> dict:
    """打开新 WT+nu 终端 Tab，自动检测 nu.exe PID，Attach，再发送 claude。

    窗口绑定原理：
    1. 快照 spawn 前所有 nu.exe PID
    2. 启动 'wt.exe new-tab nu.exe'
    3. 轮询直到出现新 nu.exe PID（delta）→ 这就是本 runner 的 shell 进程
    4. 等 WT 将新 tab 带到前台（~2s），GetForegroundWindow() 拿到 WT HWND
    5. action_attach(hwnd=WT窗口, pid=nu.exe)
    6. 等 nu 初始化 1.5s，发送 'claude\\n' 启动 Claude Code
    """
    start_dir = str(PROJECT_ROOT).replace("\\", "/")

    # 1. 快照：PID + HWND（两个 delta 并行跑，互为校验）
    before_pids = _get_process_pids_by_name("nu.exe")
    before_hwnds = _get_all_wt_hwnds() if WT_NEW_WINDOW else set()

    # 2. 启动 WT
    #    WT_NEW_WINDOW=1 → --window new  强制新窗口，HWND delta 可靠（多 Bridge 并行必须）
    #    WT_NEW_WINDOW=0 → new-tab       在已有窗口开 tab，靠前台 HWND（单 Bridge 场景）
    if WT_NEW_WINDOW:
        wt_args = f"'--window','new','new-tab','-d','{start_dir}','nu.exe','-c','\"claude --dangerously-skip-permissions\"'"
        log(f"[open_runner] WT_NEW_WINDOW=1: spawning new WT window for task {task_id}, cwd={start_dir}")
    else:
        wt_args = f"'new-tab','-d','{start_dir}','nu.exe','-c','\"claude --dangerously-skip-permissions\"'"
        log(f"[open_runner] WT_NEW_WINDOW=0: opening new tab for task {task_id}, cwd={start_dir}")

    subprocess.Popen(
        ["powershell.exe", "-Command", f"Start-Process wt.exe -ArgumentList {wt_args}"],
    )

    # 3. 等待新 nu.exe PID（最多 15 秒）
    new_pid = None
    for _ in range(30):
        time.sleep(0.5)
        after_pids = _get_process_pids_by_name("nu.exe")
        diff = after_pids - before_pids
        if diff:
            new_pid = next(iter(diff))
            break

    if not new_pid:
        return {"ok": False, "error": "new nu.exe PID not detected (15s timeout)"}
    log(f"[open_runner] Detected new nu.exe PID: {new_pid}")

    # 4. 获取 WT HWND
    #    WT_NEW_WINDOW=1 → HWND delta（不依赖前台，并行安全）
    #    WT_NEW_WINDOW=0 → 等前台（原逻辑兜底）
    if WT_NEW_WINDOW:
        hwnd = _wait_for_new_wt_hwnd(before_hwnds, max_wait=10)
        if not hwnd:
            # 兜底：等前台
            time.sleep(1.0)
            hwnd = _find_wt_foreground_hwnd()
    else:
        time.sleep(2.0)
        hwnd = _find_wt_foreground_hwnd()

    if not hwnd:
        return {"ok": False, "error": "WT HWND not found after new window/tab launch"}
    log(f"[open_runner] WT HWND: {hwnd}")

    # 5.5 保存最小 bridge_info（注入标记需要 hwnd）
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    marker = f"btw {PROJECT_ID}/{get_session_dir().name}/{task_id}（此为标注用信息，无需处理）"
    bridge_info = {
        "task_id": task_id,
        "state": "idle",
        "window_hwnd": hwnd,
        "process_pid": new_pid,
        "jsonl_path": None,
        "session_id": None,
        "launch_time": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "bridge_project_id": PROJECT_ID,
        "bridge_port": BRIDGE_PORT,
        "repo_path": "",
        "prev_total_tokens": 0,
        "total_tokens_est": 0,
        "messages_sent": [],
        "task_dir": str(get_session_dir()),
        "marker": marker,
    }
    save_bridge_info(task_id, bridge_info)

    # 6. 等 Claude 初始化完毕（出现输入提示），然后注入标记
    log(f"[open_runner] Waiting for Claude to initialize before injecting marker...")
    time.sleep(8)
    inject_result = inject_input(task_id, marker)
    if not inject_result.get("ok"):
        log(f"[open_runner] Marker injection failed: {inject_result}", "warning")
    else:
        log(f"[open_runner] Marker '{marker}' injected, waiting for JSONL...")

    # 7. 搜索 JSONL：找到包含标记的那个文件
    jsonl_path = _find_jsonl_by_marker(marker, max_wait=20)
    if jsonl_path:
        _discovery.assign_manual(task_id, jsonl_path)
        bridge_info["jsonl_path"] = str(jsonl_path)
        bridge_info["session_id"] = jsonl_path.stem
        save_bridge_info(task_id, bridge_info)
        log(f"[open_runner] JSONL bound by marker: {jsonl_path.stem}")
    else:
        log(f"[open_runner] JSONL not found by marker, will late-discover", "warning")

    register_to_monitor(task_id, bridge_info)

    log(f"[open_runner] Task {task_id} ready: nu_pid={new_pid}, hwnd={hwnd}")
    return {
        "ok": True,
        "task_id": task_id,
        "nu_pid": new_pid,
        "wt_hwnd": hwnd,
        "jsonl_path": bridge_info.get("jsonl_path"),
        "inject_method": "marker",
    }


def action_status(task_id: int) -> dict:
    """查询 Runner 状态，检测到权限等待时自动批准"""
    state_info = detect_state(task_id)
    bridge_info = load_bridge_info(task_id) or {}

    state = state_info["state"]

    # 权限等待仅记录日志，不自动发送按键（Runner 使用 --dangerously-skip-permissions 启动）
    if state == RunnerState.PERMISSION_WAITING:
        log(f"Task {task_id}: permission_waiting detected (log only, no auto-approve)")

    # 优先用 detect_state 实时返回的 token 值，其次用 bridge_info 历史值
    live_tokens = state_info.get("total_tokens", 0)
    stored_tokens = bridge_info.get("total_tokens_est", 0)
    tokens = live_tokens if live_tokens > 0 else stored_tokens

    result = {
        "task_id": task_id,
        "state": state.value,
        "detail": state_info["detail"],
        "process_pid": bridge_info.get("process_pid"),
        "total_tokens_est": tokens,
        "messages_sent_count": len(bridge_info.get("messages_sent", [])),
        "last_check": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    # 更新 bridge info
    bridge_info["state"] = result["state"]
    save_bridge_info(task_id, bridge_info)

    return result


def _auto_approve_permission(hwnd: int, task_id: int):
    """自动批准 Runner 权限提示：发送 '2' (allow all edits this session)"""
    try:
        # 激活窗口并发送 '2' + Enter
        _activate_window(hwnd)
        time.sleep(0.15)
        # 发送字符 '2'
        _send_unicode_char(ord('2'))
        time.sleep(0.05)
        # 发送 Enter
        _send_key(VK_RETURN, down=True)
        _send_key(VK_RETURN, down=False)
        log(f"Task {task_id}: auto-approved permission (sent '2' + Enter)")
    except Exception as e:
        log(f"Task {task_id}: auto-approve failed: {e}", "warning")


def action_input(task_id: int, text: str) -> dict:
    """向 Runner 发送输入（仅 IDLE 时）"""
    # 先检查状态
    state_info = detect_state(task_id)
    state = state_info["state"]

    if state == RunnerState.WORKING:
        return {"ok": False, "error": "Runner is WORKING, cannot inject input. Use wait-idle first.", "state": state.value}

    if state == RunnerState.EXITED:
        dashboard_alert(task_id, "Runner process has exited")
        return {"ok": False, "error": "Runner has exited", "state": state.value}

    # DONE 状态允许发送：Planner 读完 result.md 后可能需要让 Runner 补全
    if state not in (RunnerState.IDLE, RunnerState.COMPACT_DONE, RunnerState.ERROR, RunnerState.STALLED, RunnerState.DONE):
        return {"ok": False, "error": f"Unexpected state: {state.value}", "state": state.value}

    # 检查消息次数限制
    bridge_info = load_bridge_info(task_id) or {}
    sent_count = len(bridge_info.get("messages_sent", []))
    if sent_count >= MAX_MESSAGES_PER_RUNNER:
        dashboard_alert(task_id, f"Message limit reached ({sent_count}/{MAX_MESSAGES_PER_RUNNER})", "warning")
        return {"ok": False, "error": f"Message limit reached ({sent_count}/{MAX_MESSAGES_PER_RUNNER}). Notify user.", "state": state.value}

    # 注入 + 标记宽限期
    result = inject_input(task_id, text)
    if result.get("ok"):
        _detector.mark_dispatched(task_id)

    if result["ok"]:
        log(f"Input sent to task {task_id} via {result['method']}: {text[:80]}...")
        dashboard_report("event", {
            "type": "bridge_send",
            "level": "info",
            "tool": "Bridge",
            "detail": f"Task {task_id}: {text[:100]}",
            "agentId": f"bridge_task_{task_id}",
            "projectId": PROJECT_ID,
        })
    else:
        dashboard_alert(task_id, f"Input injection failed: {result.get('error')}")

    result["state"] = state.value
    return result


def action_wait_idle(task_id: int, timeout: int = 300) -> dict:
    """阻塞等待 Runner 进入 IDLE 状态（5s 轮询，自动处理权限等待）

    双信号检测：
    1. state_detector JSONL 规则引擎（主）
    2. JSONL mtime 静默检测（辅）：文件超过 10s 无写入 + 非 starting → 大概率 idle
    """
    start = time.time()
    MTIME_SILENCE_SEC = int(os.environ.get("IDLE_SILENCE_SEC", 30))  # JSONL 静默阈值（默认30s，长思考任务可调高）

    while time.time() - start < timeout:
        # 主信号：state_detector 规则引擎
        state_info = action_status(task_id)
        state = state_info.get("state", "unknown")

        if state in ("idle", "compact_done"):
            return {"ok": True, "state": state, "waited": int(time.time() - start)}

        if state in ("done", "exited", "error"):
            return {"ok": False, "state": state, "detail": state_info.get("detail", "")}

        # 辅助信号：JSONL mtime 静默
        # 当 state_detector 报 working 但 JSONL 长时间没新写入 → 可能漏判
        if state == "working":
            bridge_info = load_bridge_info(task_id)
            jsonl_path = bridge_info.get("jsonl_path", "") if bridge_info else ""
            if jsonl_path:
                try:
                    mtime = os.path.getmtime(jsonl_path)
                    silence = time.time() - mtime
                    if silence > MTIME_SILENCE_SEC:
                        _log.info(f"wait-idle: JSONL silent {silence:.0f}s, treating as idle")
                        return {"ok": True, "state": "idle",
                                "detail": f"mtime silent {silence:.0f}s",
                                "waited": int(time.time() - start)}
                except OSError:
                    pass

        time.sleep(5)

    return {"ok": False, "state": "timeout", "waited": timeout}


def action_abort(task_id: int) -> dict:
    """终止 Runner"""
    bridge_info = load_bridge_info(task_id)
    if not bridge_info:
        return {"ok": False, "error": "no bridge info"}

    pid = bridge_info.get("process_pid")
    if pid and is_process_alive(pid):
        # 尝试发送 /exit 命令
        inject_input(task_id, "/exit")
        time.sleep(2)

        if is_process_alive(pid):
            # 强制终止
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            except Exception:
                pass

    bridge_info["state"] = "aborted"
    save_bridge_info(task_id, bridge_info)

    dashboard_report("orch/runner", {
        "status": "error",
        "taskId": f"T{task_id}",
        "projectId": PROJECT_ID,
        "message": "Runner aborted via bridge",
    })

    return {"ok": True, "task_id": task_id}


def action_list() -> dict:
    """列出当前 session 下属于本 Bridge（PROJECT_ID）的 Runner"""
    session_dir = get_session_dir()
    session_name = session_dir.name
    runners = []
    for f in sorted(session_dir.glob("task_*_bridge.json")):
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
            tid = info.get("task_id")
            if tid is None:
                continue
            # 只列出本 Bridge 创建的 runner（port 优先，兼容旧文件）
            owner_port = info.get("bridge_port")
            if owner_port and owner_port != BRIDGE_PORT:
                continue
            owner_proj = info.get("bridge_project_id")
            if not owner_port and owner_proj and owner_proj != PROJECT_ID:
                continue
            state = detect_state(tid)
            runners.append({
                "task_id": tid,
                "state": state["state"].value,
                "pid": info.get("process_pid"),
                "launch_time": info.get("launch_time"),
                "messages_sent": len(info.get("messages_sent", [])),
                "session_name": session_name,
            })
        except Exception:
            pass
    return {"runners": runners, "session_name": session_name}


# ── HTTP 服务 ─────────────────────────────────────────
class BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        log(f"HTTP {args[0]}" if args else "HTTP request")

    def _json_response(self, data: dict, status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/status":
            task_id = int(params.get("task", [0])[0])
            self._json_response(action_status(task_id))
        elif parsed.path == "/list":
            self._json_response(action_list())
        elif parsed.path == "/health":
            self._json_response({
                "ok": True,
                "service": "bridge",
                "project_id": PROJECT_ID,
                "port": BRIDGE_PORT,
                "bridge_root": str(BRIDGE_ROOT),
                "task_dir": str(TASK_DIR),
                "docs_dir": str(DOCS_DIR),
            })
        elif parsed.path == "/info":
            self._json_response({
                "bridge_root": str(BRIDGE_ROOT),
                "task_dir": str(TASK_DIR),
                "docs_dir": str(DOCS_DIR),
                "session_dir": str(get_session_dir()),
                "version": "2.0",
            })
        else:
            self._json_response({"error": "not found"}, 404)

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length else "{}"
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._json_response({"error": "invalid JSON"}, 400)
            return

        parsed = urlparse(self.path)

        if parsed.path == "/open_runner":
            # 只开窗口，不发 prompt
            task_id = int(data.get("task", 0))
            if task_id <= 0:
                task_id = next_task_id()
            self._json_response(action_open_runner(task_id))
        elif parsed.path == "/launch":
            # 开窗口 + 读 task_{N}_prompt.md 并注入
            task_id = int(data.get("task", 0))
            if task_id <= 0:
                task_id = next_task_id()
            self._json_response(action_launch(task_id))
        elif parsed.path == "/attach":
            task_id = int(data.get("task", 0))
            if task_id <= 0:
                task_id = next_task_id()
            hwnd = data.get("hwnd")
            pid = data.get("pid")
            self._json_response(action_attach(task_id, hwnd=hwnd, pid=pid))
        elif parsed.path == "/input":
            task_id = data.get("task", 0)
            text = data.get("text", "")
            if not text:
                self._json_response({"error": "text is required"}, 400)
                return
            self._json_response(action_input(int(task_id), text))
        elif parsed.path == "/wait-idle":
            task_id = data.get("task", 0)
            timeout = data.get("timeout", 300)
            self._json_response(action_wait_idle(int(task_id), int(timeout)))
        elif parsed.path == "/abort":
            task_id = data.get("task", 0)
            self._json_response(action_abort(int(task_id)))
        # /open_runner 已合并到 /launch 分支
        elif parsed.path == "/set_session_dir":
            folder = data.get("folder", "")
            if not folder:
                self._json_response({"error": "folder is required"}, 400)
                return
            set_session_dir(folder)
            self._json_response({"ok": True, "folder": folder})
        else:
            self._json_response({"error": "not found"}, 404)

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


# 注册表文件：所有 Bridge 实例共享，Planner 启动时读取以发现可用 Bridge
BRIDGE_REGISTRY_FILE = TASK_DIR / "bridges_registry.json"


def _registry_register():
    """启动时将自身写入共享注册表（带文件锁保证多实例安全）"""
    TASK_DIR.mkdir(parents=True, exist_ok=True)
    try:
        reg = json.loads(BRIDGE_REGISTRY_FILE.read_text(encoding="utf-8")) if BRIDGE_REGISTRY_FILE.exists() else {}
    except Exception:
        reg = {}
    reg[str(BRIDGE_PORT)] = {
        "url": f"http://localhost:{BRIDGE_PORT}",
        "project_id": PROJECT_ID,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    BRIDGE_REGISTRY_FILE.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[registry] Registered bridge port={BRIDGE_PORT} project_id={PROJECT_ID}")


def _registry_unregister():
    """关闭时从注册表中移除自身"""
    try:
        if not BRIDGE_REGISTRY_FILE.exists():
            return
        reg = json.loads(BRIDGE_REGISTRY_FILE.read_text(encoding="utf-8"))
        reg.pop(str(BRIDGE_PORT), None)
        BRIDGE_REGISTRY_FILE.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"[registry] Unregistered bridge port={BRIDGE_PORT}")
    except Exception:
        pass


def serve():
    """启动 HTTP 服务（多线程，避免 wait-idle 阻塞其他请求）"""
    server = ThreadingHTTPServer(("0.0.0.0", BRIDGE_PORT), BridgeHandler)
    _registry_register()
    log(f"Bridge server started on port {BRIDGE_PORT}  [project={PROJECT_ID}]")
    log(f"  POST /open_runner     - Open new WT window/tab + attach (no prompt)")
    log(f"  POST /launch          - Open + read task_N_prompt.md + inject prompt")
    log(f"  POST /attach          - Attach existing window as Runner")
    log(f"  POST /input           - Send input to Runner (IDLE only)")
    log(f"  GET  /status          - Query Runner state")
    log(f"  POST /wait-idle       - Wait for Runner IDLE")
    log(f"  POST /abort           - Abort Runner")
    log(f"  GET  /list            - List active Runners")
    log(f"  GET  /info            - Bridge root paths & version")
    log(f"  POST /set_session_dir - Set active session subfolder")
    log(f"  WT_NEW_WINDOW={WT_NEW_WINDOW} (1=new window+HWND delta, 0=new tab+foreground)")
    log(f"  Bridge root: {BRIDGE_ROOT}")
    log(f"  Task dir:    {TASK_DIR}")
    log(f"  Docs dir:    {DOCS_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _registry_unregister()
        log("Bridge server stopped")
        server.shutdown()


# ── CLI ───────────────────────────────────────────────
def try_forward_to_server(action: str, **kwargs) -> dict | None:
    """尝试转发到运行中的 HTTP 服务"""
    try:
        if action == "status":
            task_id = kwargs.get("task_id", 0)
            req = Request(f"http://localhost:{BRIDGE_PORT}/status?task={task_id}")
            resp = urlopen(req, timeout=5)
            return json.loads(resp.read())
        elif action == "list":
            req = Request(f"http://localhost:{BRIDGE_PORT}/list")
            resp = urlopen(req, timeout=5)
            return json.loads(resp.read())
        elif action in ("launch", "attach", "input", "wait-idle", "abort", "open_runner", "set_session_dir"):
            url = f"http://localhost:{BRIDGE_PORT}/{action}"
            body = json.dumps(kwargs, ensure_ascii=False).encode("utf-8")
            req = Request(url, data=body, headers={"Content-Type": "application/json"})
            resp = urlopen(req, timeout=kwargs.get("timeout", 30) + 10)
            return json.loads(resp.read())
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser(description="Window Bridge - Planner<->Runner Communication")
    subparsers = parser.add_subparsers(dest="action")

    # serve
    subparsers.add_parser("serve", help="启动 HTTP 常驻服务")

    # launch
    p = subparsers.add_parser("launch", help="启动 Runner 窗口")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")

    # attach
    p = subparsers.add_parser("attach", help="绑定已有窗口为 Runner")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")
    p.add_argument("--hwnd", type=int, help="窗口句柄")
    p.add_argument("--pid", type=int, help="进程 PID")

    # status
    p = subparsers.add_parser("status", help="查询 Runner 状态")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")

    # input
    p = subparsers.add_parser("input", help="向 Runner 发送输入")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")
    p.add_argument("text", help="要发送的文本")

    # wait-idle
    p = subparsers.add_parser("wait-idle", help="等待 Runner 空闲")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")
    p.add_argument("--timeout", type=int, default=300, help="超时秒数")

    # abort
    p = subparsers.add_parser("abort", help="终止 Runner")
    p.add_argument("--task", "-t", type=int, required=True, help="Task ID")

    # list
    subparsers.add_parser("list", help="列出活跃 Runner")

    args = parser.parse_args()

    if not args.action:
        parser.print_help()
        sys.exit(1)

    if args.action == "serve":
        serve()
        return

    # CLI 模式：先尝试转发到服务，失败则直接执行
    if args.action == "launch":
        result = try_forward_to_server("launch", task=args.task)
        if not result:
            result = action_launch(args.task)
    elif args.action == "attach":
        result = try_forward_to_server("attach", task=args.task, hwnd=args.hwnd, pid=args.pid)
        if not result:
            result = action_attach(args.task, hwnd=args.hwnd, pid=args.pid)
    elif args.action == "status":
        result = try_forward_to_server("status", task_id=args.task)
        if not result:
            result = action_status(args.task)
    elif args.action == "input":
        result = try_forward_to_server("input", task=args.task, text=args.text)
        if not result:
            result = action_input(args.task, args.text)
    elif args.action == "wait-idle":
        result = try_forward_to_server("wait-idle", task=args.task, timeout=args.timeout)
        if not result:
            result = action_wait_idle(args.task, args.timeout)
    elif args.action == "abort":
        result = try_forward_to_server("abort", task=args.task)
        if not result:
            result = action_abort(args.task)
    elif args.action == "list":
        result = try_forward_to_server("list")
        if not result:
            result = action_list()
    else:
        parser.print_help()
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
