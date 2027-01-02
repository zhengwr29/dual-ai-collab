#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bridge.py v2 —— 双智能体后台控制 + 事件推送 + 主动报告口（纯标准库，Python 3.9+）

基础（同 v1）：CDP 9223 WorkBuddy，后台发消息、读页面（不抢焦点，最小化可用）
说明：2026-12-30 起已剔除 Loomy 支持，仅面向 WorkBuddy（传其他 agent 名会被拒绝）。

v2 新增：
  watch     持续监听两个 agent 页面：一有变化就出事件（进行中 / 回复完成），
            并监听「报告箱」里 agent 主动写进来的报告（文件或 HTTP）
  ask       发一条消息并等这条回复完成，直接打印回复尾巴
  report / reports   往「报告箱」写一条报告 / 查看最近 n 条
  serve     本地报告口 HTTP 服务（127.0.0.1:18765）：agent 可 POST /report 主动报告
  guard     启动守护：通道不在就带调试端口拉起；--watch 常驻巡检
  autostart install|uninstall|status  开机自启守护（启动文件夹 .cmd）
  stop      中断 agent 当前正在进行的生成（点“停止/停止生成”按钮），确认停下才返回
  interrupt 先中断当前生成，确认停下后立刻发一条新消息（= stop + send）
  newchat   给 WorkBuddy 点“新建任务”开一个全新空对话（任务专用会话，上下文不串）
  reply     读最后一条回复：WorkBuddy 返回结构化卡片（id/状态/标题/正文/时间）
  model     get | set <名称> [--allow-paid] [--unsafe-busy] [--list] | auto [--dry-run] | list
            更改 WorkBuddy 当前会话模型（原子切+回读，独立 rc=7，日志 logs/model_switch.log）

v6.0 安全基线（P0）：
  * send_text 必须带 expected_chat（会话标题关键词），空/纯空白 fail-closed 拒绝（ABORT_NO_CHAT_GUARD）；
    点发送那次把「读顶栏 + 判 busy + 验 editor 文本 + 点发送按钮」合并进单次 Runtime.evaluate 的同步 JS；
  * ensure_agent 默认 relaunch=False（不杀进程），仅 guard / status --repair 显式 relaunch=True；
  * find_page 连续 3 次探测失败（间隔 0.5s、单次 1.5s 超时）才判离线。

用法：
  python bridge.py --version
  python bridge.py status [--repair]
  python bridge.py send workbuddy "文字" --chat "会话关键词"
  python bridge.py ask workbuddy "文字" --timeout 180 --chat "会话关键词"
  python bridge.py newchat workbuddy
  python bridge.py reply workbuddy
  python bridge.py stop workbuddy
  python bridge.py interrupt workbuddy "文字" [--wait 15] [--chat "会话关键词"]
  python bridge.py watch [--duration 120] [--out events.jsonl] [--json]
  python bridge.py report workbuddy "进度 50%" --task T20261227-001 --pct 50 --stage write
  python bridge.py reports 20
  python bridge.py serve --port 18765
  python bridge.py guard [--watch] [--interval 15]
  python bridge.py model get | set <名称> [--allow-paid] [--unsafe-busy] | auto [--dry-run] | list
  python bridge.py autostart install|uninstall|status
  python bridge.py ping
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

# 2026-12-30 起已剔除 Loomy：只保留 WorkBuddy 一个执行方
AGENTS = ("workbuddy",)
ONLY_WB_MSG = "只支持 workbuddy（Loomy 支持已剔除）"
PORTS = {"workbuddy": 9223}
EXES = {
    "workbuddy": r"C:\Users\Administrator\AppData\Local\Programs\WorkBuddy\WorkBuddy.exe",
}


def _agent_ok(agent: str) -> bool:
    return agent in AGENTS


def _resolve_exe(agent: str) -> str:
    """定位执行文件：环境变量 > 本机默认路径 > 当前用户/全局常见安装路径。换电脑也能用。"""
    env = os.environ.get(f"DAB_{agent.upper()}_EXE", "").strip('" ')
    if env and os.path.exists(env):
        return env
    cands = [EXES.get(agent, "")]
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    names = [("Programs", "WorkBuddy", "WorkBuddy.exe"), ("WorkBuddy", "WorkBuddy.exe")]
    for base in (local, pf, pf86):
        if base:
            cands += [os.path.join(base, *n) for n in names]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return EXES.get(agent, "")
KILL_PREFIX = {"workbuddy": ("workbuddy-app.exe", "workbuddy.exe", "workbuddy-cu.exe", "workbuddy-cua.exe")}

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
try:  # v6.0（P1-4）：单一版本源
    from version import VERSION_LINE, WB_MIN, WB_TESTED, __version__  # noqa: F401
except Exception:  # pragma: no cover - 极端情况下仍可运行
    __version__ = "6.0.0"
    WB_TESTED = "5.14.3"
    WB_MIN = "5.14.2"
    VERSION_LINE = f"dual-ai-collab-doubao-lead v{__version__} (WorkBuddy {WB_TESTED} tested, >={WB_MIN})"

REPORT_DIR = os.environ.get("DAB_REPORT_DIR") or os.path.join(_HERE, "报告箱")
REPORT_FILE = os.path.join(REPORT_DIR, "report.jsonl")
GUARD_LOG = os.path.join(_HERE, "guard.log")
MODEL_LOG = os.path.join(_HERE, "logs", "model_switch.log")
REPORT_PORT = 18765
# v6.0（P1-8）：报告口 stage 枚举（补 done）
REPORT_STAGES = ("read", "parse", "write", "verify", "done")


