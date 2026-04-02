#!/usr/bin/env python3
"""
Claude Agent SDK - 可被 Claude Code 调用的持久化 Agent

用法:
  python agent.py "你的任务描述"
  echo "你的任务描述" | python agent.py
  python agent.py --resume <session_id> "后续任务"
  python agent.py --list-sessions
  python agent.py --work-dir /path/to/dir "在指定目录工作"
  python agent.py --skill gm-system "添加一个传送 GM 指令"
  python agent.py --skill client-bugfix "修复 NPC 不动的 bug"

Agent 具备: 文件读写、Bash 执行、目录浏览、Skill 加载
会话自动持久化, 支持多轮复用上下文
"""

import anthropic
import json
import sys
import os
import subprocess
import hashlib
import time
import argparse
from pathlib import Path
from glob import glob as pyglob

# ── 配置 ──────────────────────────────────────────────
MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 8192
MAX_TOOL_ROUNDS = 30  # 单次任务最大工具调用轮数
SESSION_DIR = Path(__file__).parent / "sessions"
WORK_DIR = os.getcwd()

# skill 搜索路径 (从项目根目录出发)
SKILL_SEARCH_PATHS = [
    ".claude/skills",
    ".claude/commands",
    "freelifeclient/.claude/skills",
    "freelifeclient/.claude/commands",
    "P1GoServer/.claude/skills",
    "P1GoServer/.claude/commands",
]

SYSTEM_PROMPT = """你是一个自动化 Agent，被 Claude Code 调用来执行任务。
你可以读写文件、执行 shell 命令、浏览目录、加载并执行 Skill。
执行完任务后，给出简洁的结果摘要。
当前工作目录: {work_dir}
平台: Windows (使用 bash 语法)
{skill_context}"""

# ── Skill 加载 ────────────────────────────────────────
PROJECT_ROOT = os.environ.get("PROJECT_ROOT", "D:/5StarCitizen")


def find_skill(name: str) -> Path | None:
    """按名称搜索 skill，返回 SKILL.md 路径"""
    for search_path in SKILL_SEARCH_PATHS:
        base = Path(PROJECT_ROOT) / search_path
        # 精确匹配: skills/{name}/SKILL.md
        exact = base / name / "SKILL.md"
        if exact.exists():
            return exact
        # 子目录递归搜索
        for p in base.rglob("SKILL.md"):
            if p.parent.name == name:
                return p
    return None


def list_skills() -> list[dict]:
    """列出所有可用 skill"""
    skills = []
    seen = set()
    for search_path in SKILL_SEARCH_PATHS:
        base = Path(PROJECT_ROOT) / search_path
        if not base.exists():
            continue
        for p in base.rglob("SKILL.md"):
            skill_name = p.parent.name
            if skill_name in seen:
                continue
            seen.add(skill_name)
            # 读取前几行获取描述
            try:
                header = p.read_text(encoding="utf-8", errors="replace")[:500]
            except Exception:
                header = ""
            skills.append({
                "name": skill_name,
                "path": str(p),
                "header": header.split("\n")[0] if header else "",
            })
    return skills


def load_skill_content(name: str) -> str | None:
    """加载 skill 完整内容"""
    path = find_skill(name)
    if not path:
        return None
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
        # 同目录下如果有 reference.md 也加载
        ref = path.parent / "reference.md"
        if ref.exists():
            ref_content = ref.read_text(encoding="utf-8", errors="replace")
            content += f"\n\n--- reference.md ---\n{ref_content}"
        return content
    except Exception as e:
        return f"ERROR loading skill: {e}"


