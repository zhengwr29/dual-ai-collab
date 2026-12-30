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

用法：
  python bridge.py status
  python bridge.py send workbuddy "文字"
  python bridge.py ask workbuddy "文字" --timeout 180
  python bridge.py newchat workbuddy
  python bridge.py reply workbuddy
  python bridge.py stop workbuddy
  python bridge.py interrupt workbuddy "文字" [--wait 15]
  python bridge.py watch [--duration 120] [--out events.jsonl] [--json]
  python bridge.py report workbuddy "进度 50%" --task T20261227-001 --pct 50
  python bridge.py reports 20
  python bridge.py serve --port 18765
  python bridge.py guard [--watch] [--interval 15]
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
REPORT_DIR = os.environ.get("DAB_REPORT_DIR") or os.path.join(_HERE, "报告箱")
REPORT_FILE = os.path.join(REPORT_DIR, "report.jsonl")
GUARD_LOG = os.path.join(_HERE, "guard.log")
REPORT_PORT = 18765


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
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return []


def find_page(agent: str) -> dict | None:
    if not _agent_ok(agent):
        return None
    port = PORTS[agent]
    pages = [t for t in _targets(port) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    for t in pages:
        blob = (str(t.get("title", "")) + str(t.get("url", ""))).lower()
        if "workbuddy" in blob:
            return t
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
    """构造拉起环境。WorkBuddy 5.14.2 起打包态会剥掉 --remote-debugging-port 参数，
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


def ensure_agent(agent: str, relaunch: bool = True, timeout: float = 45.0) -> tuple[bool, str]:
    """确保 agent 的 CDP 页面可用。在线→直接返回；不在线→带调试端口拉起。

    拉起失败后按指数退避冷却（连续失败 3 次转长暂停），冷却期内直接返回失败、不再杀进程重试。
    """
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG
    t = find_page(agent)
    if t:
        reset_relaunch_block(agent)
        return True, "在线"
    if not relaunch:
        return False, f"端口 {PORTS[agent]} 未开"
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
            t = find_page(agent)
            if t:
                reset_relaunch_block(agent)
                return True, "已重新拉起"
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


def open_cdp(agent: str) -> CDP:
    ok, why = ensure_agent(agent)
    if not ok:
        raise RuntimeError(why)
    t = find_page(agent)
    return CDP(t["webSocketDebuggerUrl"])


# ----------------------------------------------------------------------------- 通道体检
def check(agent: str) -> dict:
    """返回 {ok, stage, detail}；stage: port/page/ready/login"""
    if not _agent_ok(agent):
        return {"ok": False, "stage": "unknown", "detail": ONLY_WB_MSG}
    t = find_page(agent)
    if not t:
        return {"ok": False, "stage": "port", "detail": f"端口 {PORTS[agent]} 未开（未带调试端口启动或未运行）"}
    try:
        c = CDP(t["webSocketDebuggerUrl"], timeout=8)
        title = c.ev("document.title") or ""
        ed = c.ev("document.querySelectorAll('[contenteditable=\"true\"]').length") or 0
        txt = c.ev("document.body.innerText.slice(0,200)") or ""
        c.close()
        if ed:
            return {"ok": True, "stage": "ready", "detail": f"页面就绪（{title}），输入框 contenteditable 可用"}
        if "登录" in txt or "扫码" in txt:
            return {"ok": False, "stage": "login", "detail": "停在登录页，需要你在窗口里登录一次"}
        return {"ok": False, "stage": "page", "detail": "页面已连上，但没找到输入框（可能还在加载）"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "page", "detail": f"{type(e).__name__}: {e}"}


# ----------------------------------------------------------------------------- 发送与读取
WB_FOCUS = "(() => {const e=document.querySelector('[contenteditable=\"true\"]'); if(!e) return 'NO_EDITOR'; e.focus(); return document.activeElement===e ? 'FOCUSED' : 'FOCUS_FAIL';})()"
WB_READ = "(() => {const e=document.querySelector('[contenteditable=\"true\"]'); return e ? e.innerText : '';})()"
WB_SEND = "(() => {const b=[...document.querySelectorAll('button')].find(x=>(x.getAttribute('aria-label')||'').trim()==='发送'); if(!b) return 'NO_BTN'; if(b.disabled) return 'DISABLED'; b.click(); return 'CLICKED';})()"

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


def send_text(agent: str, text: str) -> tuple[bool, str]:
    """后台把 text 写进 WorkBuddy 输入框并点发送。返回 (ok, detail)。"""
    if not _agent_ok(agent):
        return False, ONLY_WB_MSG
    c = open_cdp(agent)
    try:
        f = c.ev(WB_FOCUS)
        if f != "FOCUSED":
            return False, f"聚焦输入框失败：{f}"
        # 先全选（若有草稿则替换），再 insertText 写入
        c.call("Input.dispatchKeyEvent", type="keyDown", modifiers=2, key="a", code="KeyA",
               windowsVirtualKeyCode=65, nativeVirtualKeyCode=65)
        c.call("Input.dispatchKeyEvent", type="keyUp", modifiers=2, key="a", code="KeyA",
               windowsVirtualKeyCode=65, nativeVirtualKeyCode=65)
        c.call("Input.insertText", text=text)
        time.sleep(0.6)
        cur = c.ev(WB_READ) or ""
        if text[:20] not in cur:
            return False, f"文字没写进去（当前输入框：{cur[:40]!r}）"
        r = c.ev(WB_SEND)
        if r != "CLICKED":
            return False, f"点发送失败：{r}（文字已填入，可手动点发送）"
        time.sleep(1.0)
        left = c.ev(WB_READ) or ""
        if not _wb_empty(left):
            return False, f"点了发送但输入框仍有残留：{left[:60]!r}（请检查是否已发出）"
        return True, "WorkBuddy 已发送（输入框已清空）"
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
  return JSON.stringify({len: txt.length, busy: busy, tail: txt.slice(-1000), frames: frames.length, last: last});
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


def interrupt_and_send(agent: str, text: str, wait: float = 15.0) -> tuple[bool, str]:
    """先中断当前生成（若在生成），确认停下后再发新消息。返回 (ok, detail)。"""
    ok, detail = stop_agent(agent, wait=wait)
    if not ok:
        return False, f"中断失败，未发送新消息：{detail}"
    time.sleep(0.5)
    ok2, d2 = send_text(agent, text)
    prefix = "" if "不在生成" in detail else f"{detail}；"
    return ok2, prefix + d2


def ping(agent: str, timeout: float = 120.0) -> tuple[bool, str]:
    """给 agent 发一条“只回复收到”，轮询页面直到看到回复。"""
    mark = f"收到{int(time.time()) % 10000}"
    msg = f"【后台通道自检】请只回复“{mark}”这几个字，不要做任何其他操作。"
    ok, detail = send_text(agent, msg)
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
        return False, {"busy": False, "tail": ONLY_WB_MSG, "last": None, "frames": 0}
    c = open_cdp(agent)
    try:
        rd = lambda: read_state_wb(c)
        prev = base_state if isinstance(base_state, dict) else None
        if prev is None or "frames" not in prev:
            prev = rd()
        base_id = _wb_last_id(prev)
        prev_sig = _obs_sig(agent, prev)
        last_change = time.time()
        t0 = time.time()
        pending = False
        while time.time() - t0 < timeout:
            c.ev_async(_wait_change_js(1200), timeout_s=20)
            st = rd()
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


def ask(agent: str, text: str, timeout: float = 240.0) -> tuple[bool, str, str]:
    """发一条并等它回完。返回 (ok, detail, 回复正文)。WorkBuddy 返回的是解析出来的本轮回复正文。"""
    try:
        base = get_state(agent)
    except Exception as e:  # noqa: BLE001
        return False, f"发送前读状态失败：{type(e).__name__}: {e}", ""
    ok, detail = send_text(agent, text)
    if not ok:
        return False, detail, ""
    ok2, st = wait_reply(agent, base_state=base, timeout=timeout)
    if not ok2:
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


def append_report(text: str = "", agent: str = "", task: str = "", pct=None, ws: str = "",
                  stage: str = "", **extra) -> dict:
    """往报告箱追加一条报告（JSON 行）。ws 非空时写工作区专用报告箱，并记下 ws 字段。
    v4.7（Gate3）：可选 stage（阶段，如 read/parse/write/verify），写进记录。
    v4.8（P1-2）：按已有文件 BOM 选择追加编码（UTF-16 箱继续按 UTF-16 写，不再写坏）。"""
    path = report_file_for(ws)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if isinstance(pct, str) and pct.strip().lstrip("-").isdigit():
        try:
            pct = int(pct.strip())   # 命令行 --pct 50 传进来是字符串 → 统一成整数
        except Exception:
            pass
    rec = {"ts": _now_str(), "agent": (agent or "").strip().lower(), "task": task or "",
           "pct": pct, "text": text or ""}
    st = str(stage or "").strip()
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
        rec = append_report(
            text=str(data.get("text") or data.get("msg") or ""),
            agent=str(data.get("agent") or ""),
            task=str(data.get("task") or ""),
            pct=data.get("pct"),
            ws=ws_post,
            stage=str(data.get("stage") or ""),
        )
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


def guard_once() -> dict:
    """巡检一次：WorkBuddy 通道不在线就拉起。返回 {agent: (状态, 说明)}"""
    res = {}
    for ag in AGENTS:
        st = check(ag)
        if st["ok"]:
            reset_relaunch_block(ag)
            res[ag] = ("ok", st["detail"])
        else:
            ok, why = ensure_agent(ag)
            res[ag] = ("restarted", why) if ok else ("fail", why)
    return res


def guard_watch(interval: float = 20.0, log_path: str | None = GUARD_LOG) -> None:
    last = None
    _say(f"[guard] 启动守护已开，巡检间隔 {int(interval)} 秒", log_path)
    while True:
        res = guard_once()
        sig = tuple((k, v[0]) for k, v in res.items())
        if sig != last:
            for ag, (state, why) in res.items():
                name = {"ok": "在线", "restarted": "已拉起", "fail": "拉起失败"}.get(state, state)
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
    cmd = argv[0]
    if cmd == "status":
        for ag in AGENTS:
            r = check(ag)
            print(f"[{ag}] {'可用' if r['ok'] else '不可用'} — {r['detail']}")
        return 0
    if cmd == "send":
        if len(argv) < 3:
            print("用法: bridge.py send workbuddy \"消息\"")
            return 1
        ok, detail = send_text(argv[1], argv[2])
        print(("[完成] " if ok else "[失败] ") + detail)
        return 0 if ok else 2
    if cmd == "tail":
        ag = argv[1] if len(argv) > 1 else "workbuddy"
        n = int(argv[2]) if len(argv) > 2 else 400
        print(read_tail(ag, n))
        return 0
    if cmd == "ping":
        targets = list(AGENTS) if len(argv) < 2 or argv[1] in ("both", "all") else [argv[1]]
        rc = 0
        for ag in targets:
            ok, detail = ping(ag)
            print(("[完成] " if ok else "[失败] ") + detail)
            rc = rc or (0 if ok else 2)
        return rc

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
        if len(argv) < 3:
            print("用法: bridge.py interrupt workbuddy \"新消息\" [--wait 15]")
            return 1
        _, opt = _parse_flags(argv[1:])
        ag = argv[1]
        text = argv[2]
        ok, detail = interrupt_and_send(ag, text, wait=float(opt.get("wait", 15)))
        print(("[完成] " if ok else "[失败] ") + detail)
        return 0 if ok else 2

    if cmd == "ask":
        if len(argv) < 3:
            print("用法: bridge.py ask workbuddy \"消息\" [--timeout 240]")
            return 1
        _, opt = _parse_flags(argv[1:])
        ag = argv[1]
        text = argv[2]
        timeout = float(opt.get("timeout", 240))
        ok, detail, tail = ask(ag, text, timeout=timeout)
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
            print("用法: bridge.py report <workbuddy|-> \"内容\" [--task T…] [--pct 50] [--stage read|parse|write|verify] [--ws <工作区>]")
            return 1
        ag = "" if pos[0] in ("-", "none") else pos[0]
        ws_arg = str(opt.get("ws", "") or "")
        rec = append_report(text=pos[1], agent=ag, task=str(opt.get("task", "")),
                            pct=opt.get("pct"), ws=ws_arg, stage=str(opt.get("stage", "") or ""))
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