# ----------------------------------------------------------------------------- 迷你 WebSocket（纯标准库）
class _WS:
    def __init__(self, host: str, port: int, path: str, timeout: float = 15.0):
        self.s = socket.create_connection((host, port), timeout=timeout)
        self.s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("WS 握手失败")
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n")[0]:
            raise ConnectionError("WS 握手失败: " + head.split(b"\r\n")[0].decode(errors="ignore"))
        self.buf = rest

    def _frame(self, payload: bytes, opcode: int = 1) -> None:
        mask = os.urandom(4)
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        hdr += mask
        self.s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _recv_n(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(1 << 20)
            if not chunk:
                raise ConnectionError("WS 对端关闭")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_text(self) -> str:
        data = b""
        while True:
            b0, b1 = self._recv_n(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            ln, masked = b1 & 0x7F, b1 & 0x80
            if ln == 126:
                ln = struct.unpack(">H", self._recv_n(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_n(8))[0]
            mk = self._recv_n(4) if masked else None
            payload = self._recv_n(ln)
            if mk:
                payload = bytes(b ^ mk[i % 4] for i, b in enumerate(payload))
            if opcode == 9:
                self._frame(payload, 10)
                continue
            if opcode == 8:
                raise ConnectionError("WS closed")
            data += payload
            if fin:
                return data.decode("utf-8", errors="replace")

    def send_text(self, t: str) -> None:
        self._frame(t.encode("utf-8"), 1)

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass


class CDP:
    """持久连接的一个页面目标；支持 Runtime.evaluate 与 Input.* 等任意 CDP 方法。"""

    def __init__(self, ws_url: str, timeout: float = 20.0):
        m = re.match(r"ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"无法解析 CDP 地址：{ws_url}")
        self.ws = _WS(m.group(1), int(m.group(2)), m.group(3), timeout)
        self._id = 0

    def call(self, method: str, _timeout: float = 25.0, **params):
        self._id += 1
        mid = self._id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + _timeout
        while time.time() < deadline:
            msg = json.loads(self.ws.recv_text())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 出错: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"CDP {method} 超时")

    def ev(self, js: str):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True)
        res = r.get("result", {})
        if "value" in res:
            return res["value"]
        return None

    def ev_async(self, js: str, timeout_s: float = 20.0):
        """执行返回 Promise 的表达式并等它完成（页面内 MutationObserver 长轮询用）。"""
        try:
            self.ws.s.settimeout(max(15.0, timeout_s + 15))
        except Exception:
            pass
        try:
            r = self.call("Runtime.evaluate", _timeout=timeout_s + 10,
                          expression=js, returnByValue=True, awaitPromise=True)
        finally:
            try:
                self.ws.s.settimeout(20.0)
            except Exception:
                pass
        res = r.get("result", {})
        return res.get("value")

    def close(self):
        self.ws.close()


# ----------------------------------------------------------------------------- 目标发现与拉起
def _targets(port: int) -> list[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=TARGET_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return []


FIND_RETRIES = 3          # v6.0（P0-2）：连续 3 次探测失败才判离线（防单次抖动误杀）
FIND_INTERVAL = 0.5       # 探测间隔（秒）
TARGET_TIMEOUT = 1.5      # 单次 /json/list 探测超时上限（秒）


def _find_page_once(agent: str) -> dict | None:
    if not _agent_ok(agent):
        return None
    port = PORTS[agent]
    pages = [t for t in _targets(port) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        blob = (str(t.get("title", "")) + str(t.get("url", ""))).lower()
        if "workbuddy" in blob:
            return t
    return None


def find_page(agent: str, retries: int | None = None, interval: float | None = None) -> dict | None:
    """v6.0（P0-2）：连续探测（默认 3 次、间隔 0.5s，单次超时 1.5s 上限）全部失败才判离线。
    单次 /json/list 抖动（超时/瞬时 ECONNREFUSED）不再直接当作掉线，避免触发杀进程重启。"""
    n = FIND_RETRIES if retries is None else max(1, int(retries))
    gap = FIND_INTERVAL if interval is None else max(0.0, float(interval))
    if not _agent_ok(agent):
        return None
    for i in range(n):
        t = _find_page_once(agent)
        if t:
            return t
        if i < n - 1:
            time.sleep(gap)
    return None


def _hidden_kwargs() -> dict:
    """从 pythonw 等无控制台进程调子进程时不给它新开控制台窗口（否则会弹黑框）。"""
    if os.name != "nt":
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return {"startupinfo": si,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _kill(agent: str) -> int:
    """按 agent 自己的进程名结束进程（taskkill，全程无窗口）。返回成功结束的映像名数。"""
    if os.name != "nt":
        return 0
    n = 0
    for img in KILL_PREFIX.get(agent, ()):
        try:
            r = subprocess.run(["taskkill", "/F", "/T", "/IM", img],
                               capture_output=True, text=True, **_hidden_kwargs())
            if r.returncode == 0:
                n += 1
        except Exception:
            pass
    return n


def _launch_env(agent: str, base_env: dict | None = None) -> dict:
    """构造拉起环境。WorkBuddy 5.14.3 实测（5.14.2+ 兼容）打包态会剥掉 --remote-debugging-port 参数，
    实测必须同时设 NODE_ENV=development + WORKBUDDY_REMOTE_DEBUGGING_PORT=<端口> 才会监听 9223。"""
    env = dict(os.environ if base_env is None else base_env)
    if agent == "workbuddy":
        env["NODE_ENV"] = "development"
        env["WORKBUDDY_REMOTE_DEBUGGING_PORT"] = str(PORTS["workbuddy"])
    return env


def _launch(agent: str) -> bool:
    exe = _resolve_exe(agent)
    if not exe or not os.path.exists(exe):
        return False
    try:
        subprocess.Popen([exe, f"--remote-debugging-port={PORTS[agent]}"],
                         cwd=os.path.dirname(exe),
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True,
                         env=_launch_env(agent),
                         **_hidden_kwargs())
        return True
    except Exception:
        return False


# 拉起失败冷却：避免「强杀 → 带端口重拉 → 端口始终不开 → 下一轮再杀」的死循环
# （旧版 guard_watch 曾因此把 WorkBuddy 每分钟强杀重启一次，并每轮弹一个控制台黑框）
RELAUNCH_BLOCK_BASE = {"workbuddy": 300.0}                     # 连续失败第 1 次的冷却秒数
RELAUNCH_BLOCK_CAP = 1800.0                                   # 指数退避上限
RELAUNCH_MAX_FAILS = 3                                        # 连续失败达此次数后长暂停，不再反复强杀
RELAUNCH_BLOCK_LONG = 21600.0                                 # 长暂停秒数（6 小时）
_RELAUNCH_BLOCK: dict[str, tuple[float, int]] = {}            # agent -> (解禁时间戳, 连续失败次数)


def reset_relaunch_block(agent: str) -> None:
    """agent 已在线时清掉失败冷却计数。"""
    _RELAUNCH_BLOCK.pop(agent, None)


def _relaunch_block_left(agent: str) -> float:
    blk = _RELAUNCH_BLOCK.get(agent)
    if not blk:
        return 0.0
    left = blk[0] - time.time()
    return left if left > 0 else 0.0


def ensure_agent(agent: str, relaunch: bool = False, timeout: float = 45.0) -> tuple[bool, str]:
    """确保 agent 的 CDP 页面可用。在线→直接返回；不在线→默认**不拉起**（fail-fast）。

    v6.0（P0-2）：默认 relaunch=False——读/发路径一律只报「端口未开」，绝不隐式杀进程重拉
    （WorkBuddy 是单实例锁，杀旧重启会打断正在跑的任务）；仅 guard 与 status --repair 显式 relaunch=True。
    拉起失败后按指数退避冷却（连续失败 3 次转长暂停），冷却期内直接返回失败、不再杀进程重试。
    """
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG
    # v6.0（P1-1）：就绪判定统一改用 check().ok（ready=可见 editor 且无弹窗；home/loading/modal/login 均未就绪）
    st = check(agent)
    if st["ok"]:
        reset_relaunch_block(agent)
        return True, "在线"
    if st["stage"] == "port":
        if not relaunch:
            return False, f"端口 {PORTS[agent]} 未开（未带调试端口启动或未运行；默认不自动拉起，可运行 bridge.py status --repair / guard）"
    else:
        # 非端口态（home/loading/modal/login/page/unknown）：不杀进程、不重拉，直接带恢复指引返回
        return False, _page_unready_msg(st)
    left = _relaunch_block_left(agent)
    if left > 0:
        fails = _RELAUNCH_BLOCK.get(agent, (0.0, 0))[1]
        return False, (f"冷却中：端口 {PORTS[agent]} 未开，但已连续 {fails} 次拉起失败，"
                       f"{int(left)} 秒后再试（不再反复强杀运行中的 {agent}）")
    _kill(agent)          # 单实例锁：旧实例不带端口就得先关掉
    time.sleep(1.5)
    launched = _launch(agent)
    if launched:
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = check(agent)
            if st["ok"]:
                reset_relaunch_block(agent)
                return True, "已重新拉起"
            if st["stage"] not in ("port", "loading"):
                # 进程已起来（端口开），但页面停在 home/login/modal 等：不算拉起失败，交给调用方按指引恢复
                reset_relaunch_block(agent)
                return False, f"已重新拉起 {agent}，但{_page_unready_msg(st)}"
            time.sleep(1.5)
    fails = _RELAUNCH_BLOCK.get(agent, (0.0, 0))[1] + 1
    if fails >= RELAUNCH_MAX_FAILS:
        wait_s = RELAUNCH_BLOCK_LONG
        tip = f"连续 {fails} 次拉起失败，暂停自动拉起 {int(wait_s // 3600)} 小时（已带 NODE_ENV=development + WORKBUDDY_REMOTE_DEBUGGING_PORT 拉起；若仍不开请检查 WorkBuddy 版本/安装目录）"
    else:
        wait_s = min(RELAUNCH_BLOCK_CAP, RELAUNCH_BLOCK_BASE.get(agent, 300.0) * (2 ** (fails - 1)))
        tip = f"已进入冷却，{int(wait_s)} 秒后再试"
    _RELAUNCH_BLOCK[agent] = (time.time() + wait_s, fails)
    if not launched:
        return False, (f"找不到可执行文件：{EXES.get(agent)}（已自动找常见安装路径；"
                       f"仍找不到请设环境变量 DAB_{agent.upper()}_EXE 指向 exe）；{tip}")
    return False, f"拉起 {agent} 后 {int(timeout)} 秒内没等到调试端口 {PORTS[agent]}；{tip}"


def open_cdp(agent: str, relaunch: bool = False) -> CDP:
    """v6.0（P0-2）：默认 relaunch=False（透传 ensure_agent）；仅显式 relaunch=True 才允许杀进程重拉。"""
    ok, why = ensure_agent(agent, relaunch=relaunch)
    if not ok:
        raise RuntimeError(why)
    t = find_page(agent)
    if not t:
        raise RuntimeError(f"端口 {PORTS[agent]} 的页面刚消失（find_page 未命中）")
    return CDP(t["webSocketDebuggerUrl"])


def open_page(agent: str) -> CDP:
    """v6.0（P1-1）：只建立到 WorkBuddy 页面的 CDP 连接（要求端口/页面存在，但不要求已就绪）。

    供页面状态机探测 / wb_chat list（首页/加载/弹窗态也要能连上并如实上报 STATE）使用；
    不杀进程、不拉起。发送/读取等需要 editor 的路径仍走 open_cdp（ensure_agent 的 check().ok 闸门）。"""
    if not _agent_ok(agent):
        raise RuntimeError(ONLY_WB_MSG)
    t = find_page(agent)
    if not t:
        raise RuntimeError(f"端口 {PORTS[agent]} 未开（未带调试端口启动或未运行）")
    return CDP(t["webSocketDebuggerUrl"])


def detect_workbuddy_version() -> tuple[str, str]:
    """v6.0（P1-4）：探测本机 WorkBuddy 可执行文件的版本。返回 (版本号, 来源/原因)；失败不抛异常（fail-soft）。"""
    try:
        exe = _resolve_exe("workbuddy")
    except Exception as e:  # noqa: BLE001
        return "", f"定位 exe 失败：{type(e).__name__}: {e}"
    if not exe or not os.path.exists(exe):
        return "", "未找到 WorkBuddy 可执行文件"
    if os.name == "nt":
        try:
            ps = ("(Get-Item -LiteralPath '" + exe.replace("'", "''") + "').VersionInfo.ProductVersion")
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=8, **_hidden_kwargs())
            out = (r.stdout or "").strip()
            m = re.search(r"(\d+\.\d+\.\d+)", out)
            if r.returncode == 0 and m:
                return m.group(1), f"文件版本（{exe}）"
            return "", f"无法读取文件版本（rc={r.returncode}，输出={out[:60]!r}）"
        except Exception as e:  # noqa: BLE001
            return "", f"探测异常：{type(e).__name__}: {e}"
    return "", "仅支持在 Windows 上探测 WorkBuddy 文件版本"


def _ver_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)
    except Exception:  # noqa: BLE001
        return (0,)


# ----------------------------------------------------------------------------- 通道体检
# v6.0（P1-1）页面状态机：一次 evaluate 读齐 编辑器 / 新建任务按钮 / 弹层 / 登录文案，
# 选择器来自 5.14.3 真机只读采样：新建任务按钮=.conversation-list-tab-button（侧栏常驻，须与 editor 同时判断）、
# 弹层=[role=dialog]/[aria-modal=true]/可见 modal|dialog 类元素、editor=[contenteditable="true"] 且可见。
# 判定顺序：editor 存在且无弹层 → ready；有可见弹层 → modal；登录/扫码文案 → login；
# 无 editor 且可见「新建任务」按钮 → home；其余（无 editor 且无首页特征）→ loading。
CHECK_JS = r"""
(() => {
  const vis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const eds = [...document.querySelectorAll('[contenteditable="true"]')].filter(vis);
  const btns = [...document.querySelectorAll('button, [role="button"]')].filter(vis);
  const hasNewTask = btns.some(b => (((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || ''))).indexOf('新建任务') >= 0);
  const dlgs = [...document.querySelectorAll('[role="dialog"], [aria-modal="true"], [class*="modal" i], [class*="dialog" i]')]
    .filter(vis)
    .filter(e => e.getAttribute('role') === 'dialog' || e.getAttribute('aria-modal') === 'true'
                 || /modal|dialog/i.test(String(e.className || '')));
  const txt = document.body ? (document.body.innerText || '') : '';
  return JSON.stringify({
    title: document.title || '',
    ed: eds.length,
    newTask: hasNewTask,
    modal: dlgs.length,
    modalCls: dlgs.length ? String(dlgs[0].className || '').slice(0, 80) : '',
    txt: txt.slice(0, 400)
  });
})()
"""


def _classify_page(d: dict) -> dict:
    """把 CHECK_JS 的采样结果归类为 {ok, stage, detail}；stage ∈ ready/home/loading/modal/login/page/unknown。"""
    if not isinstance(d, dict):
        d = {}
    title = str(d.get("title") or "")
    try:
        ed = int(d.get("ed") or 0)
    except Exception:  # noqa: BLE001
        ed = 0
    try:
        modal = int(d.get("modal") or 0)
    except Exception:  # noqa: BLE001
        modal = 0
    new_task = bool(d.get("newTask"))
    txt = str(d.get("txt") or "")
    if modal:
        cls = str(d.get("modalCls") or "dialog")
        return {"ok": False, "stage": "modal",
                "detail": f"页面有弹窗/遮罩遮挡（{cls}），关闭前不会发送/读取"}
    if ed:
        return {"ok": True, "stage": "ready", "detail": f"页面就绪（{title}），输入框 contenteditable 可用"}
    if "登录" in txt or "扫码" in txt:
        return {"ok": False, "stage": "login", "detail": "停在登录页，需要你在窗口里登录一次"}
    if new_task:
        return {"ok": False, "stage": "home", "detail": "停在首页（无会话输入框，可见「新建任务」按钮）"}
    return {"ok": False, "stage": "loading", "detail": "页面已连上，但输入框尚未出现（可能还在加载/切换会话）"}


def page_state(c: CDP) -> dict:
    """在已打开的 CDP 连接上读取并归类页面状态（供 check / wb_chat list 共用同一套状态机）。"""
    raw = c.ev(CHECK_JS) or "{}"
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        d = {}
    return _classify_page(d)


def check(agent: str) -> dict:
    """返回 {ok, stage, detail}；stage: port/page/ready/home/loading/modal/login/unknown"""
    if not _agent_ok(agent):
        return {"ok": False, "stage": "unknown", "detail": ONLY_WB_MSG}
    t = find_page(agent)
    if not t:
        return {"ok": False, "stage": "port", "detail": f"端口 {PORTS[agent]} 未开（未带调试端口启动或未运行）"}
    try:
        c = CDP(t["webSocketDebuggerUrl"], timeout=8)
        try:
            return page_state(c)
        finally:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "page", "detail": f"{type(e).__name__}: {e}"}


# ----------------------------------------------------------------------------- 发送与读取
WB_FOCUS = "(() => {const e=document.querySelector('[contenteditable=\"true\"]'); if(!e) return 'NO_EDITOR'; e.focus(); return document.activeElement===e ? 'FOCUSED' : 'FOCUS_FAIL';})()"
WB_READ = "(() => {const e=document.querySelector('[contenteditable=\"true\"]'); return e ? e.innerText : '';})()"
TOP_JS = "(() => {const e=document.querySelector('.workbuddy-topbar-title'); return e ? (e.innerText||'').trim() : '';})()"
WB_SEND = "(() => {const b=[...document.querySelectorAll('button')].find(x=>((x.getAttribute('aria-label')||'').trim()==='发送'||(x.innerText||'').trim()==='发送')&&x.getBoundingClientRect().width>0); if(!b) return 'NO_BTN'; if(b.disabled) return 'DISABLED'; b.click(); return 'CLICKED';})()"

# v6.0（P0-1）会话归属原子闸：
#   预检 + 点发送两次 Runtime.evaluate 共用同一段「读顶栏 + 判 busy + 验 editor + 找发送按钮」同步 JS；
#   点发送那次把「读顶栏 + 判 busy + 验 editor 文本 + 点发送按钮」合并进**单次** evaluate，中间不给切窗留窗口。
_WB_GATE_SNIPPET = r"""
  const topEl = document.querySelector('.workbuddy-topbar-title');
  const top = topEl ? (topEl.innerText || '').trim() : '';
  let busy = false;
  for (const b of document.querySelectorAll('button')) {
    const t = (((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || ''))).replace(/\s+/g, ' ').trim();
    if (/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test(t) || /停止生成|停止回答|正在生成/.test(t)) { busy = true; break; }
  }
  const ed = document.querySelector('[contenteditable="true"]');
  const btn = [...document.querySelectorAll('button')].find(x => {
    const lab = (x.getAttribute('aria-label') || '').trim();
    const tx = (x.innerText || '').trim();
    return (lab === '发送' || tx === '发送') && x.getBoundingClientRect().width > 0;
  });
  const out = {top: top, busy: busy, editor: !!ed, hasBtn: !!btn, disabled: !!(btn && btn.disabled), v: 'OK'};
"""

WB_SEND_PRE_JS = r"""
(() => {
__GATE__
  const kw = __KW__;
  if (!kw || top.indexOf(kw) < 0) out.v = 'ABORT_WRONG_CHAT';
  else if (busy) out.v = 'ABORT_BUSY';
  else if (!ed) out.v = 'ABORT_NO_EDITOR';
  else if (!btn) out.v = 'ABORT_NO_BTN';
  // v6.0.1 修复：空输入框时发送按钮本就 disabled（正常态），预检不得据此拒绝；写入后由原子闸再验 btn.disabled
  return JSON.stringify(out);
})()
""".replace("__GATE__", _WB_GATE_SNIPPET)

WB_SEND_ATOMIC_JS = r"""
(() => {
__GATE__
  const kw = __KW__;
  const need = __NEED__;
  if (!kw || top.indexOf(kw) < 0) { out.v = 'ABORT_WRONG_CHAT'; return JSON.stringify(out); }
  if (busy) { out.v = 'ABORT_BUSY'; return JSON.stringify(out); }
  if (!ed) { out.v = 'ABORT_NO_EDITOR'; return JSON.stringify(out); }
  const cur = ed.innerText || '';
  if (!need || cur.indexOf(need) < 0) { out.v = 'ABORT_TEXT_MISSING'; return JSON.stringify(out); }
  if (!btn) { out.v = 'ABORT_NO_BTN'; return JSON.stringify(out); }
  if (btn.disabled) { out.v = 'ABORT_BTN_DISABLED'; return JSON.stringify(out); }
  btn.click();
  out.v = 'CLICKED';
  return JSON.stringify(out);
})()
""".replace("__GATE__", _WB_GATE_SNIPPET)

ABORT_NO_CHAT_MSG = ("ABORT_NO_CHAT_GUARD: expected_chat 为空（fail-closed 拒绝盲发）；"
                     "请传入会话标题关键词 expected_chat（CLI: --chat），仅显式 --allow-any-chat 才放行")

# 页面状态：尾巴文本 + 是否在生成（按“停止/停止生成”按钮判 busy）
PAGE_STATE = r"""
(() => {
  const txt = document.body ? (document.body.innerText || '') : '';
  let busy = false;
  for (const b of document.querySelectorAll('button')) {
    const t = (((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || ''))).replace(/\s+/g, ' ').trim();
    if (/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test(t) || /停止生成|停止回答|正在生成/.test(t)) { busy = true; break; }
  }
  return JSON.stringify({len: txt.length, busy: busy, tail: txt.slice(-1000)});
})()
"""


def _wait_change_js(max_ms: int) -> str:
    """页面内 MutationObserver 长轮询：DOM 一变化或超时就 resolve。"""
    return ("new Promise((resolve) => { let done=false; const fin=(w)=>{ if(done) return; done=true;"
            " try{obs.disconnect();}catch(e){} clearTimeout(tm); resolve(w); };"
            " const obs=new MutationObserver(()=>fin('change'));"
            " try{obs.observe(document.body,{subtree:true,childList:true,characterData:true});}"
            " catch(e){fin('error'); return;}"
            " const tm=setTimeout(()=>fin('timeout'), " + str(int(max_ms)) + "); })")


def _wb_empty(txt: str) -> bool:
    """WorkBuddy 编辑器为空时 innerText 会残留占位提示文字，这里判空。"""
    s = (txt or "").replace("\ufeff", "").replace("\u200b", "").strip()
    return s == "" or s.startswith("今天帮你做些什么")


def _gate_json(raw) -> dict:
    try:
        d = json.loads(raw or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _gate_reason(v: str, res: dict, kw: str) -> str:
    top = str(res.get("top") or "")
    if v == "ABORT_WRONG_CHAT":
        return f"ABORT_WRONG_CHAT: 当前顶栏 {top!r} 不含 {kw!r}（未写入、未点击；可先 wb_chat.py list / switch）"
    if v == "ABORT_BUSY":
        return "ABORT_BUSY: WorkBuddy 正在生成（未写入、未点击）"
    if v == "ABORT_NO_EDITOR":
        return "ABORT_NO_EDITOR: 未找到可用输入框（未写入、未点击）"
    if v == "ABORT_NO_BTN":
        return "ABORT_NO_BTN: 未找到可见的发送按钮（未写入、未点击）"
    if v == "ABORT_BTN_DISABLED":
        return "ABORT_BTN_DISABLED: 发送按钮处于禁用状态（未写入、未点击）"
    if v == "ABORT_TEXT_MISSING":
        return "ABORT_TEXT_MISSING: 文字没写进去（原子闸校验 editor 文本失败）"
    return f"ABORT_UNKNOWN: {v or '空返回'}（top={top!r}）"


def _send_text_on(c, text: str, kw: str = "", allow_any_chat: bool = False) -> tuple[bool, str]:
    """v6.0（P0-1）：在**已打开的同一 CDP 连接**上完成会话归属原子闸发送。
    调用方必须已做过 expected_chat 空值拒绝（或用 allow_any_chat 显式放行）。"""
    if not kw and allow_any_chat:
        print("[send_text] WARNING: 未提供 expected_chat（--allow-any-chat 放行）：跳过会话归属校验，只查 busy/editor/按钮", flush=True)
    # 1) 写入前一次早退校验（同一连接）
    pre = _gate_json(c.ev(WB_SEND_PRE_JS.replace("__KW__", json.dumps(kw, ensure_ascii=False))))
    v = str(pre.get("v") or "ABORT_UNKNOWN")
    if v != "OK":
        return False, _gate_reason(v, pre, kw)
    # 2) 聚焦 → 全选（若有草稿则替换）→ insertText 写入
    f = c.ev(WB_FOCUS)
    if f != "FOCUSED":
        return False, f"聚焦输入框失败：{f}"
    c.call("Input.dispatchKeyEvent", type="keyDown", modifiers=2, key="a", code="KeyA",
           windowsVirtualKeyCode=65, nativeVirtualKeyCode=65)
    c.call("Input.dispatchKeyEvent", type="keyUp", modifiers=2, key="a", code="KeyA",
           windowsVirtualKeyCode=65, nativeVirtualKeyCode=65)
    c.call("Input.insertText", text=text)
    time.sleep(0.6)
    # 3) 原子闸：单次 Runtime.evaluate 内「读顶栏 + 判 busy + 验 editor 文本 + 找发送按钮 + 点击」
    js = (WB_SEND_ATOMIC_JS
          .replace("__KW__", json.dumps(kw, ensure_ascii=False))
          .replace("__NEED__", json.dumps(text[:20], ensure_ascii=False)))
    res = _gate_json(c.ev(js))
    rv = str(res.get("v") or "ABORT_UNKNOWN")
    if rv != "CLICKED":
        if rv == "ABORT_WRONG_CHAT":
            return False, (f"ABORT_WRONG_CHAT: 点击前复验发现顶栏已变为 {res.get('top')!r}（不含 {kw!r}）；"
                           "未点击、不重发")
        if rv == "ABORT_TEXT_MISSING":
            left = ""
            try:
                left = c.ev(WB_READ) or ""
            except Exception:  # noqa: BLE001
                pass
            return False, f"ABORT_TEXT_MISSING: 文字没写进去（当前输入框：{left[:40]!r}）"
        return False, _gate_reason(rv, res, kw) + "（文字可能已填入，勿重复发送）"
    # 4) 发送后回读：仅告警（不重发、不据此判失败）
    time.sleep(1.0)
    post = _gate_json(c.ev(WB_SEND_PRE_JS.replace("__KW__", json.dumps(kw, ensure_ascii=False))))
    try:
        left = c.ev(WB_READ) or ""
    except Exception:  # noqa: BLE001
        left = ""
    top_after = str(post.get("top") or "")
    warns = []
    if not _wb_empty(left):
        warns.append(f"点了发送但输入框仍有残留：{left[:60]!r}（请检查是否已发出，勿重复发送）")
    if kw and kw not in top_after:
        warns.append(f"发送后顶栏变为 {top_after!r}（会话可能在发送后被切走；消息应已进入发送时的会话，勿重发）")
    if warns:
        return True, "WorkBuddy 已发送（输入框已清空）；WARN: " + "；".join(warns)
    return True, "WorkBuddy 已发送（输入框已清空）"


def send_text(agent: str, text: str, expected_chat: str | None = None,
              allow_any_chat: bool = False) -> tuple[bool, str]:
    """后台把 text 写进 WorkBuddy 输入框并点发送。返回 (ok, detail)。

    v6.0（P0-1 会话归属原子闸）：
      * expected_chat 为空/纯空白 → 直接拒绝（fail-closed，返回 ABORT_NO_CHAT_GUARD），
        仅显式 allow_any_chat=True 才放行并打 WARNING；
      * 同一 CDP 连接内：写入前早退校验 → 点发送那次把「读顶栏+判 busy+验 editor+点发送按钮」
        合并进单次 Runtime.evaluate 的同步 JS → 发送后回读仅告警。
    """
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG
    kw = str(expected_chat or "").strip()
    if not kw and not allow_any_chat:
        return False, ABORT_NO_CHAT_MSG
    try:
        c = open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        return False, f"通道暂不可达：{type(e).__name__}: {e}"
    try:
        return _send_text_on(c, text, kw, allow_any_chat)
    finally:
        c.close()


def read_tail(agent: str, n: int = 400) -> str:
    c = open_cdp(agent)
    try:
        t = c.ev(f"document.body.innerText.slice(-{int(n)})") or ""
        return t
    finally:
        c.close()


def read_state(c: CDP) -> dict:
    """{len, busy, tail}：当前页面文本尾巴 + 是否在生成。"""
    raw = c.ev(PAGE_STATE) or "{}"
    try:
        d = json.loads(raw)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("len", 0)
    d.setdefault("busy", False)
    d.setdefault("tail", "")
    return d


# WorkBuddy 结构化观测（v3）：在 busy 之外，直接读“最后一条助手回复卡片”的结构化信息。
# 实测两种卡片结构（2026-12-27）：
#   A 带过程/工具调用：.cr-collapse__title 显示“已完成 40s” + .cr-text-block（正文）
#   B 直接回答（新对话常见）：.cr-agent__completion-status 显示“已完成 11s” + [data-assistant-content] .cr-markdown（正文）
# 注意：1) 发送后立刻会出现一个合成占位卡片 data-cr-frame-id="cr-synthetic-pending-assistant"（status=complete、无内容）→ 必须过滤；
#       2) 流式生成期间 data-status 就已经是 "complete"、且无标题 → “是否完成”要看 busy 与 “已完成/已取消…” 标题，不能只看 data-status。
WB_OBSERVE = r"""
(() => {
  const txt = document.body ? (document.body.innerText || '') : '';
  let busy = false;
  for (const b of document.querySelectorAll('button')) {
    const t = (((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || ''))).replace(/\s+/g, ' ').trim();
    if (/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test(t) || /停止生成|停止回答|正在生成/.test(t)) { busy = true; break; }
  }
  const frames = [...document.querySelectorAll('.cr-frame--left')].filter(f => {
    const id = f.getAttribute('data-cr-frame-id') || '';
    return id && !id.startsWith('cr-synthetic') && f.querySelector('.cr-agent');
  });
  const f = frames[frames.length - 1] || null;
  let last = null;
  if (f) {
    const agent = f.querySelector('.cr-agent');
    const titleEl = f.querySelector('.cr-collapse__title') || f.querySelector('.cr-agent__completion-status');
    let blocks = [...f.querySelectorAll('.cr-text-block')].map(e => (e.innerText || '').trim()).filter(Boolean);
    if (!blocks.length) blocks = [...f.querySelectorAll('.cr-markdown')].map(e => (e.innerText || '').trim()).filter(Boolean);
    const timeEl = f.querySelector('.cb-message-time-tip');
    last = {
      id: (agent && agent.getAttribute('data-message-id')) || f.getAttribute('data-cr-frame-id') || '',
      status: f.getAttribute('data-status') || '',
      title: titleEl ? (titleEl.innerText || '').trim() : '',
      text: blocks.join('\n\n').slice(-6000),
      time: timeEl ? (timeEl.innerText || '').trim() : ''
    };
  }
  return JSON.stringify({len: txt.length, busy: busy, tail: txt.slice(-1000), frames: frames.length, last: last,
                         editor: !!document.querySelector('[contenteditable="true"]')});
})()
"""


def read_state_wb(c: CDP) -> dict:
    """WorkBuddy 版状态：read_state 的字段 + frames（助手回复卡片数）+ last（最后一张卡片的结构化信息）。"""
    raw = c.ev(WB_OBSERVE) or "{}"
    try:
        d = json.loads(raw)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("len", 0)
    d.setdefault("busy", False)
    d.setdefault("tail", "")
    d.setdefault("frames", 0)
    d.setdefault("last", None)
    return d


def get_state(agent: str) -> dict:
    """打开→读状态→关闭 的便捷封装（仅 WorkBuddy，走结构化观测）。"""
    if not _agent_ok(agent):
        raise ValueError(ONLY_WB_MSG)
    c = open_cdp(agent)
    try:
        return read_state_wb(c)
    finally:
        c.close()


# 一轮回复“已结束”的判定（实测：完成后才出现“已完成 Ns / 已取消 Ns”标题；流式期间 data-status 也是 complete，不能单看 status）
_WB_DONE_STATUS = ("cancelled", "canceled", "error", "failed", "stopped")
_WB_DONE_TITLE_PREFIX = ("已完成", "已取消", "已停止", "失败", "出错")


def wb_reply_ready(st: dict) -> bool:
    """WorkBuddy：这一轮助手回复是否已经结束（非 busy，且最后一张卡片带“已完成/已取消/…”标题）。"""
    if st.get("busy"):
        return False
    last = st.get("last") or {}
    if not last:
        return False
    status = str(last.get("status") or "").lower()
    title = str(last.get("title") or "").strip()
    if title.startswith(_WB_DONE_TITLE_PREFIX):
        return True
    if status in _WB_DONE_STATUS:
        return True
    return False


def _wb_last_id(st: dict) -> str:
    return ((st.get("last") or {}).get("id")) or ""


def _obs_sig(agent: str, st: dict):
    """事件/等待用的变化签名：只看“最后一张卡片 id/状态/标题/正文长度 + busy”，
    不受侧栏历史、推荐按钮等页面噪声影响（仅 WorkBuddy）。"""
    last = st.get("last") or {}
    return (bool(st.get("busy")), last.get("id") or "", last.get("status") or "",
            last.get("title") or "", len(last.get("text") or ""))


def _brief_last(last: dict) -> dict:
    """事件里带的简化回复信息（控制体积）。"""
    return {"id": last.get("id", ""), "status": last.get("status", ""), "title": last.get("title", ""),
            "text": (last.get("text") or "")[-1200:], "time": last.get("time", "")}


# 停止按钮：与 PAGE_STATE 的 busy 判定同一套
STOP_JS = r"""
(() => {
  for (const b of document.querySelectorAll('button')) {
    const t = (((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || ''))).replace(/\s+/g, ' ').trim();
    if (/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test(t) || /停止生成|停止回答|正在生成/.test(t)) {
      b.click();
      return 'CLICKED:' + t;
    }
  }
  return 'NOT_BUSY';
})()
"""


def stop_agent(agent: str, wait: float = 15.0) -> tuple[bool, str]:
    """中断 agent 当前正在进行的生成：点“停止/停止生成”按钮，再确认 busy 变 False 且文本不再变。
    没在生成时返回 (True, '本来就不在生成')。
    """
    c = open_cdp(agent)
    try:
        st0 = read_state(c)
        if not st0["busy"]:
            return True, "当前不在生成（无需停止）"
        # v3：点一次不生效时再补点一次（首次点太早时可能落空）
        for attempt in (1, 2):
            r = str(c.ev(STOP_JS) or "")
            if not r.startswith("CLICKED"):
                return False, f"没点到停止按钮：{r or '空返回'}"
            t0 = time.time()
            last = st0
            stable_since = None
            while time.time() - t0 < wait:
                time.sleep(0.6)
                st = read_state(c)
                if not st["busy"] and st["tail"] == last["tail"]:
                    stable_since = stable_since or time.time()
                    if time.time() - stable_since >= 1.5:
                        extra = f"，第 {attempt} 次点击生效" if attempt > 1 else ""
                        return True, f"已停止（按钮「{r.split(':', 1)[1]}」，用时 {time.time() - t0:.1f} 秒{extra}）"
                else:
                    stable_since = None
                last = st
            if not last["busy"]:
                return True, f"已停止（{wait:.0f} 秒内 busy 已变 False）"
            if attempt == 1:
                time.sleep(0.8)   # 再点一次
        return False, f"连点两次停止按钮，{wait:.0f} 秒后仍在生成（按钮={r}）"
    finally:
        c.close()


def interrupt_and_send(agent: str, text: str, wait: float = 15.0,
                       expected_chat: str | None = None, allow_any_chat: bool = False) -> tuple[bool, str]:
    """先中断当前生成（若在生成），确认停下后再发新消息。返回 (ok, detail)。"""
    ok, detail = stop_agent(agent, wait=wait)
    if not ok:
        return False, f"中断失败，未发送新消息：{detail}"
    time.sleep(0.5)
    ok2, d2 = send_text(agent, text, expected_chat=expected_chat, allow_any_chat=allow_any_chat)
    prefix = "" if "不在生成" in detail else f"{detail}；"
    return ok2, prefix + d2


def ping(agent: str, timeout: float = 120.0, expected_chat: str = "") -> tuple[bool, str]:
    """给 agent 发一条“只回复收到”，轮询页面直到看到回复。自检消息本身不针对业务会话（显式 allow_any_chat，打 WARNING）。"""
    mark = f"收到{int(time.time()) % 10000}"
    msg = f"【后台通道自检】请只回复“{mark}”这几个字，不要做任何其他操作。"
    ok, detail = send_text(agent, msg, expected_chat=expected_chat, allow_any_chat=True)
    if not ok:
        return False, detail
    t0 = time.time()
    while time.time() - t0 < timeout:
        tail = read_tail(agent, 600)
        # 去掉我们自己发出去的那句话，再看回复标记是否还在页面里
        cleaned = tail.replace(msg, "")
        if mark in cleaned:
            return True, f"{agent} 回复确认（{int(time.time() - t0)} 秒）"
        time.sleep(3)
    return False, f"{agent} 已发送，但 {int(timeout)} 秒内没等到回复标记（请用 tail 看页面）"


# ============================================================================ v3：任务专用会话 + 结构化回复
NEW_CHAT_JS = r"""
(() => {
  const bs = [...document.querySelectorAll('button')];
  const b = bs.find(x => (x.innerText || '').trim() === '新建任务' && x.getBoundingClientRect().width > 0);
  if (!b) return 'NO_BTN';
  b.click();
  return 'CLICKED';
})()
"""


def new_chat(agent: str = "workbuddy", timeout: float = 15.0) -> tuple[bool, str]:
    """WorkBuddy 点“新建任务”开一个全新空对话（任务专用会话：老对话仍留在侧栏，但上下文不再互相污染）。
    实测：点完 1 秒内对话清空（frames=0）、输入框仍在、权限仍是“允许完全访问”、模型不变。"""
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG
    c = open_cdp(agent)
    try:
        r = c.ev(NEW_CHAT_JS)
        if r != "CLICKED":
            return False, f"没找到可见的“新建任务”按钮：{r}"
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(0.6)
            st = read_state_wb(c)
            if not st["busy"] and st["frames"] == 0:
                ed = c.ev("document.querySelectorAll('[contenteditable=\"true\"]').length") or 0
                if ed:
                    return True, f"已新建空对话（{time.time() - t0:.1f} 秒；输入框可用）"
        return False, f"点了“新建任务”，但 {int(timeout)} 秒内没等到空对话就绪"
    finally:
        c.close()


def last_reply(agent: str) -> dict:
    """读最后一条回复：WorkBuddy 返回结构化卡片信息。"""
    if not _agent_ok(agent):
        raise ValueError(ONLY_WB_MSG)
    st = get_state(agent)
    last = st.get("last") or {}
    return {"agent": agent, "ready": wb_reply_ready(st), "busy": bool(st.get("busy")),
            "id": last.get("id", ""), "status": last.get("status", ""), "title": last.get("title", ""),
            "time": last.get("time", ""), "text": last.get("text", ""), "frames": st.get("frames", 0)}


# ============================================================================ v2：事件推送
def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def format_event(ev: dict) -> str:
    t = time.strftime("%H:%M:%S", time.localtime(ev.get("ts", time.time())))
    kind = ev.get("kind")
    if kind == "report":
        st = ev.get("stage")
        stag = f"[阶段 {st}] " if st else ""
        # v4.8（P2-3）：多工作区同任务号时，人类可读行也带来源工作区（basename）
        wsv = str(ev.get("ws") or "").strip()
        wsl = f"ws={os.path.basename(wsv.rstrip(chr(92) + '/')) or wsv} " if wsv else ""
        return (f"[{t}] 【报告】{ev.get('agent') or '?'} {wsl}task={ev.get('task') or '-'} "
                f"pct={ev.get('pct') if ev.get('pct') is not None else '-'} {stag}:: "
                f"{str(ev.get('text', ''))[:300]}")
    tail = (ev.get("tail") or "").replace("\r", "").replace("\n", " ⏎ ")[-220:]
    rep = ev.get("reply") if isinstance(ev.get("reply"), dict) else None
    if kind == "progress":
        extra = f"（{rep.get('title')}）" if rep and rep.get("title") else ""
        return f"[{t}] [{ev.get('agent')}] 进行中{'（生成中）' if ev.get('busy') else ''}{extra} :: …{tail}"
    if kind == "reply_done":
        if rep and (rep.get("title") or rep.get("text")):
            body = (rep.get("text") or "").replace("\r", "").replace("\n", " ⏎ ")[-220:]
            return f"[{t}] [{ev.get('agent')}] 回复结束（{rep.get('title') or rep.get('status') or '完成'}，id={str(rep.get('id',''))[:8]}）:: …{body}"
        return f"[{t}] [{ev.get('agent')}] 回复完成 :: …{tail}"
    return f"[{t}] {json.dumps(ev, ensure_ascii=False)}"


def _watch_agent(agent: str, on_event, stop: threading.Event,
                 max_wait_ms: int = 1200, quiet: float = 1.5, progress_gap: float = 2.0) -> None:
    """一个 agent 的事件线程：用页面内 MutationObserver 长轮询等变化，变化即出事件。

    WorkBuddy 事件线程：用页面内 MutationObserver 长轮询等变化，变化即出事件。只看最后一张回复卡片
    id/状态/标题/正文长度，侧栏历史、推荐按钮等页面噪声不再触发假事件；reply_done 事件里带
    reply={id,status,title,text,time}。
    """
    if not _agent_ok(agent):
        on_event({"ts": time.time(), "kind": "warn", "agent": agent, "text": ONLY_WB_MSG})
        return
    while not stop.is_set():
        c = None
        try:
            c = open_cdp(agent)
            prev = read_state_wb(c)
            prev_sig = _obs_sig(agent, prev)
            last_change = time.time()
            pending = False
            last_progress = 0.0
            done_key = None
            while not stop.is_set():
                c.ev_async(_wait_change_js(max_wait_ms), timeout_s=max_wait_ms / 1000.0 + 20)
                st = read_state_wb(c)
                now = time.time()
                sig = _obs_sig(agent, st)
                if sig != prev_sig:
                    prev_sig = sig
                    last_change = now
                    pending = True
                    if now - last_progress >= progress_gap:
                        last_progress = now
                        ev = {"ts": now, "kind": "progress", "agent": agent,
                              "busy": bool(st["busy"]), "tail": st["tail"][-400:]}
                        if st.get("last"):
                            ev["reply"] = _brief_last(st["last"])
                        on_event(ev)
                elif pending and not st["busy"] and (now - last_change) >= quiet:
                    if not wb_reply_ready(st):
                        continue
                    pending = False
                    last_change = now
                    key = _wb_last_id(st) + "|" + str((st.get("last") or {}).get("status") or "")
                    if key == done_key:
                        continue
                    done_key = key
                    ev = {"ts": now, "kind": "reply_done", "agent": agent, "tail": st["tail"][-600:]}
                    if st.get("last"):
                        ev["reply"] = _brief_last(st["last"])
                    on_event(ev)
        except Exception as e:  # noqa: BLE001
            if stop.is_set():
                break
            on_event({"ts": time.time(), "kind": "warn", "agent": agent,
                      "text": f"{type(e).__name__}: {e}（2 秒后重连）"})
            time.sleep(2.0)
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass


def wait_reply(agent: str, base_state: dict | None = None, timeout: float = 240.0,
               quiet: float = 1.5, on_progress=None) -> tuple[bool, dict]:
    """发送之后用：等这一轮回复结束，返回 (ok, 最后状态)。
    WorkBuddy：等到“出现一张新的（id 不同于发送前最后一张）回复卡片且状态为完成/取消/失败”。"""
    if not _agent_ok(agent):
        return False, {"busy": False, "tail": ONLY_WB_MSG, "last": None, "frames": 0, "rc": 2}
    # v6.0（P1-1）：首轮页面非 ready（首页/加载/弹窗/登录/端口未开）立即失败并给恢复指引（rc=2）
    st_chk = check(agent)
    if not st_chk["ok"]:
        return False, {"busy": False, "tail": _page_unready_msg(st_chk), "last": None, "frames": 0,
                       "rc": 2, "stage": st_chk.get("stage")}
    try:
        c = open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        return False, {"busy": False, "tail": f"通道暂不可达：{type(e).__name__}: {e}", "last": None,
                       "frames": 0, "rc": 2}
    try:
        rd = lambda: read_state_wb(c)
        prev = base_state if isinstance(base_state, dict) else None
        if prev is None or "frames" not in prev:
            prev = rd()
            if prev.get("editor") is False:
                return False, dict(prev, rc=2, stage="no_editor",
                                   tail="首轮观测无输入框（editor 不存在，可能停在首页/弹窗/加载中）："
                                        "请运行 `python bridge.py newchat workbuddy` 新建任务会话后再试")
        base_id = _wb_last_id(prev)
        prev_sig = _obs_sig(agent, prev)
        last_change = time.time()
        t0 = time.time()
        pending = False
        first_obs = True
        while time.time() - t0 < timeout:
            c.ev_async(_wait_change_js(1200), timeout_s=20)
            st = rd()
            if first_obs and st.get("editor") is False:
                return False, dict(st, rc=2, stage="no_editor",
                                   tail="首轮观测无输入框（editor 不存在，可能停在首页/弹窗/加载中）："
                                        "请运行 `python bridge.py newchat workbuddy` 新建任务会话后再试")
            first_obs = False
            now = time.time()
            sig = _obs_sig(agent, st)
            if sig != prev_sig:
                prev_sig = sig
                prev = st
                last_change = now
                pending = True
                if on_progress:
                    try:
                        on_progress(st)
                    except Exception:
                        pass
            elif pending and not st["busy"] and (now - last_change) >= quiet:
                if _wb_last_id(st) and _wb_last_id(st) != base_id and wb_reply_ready(st):
                    return True, st
        return False, prev
    finally:
        c.close()


def ask(agent: str, text: str, timeout: float = 240.0,
        expected_chat: str | None = None, allow_any_chat: bool = False) -> tuple[bool, str, str]:
    """发一条并等它回完。返回 (ok, detail, 回复正文)。WorkBuddy 返回的是解析出来的本轮回复正文。"""
    # v6.0（P1-1）：首轮无 editor（首页/加载/弹窗/登录）立即失败并给恢复指引（CLI 返回 rc=2）
    st0 = check(agent)
    if not st0["ok"]:
        return False, _page_unready_msg(st0), ""
    try:
        base = get_state(agent)
    except Exception as e:  # noqa: BLE001
        return False, f"发送前读状态失败：{type(e).__name__}: {e}", ""
    ok, detail = send_text(agent, text, expected_chat=expected_chat, allow_any_chat=allow_any_chat)
    if not ok:
        return False, detail, ""
    ok2, st = wait_reply(agent, base_state=base, timeout=timeout)
    if not ok2:
        if st.get("rc") == 2:
            return False, str(st.get("tail") or "页面未就绪（无输入框）"), ""
        return False, f"{agent} 已发送，但 {int(timeout)} 秒内没等到回复完成", st.get("tail", "")
    last = st.get("last") or {}
    title = last.get("title") or last.get("status") or ""
    body = last.get("text") or ""
    return True, f"workbuddy 回复完成（{title or '已完成'}；正文 {len(body)} 字）", body


# ============================================================================ v2：主动报告口（报告箱）
_report_lock = threading.Lock()


def _norm_ws(ws: str) -> str:
    # 与 dab.ws_root（Path.resolve()）保持一致：解析符号链接/NTFS 目录联接点（如 C:\…\DoubaoWork → E:\…），
    # 否则同一工作区会出现两种 ws 字符串，导致 serve --ws 接管清单匹配失败（HTTP 403）或路径不一致。
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(ws or ""))))