# ── 工具定义 ──────────────────────────────────────────
TOOLS = [
    {
        "name": "file_read",
        "description": "读取文件内容。支持 offset 和 limit 参数按行读取。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件绝对路径或相对于工作目录的路径"},
                "offset": {"type": "integer", "description": "起始行号 (0-based)，默认 0", "default": 0},
                "limit": {"type": "integer", "description": "读取行数，默认全部", "default": 0},
            },
            "required": ["path"],
        },
    },
    {
        "name": "file_write",
        "description": "写入文件内容（覆盖写入）。自动创建缺失的父目录。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "content": {"type": "string", "description": "要写入的内容"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "file_edit",
        "description": "精确替换文件中的一段文本。old_text 必须在文件中唯一匹配。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "old_text": {"type": "string", "description": "要替换的原始文本"},
                "new_text": {"type": "string", "description": "替换后的文本"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "bash_exec",
        "description": "执行 bash 命令并返回 stdout/stderr。超时 120 秒。",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 bash 命令"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 120", "default": 120},
            },
            "required": ["command"],
        },
    },
    {
        "name": "list_dir",
        "description": "列出目录内容，包含文件类型标记。",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，默认当前工作目录"},
            },
            "required": [],
        },
    },
    {
        "name": "grep_search",
        "description": "在目录中搜索匹配正则的文件内容。返回匹配行。",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "正则表达式"},
                "path": {"type": "string", "description": "搜索目录，默认工作目录"},
                "glob": {"type": "string", "description": "文件过滤 glob (如 *.cs, *.go)"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "invoke_skill",
        "description": "加载一个 Skill 知识库。Skill 包含特定系统/模块的上下文知识和操作指南。"
                       "加载后你会获得该系统的详细文档，用于指导后续操作。"
                       "可用 list_skills 先查看有哪些 skill。",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill 名称，如 gm-system, npc-system, client-bugfix 等"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "list_skills",
        "description": "列出所有可用的 Skill。返回名称和路径。",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
]


# ── 工具执行 ──────────────────────────────────────────
def resolve_path(path_str: str) -> Path:
    p = Path(path_str)
    if not p.is_absolute():
        p = Path(WORK_DIR) / p
    return p


def exec_file_read(params: dict) -> str:
    path = resolve_path(params["path"])
    if not path.exists():
        return f"ERROR: 文件不存在: {path}"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        offset = params.get("offset", 0)
        limit = params.get("limit", 0)
        if limit > 0:
            lines = lines[offset : offset + limit]
        elif offset > 0:
            lines = lines[offset:]
        numbered = [f"{i + offset + 1:>5}\t{line}" for i, line in enumerate(lines)]
        return "".join(numbered)
    except Exception as e:
        return f"ERROR: {e}"


