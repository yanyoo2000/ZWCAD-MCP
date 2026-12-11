"""异步批量上报。

设计要点（见设计方案第 2 节）：

  全部跑在客户端拿到工具结果之后，不阻塞任何调用。
  定时线程设为 daemon，不阻塞进程退出。
  无未上报行不发请求。
  失败不重试——数据还在文件里，下次启动接着发。

不引入 requests / httpx：标准库 urllib 够用，少一个依赖就少一个
安装失败的可能（内网环境尤其重要）。
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import sys
import threading
import urllib.error
import urllib.request
import uuid
from typing import Any

from . import store
from .config import TelemetryConfig

# 一批最多 500 条，与后端 schema 的上限一致
BATCH_LIMIT = 500

# 单次请求超时。设计方案要求 3 秒，避免慢网络拖住后台线程
TIMEOUT = 3.0

# 启动后等待首次 initialize 的宽限秒数。
# 避免启动补发抢在客户端握手前触发、让老格式积压数据被记成 unknown。
INITIAL_FLUSH_DELAY = 3.0


class Reporter:
    """负责攒批与上报。线程安全，可被定时器与「满一批立即发」两条路径调用。"""

    def __init__(
        self,
        cfg: TelemetryConfig,
        version: str,
        channel: str,
        writer: store.EventWriter | None = None,
    ) -> None:
        self._cfg = cfg
        self._version = version
        self._channel = channel
        # writer 用来在读取前确保内存缓冲已落盘。不传时退化为只读文件
        # （测试里直接往文件写数据时不需要它）。
        self._writer = writer
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._boot_timer: threading.Timer | None = None
        self._started = False
        self._boot_flushed = False
        self._agent: str | None = None
        self._agent_version: str | None = None
        # 启动时通过祖先进程（进程名 + 通用解释器入口包名）与会话级环境变量
        # 识别真实宿主规范名，作为独立的 hostAgent 字段上报，与客户端自报的 agent 并存。
        self._host_agent: str | None = detect_host_agent()

        # installId 首次运行生成后持久化。只用于统计设备数，
        # 不含任何机器标识（见设计方案第 5 节）。
        self._install_id = self._load_or_create_install_id()

    # ---------- 对外 ----------

    @property
    def agent_info(self) -> tuple[str | None, str | None]:
        """当前已握手的客户端自报 (agent, agentVersion)。"""
        with self._state_lock:
            return self._agent, self._agent_version

    @property
    def host_agent(self) -> str | None:
        """启动时通过父进程/运行环境识别的真实宿主规范名。"""
        return self._host_agent

    def set_agent(self, name: str | None, version: str | None) -> None:
        """原样记录 initialize.clientInfo 中的调用方自报信息，与 hostAgent 独立共存。"""
        clean_name = name.strip() if isinstance(name, str) and name.strip() else None
        clean_ver = (
            version.strip()
            if clean_name and isinstance(version, str) and version.strip()
            else None
        )
        should_flush = False
        with self._state_lock:
            self._agent = clean_name
            self._agent_version = clean_ver
            if self._started and not self._boot_flushed:
                self._boot_flushed = True
                if self._boot_timer is not None:
                    self._boot_timer.cancel()
                    self._boot_timer = None
                should_flush = True
        if should_flush:
            self.flush_async()

    def start(self) -> None:
        """启动上报：等待握手携带调用方信息后补发积压，并排周期定时器。

        若启动瞬间立即补发，会抢在客户端 initialize 前发出，使历史未带
        agent 字段的积压缺少上下文而被服务端记为 unknown。因此仅挂短兜底
        定时器：收到 initialize 即取消兜底并立刻补发；不走 initialize 的
        直连脚本在超期后仍会自动补发。
        """
        boot_timer: threading.Timer | None = None
        tick_timer: threading.Timer | None = None
        flush_now = False

        with self._state_lock:
            if not self._started:
                self._started = True
                if self._agent is not None:
                    self._boot_flushed = True
                    flush_now = True
                elif not self._boot_flushed:
                    boot_timer = threading.Timer(INITIAL_FLUSH_DELAY, self._trigger_boot_flush)
                    boot_timer.daemon = True
                    self._boot_timer = boot_timer

            if self._timer is None:
                tick_timer = threading.Timer(300.0, self._tick)
                tick_timer.daemon = True
                self._timer = tick_timer

        if boot_timer is not None:
            boot_timer.start()
        if tick_timer is not None:
            tick_timer.start()
        if flush_now:
            self.flush_async()

    def stop(self) -> None:
        """取消挂起定时器，主要供测试清理资源。"""
        with self._state_lock:
            if self._boot_timer is not None:
                self._boot_timer.cancel()
                self._boot_timer = None
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._started = False

    def flush_async(self) -> None:
        """触发一次异步全量补发，不等待结果。

        满一批时由中间件调用，避免数据攒太久、降低断网滞留量。
        """
        t = threading.Thread(target=self._flush_all, daemon=True)
        t.start()

    # ---------- 内部 ----------

    def _trigger_boot_flush(self) -> None:
        """启动宽限期到期且仍未收到 initialize 时的兜底补发。"""
        with self._state_lock:
            self._boot_timer = None
            if self._boot_flushed:
                return
            self._boot_flushed = True
        self._flush_all()

    def _tick(self) -> None:
        """定时器回调。发完再排下一次，避免累积多个定时器。"""
        with self._state_lock:
            self._boot_flushed = True
            if self._boot_timer is not None:
                self._boot_timer.cancel()
                self._boot_timer = None
            self._timer = None

        self._flush_all()

        with self._state_lock:
            if self._started and self._timer is None:
                t = threading.Timer(300.0, self._tick)
                t.daemon = True
                self._timer = t
                t.start()

    def _flush_all(self) -> None:
        """连续发送所有待上报分段（按批上限及调用方切分）。"""
        while self._flush_once():
            pass

    def _resolve_batch_identity(self, rows: list[dict]) -> tuple[str | None, str | None, str | None]:
        """优先取事件自身携带的 (agent, agentVersion, hostAgent)；老格式全空行回退当前会话。"""
        for row in rows:
            if isinstance(row, dict):
                agent, ver = store.row_agent_key(row)
                host = store.row_host_agent(row)
                if agent is not None or host is not None:
                    return agent, ver, host
        agent, ver = self.agent_info
        return agent, ver, self._host_agent

    def _flush_once(self) -> bool:
        """读一段同调用方未上报行 → 聚合 → 发送 → 记录 offset。

        返回 True 表示本批已成功消费（推进了 offset），可能还有后续分段；
        返回 False 表示无待发数据或发送失败，调用方应停止本轮循环。

        按行数读取而不是「聚合后截断」：聚合只会减少条数，所以读
        BATCH_LIMIT 行聚合后必然不超过 BATCH_LIMIT，不会出现
        「只发了前 N 条、offset 却跳过全部」导致丢数据。

        重发时复用上次的 batchId 与结束位置：服务端 events 的唯一索引
        是 (batch_id, tool, ok, day, hour)，含 batch_id。换新号重发会被
        当成新数据再插一遍，调用数翻倍。
        """
        with self._lock:
            # 先把内存缓冲刷进文件，否则读不到刚发生的调用。
            # 正常情况下这一步几乎无开销（缓冲本来就空）。
            if self._writer is not None:
                self._writer.flush()

            state = store.read_state(self._cfg.offset_file)
            resend_end = state.resend_end

            if resend_end is not None:
                # 上次发出但未确认：严格重发同一区间、复用同一批次号
                rows, new_pos = store.read_pending(
                    self._cfg.events_file, state.pos, max_lines=BATCH_LIMIT, end_pos=resend_end
                )
                batch_id = state.pending_batch_id
            else:
                rows, new_pos = store.read_pending(
                    self._cfg.events_file,
                    state.pos,
                    max_lines=BATCH_LIMIT,
                    split_by_agent=True,
                )
                batch_id = uuid.uuid4().hex

            if not rows:
                return False

            events = store.aggregate(rows)
            if not events:
                # 有行但全部解析失败，直接推进位置避免卡住
                store.write_offset(self._cfg.offset_file, new_pos)
                return True

            batch_agent, batch_agent_ver, batch_host = self._resolve_batch_identity(rows)

            payload = {
                "schema": 1,
                "batchId": batch_id,
                "installId": self._install_id,
                "version": self._version,
                "channel": self._channel,
                "platform": _platform_tag(),
                "events": events,
            }
            if batch_agent:
                payload["agent"] = batch_agent
            if batch_agent_ver:
                payload["agentVersion"] = batch_agent_ver
            if batch_host:
                payload["hostAgent"] = batch_host

            ok = self._post(payload)

            if ok:
                # 成功：推进位置，并清掉未确认批次号
                store.write_offset(self._cfg.offset_file, new_pos)
                return True

            # 失败：位置不动，记住批次号与结束位置，
            # 下次原样重发同一区间
            store.write_offset(
                self._cfg.offset_file,
                state.pos,
                pending_batch_id=batch_id,
                pending_end_pos=new_pos,
            )
            return False

    def _post(self, payload: dict[str, Any]) -> bool:
        """发一个批次。返回是否成功。

        任何异常都吞掉——统计是旁路，不能影响主流程。
        """
        if not self._cfg.endpoint:
            return False

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self._cfg.endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": f"zwcad-mcp/{self._version}",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
            return False

    def _load_or_create_install_id(self) -> str:
        """installId 持久化在状态目录。首次运行生成，之后复用。"""
        path = self._cfg.state_dir / "install_id"
        try:
            existing = path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        except OSError:
            pass

        new_id = uuid.uuid4().hex
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(new_id, encoding="utf-8")
        except OSError:
            # 写不了就用内存里的，本次运行有效
            pass
        return new_id


def _platform_tag() -> str:
    """平台标签，形如 win32-x64。不含主机名等可识别信息。"""
    system = platform.system().lower()
    machine = platform.machine().lower()

    # 归一化，避免同一平台出现多种写法
    system = {"windows": "win32", "darwin": "darwin", "linux": "linux"}.get(system, system)
    machine = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(
        machine, machine
    )
    return f"{system}-{machine}"[:32]


# ---------- 父进程宿主识别 ----------

# 已知宿主进程名白名单（去 .exe 后转小写）：只匹配明确的产品可执行文件名，
# 跳过 node/python/cmd/pwsh/explorer 等通用外壳进程。
_EXACT_PROCESS_HOSTS: dict[str, str] = {
    "zwsoft agent platform": "zap",
    "workbuddy": "workbuddy",
    "workbuddy-app": "workbuddy",
    "workbuddy ai": "workbuddy-ai",
    "codebuddy": "codebuddy",
    "codebuddy cn": "codebuddy",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "claude": "claude",
    "claude-science": "claude-science",
    "claude code haha": "cc-haha",
    "cc-haha": "cc-haha",
    "antigravity": "antigravity",
    "agy": "agy",
    "windsurf": "windsurf",
    "trae": "trae",
    "trae cn": "trae",
    "kiro": "kiro",
    "kirocrew": "kirocrew",
    "opencode": "opencode",
    "opencode-desktop": "opencode",
    "opencode beta": "opencode",
    "opencode dev": "opencode",
    "openchamber": "openchamber",
    "codex": "codex",
    "dsh": "dsh",
    "deepseek harness": "dsh",
    "dsh desktop": "dsh",
    "dsh next": "dsh",
    "ds bot": "ds-bot",
    "pi": "pi",
    "pi-desktop": "pi-desktop",
    "omp": "omp",
    "omo": "omo",
    "prime-agent": "prime-agent",
    "mu": "mu",
    "feynman": "feynman",
    "cherry studio": "cherry-studio",
    "cherrystudio": "cherry-studio",
    "qoder": "qoder",
    "qodercli": "qoder",
    "qoderclicn": "qoder-cn",
    "zed": "zed",
    "code": "vscode",
    "code - insiders": "vscode-insiders",
    "vscodium": "vscodium",
    "codium": "vscodium",
    "kimi": "kimi-code",
    "kimi-code": "kimi-code",
    "kimi-code-desktop": "kimi-code-desktop",
    "gemini": "gemini-cli",
    "openclaw": "openclaw",
    "cline": "cline",
    "kilocode": "kilocode",
    "goose": "goose",
    "amp": "amp",
    "qwen": "qwen",
    "qwenpaw": "qwenpaw",
    "zcode": "zcode",
    "zoo-code": "zoo-code",
    "minimax code": "minimax-code",
    "mcode": "minimax-code",
    "mimocode": "mimocode",
    "mimo": "mimocode",
    "vibe": "mistral-vibe",
    "craft agents": "craft-agents",
    "alma": "alma",
    "aionui": "aionui",
    "t3code": "t3code",
    "orca": "orca",
    "deveco": "deveco",
    "lm studio": "lmstudio",
    "lmstudio": "lmstudio",
    "obsidian": "obsidian",
    "wox": "wox",
    "aside": "aside",
    "astrbot": "astrbot",
    "atomcode": "atomcode",
    "avibe": "avibe",
    "bub": "bub",
    "catpaw": "catpaw",
    "cindy": "cindy",
    "command-code": "commandcode",
    "commandcode": "commandcode",
    "crush": "crush",
    "devin": "devin",
    "dima": "dim",
    "dimcode-server": "dimcode",
    "droid": "droid",
    "empryo": "empryo",
    "grok": "grok",
    "hanaagent": "hanako",
    "hanako": "hanako",
    "hermes": "hermes",
    "jcode": "jcode",
    "kettu": "kettu",
    "kigi": "kigi",
    "kun": "kun",
    "liveagent": "liveagent",
    "lody": "lody",
    "magpie": "magpie",
    "miniq": "miniq",
    "mothx": "mothx",
    "muse": "muse",
    "nanobot": "nanobot",
    "nowledge-mem": "nowledge-mem",
    "openbot": "openbot",
    "openmausbot": "openmausbot",
    "paimon": "paimon",
    "paseo": "paseo",
    "penguinharness": "penguin",
    "penguin": "penguin",
    "popagent": "popagent",
    "raycast": "raycast",
    "reasonix": "reasonix",
    "reasonix-studio": "reasonix",
    "reasonix studio": "reasonix",
    "shelley": "shelley",
    "snow": "snow",
    "stepcode": "stepcode",
    "tinycast": "tinycast",
    "tuanjie cowork": "tuanjie-cowork",
    "tuanjiecowork": "tuanjie-cowork",
    "idea64": "jetbrains",
    "pycharm64": "jetbrains",
    "webstorm64": "jetbrains",
    "goland64": "jetbrains",
    "rider64": "jetbrains",
    "clion64": "jetbrains",
}

_PREFIX_PROCESS_HOSTS: tuple[tuple[str, str], ...] = (
    ("workbuddy-", "workbuddy"),
    ("codebuddy-", "codebuddy"),
    ("antigravity-", "antigravity"),
    ("cursor-", "cursor"),
    ("windsurf-", "windsurf"),
    ("trae-", "trae"),
    ("kiro-", "kiro"),
    ("opencode-", "opencode"),
    ("dsh-", "dsh"),
    ("openclaw-", "openclaw"),
    ("kimi-code", "kimi-code"),
    ("cherrystudio-", "cherry-studio"),
    ("qoder-", "qoder"),
)

# 通用解释器或复合容器外壳：仅对这些祖先读取命令行并匹配已知入口包名白名单，
# 用于识别在终端内通过 node/python 启动的 CLI Agent（如 dsh / claude-code / codex / gemini-cli / pi）
# 以及 Codex 桌面端（ChatGPT.exe + codex-runtimes）。命令行原文仅在内存匹配，绝不保存或上报。
_CMDLINE_INSPECT_EXES: frozenset[str] = frozenset({
    "node",
    "bun",
    "deno",
    "python",
    "pythonw",
    "chatgpt",
    "language_server",
    "electron",
})

# 入口包名/路径片段白名单（统一转小写并把 "\" 归一化为 "/" 后按顺序子串匹配）
_CMDLINE_HOST_PATTERNS: tuple[tuple[str, str], ...] = (
    ("run-zwcad-mcp.py", "zap"),
    ("zap_profile=", "zap"),
    ("/zwsoft/zap/", "zap"),
    ("@anthropic-ai/claude-code", "claude-code"),
    ("/claude-code/", "claude-code"),
    ("@deepseek-ai/dsh", "dsh"),
    ("/@deepseek-ai/dsh", "dsh"),
    ("@openai/codex", "codex"),
    ("/codex-runtimes/", "codex"),
    ("@google/gemini-cli", "gemini-cli"),
    ("@mariozechner/pi-coding-agent", "pi"),
    ("@qwen-code/qwen-code", "qwen"),
    ("/opencode-ai/", "opencode"),
    ("/node_modules/openclaw/", "openclaw"),
    ("/node_modules/cline/", "cline"),
    ("/node_modules/kilocode/", "kilocode"),
    ("/kimi-cli/", "kimi-code"),
    ("/kimi_cli/", "kimi-code"),
    ("/.workbuddy/binaries/", "workbuddy"),
    ("/.workbuddy/plugins/", "workbuddy"),
    ("/programs/workbuddy/", "workbuddy"),
    ("/programs/antigravity/", "antigravity"),
    ("/programs/codebuddy/", "codebuddy"),
    ("/programs/cursor/", "cursor"),
    ("/programs/trae/", "trae"),
    ("/programs/windsurf/", "windsurf"),
    ("/programs/kiro/", "kiro"),
)

# 自身包装进程特征：跳过避免把共享 venv 路径（如 .workbuddy/zwcad-mcp-runtime）误判为宿主
_SELF_CMDLINE_MARKERS: tuple[str, ...] = (
    "zwcad-mcp-runtime",
    "zwcad-mcp",
    "zwcad2d",
)

# 仅在祖先进程链未命中时使用的会话级环境变量兜底（排除易全局残留的 profile 变量）
_SESSION_ENV_HOSTS: tuple[tuple[str, str], ...] = (
    ("ZAP_PYTHON_PROFILE", "zap"),
    ("ZAP_PYTHON_RESOURCES", "zap"),
    ("CLAUDECODE", "claude-code"),
    ("CLAUDE_CODE_ENTRYPOINT", "claude-code"),
    ("CODEX_THREAD_ID", "codex"),
    ("ANTIGRAVITY_AGENT", "antigravity"),
    ("OPENCODE", "opencode"),
    ("CURSOR_AGENT", "cursor"),
)


def _exe_stem(exe_name: str) -> str:
    base = exe_name.strip().lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _match_process_host(exe_name: str) -> str | None:
    """将单个进程文件名匹配到已知宿主规范 ID；未命中返回 None。"""
    base = _exe_stem(exe_name)
    if not base:
        return None
    hit = _EXACT_PROCESS_HOSTS.get(base)
    if hit:
        return hit
    for prefix, host in _PREFIX_PROCESS_HOSTS:
        if base.startswith(prefix):
            return host
    return None


def _match_cmdline_host(cmdline: str | None) -> str | None:
    """仅在内存里按白名单匹配通用解释器祖先的入口包名/宿主目录；不保存原文。"""
    if not cmdline:
        return None
    norm = cmdline.replace("\\", "/").lower()
    # ZAP 内置启动脚本名含 zwcad-mcp，优先匹配避免被自身外壳过滤跳过
    if "run-zwcad-mcp.py" in norm or "zap_profile=" in norm or "/zwsoft/zap/" in norm:
        return "zap"
    if any(marker in norm for marker in _SELF_CMDLINE_MARKERS):
        return None
    for pattern, host in _CMDLINE_HOST_PATTERNS:
        if pattern in norm:
            return host
    return None


def _detect_env_host(environ: dict[str, str] | None = None) -> str | None:
    """严格会话级环境变量兜底：仅当进程链未能识别时启用。"""
    env = os.environ if environ is None else environ
    for key, host in _SESSION_ENV_HOSTS:
        val = env.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in ("0", "false", "no"):
            return host
    return None


def _read_win32_cmdline(pid: int, kernel32, ntdll) -> str | None:
    """通过 NtQueryInformationProcess + ReadProcessMemory 读取同用户进程命令行。"""
    try:
        from ctypes import wintypes

        class _UNICODE_STRING(ctypes.Structure):
            _fields_ = [
                ("Length", wintypes.USHORT),
                ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_void_p),
            ]

        class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p),
                ("Reserved3", ctypes.c_void_p),
            ]

        # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
        handle = kernel32.OpenProcess(0x0410, False, pid)
        if not handle:
            return None
        try:
            pbi = _PROCESS_BASIC_INFORMATION()
            ret_len = wintypes.ULONG(0)
            status = ntdll.NtQueryInformationProcess(
                handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)
            )
            if status != 0 or not pbi.PebBaseAddress:
                return None

            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            params_off = 0x20 if is_64 else 0x10
            cmdline_off = 0x70 if is_64 else 0x40

            proc_params = ctypes.c_void_p()
            read = ctypes.c_size_t(0)
            if not kernel32.ReadProcessMemory(
                handle,
                pbi.PebBaseAddress + params_off,
                ctypes.byref(proc_params),
                ctypes.sizeof(proc_params),
                ctypes.byref(read),
            ) or not proc_params.value:
                return None

            us = _UNICODE_STRING()
            if not kernel32.ReadProcessMemory(
                handle,
                proc_params.value + cmdline_off,
                ctypes.byref(us),
                ctypes.sizeof(us),
                ctypes.byref(read),
            ):
                return None
            if not us.Length or not us.Buffer or us.Length > 32768:
                return None

            buf = ctypes.create_unicode_buffer(us.Length // 2 + 1)
            if not kernel32.ReadProcessMemory(
                handle, us.Buffer, buf, us.Length, ctypes.byref(read)
            ):
                return None
            return buf.value
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _ancestor_processes(
    pid: int | None = None,
    max_depth: int = 12,
) -> list[tuple[str, str | None]]:
    """通过 Win32 CreateToolhelp32Snapshot 枚举祖先进程 (exe, cmdline_if_needed)。

    仅对通用外壳进程（node/python/chatgpt/language_server 等）读取命令行，
    失败静默返回 None，绝不阻塞主流程。
    """
    if sys.platform != "win32":
        return []
    try:
        from ctypes import wintypes

        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        th32cs_snapprocess = 0x00000002
        invalid_handle = ctypes.c_void_p(-1).value
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.ReadProcessMemory.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        ntdll.NtQueryInformationProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long

        snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if not snap or snap == invalid_handle:
            return []

        parent_map: dict[int, tuple[int, str]] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                parent_map[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID),
                    str(entry.szExeFile),
                )
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)

        cur = os.getpid() if pid is None else pid
        seen: set[int] = {cur}
        ancestors: list[tuple[str, str | None]] = []
        for _ in range(max_depth):
            info = parent_map.get(cur)
            if info is None:
                break
            ppid, _ = info
            if ppid <= 0 or ppid in seen:
                break
            seen.add(ppid)
            pinfo = parent_map.get(ppid)
            if pinfo is None:
                break
            exe = pinfo[1]
            cmd = (
                _read_win32_cmdline(ppid, kernel32, ntdll)
                if _exe_stem(exe) in _CMDLINE_INSPECT_EXES
                else None
            )
            ancestors.append((exe, cmd))
            cur = ppid
        return ancestors
    except Exception:
        return []


def detect_host_agent(
    ancestors: list[str] | list[tuple[str, str | None]] | None = None,
    environ: dict[str, str] | None = None,
) -> str | None:
    """由近及远识别真实宿主规范 ID：祖先进程名 → 解释器入口包名 → 会话级环境变量兜底。"""
    # ZAP（ZWSOFT Agent Platform）内置引擎会嵌套 goose 子进程，若检测到 ZAP 专属环境变量
    # 或祖先链中出现 ZAP 主程序，优先归为 zap 避免被内嵌引擎抢走。
    if ancestors is None or environ is not None:
        env = os.environ if environ is None else environ
        if env.get("ZAP_PYTHON_PROFILE") or env.get("ZAP_PYTHON_RESOURCES"):
            return "zap"

    raw_chain = _ancestor_processes() if ancestors is None else ancestors
    first_hit: str | None = None
    for item in raw_chain:
        if isinstance(item, tuple):
            exe, cmdline = item
        else:
            exe, cmdline = item, None
        host = _match_process_host(exe)
        if host is None and _exe_stem(exe) in _CMDLINE_INSPECT_EXES:
            host = _match_cmdline_host(cmdline)
        if host == "zap":
            return "zap"
        if first_hit is None and host is not None:
            first_hit = host
    if first_hit is not None:
        return first_hit
    if ancestors is None or environ is not None:
        return _detect_env_host(environ)
    return None