def report_file_for(ws: str = "") -> str:
    """报告落盘路径：给了工作区 → 工作区专用报告箱 <ws>/报告箱/report.jsonl（v4 隔离，防串台）；
    没给 → 工具包全局报告箱（v2 兼容 / watch 默认监听的那个）。"""
    if ws:
        return os.path.join(_norm_ws(ws), "报告箱", "report.jsonl")
    return REPORT_FILE


def _decode_report_bytes(raw: bytes) -> str:
    """v4.7（Gate3）：报告箱统一解码——UTF-16 BOM / UTF-8 BOM / 普通 UTF-8 都认，坏字节不崩。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16")
        except Exception:
            return raw.decode("utf-16", "replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace")
    return raw.decode("utf-8", "replace")


def _parse_report_text(text: str) -> list[dict]:
    out: list[dict] = []
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff").strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if not isinstance(rec, dict):
                rec = {"text": str(rec)}
        except Exception:
            rec = {"text": line}
        out.append(rec)
    return out


def _report_lines(path: str) -> list[dict]:
    """读一个报告箱文件的全部行（统一解码、去行首残留 BOM、坏行降级为 {"text": line}）。"""
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return []
    return _parse_report_text(_decode_report_bytes(raw))


def _box_snapshot(path: str):
    """v4.8（P1-2）：返回 (raw, recs, sig)；sig=(size, sha256[:16], 行数)，文件不存在→sig=None。"""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return b"", [], None
    recs = _parse_report_text(_decode_report_bytes(raw))
    sig = (len(raw), hashlib.sha256(raw).hexdigest()[:16], len(recs))
    return raw, recs, sig


def _append_encoding(path: str) -> str:
    """v4.8（P1-2）：按已有报告箱的 BOM 决定追加编码（utf-8 / utf-16-le / utf-16-be），不带新 BOM。"""
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except Exception:
        return "utf-8"
    if head.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if head.startswith(b"\xfe\xff"):
        return "utf-16-be"
    return "utf-8"


def _needs_newline_prefix(path: str, enc: str) -> bool:
    """已有文件末尾不是换行时，追加前先补一个换行（避免两条记录粘成一行）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return False
            if enc == "utf-16-le":
                f.seek(max(0, size - 2)); tail = f.read(2)
                return tail != b"\n\x00"
            if enc == "utf-16-be":
                f.seek(max(0, size - 2)); tail = f.read(2)
                return tail != b"\x00\n"
            f.seek(size - 1); tail = f.read(1)
            return tail not in (b"\n", b"\r")
    except Exception:
        return False