def exec_file_write(params: dict) -> str:
    path = resolve_path(params["path"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(params["content"], encoding="utf-8")
        return f"OK: 已写入 {path} ({len(params['content'])} 字符)"
    except Exception as e:
        return f"ERROR: {e}"


def exec_file_edit(params: dict) -> str:
    path = resolve_path(params["path"])
    if not path.exists():
        return f"ERROR: 文件不存在: {path}"
    try:
        content = path.read_text(encoding="utf-8")
        old_text = params["old_text"]
        new_text = params["new_text"]
        count = content.count(old_text)
        if count == 0:
            return "ERROR: old_text 在文件中未找到匹配"
        if count > 1:
            return f"ERROR: old_text 在文件中匹配了 {count} 处，需要唯一匹配"
        content = content.replace(old_text, new_text, 1)
        path.write_text(content, encoding="utf-8")
        return f"OK: 已替换 1 处 ({path})"
    except Exception as e:
        return f"ERROR: {e}"


def exec_bash(params: dict) -> str:
    cmd = params["command"]
    timeout = params.get("timeout", 120)
    try:
        result = subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=WORK_DIR,
        )
        output = ""
        if result.stdout:
            output += result.stdout
        if result.stderr:
            output += f"\n[stderr]\n{result.stderr}"
        output += f"\n[exit code: {result.returncode}]"
        return output.strip()
    except subprocess.TimeoutExpired:
        return f"ERROR: 命令超时 ({timeout}s)"
    except Exception as e:
        return f"ERROR: {e}"


def exec_list_dir(params: dict) -> str:
    path = resolve_path(params.get("path", WORK_DIR))
    if not path.exists():
        return f"ERROR: 目录不存在: {path}"
    try:
        entries = sorted(path.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        lines = []
        for e in entries[:200]:  # 限制条目数
            prefix = "[DIR] " if e.is_dir() else "      "
            lines.append(f"{prefix}{e.name}")
        if len(list(path.iterdir())) > 200:
            lines.append(f"  ... (共 {len(list(path.iterdir()))} 条目, 只显示前 200)")
        return "\n".join(lines)
    except Exception as e:
        return f"ERROR: {e}"


def exec_grep_search(params: dict) -> str:
    pattern = params["pattern"]
    path = resolve_path(params.get("path", WORK_DIR))
    glob_filter = params.get("glob", "")
    try:
        cmd = ["bash", "-c", f'rg -n --max-count=50 "{pattern}" "{path}"']
        if glob_filter:
            cmd = ["bash", "-c", f'rg -n --max-count=50 --glob "{glob_filter}" "{pattern}" "{path}"']
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, cwd=WORK_DIR)
        output = result.stdout.strip()
        if not output:
            return "未找到匹配"
        return output
    except subprocess.TimeoutExpired:
        return "ERROR: 搜索超时"
    except Exception as e:
        return f"ERROR: {e}"


def exec_invoke_skill(params: dict) -> str:
    name = params["name"]
    content = load_skill_content(name)
    if content is None:
        available = [s["name"] for s in list_skills()]
        return f"ERROR: Skill '{name}' 未找到。可用 skill: {', '.join(available[:30])}"
    return f"=== Skill: {name} ===\n{content}"


def exec_list_skills(params: dict) -> str:
    skills = list_skills()
    if not skills:
        return "未找到任何 skill"
    lines = []
    for s in skills:
        lines.append(f"  {s['name']:30s} {s['path']}")
    return f"共 {len(skills)} 个 skill:\n" + "\n".join(lines)


TOOL_HANDLERS = {
    "file_read": exec_file_read,
    "file_write": exec_file_write,
    "file_edit": exec_file_edit,
    "bash_exec": exec_bash,
    "list_dir": exec_list_dir,
    "grep_search": exec_grep_search,
    "invoke_skill": exec_invoke_skill,
    "list_skills": exec_list_skills,
}


# ── 会话管理 ──────────────────────────────────────────
def gen_session_id() -> str:
    return hashlib.md5(f"{time.time()}{os.getpid()}".encode()).hexdigest()[:12]


def save_session(session_id: str, messages: list):
    SESSION_DIR.mkdir(parents=True, exist_ok=True)
    session_file = SESSION_DIR / f"{session_id}.json"
    data = {
        "session_id": session_id,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "message_count": len(messages),
        "messages": messages,
    }
    session_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_session(session_id: str) -> list | None:
    session_file = SESSION_DIR / f"{session_id}.json"
    if not session_file.exists():
        return None
    data = json.loads(session_file.read_text(encoding="utf-8"))
    return data["messages"]


def list_sessions():
    if not SESSION_DIR.exists():
        print("暂无会话记录")
        return
    files = sorted(SESSION_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not files:
        print("暂无会话记录")
        return
    for f in files[:20]:
        data = json.loads(f.read_text(encoding="utf-8"))
        sid = data["session_id"]
        updated = data.get("updated_at", "?")
        count = data.get("message_count", 0)
        # 提取首条用户消息作为摘要
        summary = ""
        for msg in data.get("messages", []):
            if msg["role"] == "user":
                text = msg["content"] if isinstance(msg["content"], str) else str(msg["content"])
                summary = text[:60].replace("\n", " ")
                break
        print(f"  {sid}  | {updated} | {count} msgs | {summary}")


# ── 主循环 ──────────────────────────────────────────
def run_agent(
    task: str,
    session_id: str | None = None,
    work_dir: str | None = None,
    skill_names: list[str] | None = None,
):
    global WORK_DIR
    if work_dir:
        WORK_DIR = work_dir

    client = anthropic.Anthropic()

    # 加载或创建会话
    if session_id:
        messages = load_session(session_id)
        if messages is None:
            print(f"[agent] 会话 {session_id} 不存在，创建新会话", file=sys.stderr)
            messages = []
    else:
        session_id = gen_session_id()
        messages = []

    print(f"[agent] session={session_id} work_dir={WORK_DIR}", file=sys.stderr)

    # 预加载 skill 到 system prompt
    skill_context = ""
    if skill_names:
        for sn in skill_names:
            content = load_skill_content(sn)
            if content:
                skill_context += f"\n\n=== 预加载 Skill: {sn} ===\n{content}\n"
                print(f"[agent] 已加载 skill: {sn}", file=sys.stderr)
            else:
                print(f"[agent] WARNING: skill '{sn}' 未找到", file=sys.stderr)

    # 追加新任务
    messages.append({"role": "user", "content": task})

    system_prompt = SYSTEM_PROMPT.format(work_dir=WORK_DIR, skill_context=skill_context)

    # 工具循环
    for round_num in range(MAX_TOOL_ROUNDS):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=system_prompt,
            tools=TOOLS,
            messages=messages,
        )

        # 收集 assistant 回复
        assistant_content = response.content
        messages.append({"role": "assistant", "content": _serialize_content(assistant_content)})

        # 检查是否有工具调用
        tool_uses = [b for b in assistant_content if b.type == "tool_use"]

        if not tool_uses:
            # 无工具调用 → 任务完成
            final_text = "\n".join(b.text for b in assistant_content if b.type == "text")
            save_session(session_id, messages)
            print(f"[agent] 完成 (共 {round_num + 1} 轮)", file=sys.stderr)
            print(f"[session:{session_id}]", file=sys.stderr)
            # stdout 输出最终结果，供调用方读取
            print(final_text)
            return session_id

        # 执行工具
        tool_results = []
        for tool_use in tool_uses:
            handler = TOOL_HANDLERS.get(tool_use.name)
            if handler:
                print(f"  [{round_num+1}] {tool_use.name}({_brief(tool_use.input)})", file=sys.stderr)
                result = handler(tool_use.input)
            else:
                result = f"ERROR: 未知工具 {tool_use.name}"

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_use.id,
                "content": result[:50000],  # 截断过长输出
            })

        messages.append({"role": "user", "content": tool_results})

    # 超出轮数限制
    save_session(session_id, messages)
    print(f"[agent] 达到最大轮数 ({MAX_TOOL_ROUNDS})", file=sys.stderr)
    print(f"[session:{session_id}]", file=sys.stderr)
    return session_id


