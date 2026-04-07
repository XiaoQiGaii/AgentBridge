#!/usr/bin/env python3
"""
Window Bridge GUI - Planner<->Runner 可视化控制台

双击启动，提供:
- 选中已有窗口作为 Runner
- 创建新 Runner 窗口
- 实时状态监控 + JSONL 日志流
- 输入指令注入
- 后台 HTTP 服务 (port 3121)
"""

import os
import sys
import subprocess
from pathlib import Path

# ── 早期配置读取（在 WT 重启判断之前）──────────────────
def _load_early_config() -> dict:
    """极早期读取 bridge_config.json，仅用 stdlib，不依赖任何重型 import。"""
    import json as _json
    try:
        if getattr(sys, "frozen", False):
            _cfg = Path(sys.executable).parent / "bridge_config.json"
        else:
            _cfg = Path(__file__).parent / "bridge_config.json"
        if _cfg.exists():
            return _json.load(open(_cfg, encoding="utf-8"))
    except Exception:
        pass
    return {}

_EARLY_CONFIG = _load_early_config()

# ── 早期 WT 检测（在所有重型 import 之前）────────────────
def _early_wt_check() -> bool:
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        for _ in range(5):
            parent = proc.parent()
            if parent is None:
                break
            if parent.name().lower() in ("openconsole.exe", "windowsterminal.exe"):
                return True
            proc = parent
    except Exception:
        pass
    return False

# show_console=false 时跳过 WT 重启，直接隐藏控制台即可
if _EARLY_CONFIG.get("show_console", False) and not _early_wt_check():
    try:
        exe = sys.executable
        subprocess.Popen(["wt", "nt", "--title", "Bridge", "--", exe] + sys.argv[1:], shell=False)
        sys.exit(0)
    except FileNotFoundError:
        pass  # wt.exe 不存在则跳过，继续正常启动

# ── 重型 import（只有在 WT 内才执行）────────────────────
import tkinter as tk
from tkinter import ttk, scrolledtext, filedialog, messagebox
import threading
import json
import time
import ctypes
import ctypes.wintypes

# 确保能 import bridge 核心模块
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

import bridge

# ── 多语言支持 ─────────────────────────────────────────
_CONFIG_FILE = SCRIPT_DIR / "bridge_config.json" if 'SCRIPT_DIR' in dir() else Path(__file__).parent / "bridge_config.json"

def _load_gui_config() -> dict:
    try:
        # frozen (PyInstaller): __file__ 指向 _MEIPASS 临时目录，需用 exe 所在目录
        if getattr(sys, "frozen", False):
            cfg_path = Path(sys.executable).parent / "bridge_config.json"
        else:
            cfg_path = Path(__file__).parent / "bridge_config.json"
        if cfg_path.exists():
            return json.load(open(cfg_path, encoding="utf-8"))
    except Exception:
        pass
    return {"language": "zh", "runner_shell": "wt_nu"}

_GUI_CONFIG = _load_gui_config()
_LANG = _GUI_CONFIG.get("language", "zh")

_STRINGS = {
    # 面板标题
    "select_window":      {"zh": "选择窗口",          "en": "Select Window"},
    "create_runner":      {"zh": "创建 Runner",        "en": "Create Runner"},
    "active_runners":     {"zh": "活跃 Runners",       "en": "Active Runners"},
    "runner_status":      {"zh": "Runner 状态",        "en": "Runner Status"},
    "task_files":         {"zh": "任务文件",            "en": "Task Files"},
    "send_input":         {"zh": "发送输入 (IDLE/DONE)","en": "Send Input (IDLE/DONE)"},
    "live_log":           {"zh": "实时日志",            "en": "Live Log"},
    # 按钮
    "refresh":            {"zh": "刷新",               "en": "Refresh"},
    "attach":             {"zh": "绑定",               "en": "Attach"},
    "browse":             {"zh": "浏览...",             "en": "Browse..."},
    "create":             {"zh": "创建",               "en": "Create"},
    "set":                {"zh": "设置",               "en": "Set"},
    "new_runner":         {"zh": "新建 Runner (WT+nu)", "en": "New Runner (WT+nu)"},
    "open":               {"zh": "打开",               "en": "Open"},
    "open_dir":           {"zh": "打开目录",            "en": "Open Dir"},
    "send":               {"zh": "发送",               "en": "Send"},
    "clear":              {"zh": "清空",               "en": "Clear"},
    # 字段标签
    "directory":          {"zh": "目录:",              "en": "Directory:"},
    "task_id":            {"zh": "Task ID:",           "en": "Task ID:"},
    "session_folder":     {"zh": "Session 文件夹:",    "en": "Session Folder:"},
    # 状态
    "bridge_starting":    {"zh": "Bridge: 启动中...",  "en": "Bridge: Starting..."},
    "bridge_online":      {"zh": "Bridge: 在线",       "en": "Bridge: Online"},
    "bridge_offline":     {"zh": "Bridge: 离线",       "en": "Bridge: Offline"},
    "dashboard_checking": {"zh": "Dashboard: 检查中...","en": "Dashboard: Checking..."},
    "dashboard_online":   {"zh": "Dashboard: 在线",    "en": "Dashboard: Online"},
    "dashboard_offline":  {"zh": "Dashboard: 离线",    "en": "Dashboard: Offline"},
    "state_unknown":      {"zh": "Status: --",          "en": "State: --"},
    "pid_unknown":        {"zh": "PID: --",            "en": "PID: --"},
    "session_unknown":    {"zh": "Session: --",        "en": "Session: --"},
    "tokens_unknown":     {"zh": "Tokens: --",         "en": "Tokens: --"},
    "msgs_default":       {"zh": "消息: 0/10",         "en": "Messages: 0/10"},
    # 启动弹窗
    "startup_title":      {"zh": "Bridge 启动配置",    "en": "Bridge Startup Config"},
    "port_label":         {"zh": "端口:",              "en": "Port:"},
    "project_id_label":   {"zh": "项目 ID:",           "en": "Project ID:"},
    "project_root_label": {"zh": "项目根目录:",         "en": "Project Root:"},
    "browse":             {"zh": "浏览",               "en": "Browse"},
    "launch":             {"zh": "启动",               "en": "Launch"},
    "cancel":             {"zh": "取消",               "en": "Cancel"},
    # 错误提示
    "port_error_title":   {"zh": "端口错误",           "en": "Port Error"},
    "port_error_msg":     {"zh": "端口必须是数字，当前值: {}", "en": "Port must be a number, got: {}"},
    "port_busy_title":    {"zh": "端口已被占用",        "en": "Port In Use"},
    "port_busy_msg":      {"zh": "端口 {} 已被占用，请换一个端口再启动。", "en": "Port {} is already in use. Please choose another port."},
    "clean_session_label": {"zh": "清除该端口的旧任务记录", "en": "Clear old task records for this port"},
    # 动态状态标签
    "state_value":        {"zh": "Status: {}",          "en": "State: {}"},
    "task_pid":           {"zh": "Task {}  PID: {}",   "en": "Task {}  PID: {}"},
    "window_title":       {"zh": "窗口: {}",           "en": "Window: {}"},
    "session_id":         {"zh": "Session: {}...",     "en": "Session: {}..."},
    "tokens_value":       {"zh": "Tokens: {}",         "en": "Tokens: {}"},
    "msgs_value":         {"zh": "消息: {}/10",        "en": "Messages: {}/10"},
    "bridge_running":     {"zh": "Bridge: 运行中 (:{})", "en": "Bridge: Running (:{})" },
}