def _norm_report_pct(pct):
    """v6.0（P1-8 / S15）：pct 强制 int 并夹取到 0–100；None/空串 → None；非数字抛 ValueError。"""
    if pct is None:
        return None
    if isinstance(pct, bool):
        raise ValueError(f"pct 必须是 0-100 的整数，收到布尔值 {pct!r}")
    if isinstance(pct, str):
        s = pct.strip()
        if s == "":
            return None
        try:
            pct = int(s)
        except ValueError:
            raise ValueError(f"pct 必须是 0-100 的整数（非数字）：{pct!r}")
    elif isinstance(pct, float):
        if pct != int(pct):
            raise ValueError(f"pct 必须是 0-100 的整数（收到小数）：{pct!r}")
        pct = int(pct)
    elif not isinstance(pct, int):
        raise ValueError(f"pct 必须是 0-100 的整数，收到 {type(pct).__name__}: {pct!r}")
    if pct < 0 or pct > 100:
        clamped = max(0, min(100, pct))
        print(f"[report] WARNING: pct={pct} 超出 0-100，已夹取为 {clamped}", flush=True)
        pct = clamped
    return pct


def _norm_report_stage(stage) -> str:
    """v6.0（P1-8 / S15）：stage 枚举校验（read/parse/write/verify/done），空 → 不写；非法抛 ValueError。"""
    st = str(stage or "").strip().lower()
    if not st:
        return ""
    if st not in REPORT_STAGES:
        raise ValueError(f"stage 必须是 {'/'.join(REPORT_STAGES)} 之一，收到 {stage!r}")
    return st