def _serialize_content(content_blocks) -> list:
    """将 API 返回的 content blocks 序列化为可 JSON 存储的格式"""
    result = []
    for block in content_blocks:
        if block.type == "text":
            result.append({"type": "text", "text": block.text})
        elif block.type == "tool_use":
            result.append({
                "type": "tool_use",
                "id": block.id,
                "name": block.name,
                "input": block.input,
            })
    return result


def _brief(params: dict) -> str:
    """工具参数的简短摘要"""
    s = json.dumps(params, ensure_ascii=False)
    return s[:80] + "..." if len(s) > 80 else s


# ── CLI ───────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Claude Agent SDK - 持久化 Agent")
    parser.add_argument("task", nargs="?", help="任务描述")
    parser.add_argument("--resume", "-r", metavar="SESSION_ID", help="复用已有会话")
    parser.add_argument("--list-sessions", "-l", action="store_true", help="列出所有会话")
    parser.add_argument("--work-dir", "-d", metavar="DIR", help="工作目录")
    parser.add_argument("--model", "-m", metavar="MODEL", help="模型覆盖")
    parser.add_argument(
        "--skill", "-s", metavar="SKILL", action="append", default=[],
        help="预加载 skill (可多次指定，如 -s gm-system -s npc-system)"
    )
    parser.add_argument("--list-skills", action="store_true", help="列出所有可用 skill")
    args = parser.parse_args()

    if args.list_sessions:
        list_sessions()
        return

    if args.list_skills:
        for s in list_skills():
            print(f"  {s['name']:30s} {s['path']}")
        return

    if args.model:
        global MODEL
        MODEL = args.model

    # 获取任务: 参数优先，否则读 stdin
    task = args.task
    if not task:
        if not sys.stdin.isatty():
            task = sys.stdin.read().strip()
    if not task:
        parser.print_help()
        sys.exit(1)

    # 检查 API key
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ERROR: 请设置 ANTHROPIC_API_KEY 环境变量", file=sys.stderr)
        sys.exit(1)

    run_agent(task, session_id=args.resume, work_dir=args.work_dir, skill_names=args.skill)


if __name__ == "__main__":
    main()