def T(key: str, *args) -> str:
    entry = _STRINGS.get(key, {})
    s = entry.get(_LANG) or entry.get("zh") or key
    return s.format(*args) if args else s

# ── 配置（从 bridge 模块继承，保持一致） ──────────────
PROJECT_ROOT = bridge.PROJECT_ROOT
PRESET_DIRS = bridge.REPO_MAP
TASK_DIR = bridge.TASK_DIR
DOCS_DIR = bridge.DOCS_DIR


def _get_descendant_pids(root_pid: int) -> set[int]:
    """获取 root_pid 的所有子孙进程 PID（用于在 WT 进程树中找 Claude 子进程）"""
    try:
        out = subprocess.check_output(
            ["powershell", "-Command",
             f"function Get-Descendants($id) {{"
             f"  $cs = Get-WmiObject Win32_Process | Where-Object ParentProcessId -eq $id;"
             f"  foreach ($c in $cs) {{ $c.ProcessId; Get-Descendants $c.ProcessId }}"
             f"}}; Get-Descendants {root_pid}"],
            encoding="utf-8", errors="replace", timeout=8
        )
        return set(int(x) for x in out.strip().splitlines() if x.strip().isdigit())
    except Exception:
        return set()


# ── 窗口枚举 ─────────────────────────────────────────
user32 = ctypes.windll.user32
WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)