def append_report(text: str = "", agent: str = "", task: str = "", pct=None, ws: str = "",
                  stage: str = "", **extra) -> dict:
    """往报告箱追加一条报告（JSON 行）。ws 非空时写工作区专用报告箱，并记下 ws 字段。
    v4.7（Gate3）：可选 stage（阶段，如 read/parse/write/verify），写进记录。
    v4.8（P1-2）：按已有文件 BOM 选择追加编码（UTF-16 箱继续按 UTF-16 写，不再写坏）。
    v6.0（P1-8 / S15）：pct 强制 int 夹取 0–100（非数字抛 ValueError）；stage 枚举校验并补 done（非法抛 ValueError）。"""
    pct_v = _norm_report_pct(pct)
    st = _norm_report_stage(stage)
    path = report_file_for(ws)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rec = {"ts": _now_str(), "agent": (agent or "").strip().lower(), "task": task or "",
           "pct": pct_v, "text": text or ""}
    if st:
        rec["stage"] = st
    rec.update(extra)
    if ws:
        rec["ws"] = _norm_ws(ws)
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _report_lock:
        enc = _append_encoding(path)
        if _needs_newline_prefix(path, enc):
            line = "\n" + line
        with open(path, "a", encoding=enc, newline="") as f:
            f.write(line)
    return rec


def _clamp_n(n, default: int = 20) -> int:
    try:
        k = int(n)
    except Exception:
        k = default
    return max(1, min(1000, k))


def read_reports(n: int = 20, ws: str = "") -> list[dict]:
    """读报告箱最近 n 条（按写入顺序，n 限幅 1..1000）；ws 非空读该工作区的报告箱。
    v4.7（Gate3）：统一解码（UTF-8 BOM / UTF-16 BOM 都能读）。"""
    path = report_file_for(ws)
    out = _report_lines(path)
    return out[-_clamp_n(n):]


class ReportWatcher:
    """盯报告箱：report.jsonl 新增行/重写 + 目录里新丢进来的 .md/.txt/.json 文件。
    v4.7（Gate3）：支持 ws_list（盯多个工作区专用报告箱）或 root（扫 <root>/*/报告箱/report.jsonl）；
    不传则保持旧行为盯全局报告箱。
    v4.8（P1-2/P2-2）：按 (size, sha256, 行数) 判变化——同条数重写/改编码/截断不再漏报（整份重发并标
    rewritten=True）；root 每次 poll 动态重扫新建工作区；显式传 ws_list/root 但没找到箱时不回落全局旧箱。"""

    def __init__(self, ws_list: list[str] | None = None, root: str = ""):
        self._explicit = (ws_list is not None) or bool(str(root or "").strip())
        self.root = str(root or "").strip()
        self.ws_list: list[str] = []
        if ws_list:
            self.ws_list = [_norm_ws(x) for x in ws_list if str(x).strip()]
        if self.root:
            for w in self._root_ws_dirs():
                if w not in self.ws_list:
                    self.ws_list.append(w)
        if self.ws_list:
            self.boxes: list[str] = [report_file_for(w) for w in self.ws_list]
        elif self._explicit:
            self.boxes = []          # 显式模式但暂无报告箱：不回落全局旧箱
        else:
            self.boxes = [REPORT_FILE]
        self.seen_lines: dict[str, int] = {}
        self._sigs: dict[str, object] = {}
        self.seen_files: set[str] = set()
        self._dirs: list[str] = []
        for bp in self.boxes:
            self._baseline_box(bp)
        for d in list(self._dirs):
            self._baseline_dir_files(d)

    # ---- 内部工具
    def _root_ws_dirs(self) -> list[str]:
        if not self.root:
            return []
        out: list[str] = []
        try:
            root_abs = _norm_ws(self.root)
            for name in sorted(os.listdir(root_abs)):
                w = os.path.join(root_abs, name)
                if os.path.isdir(w) and os.path.isdir(os.path.join(w, "报告箱")):
                    out.append(_norm_ws(w))
        except Exception:
            pass
        return out

    def _add_dir(self, d: str) -> None:
        if d and d not in self._dirs:
            self._dirs.append(d)

    def _baseline_dir_files(self, d: str) -> None:
        if not os.path.isdir(d):
            return
        try:
            for fn in os.listdir(d):
                p = os.path.join(d, fn)
                if fn != os.path.basename(REPORT_FILE) and os.path.isfile(p):
                    self.seen_files.add(p)
        except Exception:
            pass

    def _baseline_box(self, bp: str) -> None:
        _, recs, sig = _box_snapshot(bp)
        self._sigs[bp] = sig
        self.seen_lines[bp] = len(recs)
        self._add_dir(os.path.dirname(bp))

    def _refresh_boxes(self) -> None:
        """v4.8（P2-2）：root 模式每次 poll 重扫新建工作区；新箱不建基线 → 首轮把现有行全部发出。"""
        if not self.root:
            return
        for w in self._root_ws_dirs():
            if w not in self.ws_list:
                self.ws_list.append(w)
                bp = report_file_for(w)
                if bp not in self.boxes:
                    self.boxes.append(bp)
                    self._add_dir(os.path.dirname(bp))
        for bp in self.boxes:
            self._add_dir(os.path.dirname(bp))

    def watched(self) -> list[str]:
        return list(self.boxes)

    def poll(self) -> list[dict]:
        self._refresh_boxes()
        out: list[dict] = []
        for bp in list(self.boxes):
            d = os.path.dirname(bp)
            if d not in self._dirs:
                self._add_dir(d)
            if bp not in self._sigs:
                # 动态新增的报告箱（如 root 下新建的工作区）：把现有行全部作为新报告发出
                self._baseline_dir_files(d)
                _, recs, sig = _box_snapshot(bp)
                self._sigs[bp] = sig
                self.seen_lines[bp] = len(recs)
                for rec in recs:
                    ev = dict(rec)
                    ev["kind"] = "report"
                    ev["rewritten"] = True
                    if "ts" not in ev:
                        ev["ts"] = time.time()
                    out.append(ev)
                continue
            _, recs, sig = _box_snapshot(bp)
            prev_sig = self._sigs.get(bp)
            if sig == prev_sig:
                continue
            prev_count = int(self.seen_lines.get(bp, 0) or 0)
            if sig is None:
                self._sigs[bp] = None
                self.seen_lines[bp] = 0
                continue
            if len(recs) > prev_count:
                # 纯追加（含空箱首次写入）：只发尾部新增行
                chunk = recs[prev_count:]
                rewritten = False
            else:
                # 同条数/更少条数但内容变了：重写、改编码、截断 → 整份重发，绝不静默漏报
                chunk = recs
                rewritten = True
            for rec in chunk:
                ev = dict(rec)
                ev["kind"] = "report"
                if rewritten:
                    ev["rewritten"] = True
                if "ts" not in ev:
                    ev["ts"] = time.time()
                out.append(ev)
            self._sigs[bp] = sig
            self.seen_lines[bp] = len(recs)
        for d in self._dirs:
            if not os.path.isdir(d):
                continue
            try:
                names = os.listdir(d)
            except Exception:
                names = []
            for fn in names:
                p = os.path.join(d, fn)
                if fn == os.path.basename(REPORT_FILE) or fn.endswith(".lock") or p in self.seen_files:
                    continue
                if not os.path.isfile(p):
                    continue
                self.seen_files.add(p)
                try:
                    with open(p, "rb") as f:
                        txt = _decode_report_bytes(f.read())[:2000]
                except Exception:
                    txt = ""
                low = fn.lower()
                ag = "workbuddy" if "workbuddy" in low else ""
                out.append({"ts": time.time(), "kind": "report", "agent": ag, "task": "",
                            "text": txt, "file": fn})
        return out


_SERVE_WS: list[str] = []
_SERVE_ROOT: str = ""


def _served_boxes() -> list[str]:
    """v4.7（Gate3）：当前报告服务接管的报告箱清单（--ws / --root 展开）。"""
    paths: list[str] = []
    if _SERVE_WS:
        paths += [report_file_for(w) for w in _SERVE_WS]
    if _SERVE_ROOT:
        try:
            root_abs = _norm_ws(_SERVE_ROOT)
            for name in sorted(os.listdir(root_abs)):
                w = os.path.join(root_abs, name)
                if os.path.isdir(w) and os.path.isdir(os.path.join(w, "报告箱")):
                    paths.append(report_file_for(w))
        except Exception:
            pass
    if not paths:
        paths = [REPORT_FILE]
    seen: list[str] = []
    for p in paths:
        if p not in seen:
            seen.append(p)
    return seen


_WS_SERVED_HINT = ("带 ws 的 HTTP 上报/查询只对 serve --ws/--root 接管的工作区开放；"
                   "请改用 `python bridge.py report <agent> \"<说明>\" --task <tid> --pct <n> --stage <阶段> --ws <工作区>`，"
                   "或直接往该工作区 报告箱/report.jsonl 追加一行 JSON；"
                   "若坚持用 HTTP，请用 `bridge.py serve --ws <工作区>` 或 `--root <工作区父目录>` 重启服务")

def _ws_served(ws: str) -> bool:
    """v4.8（P1-1）：请求里的 ws 规范化后必须命中当前接管的报告箱清单（_served_boxes）。"""
    if not str(ws or "").strip():
        return False
    try:
        want = os.path.normcase(_norm_ws(report_file_for(_norm_ws(ws))))
        served = {os.path.normcase(_norm_ws(p)) for p in _served_boxes()}
        return want in served
    except Exception:
        return False


# ============================================================================ v2：HTTP 报告口
class _ReportHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静音默认日志
        pass

    def _send_json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/health":
            scoped = bool(_SERVE_WS or _SERVE_ROOT)
            return self._send_json(200, {"ok": True, "reports": REPORT_FILE,
                                         "boxes": _served_boxes(),
                                         "ws": list(_SERVE_WS), "root": _SERVE_ROOT,
                                         "ws_mode": "scoped" if scoped else "legacy-global-only"})
        if u.path == "/reports":
            q = urllib.parse.parse_qs(u.query)
            try:
                n = int((q.get("n") or ["20"])[0])
            except Exception:
                n = 20
            n = max(1, min(1000, n))
            ws_q = str((q.get("ws") or [""])[0] or "").strip()
            # v4.7（Gate3）：/reports?ws=<工作区> 读该工作区专用报告箱；不带 ws 仍是全局旧箱（兼容）
            # v4.8（P1-1）：带 ws 时必须在该服务接管的报告箱清单里，否则 403（防越权读任意目录）
            if ws_q and not _ws_served(ws_q):
                return self._send_json(403, {"ok": False, "error": "ws not served", "ws": ws_q, "hint": _WS_SERVED_HINT})
            return self._send_json(200, {"ok": True, "ws": ws_q, "reports": read_reports(n, ws=ws_q)})
        return self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path != "/report":
            return self._send_json(404, {"ok": False, "error": "not found"})
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except Exception:
            ln = 0
        raw = self.rfile.read(ln) if ln > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
        except Exception:
            data = {"text": raw.decode("utf-8", "replace")[:2000]}
        ws_post = str(data.get("ws") or "").strip()
        if ws_post and not _ws_served(ws_post):
            # v4.8（P1-1）：带 ws 的写入只允许落到已接管的报告箱（防任意路径建目录写文件）
            return self._send_json(403, {"ok": False, "error": "ws not served", "ws": ws_post, "hint": _WS_SERVED_HINT})
        try:
            rec = append_report(
                text=str(data.get("text") or data.get("msg") or ""),
                agent=str(data.get("agent") or ""),
                task=str(data.get("task") or ""),
                pct=data.get("pct"),
                ws=ws_post,
                stage=str(data.get("stage") or ""),
            )
        except ValueError as e:
            # v6.0（P1-8）：pct/stage 参数非法 → 400，不写坏报告箱
            return self._send_json(400, {"ok": False, "error": f"bad report param: {e}"})
        ev = dict(rec)
        ev["kind"] = "report"
        ev["ts"] = time.time()
        print(format_event(ev), flush=True)
        return self._send_json(200, {"ok": True, "received": rec})


def serve_reports(port: int = REPORT_PORT, ws_list: list[str] | None = None, root: str = "") -> None:
    global _SERVE_WS, _SERVE_ROOT
    _SERVE_WS = [_norm_ws(x) for x in (ws_list or []) if str(x).strip()]
    _SERVE_ROOT = _norm_ws(root) if root else ""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", int(port)), _ReportHandler)
    print(f"[serve] 报告口已开：http://127.0.0.1:{port}/report  (POST JSON: agent/task/pct/stage/text/ws)")
    print(f"[serve] 报告落盘：{REPORT_FILE}；接管报告箱：{_served_boxes()}")
    if not _SERVE_WS and not _SERVE_ROOT:
        print("[serve] ⚠ 未接管任何工作区（未带 --ws/--root）：带 ws 的 HTTP 上报/查询一律 403；"
              "请改用 `bridge.py report ... --ws <工作区>` 或直接追加报告箱文件，或重启 serve 带 --ws/--root", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] 已停止")
    finally:
        srv.server_close()


# ============================================================================ v2：启动守护
def _say(msg: str, log_path: str | None = None) -> None:
    line = f"[{_now_str()}] {msg}"
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass
    if log_path:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


# 非 port 态（首页/加载/弹窗/登录/空白页）的恢复指引；guard 对这些态只告警一次，绝不杀进程重拉
RECOVERY_HINT = {
    "home": "WorkBuddy 停在首页（无会话输入框）：请运行 `python bridge.py newchat workbuddy` 新建任务会话，或在窗口点「新建任务」",
    "loading": "WorkBuddy 页面加载/切换会话中（无输入框）：稍候几秒重试；仍不行请运行 `python bridge.py newchat workbuddy`（或 status --repair 检查通道）",
    "modal": "页面有弹窗/遮罩遮挡：请先在 WorkBuddy 窗口关闭弹窗后重试（弹窗未关前不会发送）",
    "page": "页面未就绪：可运行 `python bridge.py newchat workbuddy`（或先 status --repair 检查通道），检查是否停在空白页/加载中",
    "login": "请在 WorkBuddy 窗口完成扫码/登录，登录后自动恢复",
    "unknown": "仅支持 workbuddy；请检查脚本版本",
}
_GUARD_WARNED: dict[str, str] = {}


def _page_unready_msg(st: dict) -> str:
    """非 ready 状态的统一可读提示（含当时 stage 与恢复命令）。"""
    stg = str((st or {}).get("stage") or "unknown")
    hint = RECOVERY_HINT.get(stg, "请检查 WorkBuddy 窗口；必要时运行 `python bridge.py newchat workbuddy`")
    return f"页面未就绪（stage={stg}）：{(st or {}).get('detail', '')}；恢复：{hint}"


def guard_once() -> dict:
    """巡检一次：仅当 stage=port（端口未开）才显式 relaunch=True 带端口拉起；
    其它（page/login 等页面态）只告警一次并给恢复命令，绝不杀进程重拉（v6.0 P0-2 / P1-1）。
    返回 {agent: (状态, 说明)}；状态：ok / restarted / fail / warn。"""
    res = {}
    for ag in AGENTS:
        st = check(ag)
        if st["ok"]:
            reset_relaunch_block(ag)
            _GUARD_WARNED.pop(ag, None)
            res[ag] = ("ok", st["detail"])
        elif st["stage"] == "port":
            ok, why = ensure_agent(ag, relaunch=True)
            res[ag] = ("restarted", why) if ok else ("fail", why)
        else:
            hint = RECOVERY_HINT.get(st["stage"], f"python bridge.py newchat {ag}")
            if _GUARD_WARNED.get(ag) != st["stage"]:
                _GUARD_WARNED[ag] = st["stage"]
                print(f"[guard] {ag}: stage={st['stage']} 不可用（{st['detail']}）→ 不杀进程、不自动重拉；恢复：{hint}", flush=True)
            res[ag] = ("warn", f"stage={st['stage']}: {st['detail']}（不杀进程重拉；恢复：{hint}）")
    return res


def guard_watch(interval: float = 20.0, log_path: str | None = GUARD_LOG) -> None:
    last = None
    _say(f"[guard] 启动守护已开，巡检间隔 {int(interval)} 秒", log_path)
    while True:
        res = guard_once()
        sig = tuple((k, v[0]) for k, v in res.items())
        if sig != last:
            for ag, (state, why) in res.items():
                name = {"ok": "在线", "restarted": "已拉起", "fail": "拉起失败", "warn": "页面态告警（未重拉）"}.get(state, state)
                _say(f"[guard] {ag}: {name} — {why}", log_path)
            last = sig
        time.sleep(max(3.0, float(interval)))


# ----------------------------------------------------------------------------- 开机自启
AUTOSTART_NAME = "双智能体后台通道守护.cmd"


def _startup_dir() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                        "Start Menu", "Programs", "Startup")


def _pythonw() -> str:
    exe = sys.executable or "python"
    if exe.lower().endswith("python.exe") and os.path.exists(exe[:-4] + "w.exe"):
        return exe[:-4] + "w.exe"
    cand = r"C:\Users\Administrator\AppData\Local\Programs\Python\Python312\pythonw.exe"
    if os.path.exists(cand):
        return cand
    return exe


def autostart_path() -> str:
    return os.path.join(_startup_dir(), AUTOSTART_NAME)


def cmd_autostart(sub: str) -> int:
    p = autostart_path()
    if sub in ("install", "on"):
        os.makedirs(_startup_dir(), exist_ok=True)
        bridge_abs = os.path.abspath(__file__)
        content = ("@echo off\r\n"
                   f'"{_pythonw()}" "{bridge_abs}" guard --watch --interval 20\r\n')
        with open(p, "w", encoding="gbk", errors="ignore") as f:
            f.write(content)
        print(f"[autostart] 已安装开机自启：{p}")
        print(f"[autostart] 内容：{_pythonw()}  bridge.py  guard --watch --interval 20")
        return 0
    if sub in ("uninstall", "off", "remove"):
        if os.path.exists(p):
            os.remove(p)
            print(f"[autostart] 已删除：{p}")
        else:
            print(f"[autostart] 未安装（没有 {p}）")
        return 0
    # status
    print(f"[autostart] {'已安装' if os.path.exists(p) else '未安装'}：{p}")
    return 0


# ============================================================================ v6.0（P1-9）：WorkBuddy 模型选择
# 规则来源：升级方案 P1-9 + 会签 R00–R17（免费/低倍率优先，同档 DeepSeek 优先、其次 GLM）。
# 设计要点：
#   * 不承诺持久化、不缓存：每次 get/list/set/auto 都实时读 DOM；
#   * 锚点只用类名 .cr-model-selector__trigger（不硬编码英文 aria-label）；选项只认 role="option" 的
#     .cr-model-selector__item 集合，名称取 .cr-model-selector__item-name；.cr-menu-item（配置自定义模型）不参与匹配；
#   * 幂等：已是目标模型直接 rc=0，不开下拉不点击；归一化匹配（trim/折叠空白/大小写不敏感）：精确优先→唯一子串→多命中拒绝列候选；
#   * 滚动后重算坐标 + 等 1–2 帧 + elementFromPoint 命中才点（否则 rc=2）；点后每 100ms 轮询约 1.5s 回读（不一致 rc=1 语义但按方案归入 rc=7，不二次点击）；
#   * 任何失败/异常在 finally 里 Esc 关弹层并回读确认 popover 消失；
#   * 计费保护：打印徽标/倍率，默认拒绝非免费档（--allow-paid 才放行）；auto 免费档为空时允许低倍率计费档并 WARNING；
#   * 独立失败码 rc=7（未找到/不支持/回读不一致/计费拒绝/多命中），非 ready 或 busy 拒绝 rc=3（约 300ms 连读两次判空闲；--unsafe-busy 仅人工）；
#   * 每次尝试写 logs/model_switch.log（时间、from、to、回读值、耗时、结果）。
MODEL_TRIGGER_SEL = ".cr-model-selector__trigger"
MODEL_POPOVER_SEL = ".cr-model-selector__popover"
MODEL_OPTION_SEL = '.cr-model-selector__item[role="option"]'
MODEL_NAME_SEL = ".cr-model-selector__item-name"
MODEL_MENU_ITEM_SEL = ".cr-menu-item"
MODEL_IDLE_WAIT = 0.3
MODEL_READBACK_TIMEOUT = 1.5
MODEL_READBACK_STEP = 0.1
MODEL_POLL_STEP = 0.05
MODEL_POLL_MAX = 24


class ModelError(Exception):
    """模型切换失败：带独立返回码 rc（7=未找到/不支持/回读不一致/计费拒绝；2=命中检查拒点；3=非 ready/busy）。"""

    def __init__(self, rc: int, msg: str):
        super().__init__(msg)
        self.rc = int(rc)


# 以下 JS 里的 /*M:xxx*/ 注释是给离线 fake CDP 的识别标记（真实浏览器忽略注释）。
M_JS_STATE = r"""
(() => { /*M:STATE*/
  const trig = document.querySelector('.cr-model-selector__trigger');
  if (!trig) return JSON.stringify({ok: false, err: 'NO_TRIGGER'});
  const r = trig.getBoundingClientRect();
  const pop = document.querySelector('.cr-model-selector__popover');
  let popOpen = false;
  if (pop) { const pr = pop.getBoundingClientRect(); popOpen = pr.width > 0 && pr.height > 0; }
  const items = [...document.querySelectorAll('.cr-model-selector__item[role="option"]')].map((el, i) => {
    const ne = el.querySelector('.cr-model-selector__item-name');
    const name = ne ? (ne.innerText || '').trim() : '';
    const whole = (el.innerText || '').replace(/\s+/g, ' ').trim();
    let badge = whole;
    if (name && whole.indexOf(name) >= 0) badge = whole.replace(name, ' ').replace(/\s+/g, ' ').trim();
    const cls = String(el.className || '');
    const selected = /--selected/.test(cls) || el.getAttribute('aria-selected') === 'true';
    return {i: i, name: name, badge: badge, selected: selected};
  });
  const custom = [...document.querySelectorAll('.cr-menu-item')]
    .map(el => (el.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  const triggerText = (trig.innerText || '').replace(/\s+/g, ' ').trim();
  return JSON.stringify({ok: true, triggerText: triggerText, popover: popOpen,
                         trigger: {x: r.x, y: r.y, w: r.width, h: r.height},
                         items: items, custom: custom});
})()
"""

M_JS_TRIGGER_JS_CLICK = r"""
(() => { /*M:OPENJS*/
  const t = document.querySelector('.cr-model-selector__trigger');
  if (!t) return 'NO_TRIGGER';
  t.click();
  return 'CLICKED';
})()
"""

M_JS_SCROLL = r"""
((name) => { /*M:SCROLL*/
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const items = [...document.querySelectorAll('.cr-model-selector__item[role="option"]')];
  const t = items.find(el => {
    const ne = el.querySelector('.cr-model-selector__item-name');
    return ne && norm(ne.innerText) === norm(name);
  });
  if (!t) return JSON.stringify({ok: false, err: 'NOT_FOUND'});
  t.scrollIntoView({block: 'center'});
  const r = t.getBoundingClientRect();
  return JSON.stringify({ok: true, rect: {x: r.x, y: r.y, w: r.width, h: r.height}});
})(__NAME__)
"""

M_JS_POINT = r"""
((name) => { /*M:POINT*/
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const items = [...document.querySelectorAll('.cr-model-selector__item[role="option"]')];
  const t = items.find(el => {
    const ne = el.querySelector('.cr-model-selector__item-name');
    return ne && norm(ne.innerText) === norm(name);
  });
  if (!t) return JSON.stringify({ok: false, err: 'NOT_FOUND'});
  const r = t.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) {
    return JSON.stringify({ok: false, err: 'INVISIBLE', rect: {x: r.x, y: r.y, w: r.width, h: r.height}});
  }
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  const inside = !!(el && (t === el || t.contains(el)));
  let hitName = '';
  const hitItem = el && el.closest ? el.closest('.cr-model-selector__item[role="option"]') : null;
  if (hitItem) {
    const ne = hitItem.querySelector('.cr-model-selector__item-name');
    hitName = ne ? (ne.innerText || '').trim() : '';
  }
  return JSON.stringify({ok: inside, err: inside ? '' : 'NOT_HIT', cx: cx, cy: cy,
                         rect: {x: r.x, y: r.y, w: r.width, h: r.height},
                         hitTag: el ? el.tagName : '', hitName: hitName});
})(__NAME__)
"""

M_JS_WAIT_FRAMES = "new Promise(r => { requestAnimationFrame(() => requestAnimationFrame(() => r(1))); })"

M_JS_UI = r"""
(() => { /*M:UI*/
  const topEl = document.querySelector('.workbuddy-topbar-title');
  const top = topEl ? (topEl.innerText || '').trim() : '';
  let busy = false;
  for (const b of document.querySelectorAll('button')) {
    const t = (((b.getAttribute('aria-label') || '') + ' ' + (b.textContent || ''))).replace(/\s+/g, ' ').trim();
    if (/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test(t) || /停止生成|停止回答|正在生成/.test(t)) { busy = true; break; }
  }
  const ed = !!document.querySelector('[contenteditable="true"]');
  const state = busy ? 'busy' : (ed ? 'ready' : 'loading');
  return JSON.stringify({state: state, busy: busy, editor: ed, top: top});
})()
"""


def model_norm(s) -> str:
    """模型名归一化：全角空格转半角、折叠空白、trim、大小写不敏感。"""
    return " ".join(str(s or "").replace("\u3000", " ").split()).strip().lower()


def model_is_free(badge: str) -> bool:
    return "免费" in str(badge or "")


def model_ratio(badge: str):
    """从徽标里解析倍率（如 0.08x → 0.08）；无倍率返回 None。"""
    m = re.search(r"(\d+(?:\.\d+)?)\s*[xX倍]", str(badge or ""))
    return float(m.group(1)) if m else None


def match_model(target: str, items: list[dict], custom: list[str] | None = None):
    """归一化匹配。返回 (action, hit)：
    exact / substring → hit=item；multi → hit=并列候选列表；custom_unsupported → hit=菜单项列表；none → hit=[]。
    """
    nt = model_norm(target)
    if not nt:
        return "none", []
    pairs = [(str(it.get("name") or ""), it) for it in (items or []) if str(it.get("name") or "").strip()]
    exact = [it for nm, it in pairs if model_norm(nm) == nt]
    if len(exact) == 1:
        return "exact", exact[0]
    if len(exact) > 1:
        return "multi", exact
    subs = [it for nm, it in pairs if nt in model_norm(nm)]
    if len(subs) == 1:
        return "substring", subs[0]
    if len(subs) > 1:
        return "multi", subs
    cust = [c for c in (custom or []) if nt in model_norm(c)]
    if cust:
        return "custom_unsupported", cust
    return "none", []