def enum_visible_windows() -> list[dict]:
    """列出所有可见的带标题窗口，附带窗口类名"""
    windows = []

    @WNDENUMPROC
    def callback(hwnd, lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if title and len(title) > 1:
                    pid = ctypes.wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    # 获取窗口类名
                    cls_buf = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(hwnd, cls_buf, 256)
                    windows.append({
                        "hwnd": hwnd,
                        "pid": pid.value,
                        "title": title,
                        "class": cls_buf.value,
                    })
        return True

    user32.EnumWindows(callback, 0)
    return windows


def get_window_title(hwnd: int) -> str:
    """通过 HWND 获取窗口标题，失败返回空串"""
    try:
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value.strip()
    except Exception:
        pass
    return ""


# 终端窗口类名
TERMINAL_CLASSES = {
    "cascadia_hosting_window_class",  # Windows Terminal
    "consolewindowclass",             # cmd.exe / conhost
    "mintty",                         # Git Bash / mintty
    "virtualconsoleclass",            # ConEmu
    "afeclass",                       # Alacritty (some builds)
}


# ── 颜色 ─────────────────────────────────────────────
STATE_COLORS = {
    "idle": "#4CAF50",
    "working": "#2196F3",
    "starting": "#FF9800",
    "asking": "#FF9800",
    "permission_waiting": "#FF5722",
    "compact_done": "#9C27B0",
    "error": "#f44336",
    "stalled": "#f44336",
    "done": "#4CAF50",
    "exited": "#9E9E9E",
    "unknown": "#9E9E9E",
}


# ── GUI 应用 ──────────────────────────────────────────
class BridgeApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(f"ClaudeCode Bridge [{bridge.PROJECT_ID}] :{bridge.BRIDGE_PORT}")
        self.root.geometry("960x640")
        self.root.minsize(800, 500)

        # 当前选中的 runner
        self.current_task_id = tk.IntVar(value=1)
        self.session_folder = tk.StringVar(value="")
        self.current_runner = None  # bridge_info dict
        self._tid_to_local = {}    # real task_id -> 本地显示序号（每次刷新重建）
        self.jsonl_offset = 0  # JSONL 读取偏移

        # 状态缓存（避免频繁 JSONL 解析）
        self._state_cache = {}       # {task_id: state_info}
        self._state_cache_time = {}  # {task_id: timestamp}
        self._STATE_CACHE_TTL = 2.0  # 缓存有效期 2 秒

        # 后台线程控制
        self.running = True
        self.http_thread = None
        self.monitor_thread = None

        self._build_ui()
        self._start_http_server()
        self._start_monitor()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self):
        # ── 状态栏 ──
        status_frame = ttk.Frame(self.root)
        status_frame.pack(side=tk.BOTTOM, fill=tk.X, padx=5, pady=2)

        self.lbl_bridge_status = ttk.Label(status_frame, text=T("bridge_starting"))
        self.lbl_bridge_status.pack(side=tk.LEFT, padx=10)

        self.lbl_dashboard_status = ttk.Label(status_frame, text=T("dashboard_checking"))
        self.lbl_dashboard_status.pack(side=tk.LEFT, padx=10)

        # ── 主分割 ──
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        # ── 左侧面板 ──
        left = ttk.Frame(paned, width=280)
        paned.add(left, weight=0)

        # 选中窗口
        lf1 = ttk.LabelFrame(left, text=T("select_window"), padding=5)
        lf1.pack(fill=tk.X, padx=5, pady=5)

        self.cmb_windows = ttk.Combobox(lf1, state="readonly", width=32)
        self.cmb_windows.pack(fill=tk.X, pady=2)

        btn_frame1 = ttk.Frame(lf1)
        btn_frame1.pack(fill=tk.X, pady=2)
        ttk.Button(btn_frame1, text=T("refresh"), command=self._refresh_windows).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_frame1, text=T("attach"), command=self._attach_window).pack(side=tk.LEFT, padx=2)

        # 创建 Runner
        lf2 = ttk.LabelFrame(left, text=T("create_runner"), padding=5)
        lf2.pack(fill=tk.X, padx=5, pady=5)

        ttk.Label(lf2, text=T("directory")).pack(anchor=tk.W)
        self.lst_dirs = tk.Listbox(lf2, height=4, selectmode=tk.SINGLE)
        for name, path in PRESET_DIRS.items():
            self.lst_dirs.insert(tk.END, f"{name} -> {path}")
        self.lst_dirs.pack(fill=tk.X, pady=2)

        btn_frame2 = ttk.Frame(lf2)
        btn_frame2.pack(fill=tk.X, pady=2)
        ttk.Button(btn_frame2, text=T("browse"), command=self._browse_dir).pack(side=tk.LEFT, padx=2)
        ttk.Button(btn_frame2, text=T("create"), command=self._create_runner).pack(side=tk.LEFT, padx=2)

        ttk.Label(lf2, text=T("task_id")).pack(anchor=tk.W)
        self.spn_task_id = ttk.Spinbox(lf2, from_=1, to=99, textvariable=self.current_task_id, width=6)
        self.spn_task_id.pack(anchor=tk.W, pady=2)

        ttk.Separator(lf2, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=4)
        ttk.Label(lf2, text=T("session_folder")).pack(anchor=tk.W)
        sf_row = ttk.Frame(lf2)
        sf_row.pack(fill=tk.X, pady=2)
        ttk.Entry(sf_row, textvariable=self.session_folder, width=18).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(sf_row, text=T("set"), command=self._save_session_folder, width=4).pack(side=tk.LEFT, padx=2)

        ttk.Button(lf2, text=T("new_runner"), command=self._new_runner_wt).pack(fill=tk.X, pady=(4, 0))

        # 活跃 Runner 列表
        lf3 = ttk.LabelFrame(left, text=T("active_runners"), padding=5)
        lf3.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self.lst_runners = tk.Listbox(lf3, height=6, selectmode=tk.SINGLE)
        self.lst_runners.pack(fill=tk.BOTH, expand=True)
        self.lst_runners.bind("<<ListboxSelect>>", self._on_runner_select)

        # ── 右侧面板 ──
        right = ttk.Frame(paned)
        paned.add(right, weight=1)

        # 状态区
        status_panel = ttk.LabelFrame(right, text=T("runner_status"), padding=5)
        status_panel.pack(fill=tk.X, padx=5, pady=5)

        row1 = ttk.Frame(status_panel)
        row1.pack(fill=tk.X)
        self.lbl_state = ttk.Label(row1, text=T("state_unknown"), font=("Consolas", 13, "bold"))
        self.lbl_state.pack(side=tk.LEFT, padx=5)
        self.lbl_pid = ttk.Label(row1, text=T("pid_unknown"))
        self.lbl_pid.pack(side=tk.LEFT, padx=15)

        row2 = ttk.Frame(status_panel)
        row2.pack(fill=tk.X)
        self.lbl_session = ttk.Label(row2, text=T("session_unknown"))
        self.lbl_session.pack(side=tk.LEFT, padx=5)
        self.lbl_tokens = ttk.Label(row2, text=T("tokens_unknown"))
        self.lbl_tokens.pack(side=tk.LEFT, padx=15)

        # 文件目录区
        files_panel = ttk.LabelFrame(right, text=T("task_files"), padding=5)
        files_panel.pack(fill=tk.X, padx=5, pady=5)

        self.lst_files = tk.Listbox(files_panel, height=5, selectmode=tk.SINGLE,
                                     font=("Consolas", 10), bg="#2d2d2d", fg="#d4d4d4",
                                     selectbackground="#264F78")
        self.lst_files.pack(fill=tk.X, expand=True, side=tk.LEFT, padx=(0, 5))
        self.lst_files.bind("<Double-Button-1>", self._open_selected_file)

        files_btn_frame = ttk.Frame(files_panel)
        files_btn_frame.pack(side=tk.RIGHT, fill=tk.Y)
        ttk.Button(files_btn_frame, text=T("open"), command=self._open_selected_file, width=8).pack(pady=2)
        ttk.Button(files_btn_frame, text=T("refresh"), command=self._refresh_file_list, width=8).pack(pady=2)
        ttk.Button(files_btn_frame, text=T("open_dir"), command=self._open_task_dir, width=8).pack(pady=2)

        # 输入区
        input_panel = ttk.LabelFrame(right, text=T("send_input"), padding=5)
        input_panel.pack(fill=tk.X, padx=5, pady=5)

        input_row = ttk.Frame(input_panel)
        input_row.pack(fill=tk.X)
        self.txt_input = ttk.Entry(input_row)
        self.txt_input.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))
        self.txt_input.bind("<Return>", lambda e: self._send_input())
        self.btn_send = ttk.Button(input_row, text=T("send"), command=self._send_input)
        self.btn_send.pack(side=tk.RIGHT, padx=(2, 0))
        self.btn_clear_session = ttk.Button(input_row, text="/clear", command=self._clear_session)
        self.btn_clear_session.pack(side=tk.RIGHT, padx=(2, 0))

        # 日志区
        log_header = ttk.Frame(right)
        log_header.pack(fill=tk.X, padx=5, pady=(5, 0))
        ttk.Label(log_header, text=T("live_log"), font=("", 10, "bold")).pack(side=tk.LEFT)
        ttk.Button(log_header, text=T("refresh"), command=self._manual_refresh_log, width=8).pack(side=tk.RIGHT, padx=2)
        ttk.Button(log_header, text=T("clear"), command=self._clear_log, width=8).pack(side=tk.RIGHT, padx=2)

        log_panel = ttk.Frame(right)
        log_panel.pack(fill=tk.BOTH, expand=True, padx=5, pady=(2, 5))

        self.txt_log = scrolledtext.ScrolledText(
            log_panel, wrap=tk.WORD, font=("Consolas", 10),
            bg="#1e1e1e", fg="#d4d4d4", insertbackground="#d4d4d4",
            state=tk.DISABLED
        )
        self.txt_log.pack(fill=tk.BOTH, expand=True)

        # 日志颜色 tag
        self.txt_log.tag_config("assistant", foreground="#569CD6")
        self.txt_log.tag_config("user", foreground="#4EC9B0")
        self.txt_log.tag_config("tool_use", foreground="#DCDCAA")
        self.txt_log.tag_config("tool_result", foreground="#CE9178")
        self.txt_log.tag_config("progress", foreground="#6A9955")
        self.txt_log.tag_config("error", foreground="#F44747")
        self.txt_log.tag_config("system", foreground="#C586C0")
        self.txt_log.tag_config("thinking", foreground="#808080")
        self.txt_log.tag_config("bridge_msg", foreground="#FF9800")

        self._refresh_windows()
        self._refresh_file_list()

    # ── 窗口选择 ──────────────────────────────────────
    def _refresh_windows(self):
        """列出终端类窗口（按窗口 class 过滤），RUNNER_TASK_ 排最前"""
        windows = enum_visible_windows()

        runner_windows = []  # RUNNER_TASK_ 标题（最优先）
        terminal_windows = []  # 终端类窗口

        for w in windows:
            title = w["title"]
            cls = w.get("class", "").lower()

            # 只保留终端类窗口
            if cls not in TERMINAL_CLASSES:
                continue

            if "runner_task_" in title.lower():
                w["_display"] = f"★ [{w['pid']}] {title[:60]}"
                runner_windows.append(w)
            else:
                w["_display"] = f"[{w['pid']}] {title[:60]}"
                terminal_windows.append(w)

        filtered = runner_windows + terminal_windows

        self._window_list = filtered
        values = [w["_display"] for w in filtered]
        self.cmb_windows["values"] = values
        if values:
            self.cmb_windows.current(0)

    def _attach_window(self):
        idx = self.cmb_windows.current()
        if idx < 0 or idx >= len(self._window_list):
            messagebox.showwarning("Warning", "Please select a window first")
            return

        w = self._window_list[idx]
        # 使用用户手动设定的 task_id
        task_id = self.current_task_id.get()
        hwnd = w["hwnd"]

        self._log(f"Attaching task {task_id} to [{w['pid']}] {w['title']}...", "bridge_msg")
        self._log(f"Injecting marker and searching JSONL (up to 20s)...", "progress")

        # 在后台线程调用后端 action_attach（会注入 btw marker 并搜索 JSONL）
        def do_attach():
            try:
                result = bridge.action_attach(task_id, hwnd=hwnd)
                self.root.after(0, lambda: self._on_attach_done(result, w))
            except Exception as e:
                self.root.after(0, lambda: self._log(f"Attach failed: {e}", "error"))

        threading.Thread(target=do_attach, daemon=True).start()

    def _on_attach_done(self, result, w):
        """Attach 完成回调（主线程）"""
        if result.get("error"):
            self._log(f"Attach error: {result['error']}", "error")
            return

        task_id = result.get("task_id", 0)
        self.current_task_id.set(task_id)
        info = bridge.load_bridge_info(task_id)
        if info:
            self.current_runner = info
            self.jsonl_offset = 0

        jsonl_path = result.get("jsonl_path", "")
        if jsonl_path:
            self._log(f"JSONL bound by marker: {Path(jsonl_path).stem}", "progress")
        else:
            self._log(f"JSONL not found yet, will late-discover on next status check", "system")

        self._log(f"Attached to window: [{w['pid']}] {w['title']}", "bridge_msg")
        self._notify_refresh('status', 'runners', 'files', 'log')

    # ── Session 文件夹 ────────────────────────────────
    def _save_session_folder(self):
        """写 active_session.txt，后续 bridge 保存文件到此子目录"""
        sf = self.session_folder.get().strip()
        if not sf:
            messagebox.showwarning("Warning", "Session folder cannot be empty")
            return
        try:
            result = bridge.try_forward_to_server("set_session_dir", folder=sf)
            if result and result.get("ok"):
                self._log(f"Session folder → {sf}", "bridge_msg")
                return
        except Exception:
            pass
        # 直接写（bridge server 未启动时）
        bridge.set_session_dir(sf)
        self._log(f"Session folder → {sf} (direct)", "bridge_msg")

    # ── 新建 WT+nu Runner ────────────────────────────
    def _new_runner_wt(self):
        """开新 WT+nu tab，自动检测 PID，Attach，发送 claude"""
        task_id = self.current_task_id.get()
        self._log(f"Opening new WT+nu tab for task {task_id}...", "bridge_msg")

        def do_open():
            try:
                result = bridge.try_forward_to_server("open_runner", task=task_id)
                if not result:
                    result = bridge.action_open_runner(task_id)
            except Exception as e:
                result = {"ok": False, "error": str(e)}

            def update_ui():
                if result.get("ok"):
                    nu_pid = result.get("nu_pid", "?")
                    hwnd = result.get("wt_hwnd", "?")
                    jsonl = result.get("jsonl_path") or "None"
                    method = result.get("inject_method", "?")
                    self._log(f"Runner ready: task={task_id}, nu_pid={nu_pid}, hwnd={hwnd}", "bridge_msg")
                    self._log(f"JSONL: {jsonl}  inject={method}", "progress")
                    info = bridge.load_bridge_info(task_id)
                    if info:
                        self.current_runner = info
                        self.jsonl_offset = 0
                    self._notify_refresh('status', 'runners', 'files', 'windows')
                else:
                    err = result.get("error", "unknown")
                    self._log(f"ERROR open_runner: {err}", "error")

            self.root.after(0, update_ui)

        threading.Thread(target=do_open, daemon=True).start()

    # ── 创建 Runner ───────────────────────────────────
    def _browse_dir(self):
        d = filedialog.askdirectory(initialdir=str(PROJECT_ROOT))
        if d:
            self.lst_dirs.insert(tk.END, f"custom -> {d}")
            self.lst_dirs.selection_clear(0, tk.END)
            self.lst_dirs.selection_set(tk.END)

    def _create_runner(self):
        sel = self.lst_dirs.curselection()
        if not sel:
            messagebox.showwarning("Warning", "Please select a directory")
            return

        entry = self.lst_dirs.get(sel[0])
        dir_path = entry.split(" -> ", 1)[1].strip()
        task_id = self.current_task_id.get()

        if not Path(dir_path).exists():
            messagebox.showerror("Error", f"Directory not found: {dir_path}")
            return

        TASK_DIR.mkdir(parents=True, exist_ok=True)

        # ★ 快照：spawn 前记录已有 JSONL
        bridge._discovery.snapshot()
        launch_time = time.time()

        # 启动 cmd 窗口 + claude
        launch_cmd = (
            f'start cmd /k "chcp 65001 >nul && cd /d {dir_path} && '
            f'title RUNNER_TASK_{task_id} && claude --dangerously-skip-permissions"'
        )
        subprocess.run(["cmd", "/c", launch_cmd], shell=False)

        self._log(f"Creating Runner window (task={task_id}, dir={dir_path})...", "bridge_msg")

        # 后台等待窗口出现
        def wait_and_attach():
            hwnd = None
            for _ in range(15):
                time.sleep(1)
                hwnd = bridge.find_runner_window(task_id)
                if hwnd:
                    break

            if not hwnd:
                self.root.after(0, lambda: self._log("ERROR: Runner window not found", "error"))
                return

            pid = bridge.get_window_pid(hwnd)

            # ★ 发现：三重去重查找新 JSONL（轮询等待）
            jsonl = bridge._discovery.discover(task_id, after_time=launch_time,
                                                max_wait=15, poll_interval=1)

            info = {
                "task_id": task_id,
                "state": "starting",
                "window_hwnd": hwnd,
                "process_pid": pid,
                "jsonl_path": str(jsonl) if jsonl else None,
                "session_id": jsonl.stem if jsonl else None,
                "launch_time": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "repo_path": dir_path,
                "prev_total_tokens": 0,
                "total_tokens_est": 0,
                "messages_sent": [],
            }
            bridge.save_bridge_info(task_id, info)
            self.current_runner = info
            self.jsonl_offset = 0

            # 自动注册到 agent-monitor
            bridge.register_to_monitor(task_id, info)

            self.root.after(0, lambda: self._log(f"Runner created: task={task_id}, pid={pid}", "bridge_msg"))
            self.root.after(0, lambda: self._log(f"Registered to agent-monitor (task={task_id})", "progress"))
            self.root.after(0, lambda: self._notify_refresh('status', 'runners', 'files', 'windows'))

        threading.Thread(target=wait_and_attach, daemon=True).start()

    # ── 文件目录 ──────────────────────────────────────
    def _get_current_task_dir(self) -> Path:
        """获取当前 task 的文件目录（优先 bridge_info 里的 task_dir）"""
        if self.current_runner and self.current_runner.get("task_dir"):
            return Path(self.current_runner["task_dir"])
        return bridge.get_session_dir()

    def _refresh_file_list(self):
        """刷新当前 task 的关联文件列表"""
        self.lst_files.delete(0, tk.END)
        task_id = self.current_task_id.get()
        task_dir = self._get_current_task_dir()

        # task 相关文件
        task_files = [
            (f"task_{task_id}_prompt.md", "Prompt"),
            (f"task_{task_id}_result.md", "Result"),
            (f"task_{task_id}_bridge.json", "Bridge State"),
        ]
        for fname, label in task_files:
            fpath = task_dir / fname
            exists = "✓" if fpath.exists() else "✗"
            size = ""
            if fpath.exists():
                sz = fpath.stat().st_size
                size = f" ({sz:,}B)" if sz < 10000 else f" ({sz//1024}KB)"
            self.lst_files.insert(tk.END, f"[{exists}] {label}: {fname}{size}")

        # JSONL 日志文件
        if self.current_runner:
            jsonl = self.current_runner.get("jsonl_path")
            if jsonl and Path(jsonl).exists():
                sz = Path(jsonl).stat().st_size
                size = f" ({sz//1024}KB)"
                self.lst_files.insert(tk.END, f"[✓] JSONL Log: {Path(jsonl).name}{size}")
            else:
                self.lst_files.insert(tk.END, f"[✗] JSONL Log: --")

        # 追踪文档（扫描 bridge docs 目录下最近的 task-orchestrator-*.md）
        docs_dir = DOCS_DIR
        if docs_dir.exists():
            tracking_docs = sorted(docs_dir.glob("task-orchestrator-*.md"),
                                   key=lambda f: f.stat().st_mtime, reverse=True)
            if tracking_docs:
                td = tracking_docs[0]
                self.lst_files.insert(tk.END, f"[✓] Tracking: {td.name}")
            else:
                self.lst_files.insert(tk.END, f"[✗] Tracking: none")

        # 任务目录
        self.lst_files.insert(tk.END, f"--- dir: {task_dir} ---")

    def _open_selected_file(self, event=None):
        """用系统默认程序打开选中的文件"""
        sel = self.lst_files.curselection()
        if not sel:
            return
        entry = self.lst_files.get(sel[0])

        # 解析文件名
        task_id = self.current_task_id.get()
        fpath = None

        task_dir = self._get_current_task_dir()
        if "prompt.md" in entry:
            fpath = task_dir / f"task_{task_id}_prompt.md"
        elif "result.md" in entry:
            fpath = task_dir / f"task_{task_id}_result.md"
        elif "bridge.json" in entry:
            fpath = task_dir / f"task_{task_id}_bridge.json"
        elif "JSONL Log:" in entry and self.current_runner:
            jsonl = self.current_runner.get("jsonl_path")
            if jsonl:
                fpath = Path(jsonl)
        elif "Tracking:" in entry:
            docs_dir = PROJECT_ROOT / ".claude" / "Docs"
            if docs_dir.exists():
                tracking_docs = sorted(docs_dir.glob("task-orchestrator-*.md"),
                                       key=lambda f: f.stat().st_mtime, reverse=True)
                if tracking_docs:
                    fpath = tracking_docs[0]

        if fpath and fpath.exists():
            os.startfile(str(fpath))
        elif fpath:
            messagebox.showinfo("Info", f"File not found: {fpath}")

    def _open_task_dir(self):
        """打开当前 task 文件目录"""
        task_dir = self._get_current_task_dir()
        task_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(task_dir))

    # ── 日志控制 ──────────────────────────────────────
    def _manual_refresh_log(self):
        """手动刷新日志 + 文件列表"""
        self._append_jsonl_events()
        self._update_status_display()
        self._refresh_file_list()
        self._log("--- Manual refresh ---", "bridge_msg")

    def _clear_log(self):
        """清空日志区"""
        self.txt_log.config(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.config(state=tk.DISABLED)

    # ── 发送输入 ──────────────────────────────────────
    def _send_input(self):
        text = self.txt_input.get().strip()
        if not text:
            return

        if not self.current_runner:
            messagebox.showwarning("Warning", "No Runner attached")
            return

        task_id = self.current_runner["task_id"]
        result = bridge.action_input(task_id, text)

        if result.get("ok"):
            self._log(f">>> SENT: {text}", "bridge_msg")
            self.txt_input.delete(0, tk.END)
        else:
            err = result.get("error", "unknown")
            self._log(f">>> SEND FAILED: {err}", "error")
            if "WORKING" in err:
                messagebox.showinfo("Info", "Runner is WORKING. Wait for IDLE before sending.")

        self._notify_refresh('status', 'log')

    def _clear_session(self):
        """发送 /clear 并重绑定 JSONL"""
        if not self.current_runner:
            messagebox.showwarning("Warning", "No Runner attached")
            return

        task_id = self.current_runner["task_id"]

        # ★ 重绑定：旧 session 加入 pre_existing，清除绑定
        bridge._discovery.rebind_after_clear(task_id)
        bridge._detector.mark_cleared(task_id)

        # 注入 /clear 命令
        result = bridge.inject_input(task_id, "/clear")
        if result.get("ok"):
            self._log(">>> /clear sent, waiting for new session...", "bridge_msg")
            self.jsonl_offset = 0  # 重置 log 偏移

            # 后台等待新 JSONL
            def wait_rebind():
                time.sleep(3)
                jsonl = bridge._discovery.discover(
                    task_id, after_time=time.time() - 10,
                    max_wait=15, poll_interval=1
                )
                if jsonl:
                    self.current_runner["jsonl_path"] = str(jsonl)
                    self.current_runner["session_id"] = jsonl.stem
                    bridge.save_bridge_info(task_id, self.current_runner)
                    self.root.after(0, lambda: self._log(
                        f"Rebound to new session: {jsonl.stem}", "progress"))
                else:
                    self.root.after(0, lambda: self._log(
                        "WARNING: No new JSONL found after /clear", "error"))
                self.root.after(0, self._update_status_display)

            threading.Thread(target=wait_rebind, daemon=True).start()
        else:
            err = result.get("error", "unknown")
            self._log(f">>> /clear FAILED: {err}", "error")

    # ── Runner 列表 ───────────────────────────────────
    def _refresh_runner_list(self):
        prev_sel_task = None
        if self.current_runner:
            prev_sel_task = self.current_runner.get("task_id")

        self.lst_runners.delete(0, tk.END)
        result = bridge.action_list()
        session_name = result.get("session_name", "")
        runners = result.get("runners", [])
        valid_runners = [r for r in runners if r.get("task_id") is not None]

        select_idx = None
        all_tids = set()
        self._tid_to_local = {}  # real task_id -> 本地显示序号
        for i, r in enumerate(valid_runners):
            state = r.get("state", "?")
            tid = r.get("task_id", "?")
            local_num = i + 1
            self._tid_to_local[tid] = local_num
            all_tids.add(tid)
            name = r.get("session_name", session_name)
            self.lst_runners.insert(tk.END, f"Task {local_num} - {state.upper()} - {name}  (#{tid})")
            # 保持之前选中的 task
            if prev_sel_task is not None and tid == prev_sel_task:
                select_idx = i

        # 自动选中：优先保持之前选中的，否则选最后一个（最新）
        # 如果 prev_sel_task 不在当前列表（session 切换了），也选最新的
        if valid_runners:
            if select_idx is None:
                select_idx = len(valid_runners) - 1
            self.lst_runners.selection_set(select_idx)
            target_tid = valid_runners[select_idx].get("task_id")
            # 自动加载：current_runner 为空、task 变了、或旧 task 已不在列表中
            should_reload = (
                not self.current_runner
                or self.current_runner.get("task_id") != target_tid
                or prev_sel_task not in all_tids
            )
            if should_reload:
                info = bridge.load_bridge_info(target_tid)
                if info:
                    self.current_runner = info
                    self.current_task_id.set(target_tid)
                    self._clear_and_reload_log()
                    self._notify_refresh('status', 'files')

    def _on_runner_select(self, event):
        sel = self.lst_runners.curselection()
        if not sel:
            return
        entry = self.lst_runners.get(sel[0])
        # 解析 "Task N - STATE - session_name  (#real_tid)"
        try:
            task_id = int(entry.split("(#")[1].rstrip(")"))
            info = bridge.load_bridge_info(task_id)
            if info:
                self.current_runner = info
                self.current_task_id.set(task_id)
                # 清空日志并从头加载当前 runner 的 JSONL
                self._clear_and_reload_log()
                self._notify_refresh('status', 'files')
        except (ValueError, IndexError):
            pass

    def _clear_and_reload_log(self):
        """清空日志区域，从头读取当前 runner 的 JSONL"""
        self.txt_log.config(state=tk.NORMAL)
        self.txt_log.delete("1.0", tk.END)
        self.txt_log.config(state=tk.DISABLED)
        # 重置 offset 从头读取
        self.jsonl_offset = 0
        self._append_jsonl_events()

    # ── 状态显示更新 ──────────────────────────────────
    def _update_status_display(self):
        if not self.current_runner:
            self.lbl_state.config(text=T("state_unknown"))
            self.lbl_pid.config(text=T("pid_unknown"))
            self.lbl_session.config(text=T("session_unknown"))
            self.lbl_tokens.config(text=T("tokens_unknown"))
            return

        task_id = self.current_runner["task_id"]

        # 带缓存的状态检测
        now = time.time()
        cached_time = self._state_cache_time.get(task_id, 0)
        if now - cached_time < self._STATE_CACHE_TTL and task_id in self._state_cache:
            state_info = self._state_cache[task_id]
        else:
            state_info = bridge.detect_state(task_id)
            self._state_cache[task_id] = state_info
            self._state_cache_time[task_id] = now
        state = state_info["state"].value

        self.current_runner = bridge.load_bridge_info(task_id) or self.current_runner

        color = STATE_COLORS.get(state, "#9E9E9E")
        local_num = getattr(self, "_tid_to_local", {}).get(task_id, task_id)
        self.lbl_state.config(text=T("state_value", state.upper()), foreground=color)
        self.lbl_pid.config(text=T("task_pid", local_num, self.current_runner.get('process_pid', '--')))
        # 显示窗口标题（实时读取）
        hwnd = self.current_runner.get("window_hwnd") or self.current_runner.get("wt_hwnd")
        win_title = get_window_title(hwnd) if hwnd else ""
        if win_title:
            # 截断过长标题
            display_title = win_title if len(win_title) <= 40 else win_title[:37] + "..."
            self.lbl_session.config(text=T("window_title", display_title))
        else:
            sid = self.current_runner.get("session_id", "--")
            self.lbl_session.config(text=T("session_id", sid[:16] if sid else '--'))
        tokens = self.current_runner.get("total_tokens_est", 0)
        self.lbl_tokens.config(text=T("tokens_value", f"{tokens:,}"))

    # ── 日志输出 ──────────────────────────────────────
    def _log(self, text: str, tag: str = ""):
        self.txt_log.config(state=tk.NORMAL)
        ts = time.strftime("%H:%M:%S")
        self.txt_log.insert(tk.END, f"[{ts}] {text}\n", tag)
        self.txt_log.see(tk.END)
        self.txt_log.config(state=tk.DISABLED)

    def _append_jsonl_events(self):
        """从 JSONL 读取新事件并追加到日志"""
        if not self.current_runner:
            return

        jsonl_path = self.current_runner.get("jsonl_path")
        if not jsonl_path or not Path(jsonl_path).exists():
            return

        try:
            with open(jsonl_path, 'r', encoding='utf-8', errors='replace') as f:
                f.seek(self.jsonl_offset)
                new_lines = f.readlines()
                self.jsonl_offset = f.tell()

            for line in new_lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                    self._format_event(evt)
                except json.JSONDecodeError:
                    pass
        except Exception:
            pass

    def _format_event(self, evt: dict):
        """格式化 JSONL 事件为日志行"""
        evt_type = evt.get("type", "")
        tag = evt_type if evt_type in ("assistant", "user", "tool_use", "tool_result",
                                        "progress", "error", "system", "thinking") else ""

        if evt_type == "assistant":
            msg = evt.get("message", {})
            stop = msg.get("stop_reason", "")
            usage = msg.get("usage", {})
            tokens = usage.get("input_tokens", 0)
            text = f"[assistant] stop_reason={stop} tokens={tokens}"
            # 提取文本内容预览
            for block in msg.get("content", []):
                if block.get("type") == "text":
                    preview = block.get("text", "")[:80].replace("\n", " ")
                    if preview:
                        text += f"\n          {preview}"
                    break
            self._log(text, "assistant")

        elif evt_type == "user":
            content = evt.get("message", {}).get("content", "")
            if isinstance(content, str):
                preview = content[:80].replace("\n", " ")
            else:
                preview = str(content)[:80]
            self._log(f"[user] {preview}", "user")

        elif evt_type == "tool_use":
            name = evt.get("name", "?")
            self._log(f"[tool_use] {name}", "tool_use")

        elif evt_type == "tool_result":
            tid = evt.get("toolUseID", "?")[:12]
            self._log(f"[tool_result] {tid}", "tool_result")

        elif evt_type == "progress":
            data = evt.get("data", {})
            hook = data.get("hookName", "")
            if hook:
                self._log(f"[progress] {hook}", "progress")

        elif evt_type == "system":
            subtype = evt.get("subtype", "")
            self._log(f"[system] {subtype}", "system")

        elif evt_type == "thinking":
            self._log(f"[thinking] ...", "thinking")

    # ── HTTP 服务（后台线程）─────────────────────────
    def _start_http_server(self):
        def run():
            try:
                bridge.serve()
            except Exception as e:
                self.root.after(0, lambda: self._log(f"HTTP server error: {e}", "error"))

        self.http_thread = threading.Thread(target=run, daemon=True)
        self.http_thread.start()

        # 延迟检查
        self.root.after(2000, self._check_services)

    def _check_services(self):
        """初始启动检查（仅调一次，后续由 _monitor_tick 驱动）"""
        self._check_services_once()

    def _check_services_once(self):
        """检查 Bridge 和 Dashboard 状态（单次，无递归）"""
        def do_check():
            bridge_ok = False
            dash_ok = False
            try:
                from urllib.request import urlopen
                urlopen(f"http://localhost:{bridge.BRIDGE_PORT}/health", timeout=2)
                bridge_ok = True
            except Exception:
                pass
            try:
                from urllib.request import urlopen
                urlopen(f"{bridge.DASHBOARD_URL}/api/orch/state", timeout=2)
                dash_ok = True
            except Exception:
                pass
            def update():
                if bridge_ok:
                    self.lbl_bridge_status.config(text=T("bridge_running", bridge.BRIDGE_PORT), foreground="#4CAF50")
                else:
                    self.lbl_bridge_status.config(text=T("bridge_offline"), foreground="#f44336")
                if dash_ok:
                    self.lbl_dashboard_status.config(text=T("dashboard_online"), foreground="#4CAF50")
                else:
                    self.lbl_dashboard_status.config(text=T("dashboard_offline"), foreground="#9E9E9E")
            self.root.after(0, update)
        threading.Thread(target=do_check, daemon=True).start()

    # ── 监控循环（分频 + 事件触发）─────────────────────
    def _start_monitor(self):
        """用 tkinter after 调度代替后台线程轮询，避免跨线程卡顿"""
        self._tick_count = 0
        self._monitor_tick()

    def _monitor_tick(self):
        """主定时器：日志流+状态 2s，runner/文件列表 10s，窗口/健康 10s"""
        if not self.running:
            return
        self._tick_count += 1

        try:
            # 每 tick (2s): 先刷状态（reload bridge_info + 延迟发现 JSONL），再读 log
            self._update_status_display()
            self._append_jsonl_events()

            # 每 5 tick (10s): runner 列表 + 文件列表 + 窗口枚举 + 健康检查
            if self._tick_count % 5 == 0:
                self._refresh_runner_list()
                self._refresh_file_list()
                self._refresh_windows()
                self._check_services_once()
        except Exception:
            pass

        self.root.after(2000, self._monitor_tick)

    def _notify_refresh(self, *components):
        """事件触发：操作后立即刷新指定组件，无需等轮询
        components: 'status', 'runners', 'files', 'windows', 'log'
        """
        # 清状态缓存确保立即获取最新
        if 'status' in components and self.current_runner:
            tid = self.current_runner.get("task_id")
            if tid:
                self._state_cache.pop(tid, None)
                self._state_cache_time.pop(tid, None)

        for c in components:
            if c == 'status':
                self.root.after(100, self._update_status_display)
            elif c == 'runners':
                self.root.after(100, self._refresh_runner_list)
            elif c == 'files':
                self.root.after(200, self._refresh_file_list)
            elif c == 'windows':
                self.root.after(200, self._refresh_windows)
            elif c == 'log':
                self.root.after(100, self._append_jsonl_events)

    # ── 关闭 ──────────────────────────────────────────
    def _on_close(self):
        self.running = False
        self.root.destroy()


def _show_startup_dialog(root: tk.Tk) -> bool:
    """启动配置弹窗：用 Toplevel 复用主 root，避免二次 Tk() 导致 Tcl 重置。"""
    import importlib

    root.withdraw()  # 隐藏主窗口，只显示弹窗

    dlg = tk.Toplevel(root)
    dlg.title(T("startup_title"))
    dlg.geometry("460x240")
    dlg.resizable(False, False)
    dlg.grab_set()  # 模态

    pad = {"padx": 12, "pady": 4}

    tk.Label(dlg, text=T("port_label"), anchor="w").grid(row=0, column=0, sticky="w", **pad)
    port_var = tk.StringVar(value=os.environ.get("BRIDGE_PORT", "3121"))
    tk.Entry(dlg, textvariable=port_var, width=12).grid(row=0, column=1, sticky="w", **pad)

    tk.Label(dlg, text=T("project_id_label"), anchor="w").grid(row=1, column=0, sticky="w", **pad)
    proj_var = tk.StringVar(value=os.environ.get("PROJECT_ID", "default"))
    tk.Entry(dlg, textvariable=proj_var, width=20).grid(row=1, column=1, sticky="w", **pad)

    tk.Label(dlg, text=T("project_root_label"), anchor="w").grid(row=2, column=0, sticky="w", **pad)
    root_frame = tk.Frame(dlg)
    root_frame.grid(row=2, column=1, sticky="we", **pad)
    root_var = tk.StringVar(value=os.environ.get("PROJECT_ROOT", str(bridge.PROJECT_ROOT)))
    tk.Entry(root_frame, textvariable=root_var, width=28).pack(side=tk.LEFT)
    def _browse_root():
        d = filedialog.askdirectory(initialdir=root_var.get(), parent=dlg)
        if d:
            root_var.set(d)
    tk.Button(root_frame, text=T("browse"), command=_browse_root).pack(side=tk.LEFT, padx=(4, 0))

    clean_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(dlg, text=T("clean_session_label"), variable=clean_var).grid(
        row=3, column=0, columnspan=2, sticky="w", **pad)

    confirmed = [False]

    def on_launch():
        import socket
        port_str = port_var.get().strip()
        try:
            port_num = int(port_str)
        except ValueError:
            messagebox.showerror(T("port_error_title"), T("port_error_msg", port_str), parent=dlg)
            return
        # 检查端口是否已被占用：connect 成功说明有服务在监听
        _port_busy = False
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
                _s.settimeout(0.5)
                _s.connect(("127.0.0.1", port_num))
            _port_busy = True
        except (ConnectionRefusedError, socket.timeout, OSError):
            pass
        if _port_busy:
            messagebox.showerror(T("port_busy_title"), T("port_busy_msg", port_num), parent=dlg)
            return
        os.environ["BRIDGE_PORT"] = port_str
        os.environ["PROJECT_ID"] = proj_var.get().strip()
        pr = root_var.get().strip()
        if pr:
            os.environ["PROJECT_ROOT"] = pr
        # 清除旧 session 记录：删除 active_session_<PORT>.txt
        # 注意：必须用新 PROJECT_ROOT 计算 TASK_DIR
        new_task_dir = Path(pr) / ".claude" / "tasks" if pr else bridge.TASK_DIR
        if clean_var.get():
            session_file = new_task_dir / f"active_session_{port_str}.txt"
            if session_file.exists():
                session_file.unlink()
        importlib.reload(bridge)
        # 刷新 gui 模块级引用，使其指向 reload 后的新值
        global PROJECT_ROOT, PRESET_DIRS, TASK_DIR, DOCS_DIR
        PROJECT_ROOT = bridge.PROJECT_ROOT
        PRESET_DIRS = bridge.REPO_MAP
        TASK_DIR = bridge.TASK_DIR
        DOCS_DIR = bridge.DOCS_DIR
        confirmed[0] = True
        dlg.destroy()

    def on_cancel():
        dlg.destroy()

    btn_frame = tk.Frame(dlg)
    btn_frame.grid(row=4, column=0, columnspan=2, pady=10)
    tk.Button(btn_frame, text=T("launch"), width=10, command=on_launch).pack(side="left", padx=8)
    tk.Button(btn_frame, text=T("cancel"), width=10, command=on_cancel).pack(side="left", padx=8)

    dlg.bind("<Return>", lambda e: on_launch())
    dlg.bind("<Escape>", lambda e: on_cancel())
    dlg.wait_window(dlg)  # 等弹窗关闭（不启动新 mainloop）
    return confirmed[0]


def _running_inside_wt() -> bool:
    """检查当前进程是否已经在 Windows Terminal 标签页内运行。"""
    try:
        import psutil
        proc = psutil.Process(os.getpid())
        for _ in range(5):  # 向上查最多5层父进程
            parent = proc.parent()
            if parent is None:
                break
            if parent.name().lower() in ("openconsole.exe", "windowsterminal.exe"):
                return True
            proc = parent
    except Exception:
        pass
    return False


def _relaunch_in_wt():
    """用 wt new-tab 重新启动自身，然后退出当前进程。"""
    exe = sys.executable if getattr(sys, "frozen", False) is False else sys.executable
    subprocess.Popen(
        ["wt", "nt", "--title", "Bridge", "--", exe] + sys.argv[1:],
        shell=False,
    )
    sys.exit(0)


def main():
    # 根据 show_console 配置决定是否隐藏控制台窗口
    if not _GUI_CONFIG.get("show_console", False):
        try:
            hwnd_console = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd_console:
                ctypes.windll.user32.ShowWindow(hwnd_console, 0)  # SW_HIDE
        except Exception:
            pass

    root = tk.Tk()

    # DPI 感知
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    # 弹启动配置（Toplevel，复用 root，不会二次初始化 Tcl）
    if not _show_startup_dialog(root):
        root.destroy()
        return

    # ttk 主题
    style = ttk.Style()
    try:
        style.theme_use("vista")
    except Exception:
        pass

    root.deiconify()  # 显示主窗口
    app = BridgeApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