def auto_rank_models(items: list[dict]) -> list[dict]:
    """auto 选型排序：① 免费档（徽标含「免费」，倍率记 0）整体在计费档之前；② 同档倍率低者优先；
    ③ 同倍率 DeepSeek 优先、其次 GLM，其余按页面顺序；名称只取 .cr-model-selector__item-name。"""
    def key(it: dict):
        badge = str(it.get("badge") or "")
        free = model_is_free(badge)
        ratio = model_ratio(badge)
        tier = 0 if free else 1
        r = 0.0 if free else (ratio if ratio is not None else 999.0)
        nm = model_norm(it.get("name"))
        if "deepseek" in nm or nm.startswith("ds"):
            fam = 0
        elif "glm" in nm:
            fam = 1
        else:
            fam = 2
        return (tier, r, fam, int(it.get("i", 0)))
    return sorted(list(items or []), key=key)


def _m_read(c) -> dict:
    return _gate_json(c.ev(M_JS_STATE))


def _m_ui(c) -> dict:
    return _gate_json(c.ev(M_JS_UI))


def _m_sleep(sec: float) -> None:
    time.sleep(max(0.0, float(sec)))


def _m_log(rec: dict) -> None:
    try:
        os.makedirs(os.path.dirname(MODEL_LOG), exist_ok=True)
        with open(MODEL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _m_popover_open(c) -> bool:
    try:
        st = _m_read(c)
        return bool(st.get("ok") and st.get("popover"))
    except Exception:  # noqa: BLE001
        return False


def _m_ensure_closed(c) -> bool:
    """确保下拉弹层关闭：Esc（必要时补按）并回读确认 popover 消失。返回是否确认关闭。"""
    try:
        if not _m_popover_open(c):
            return True
        for _attempt in range(3):
            for typ in ("keyDown", "keyUp"):
                c.call("Input.dispatchKeyEvent", type=typ, key="Escape", code="Escape",
                       windowsVirtualKeyCode=27, nativeVirtualKeyCode=27)
            for _ in range(8):
                _m_sleep(MODEL_POLL_STEP)
                if not _m_popover_open(c):
                    return True
        return not _m_popover_open(c)
    except Exception:  # noqa: BLE001
        return False


def _m_check_idle(c, unsafe_busy: bool = False) -> None:
    """非 ready 或 busy 一律拒绝 rc=3；判空闲约 300ms 间隔连读两次都空闲才放行。"""
    ui1 = _m_ui(c)
    st1 = str(ui1.get("state") or "")
    if st1 == "busy":
        if not unsafe_busy:
            raise ModelError(3, "WorkBuddy 正在生成（busy），拒绝切换模型（--unsafe-busy 仅限人工）")
        print("[model] WARNING: 已启用 --unsafe-busy（仅限人工）：当前 busy，跳过空闲复检", flush=True)
        return
    if st1 != "ready":
        raise ModelError(3, f"当前页面非 ready（state={st1 or 'unknown'}，editor={ui1.get('editor')}），拒绝切换模型")
    _m_sleep(MODEL_IDLE_WAIT)
    ui2 = _m_ui(c)
    st2 = str(ui2.get("state") or "")
    if st2 != "ready":
        raise ModelError(3, f"空闲复检未通过（约 {int(MODEL_IDLE_WAIT * 1000)}ms 后 state={st2 or 'unknown'}），拒绝切换模型")


def _m_click_xy(c, x: float, y: float) -> None:
    for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
        params = {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1}
        if typ != "mouseMoved":
            params["buttons"] = 1
        c.call("Input.dispatchMouseEvent", **params)


def _m_open(c) -> dict:
    """打开模型下拉并返回枚举到的选项（含徽标/选中态）。打不开抛 ModelError(7)。"""
    st0 = _m_read(c)
    if not st0.get("ok"):
        raise ModelError(7, "当前版本/皮肤不支持自动切换，请手动选择（未找到锚点 .cr-model-selector__trigger）")
    if st0.get("popover") and st0.get("items"):
        return st0
    trig = st0.get("trigger") or {}
    if float(trig.get("w", 0) or 0) > 0 and float(trig.get("h", 0) or 0) > 0:
        _m_click_xy(c, float(trig.get("x", 0)) + float(trig.get("w", 0)) / 2.0,
                    float(trig.get("y", 0)) + float(trig.get("h", 0)) / 2.0)
    else:
        c.ev(M_JS_TRIGGER_JS_CLICK)
    st = st0
    for _ in range(MODEL_POLL_MAX):
        _m_sleep(MODEL_POLL_STEP)
        st = _m_read(c)
        if not st.get("ok"):
            break
        if st.get("popover") and st.get("items"):
            return st
    if not (st.get("ok") and st.get("popover") and st.get("items")):
        c.ev(M_JS_TRIGGER_JS_CLICK)   # 兜底：JS click trigger 再轮询一轮
        for _ in range(MODEL_POLL_MAX):
            _m_sleep(MODEL_POLL_STEP)
            st = _m_read(c)
            if st.get("ok") and st.get("popover") and st.get("items"):
                return st
    raise ModelError(7, "无法打开模型下拉（当前版本/皮肤不支持自动切换，请手动选择）")


def _m_click_target(c, item: dict, timeout: float = MODEL_READBACK_TIMEOUT) -> tuple[str, str]:
    """滚动到目标项 → 等帧 → 重算坐标 + elementFromPoint 命中检查（不中拒点 rc=2）→ 真实鼠标点击 → 回读轮询。"""
    name = str(item.get("name") or "")
    jname = json.dumps(name, ensure_ascii=False)
    scroll = _gate_json(c.ev(M_JS_SCROLL.replace("__NAME__", jname)))
    if not scroll.get("ok"):
        raise ModelError(2, f"滚动定位目标失败：{scroll.get('err') or scroll}（未点击）")
    try:
        c.ev_async(M_JS_WAIT_FRAMES, timeout_s=5.0)
    except Exception:  # noqa: BLE001
        pass
    pt = _gate_json(c.ev(M_JS_POINT.replace("__NAME__", jname)))
    if not pt.get("ok"):
        hit = pt.get("hitName") or pt.get("hitTag") or pt.get("err") or "未知"
        raise ModelError(2, f"滚动后命中检查未通过（elementFromPoint 命中={hit!r}，err={pt.get('err') or 'NOT_HIT'}）→ 拒点，不点击")
    _m_click_xy(c, float(pt.get("cx", 0)), float(pt.get("cy", 0)))
    t0 = time.time()
    want = model_norm(name)
    last = ""
    while True:
        st = _m_read(c)
        last = str(st.get("triggerText") or "") if st.get("ok") else ""
        if last and model_norm(last) == want:
            return last, f"{time.time() - t0:.2f}s"
        if time.time() - t0 >= timeout:
            break
        _m_sleep(MODEL_READBACK_STEP)
    st = _m_read(c)
    sel = [it.get("name") for it in (st.get("items") or []) if it.get("selected")]
    raise ModelError(7, f"回读不一致（期望 {name!r}，实际 trigger={last!r}，当前 selected={sel or '无'}）；不做二次点击")


def _m_finalize(c, ctx: dict, info: dict) -> None:
    """finally 收尾：确保弹层关闭 + 写 logs/model_switch.log（不抛异常、不遮盖原错误）。"""
    closed = False
    try:
        closed = _m_ensure_closed(c)
        if not closed:
            print("[model] WARNING: 未能确认模型弹层已关闭（Esc 后 popover 仍在），请人工检查页面", flush=True)
    except Exception:  # noqa: BLE001
        closed = False
    rec = {"ts": _now_str()}
    rec.update(ctx or {})
    rec.update(info or {})
    rec["popover_closed"] = closed
    _m_log(rec)


def _model_set_on(c, target: str, *, allow_paid=False, unsafe_busy=False,
                  list_only=False, ctx=None) -> dict:
    ctx = dict(ctx or {})
    t0 = time.time()
    info = {"from": "", "to": "", "mode": "list" if list_only else "set",
            "result": "", "readback": "", "paid": None}
    try:
        if not list_only:
            _m_check_idle(c, unsafe_busy=unsafe_busy)
        st = _m_read(c)
        if not st.get("ok"):
            raise ModelError(7, "当前版本/皮肤不支持自动切换，请手动选择（未找到锚点 .cr-model-selector__trigger）")
        cur = str(st.get("triggerText") or "").strip()
        info["from"] = cur
        if not list_only and target and model_norm(cur) == model_norm(target):
            info.update({"to": cur, "readback": cur, "result": "noop"})
            print(f"[model] 已是目标模型：{cur}（幂等 no-op：未打开下拉、未点击）")
            return info
        st = _m_open(c)
        items = st.get("items") or []
        custom = st.get("custom") or []
        cur2 = str(st.get("triggerText") or "").strip() or cur
        info["from"] = cur2
        if list_only:
            print("[model] 可选模型（实时枚举，仅干跑不点击）：")
            for it in items:
                mark = "★当前" if it.get("selected") else "     "
                print(f"  {mark} {it.get('name', '')}  [{it.get('badge') or '无徽标'}]")
            for cst in custom:
                print(f"  [菜单项·不支持切换] {cst}")
            info.update({"to": cur2, "readback": cur2, "result": "list"})
            return info
        act, hit = match_model(target, items, custom)
        if act in ("exact", "substring"):
            item = hit
        elif act == "multi":
            cands = "、".join(str(x.get("name")) for x in hit)
            raise ModelError(7, f"关键词 {target!r} 命中多个模型（{cands}）；请给出更完整的名称")
        elif act == "custom_unsupported":
            raise ModelError(7, f"{target!r} 匹配到菜单项 {hit}（.cr-menu-item 类，如「配置自定义模型」）：不支持自动切换，请手动配置")
        else:
            names = "、".join(str(x.get("name")) for x in items) or "无"
            raise ModelError(7, f"下拉里没有匹配 {target!r} 的模型（候选：{names}）")
        name = str(item.get("name") or "")
        badge = str(item.get("badge") or "")
        free = model_is_free(badge)
        info.update({"to": name, "badge": badge, "paid": not free})
        print(f"[model] 目标：{name}  徽标/倍率：{badge or '（无徽标=计费档，倍率未知）'}  计费档：{'否（免费）' if free else '是'}")
        if not free and not allow_paid:
            raise ModelError(7, f"目标 {name} 属非免费档（徽标/倍率：{badge or '未知'}）；默认拒绝切到计费档，确需切换请显式加 --allow-paid")
        if model_norm(name) == model_norm(cur2):
            info.update({"readback": cur2, "result": "noop"})
            print(f"[model] 已是目标模型：{cur2}（幂等 no-op：未点击）")
            return info
        rb, el = _m_click_target(c, item)
        info.update({"to": name, "readback": rb, "result": "switched"})
        print(f"[model] 已切换：{cur2} → {rb}（回读一致，耗时 {el}）")
        return info
    except ModelError as e:
        info.update({"result": "fail", "rc": e.rc, "error": str(e)})
        raise
    finally:
        info["elapsed"] = round(time.time() - t0, 2)
        _m_finalize(c, ctx, info)


def _model_auto_on(c, *, dry_run=False, unsafe_busy=False, ctx=None) -> dict:
    ctx = dict(ctx or {})
    t0 = time.time()
    info = {"from": "", "to": "", "mode": "auto", "result": "", "readback": "", "paid": None}
    try:
        _m_check_idle(c, unsafe_busy=unsafe_busy)
        st = _m_read(c)
        if not st.get("ok"):
            raise ModelError(7, "当前版本/皮肤不支持自动切换，请手动选择（未找到锚点 .cr-model-selector__trigger）")
        cur = str(st.get("triggerText") or "").strip()
        info["from"] = cur
        # auto 必须实时枚举徽标/倍率做排序（每次现读，不缓存）
        st = _m_open(c)
        items = st.get("items") or []
        if not items:
            raise ModelError(7, "模型下拉里没有可选模型，无法 auto 选型")
        ranked = auto_rank_models(items)
        print("[model] auto 排序（实时枚举，不缓存）：")
        for idx, it in enumerate(ranked, 1):
            print(f"  {idx}. {it.get('name', '')}  [{it.get('badge') or '无徽标'}]")
        winner = ranked[0]
        name = str(winner.get("name") or "")
        badge = str(winner.get("badge") or "")
        free = model_is_free(badge)
        any_free = any(model_is_free(it.get("badge")) for it in items)
        info.update({"to": name, "badge": badge, "paid": not free})
        if not free and not any_free:
            print(f"[model] WARNING: 下拉里没有任何免费档 → auto 按低倍率选计费档 {name}（徽标/倍率：{badge or '未知'}）", flush=True)
        if dry_run:
            info.update({"readback": cur, "result": "dry-run"})
            print(f"[model] --dry-run：auto 将选 {name}（未切换）")
            return info
        if model_norm(cur) == model_norm(name):
            info.update({"readback": cur, "result": "noop"})
            print(f"[model] 已是目标模型：{cur}（auto 选型 {name}；幂等 no-op：未点击）")
            return info
        rb, el = _m_click_target(c, winner)
        info.update({"readback": rb, "result": "switched"})
        print(f"[model] 已切换（auto）：{cur} → {rb}（回读一致，耗时 {el}）")
        return info
    except ModelError as e:
        info.update({"result": "fail", "rc": e.rc, "error": str(e)})
        raise
    finally:
        info["elapsed"] = round(time.time() - t0, 2)
        _m_finalize(c, ctx, info)


def _model_ensure_on(c, required: str, allow_paid: bool = False, ctx=None) -> tuple[bool, str, dict]:
    """push 前比对/切换（调用方已打开连接）：required 为具体名称或 'auto'。
    成功返回 (True, detail, info)；失败返回 (False, 'ABORT_MODEL_SWITCH(rc=N): ...', info)。"""
    req = str(required or "").strip()
    if not req:
        return True, "", {}
    try:
        if req.lower() == "auto":
            info = _model_auto_on(c, ctx=ctx)
        else:
            info = _model_set_on(c, req, allow_paid=allow_paid, ctx=ctx)
        if info.get("result") == "noop":
            return True, f"已是目标模型 {info.get('to')}（无需切换）", info
        return True, f"模型已切换 {info.get('from')} → {info.get('to')}（回读 {info.get('readback')}）", info
    except ModelError as e:
        return False, f"ABORT_MODEL_SWITCH(rc={e.rc}): {e}", {"rc": e.rc, "error": str(e)}


def model_get(agent: str = "workbuddy", _cdp=None) -> tuple[int, str]:
    """只读当前模型（实时读 DOM，不缓存）。返回 (rc, 模型名)。"""
    c = None
    try:
        c = _cdp if _cdp is not None else open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        print(f"[model] 通道不可用：{type(e).__name__}: {e}")
        return 7, ""
    try:
        st = _m_read(c)
        if not st.get("ok"):
            print("[model] 当前版本/皮肤不支持自动切换，请手动选择（未找到锚点 .cr-model-selector__trigger）")
            return 7, ""
        cur = str(st.get("triggerText") or "").strip()
        print(f"[model] 当前模型（实时读取，不缓存）：{cur or '(未读到模型名)'}")
        return (0 if cur else 7), cur
    except Exception as e:  # noqa: BLE001
        print(f"[model] 读取失败：{type(e).__name__}: {e}")
        return 7, ""
    finally:
        if _cdp is None and c is not None:
            c.close()


def model_set(agent: str = "workbuddy", target: str = "", *, allow_paid=False,
              unsafe_busy=False, list_only=False, _cdp=None) -> int:
    try:
        c = _cdp if _cdp is not None else open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        print(f"[model] 通道不可用：{type(e).__name__}: {e}")
        return 7
    try:
        try:
            _model_set_on(c, target, allow_paid=allow_paid, unsafe_busy=unsafe_busy, list_only=list_only)
            return 0
        except ModelError as e:
            print(f"[model] 失败（rc={e.rc}）：{e}")
            return e.rc
    finally:
        if _cdp is None:
            c.close()


def model_auto(agent: str = "workbuddy", *, dry_run=False, unsafe_busy=False, _cdp=None) -> int:
    try:
        c = _cdp if _cdp is not None else open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        print(f"[model] 通道不可用：{type(e).__name__}: {e}")
        return 7
    try:
        try:
            _model_auto_on(c, dry_run=dry_run, unsafe_busy=unsafe_busy)
            return 0
        except ModelError as e:
            print(f"[model] 失败（rc={e.rc}）：{e}")
            return e.rc
    finally:
        if _cdp is None:
            c.close()


def send_text_with_model(agent: str, text: str, expected_chat: str | None = None,
                         allow_any_chat: bool = False, model_required: str = "",
                         allow_paid: bool = False, ws: str = "", tid: str = ""):
    """同一 CDP 连接内：如需切模型先切（原子/回读/日志），再走会话归属原子闸发送。
    返回 (ok, detail, model_info)。模型失败时 ok=False 且 detail 形如 'ABORT_MODEL_SWITCH(rc=7): ...'，不发送。"""
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG, None
    kw = str(expected_chat or "").strip()
    if not kw and not allow_any_chat:
        return False, ABORT_NO_CHAT_MSG, None
    try:
        c = open_cdp(agent)
    except Exception as e:  # noqa: BLE001
        return False, f"通道暂不可达：{type(e).__name__}: {e}", None
    info = None
    try:
        req = str(model_required or "").strip()
        if req:
            ok_m, det_m, info = _model_ensure_on(c, req, allow_paid=allow_paid, ctx={"ws": ws, "tid": tid})
            if not ok_m:
                return False, det_m, info
        ok, detail = _send_text_on(c, text, kw, allow_any_chat)
        return ok, detail, info
    finally:
        c.close()


# ----------------------------------------------------------------------------- CLI
def _parse_flags(argv: list[str]) -> tuple[list[str], dict]:
    """极简参数解析：返回 (位置参数, 选项)。支持 --k v / --k=v / --flag。"""
    pos: list[str] = []
    opt: dict = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            if "=" in a:
                k, v = a[2:].split("=", 1)
                if k == "ws" and isinstance(opt.get("ws"), str) and opt["ws"]:
                    opt["ws"] = opt["ws"] + "," + v
                else:
                    opt[k] = v
            else:
                k = a[2:]
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    v = argv[i + 1]
                    if k == "ws" and isinstance(opt.get("ws"), str) and opt["ws"]:
                        opt["ws"] = opt["ws"] + "," + v   # v4.7：--ws 可重复多次
                    else:
                        opt[k] = v
                    i += 1
                else:
                    opt[k] = True
        else:
            pos.append(a)
        i += 1
    return pos, opt


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")
        except Exception:
            pass
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if argv[0] in ("--version", "-V", "-v", "version"):
        print(VERSION_LINE)
        return 0
    cmd = argv[0]
    if cmd == "status":
        _, opt = _parse_flags(argv[1:])
        repair = bool(opt.get("repair"))
        rc = 0
        for ag in AGENTS:
            r = check(ag)
            stg = r.get("stage") or ""
            print(f"[{ag}] {'可用' if r['ok'] else '不可用'}（stage={stg or '-'}） — {r['detail']}")
            if not r["ok"]:
                if repair:
                    # v6.0（P0-2）：仅 status --repair / guard 显式 relaunch=True（且只有 stage=port 才会真拉起）
                    ok, why = ensure_agent(ag, relaunch=True)
                    print(f"[status] --repair 拉起 {ag}：{'成功' if ok else '失败'} — {why}")
                    rc = 0 if ok else 2
                else:
                    rc = 2
                    if stg == "port":
                        print("[status] 提示：端口未开；可运行 `python bridge.py status --repair` 或 `python bridge.py guard` 拉起")
                    else:
                        print(f"[status] 提示：{RECOVERY_HINT.get(stg, '请人工检查 WorkBuddy 窗口')}")
                        print("[status] 恢复命令：`python bridge.py newchat workbuddy`（首页无会话时新建任务会话）；"
                              "登录/弹窗请先在窗口处理")
        return rc
    if cmd == "send":
        pos, opt = _parse_flags(argv[1:])
        if len(pos) < 2:
            print("用法: bridge.py send workbuddy \"消息\" --chat \"会话关键词\" [--allow-any-chat]")
            return 1
        ok, detail = send_text(pos[0], pos[1], expected_chat=str(opt.get("chat", "") or ""),
                               allow_any_chat=bool(opt.get("allow-any-chat")))
        print(("[完成] " if ok else "[失败] ") + detail)
        if not ok and "ABORT_NO_CHAT_GUARD" in detail:
            return 1
        return 0 if ok else 2
    if cmd == "tail":
        ag = argv[1] if len(argv) > 1 else "workbuddy"
        n = int(argv[2]) if len(argv) > 2 else 400
        print(read_tail(ag, n))
        return 0
    if cmd == "ping":
        targets = list(AGENTS) if len(argv) < 2 or argv[1] in ("both", "all") or argv[1].startswith("--") else [argv[1]]
        _, opt = _parse_flags(argv[1:])
        rc = 0
        for ag in targets:
            ok, detail = ping(ag, expected_chat=str(opt.get("chat", "") or ""))
            print(("[完成] " if ok else "[失败] ") + detail)
            rc = rc or (0 if ok else 2)
        return rc

    if cmd == "model":
        pos, opt = _parse_flags(argv[1:])
        sub = pos[0] if pos else ""
        if sub in ("get", "current"):
            rc, _ = model_get("workbuddy")
            return rc
        if sub in ("list", "ls"):
            return model_set("workbuddy", "", list_only=True)
        if sub == "set":
            if len(pos) < 2:
                if opt.get("list"):
                    return model_set("workbuddy", "", list_only=True)
                print("用法: bridge.py model set <名称> [--allow-paid] [--unsafe-busy] [--list]")
                return 1
            return model_set("workbuddy", pos[1], allow_paid=bool(opt.get("allow-paid")),
                             unsafe_busy=bool(opt.get("unsafe-busy")), list_only=bool(opt.get("list")))
        if sub == "auto":
            return model_auto("workbuddy", dry_run=bool(opt.get("dry-run")),
                              unsafe_busy=bool(opt.get("unsafe-busy")))
        print("用法: bridge.py model get | set <名称> [--allow-paid] [--unsafe-busy] [--list] | auto [--dry-run] | list")
        return 1

    # ---------------- v2 命令 ----------------
    if cmd == "newchat":
        ag = argv[1] if len(argv) > 1 and not argv[1].startswith("--") else "workbuddy"
        ok, detail = new_chat(ag)
        print(("[完成] " if ok else "[失败] ") + detail)
        return 0 if ok else 2

    if cmd == "reply":
        ag = argv[1] if len(argv) > 1 and not argv[1].startswith("--") else "workbuddy"
        try:
            r = last_reply(ag)
        except ValueError as e:
            print(f"[失败] {e}")
            return 1
        print(f"[reply] {ag} busy={r.get('busy')} ready={r.get('ready')} id={str(r.get('id', ''))[:12]} "
              f"status={r.get('status', '')} title={r.get('title', '')} time={r.get('time', '')}")
        print("—— 最后一条回复正文 ——")
        print((r.get("text") or "")[-2000:])
        return 0

    if cmd == "stop":
        if len(argv) < 2:
            print("用法: bridge.py stop workbuddy [--wait 15]")
            return 1
        _, opt = _parse_flags(argv[1:])
        ag = argv[1]
        ok, detail = stop_agent(ag, wait=float(opt.get("wait", 15)))
        print(("[完成] " if ok else "[失败] ") + detail)
        return 0 if ok else 2

    if cmd == "interrupt":
        pos, opt = _parse_flags(argv[1:])
        if len(pos) < 2:
            print("用法: bridge.py interrupt workbuddy \"新消息\" [--wait 15] --chat \"会话关键词\"")
            return 1
        ag, text = pos[0], pos[1]
        ok, detail = interrupt_and_send(ag, text, wait=float(opt.get("wait", 15)),
                                        expected_chat=str(opt.get("chat", "") or ""),
                                        allow_any_chat=bool(opt.get("allow-any-chat")))
        print(("[完成] " if ok else "[失败] ") + detail)
        return 0 if ok else 2

    if cmd == "ask":
        pos, opt = _parse_flags(argv[1:])
        if len(pos) < 2:
            print("用法: bridge.py ask workbuddy \"消息\" [--timeout 240] --chat \"会话关键词\"")
            return 1
        ag, text = pos[0], pos[1]
        timeout = float(opt.get("timeout", 240))
        ok, detail, tail = ask(ag, text, timeout=timeout,
                               expected_chat=str(opt.get("chat", "") or ""),
                               allow_any_chat=bool(opt.get("allow-any-chat")))
        print(("[完成] " if ok else "[失败] ") + detail)
        if tail:
            print("—— 页面尾巴 ——")
            print(tail[-600:])
        return 0 if ok else 2

    if cmd == "watch":
        pos, opt = _parse_flags(argv[1:])
        agents = ["workbuddy"]   # 已剔除 Loomy：watch 只监听 WorkBuddy 页面（--agents 仅兼容旧参数）
        duration = float(opt.get("duration", 0) or 0)
        out_path = opt.get("out")
        as_json = bool(opt.get("json"))
        stop = threading.Event()

        def on_event(ev: dict):
            line = json.dumps(ev, ensure_ascii=False)
            if out_path:
                try:
                    with open(out_path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except Exception:
                    pass
            print(line if as_json else format_event(ev), flush=True)

        ws_arg = str(opt.get("ws", "") or "")
        ws_list = [x.strip() for x in ws_arg.replace(";", ",").split(",") if x.strip()]
        root_arg = str(opt.get("root", "") or "")
        threads = [threading.Thread(target=_watch_agent, args=(ag, on_event, stop), daemon=True)
                   for ag in agents]
        for th in threads:
            th.start()
        # 不带 --ws/--root 的旧用法仍盯全局旧箱（ws_list=None 不触发“显式空清单”）；带 --root 空目录时 boxes=[] 不回落
        rw = ReportWatcher(ws_list=(ws_list or None), root=root_arg)
        t0 = time.time()
        print(f"[watch] 监听中：页面事件({'/'.join(agents)}) + 报告箱 {rw.watched()}", flush=True)
        try:
            while True:
                for ev in rw.poll():
                    on_event(ev)
                if duration and (time.time() - t0) >= duration:
                    break
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
        return 0

    if cmd == "report":
        pos, opt = _parse_flags(argv[1:])
        if len(pos) < 2:
            print("用法: bridge.py report <workbuddy|-> \"内容\" [--task T…] [--pct 0-100 整数] "
                  "[--stage read|parse|write|verify|done] [--ws <工作区>]")
            return 1
        ag = "" if pos[0] in ("-", "none") else pos[0]
        ws_arg = str(opt.get("ws", "") or "")
        try:
            rec = append_report(text=pos[1], agent=ag, task=str(opt.get("task", "")),
                                pct=opt.get("pct"), ws=ws_arg, stage=str(opt.get("stage", "") or ""))
        except ValueError as e:
            # v6.0（P1-8 / S15）：pct / stage 参数非法 → rc=1，不写报告箱
            print(f"[report] 参数错误：{e}")
            return 1
        print("[report] 已记录：" + json.dumps(rec, ensure_ascii=False))
        return 0

    if cmd == "reports":
        pos, opt = _parse_flags(argv[1:])
        n = int(pos[0]) if pos and pos[0].isdigit() else 20
        for rec in read_reports(n, ws=str(opt.get("ws", "") or "")):
            print(json.dumps(rec, ensure_ascii=False))
        return 0

    if cmd == "serve":
        _, opt = _parse_flags(argv[1:])
        port = int(opt.get("port", REPORT_PORT))
        ws_arg = str(opt.get("ws", "") or "")
        ws_list = [x.strip() for x in ws_arg.replace(";", ",").split(",") if x.strip()]
        root_arg = str(opt.get("root", "") or "")
        try:
            serve_reports(port, ws_list=ws_list or None, root=root_arg)
        except OSError as e:
            print(f"[失败] 端口 {port} 起不来：{e}")
            return 2
        return 0

    if cmd == "guard":
        _, opt = _parse_flags(argv[1:])
        if opt.get("watch"):
            try:
                guard_watch(float(opt.get("interval", 20)))
            except KeyboardInterrupt:
                pass
            return 0
        res = guard_once()
        rc = 0
        for ag, (state, why) in res.items():
            name = {"ok": "在线", "restarted": "已拉起", "fail": "拉起失败"}.get(state, state)
            print(f"[guard] {ag}: {name} — {why}")
            if state == "fail":
                rc = 2
        return rc

    if cmd == "autostart":
        sub = argv[1] if len(argv) > 1 else "status"
        return cmd_autostart(sub)

    print(f"未知命令：{cmd}")
    return 1


if __name__ == "__main__":
    sys.exit(main())