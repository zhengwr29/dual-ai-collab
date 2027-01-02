#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""knock.py —— wb-lead-collab 豆包 CDP 敲门通道（WorkBuddy 主控 → 豆包副手）。

原理：豆包桌面版（DoubaoWork.exe，Electron / Chrome 147 内核）接受
`--remote-debugging-port` 启动参数（本机已实测，Chrome/147.0.7727.149 端点正常）。
本脚本用纯标准库实现最小 CDP 客户端（迷你 WebSocket），对豆包聊天页做「写输入框 + 点发送」。

命令：
  status            通道体检（默认只看不拉起；打印恢复指引）
  pages             列出豆包页面 targets
  probe             探测输入框/发送按钮候选选择器 → 写 doubao_selectors.json（首跑校准）
  send <文本|文件|-> 经 CDP 送入豆包聊天窗口并点发送（原子闸：找输入框→写文字→验文字→点发送）
  spawn [--yes]     【保活，推荐】不动正在运行的豆包，用独立用户目录另起一个带调试端口的
                    第二实例（首次会在新窗口要求登录，登录一次后 profile 持久保留）
  repair [--yes] [--restart]  默认等价 spawn（保活）；仅 --restart 才结束旧豆包并重启（危险，会打断会话！）

环境变量：DAB_DOUBAO_PORT（默认 9222）、DAB_DOUBAO_EXE（豆包主程序路径）、
          DAB_DOUBAO_PROFILE（第二实例用户目录，默认 ~/.workbuddy/wb-lead-collab/doubao-profile）。
返回码：0 成功；1 参数错；2 通道不可用/超时；3 发送被拒（无输入框/无按钮）；4 校准数据缺失后失败。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import unicodedata
import urllib.request
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
try:
    from version import VERSION_LINE
except Exception:  # pragma: no cover
    VERSION_LINE = "wb-lead-collab (knock)"

DEFAULT_PORT = 9222
SELECTORS_FILE = _HERE / "doubao_selectors.json"
TARGET_TIMEOUT = 1.5

# 豆包主程序候选路径（按盘符；环境变量 DAB_DOUBAO_EXE 优先）
EXE_CANDIDATES = [
    "{d}:/DoubaoWork/LocalDoubaoWork/Application/DoubaoWork.exe",
    "{d}:/DoubaoWork/Application/DoubaoWork.exe",
]


def port() -> int:
    try:
        return int(os.environ.get("DAB_DOUBAO_PORT", str(DEFAULT_PORT)))
    except ValueError:
        return DEFAULT_PORT


# ----------------------------------------------------------------------------- 迷你 WebSocket（纯标准库，源自 bridge.py 同款设计）
class _WS:
    def __init__(self, host: str, p: int, path: str, timeout: float = 15.0):
        self.s = socket.create_connection((host, p), timeout=timeout)
        self.s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}:{p}\r\nUpgrade: websocket\r\n"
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
    """一个页面目标的持久 CDP 连接。"""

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

    def ev(self, js: str, await_promise: bool = False):
        r = self.call("Runtime.evaluate", expression=js, returnByValue=True, awaitPromise=await_promise)
        res = r.get("result", {})
        exc = res.get("exceptionDetails")
        if exc:
            raise RuntimeError(f"页面 JS 异常: {str(exc)[:200]}")
        return res.get("value")

    def close(self):
        self.ws.close()


# ----------------------------------------------------------------------------- 目标发现
def _targets(p: int) -> list:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/list", timeout=TARGET_TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return []


def cdp_alive(p: int | None = None) -> bool:
    p = port() if p is None else p
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=TARGET_TIMEOUT) as r:
            return bool(json.loads(r.read().decode("utf-8", "replace")))
    except Exception:
        return False

# find_chat_page 已移至下方严格版（会话归属优先，绝不退回主页）


def find_any_chat_page(p: int | None = None) -> dict | None:
    """宽松查找（仅供 probe/pages 等只读校准场景）：优先进行中会话页，其次主页，绝不用于发送/读取。"""
    p = port() if p is None else p
    pages = [t for t in _targets(p) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    pages = [t for t in pages if "devtools" not in (str(t.get("title", "")) + str(t.get("url", ""))).lower()]
    pages = [t for t in pages if "doubao" in (str(t.get("title", "")) + str(t.get("url", ""))).lower()] or pages
    conv = [t for t in pages if _conv_of(t)]
    home = [t for t in pages if str(t.get("title", "")).strip() == "豆包工作"]
    return (conv or home or pages or [None])[0]


def find_doubao_exe() -> str:
    env = os.environ.get("DAB_DOUBAO_EXE", "").strip()
    if env and Path(env).exists():
        return env
    for d in ("C", "D", "E", "F"):
        for tpl in EXE_CANDIDATES:
            cand = Path(tpl.format(d=d))
            try:
                if cand.exists():
                    return str(cand)
            except OSError:
                continue
    return ""


# ----------------------------------------------------------------------------- DOM 探测与发送
EDITOR_FALLBACK = '[contenteditable="true"], textarea'
BUTTON_FALLBACK = (
    'button:not([disabled])'
)

PROBE_JS = r"""
(() => {
  const vis = el => el && el.offsetParent !== null && !el.disabled;
  const editors = [...document.querySelectorAll('textarea, [contenteditable="true"]')]
    .filter(vis)
    .filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })  // 排除 tiptap 隐藏 IME textarea
    .map(el => ({tag: el.tagName, ce: el.getAttribute('contenteditable'),
                 cls: String(el.className).slice(0,120), ph: el.getAttribute('placeholder') || '',
                 rect: (() => { const r = el.getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; })()}));
  const btns = [...document.querySelectorAll('button, [role="button"]')]
    .filter(vis)
    .map(el => ({txt: (el.innerText || el.getAttribute('aria-label') || el.title || '').trim().slice(0,30),
                 aria: el.getAttribute('aria-label') || '', cls: String(el.className).slice(0,120),
                 disabled: !!el.disabled}))
    .filter(b => b.txt || b.aria);
  const brk = [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')]
    .filter(e => e.offsetParent !== null).length;
  return JSON.stringify({url: location.href.slice(0,120), editors, buttons: btns.slice(0, 30), brk});
})()
"""


def _pick_from_probe(probe: dict) -> dict:
    """从 probe 结果里挑最像「聊天输入框 + 发送按钮」的组合。"""
    eds = probe.get("editors") or []
    editor = None
    for e in eds:
        w, h = e.get("rect", [0, 0])
        if w > 100 and h > 20:  # 排除搜索框等小输入框
            editor = e
            break
    btn = None
    for b in probe.get("buttons") or []:
        blob = (b.get("txt", "") + b.get("aria", "")).lower()
        if any(k in blob for k in ("发送", "send", "提交", "submit")):
            btn = b
            break
    return {"editor": editor, "button": btn}


def cmd_probe(a) -> int:
    p = port()
    if not cdp_alive(p):
        print(f"[probe] 豆包 CDP（127.0.0.1:{p}）不在线；先按 repair 指引带调试端口重启豆包")
        return 2
    t = find_any_chat_page(p)
    if not t:
        print("[probe] 未找到豆包聊天页 target（pages 看详情）")
        return 2
    c = CDP(t["webSocketDebuggerUrl"])
    try:
        raw = c.ev(PROBE_JS)
    finally:
        c.close()
    if not raw:
        print("[probe] 页面 JS 执行失败（页面可能未就绪；等加载完再试）")
        return 2
    probe = json.loads(raw)
    picked = _pick_from_probe(probe)
    out = {"probed_at": time.strftime("%Y-%m-%d %H:%M:%S"), "url": probe.get("url", ""),
           "picked": picked, "raw": probe}
    SELECTORS_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[probe] 探测完成 → {SELECTORS_FILE}")
    print(f"  页面：{probe.get('url', '')}")
    print(f"  输入框候选 {len(probe.get('editors') or [])} 个；发送按钮候选 {len(probe.get('buttons') or [])} 个")
    if picked.get("editor"):
        e = picked["editor"]
        print(f"  选定输入框：{e['tag']}(contenteditable={e.get('ce')}) class={e.get('cls', '')[:60]}")
    else:
        print("  ⚠ 未选定输入框（页面可能不在聊天界面）")
    if picked.get("button"):
        b = picked["button"]
        print(f"  选定发送按钮：txt={b.get('txt')!r} aria={b.get('aria')!r}")
    else:
        print("  ⚠ 未匹配到「发送」按钮——send 时会退化为 Enter 提交（部分豆包版本支持）")
    brk = int(probe.get("brk") or 0)
    print(f"  生成中锚点（chat_input_local_break_button 可见数）：{brk}；口径={BUSY_ANCHOR}")
    if brk:
        print("  ⚠ 检测到生成中锚点可见：若此刻页面其实空闲/已答完 → 可能客户端改版复用了该 testid；"
              "设环境变量 WB_BUSY_ANCHOR=text 回退文字按钮锚点，并更新 knock.py 锚点")
    return 0


# 生成中主锚点开关（实测：停止键 = div[data-testid="chat_input_local_break_button"]，图标无文本）：
#   auto（默认）= 主锚点 + 旧版文字按钮兜底；text = 只用旧版文字按钮（客户端改版/误报 busy 恒真时设 WB_BUSY_ANCHOR=text 回退）
BUSY_ANCHOR = (os.environ.get("WB_BUSY_ANCHOR", "auto") or "auto").strip().lower()
_USE_BRK = "false" if BUSY_ANCHOR == "text" else "true"

_SEND_JS_TMPL = r"""
(async () => {
  // 会话归属原子闸 v2（移植 dual-ai-collab 设计并按豆包审核意见加固）：
  //   归属/busy/草稿检查在前，清空与写入在后；点击前一刻全量复检，单次 evaluate 内完成。
  const out = {};
  const vis = el => el && el.offsetParent !== null;
  const ED_SEL = %EDITOR_SEL%;
  const convId = (location.href.match(/chat\/(\d+)/) || [])[1] || '';
  const title = document.title || '';
  const WANT_ID = %CONV_ID_JSON%;
  const KW = %KW_JSON%;
  const ALLOW_HOME = %ALLOW_HOME%;
  // ---- 第一阶段：不动编辑器的检查 ----
  if (ALLOW_HOME) {
    // 首页首条（--newchat）：只允许在「没有 conv id 的首页」发；一旦出现 conv id 说明已不在首页 → 拒发
    if (convId) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convId; return JSON.stringify(out); }
  } else {
    if (!WANT_ID && !KW) { out.v = 'ABORT_NO_CHAT_GUARD'; return JSON.stringify(out); }
    if (WANT_ID && convId !== WANT_ID) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convId; return JSON.stringify(out); }
    if (!WANT_ID && KW && title.indexOf(KW) < 0) { out.v = 'ABORT_WRONG_CHAT'; out.conv = title; return JSON.stringify(out); }
  }
  const visBtns = [...document.querySelectorAll('button,[role="button"]')].filter(vis);
  const isStop = b => { const s = ((b.innerText || '').trim() + ' ' + (b.getAttribute('aria-label') || '').trim()).trim();
                        return s === '停止生成' || s === '停止回答'; };
  // 生成中：输入区圆形停止按钮（实测 data-testid=chat_input_local_break_button，图标无文本）+ 旧版文字按钮兜底
  const USE_BRK = %USE_BRK%;
  const breakEl = () => USE_BRK && [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')].some(e => {
    if (!e || e.offsetParent === null) return false; const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
  const busyNow = () => breakEl() || visBtns.some(isStop);
  if (busyNow()) { out.v = 'ABORT_BUSY'; return JSON.stringify(out); }
  // 真实可见 = offsetParent 非空 且 尺寸 > 0；tiptap 内部 IME 缓冲用的隐藏 textarea 尺寸为 0，必须排除
  const realVis = el => el && el.offsetParent !== null && (() => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })();
  const els = [...document.querySelectorAll(ED_SEL)].filter(realVis);
  if (!els.length) { out.v = 'ABORT_NO_EDITOR'; return JSON.stringify(out); }
  // 优先 contenteditable（真编辑器），其次 textarea
  const ed = els.find(e => e.isContentEditable) || els[els.length - 1];
  // 草稿保护：输入框非空拒发，绝不 selectAll+delete 毁掉用户正在打的草稿。
  // 唯一例外：输入框内容与本条待发文本「空白归一化后完全相等」= 上一次尝试写入后没点出去
  // 的残留（自己的），可直接续发，避免重试时误判 DIRTY 卡死。
  const nrm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const edRaw = (ed.tagName === 'TEXTAREA' || ed.tagName === 'INPUT') ? ed.value : (ed.innerText || '');
  const edText0 = nrm(edRaw);
  const text = %TEXT_JSON%;
  const ownLeftover = !!edText0 && edText0 === nrm(text);
  if (edText0 && !ownLeftover) { out.v = 'ABORT_COMPOSER_DIRTY'; return JSON.stringify(out); }
  // ---- 第二阶段：清空（此刻已确认原本为空）并写入；自己的残留则跳过写入 ----
  if (!ownLeftover) {
    ed.focus();
    if (ed.tagName === 'TEXTAREA' || ed.tagName === 'INPUT') {
      const setter = Object.getOwnPropertyDescriptor(ed.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype, 'value').set;
      setter.call(ed, '');
      ed.dispatchEvent(new Event('input', {bubbles: true}));
      setter.call(ed, text);
      ed.dispatchEvent(new Event('input', {bubbles: true}));
    } else {
      document.execCommand('insertText', false, text);
    }
  } else { out.resumed = true; }
  // 写入校验：innerText 段落间是 \n\n，原文里是 \n，必须归一化空白后再比前缀
  const cur = (ed.tagName === 'TEXTAREA' || ed.tagName === 'INPUT') ? ed.value : (ed.innerText || '');
  const curN = nrm(cur), headN = nrm(text).slice(0, 40);
  if (!curN || curN.indexOf(headN) < 0) { out.v = 'ABORT_TEXT_MISSING'; return JSON.stringify(out); }
  // ---- 第三阶段：点击前一刻全量复检 + 轮询等发送按钮（每次轮询都复检归属与 busy）----
  const findBtn = () => {
    const btns = [...document.querySelectorAll('button, [role="button"]')].filter(b => vis(b) && !b.disabled);
    for (const b of btns) {
      const blob = ((b.innerText || '') + (b.getAttribute('aria-label') || '') + (b.title || '')).toLowerCase();
      if (blob.indexOf('发送') >= 0 || blob.indexOf('send') >= 0) return b;
    }
    return null;
  };
  let btn = null;
  for (let i = 0; i < 40 && !btn; i++) {
    await new Promise(r => setTimeout(r, 100));
    const convNow = (location.href.match(/chat\/(\d+)/) || [])[1] || '';
    if (ALLOW_HOME && convNow) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convNow; return JSON.stringify(out); }
    if (WANT_ID && convNow !== WANT_ID) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convNow; return JSON.stringify(out); }
    if (busyNow()) { out.v = 'ABORT_BUSY'; return JSON.stringify(out); }
    btn = findBtn();
  }
  if (!btn) { out.v = 'ABORT_NO_BTN'; return JSON.stringify(out); }
  // 点击前最后一次原子复检
  const convLast = (location.href.match(/chat\/(\d+)/) || [])[1] || '';
  if (ALLOW_HOME && convLast) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convLast; return JSON.stringify(out); }
  if (WANT_ID && convLast !== WANT_ID) { out.v = 'ABORT_WRONG_CHAT'; out.conv = convLast; return JSON.stringify(out); }
  if (busyNow()) { out.v = 'ABORT_BUSY'; return JSON.stringify(out); }
  btn.click();
  out.v = 'OK';
  return JSON.stringify(out);
})()
""".replace("%USE_BRK%", _USE_BRK)


def _send_js(text: str, sel: dict, want_conv: str = "", kw: str = "", allow_home: bool = False) -> str:
    ed_sel = EDITOR_FALLBACK
    if sel.get("editor"):
        e = sel["editor"]
        rect = e.get("rect") or [0, 0]
        if e.get("tag") == "TEXTAREA":
            if len(rect) > 1 and (rect[1] or 0) > 0:
                ed_sel = "textarea"
            else:
                # 旧版 probe 可能误选零尺寸隐藏 textarea（tiptap IME 缓冲）→ 回退 contenteditable
                print("[send] ⚠ 校准文件里的 editor 是零尺寸隐藏 textarea（旧版 probe 残留），"
                      "已回退 [contenteditable=\"true\"]；建议重跑 knock.py probe 校准", file=sys.stderr)
                ed_sel = '[contenteditable="true"]'
        elif e.get("cls"):
            # 用 class 前缀稳定匹配（取 class 首个 token）
            first = str(e["cls"]).split()[0]
            if first:
                ed_sel = f'{e["tag"].lower()}.{first}'
    js = _SEND_JS_TMPL.replace("%EDITOR_SEL%", json.dumps(ed_sel))
    js = js.replace("%TEXT_JSON%", json.dumps(text, ensure_ascii=False))
    js = js.replace("%CONV_ID_JSON%", json.dumps(want_conv or "", ensure_ascii=False))
    js = js.replace("%KW_JSON%", json.dumps(kw or "", ensure_ascii=False))
    js = js.replace("%ALLOW_HOME%", "true" if allow_home else "false")
    return js


def _conv_of(page: dict) -> str:
    """从 target url 提取会话 id（doubaowork://…/chat/<id>）。"""
    m = re.search(r"/chat/(\d+)", str(page.get("url", "")) if page else "")
    return m.group(1) if m else ""


HOME_CONV = "@home"   # 会话归属哨兵：豆包首页「新工作任务」（无 conv id）；仅 --newchat 首条发送 / 模型切换显式使用


def find_home_page(p: int | None = None) -> dict | None:
    """找豆包首页（新工作任务页，URL 无 /chat/<id>）。只在显式 allow_home / 哨兵模式下使用，默认发送仍走 find_chat_page。"""
    p = port() if p is None else p
    pages = [t for t in _targets(p) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    pages = [t for t in pages if "devtools" not in (str(t.get("title", "")) + str(t.get("url", ""))).lower()]
    pages = [t for t in pages if "doubao" in (str(t.get("title", "")) + str(t.get("url", "")).lower())] or pages
    for t in pages:
        if _conv_of(t):
            continue
        u = str(t.get("url", ""))
        ti = str(t.get("title", "")).strip()
        if "launcher/chat" in u or ti == "豆包工作" or u.rstrip("/").endswith("/chat") or "/chat/?" in u:
            return t
    return None


def current_conv_id(p: int | None = None) -> str:
    """从页面 targets 抓当前会话 id（首页发出首条后 SPA 会把 URL 跳到 /chat/<id>）。"""
    p = port() if p is None else p
    for t in _targets(p):
        if t.get("type") == "page":
            c = _conv_of(t)
            if c:
                return c
    return ""


def find_chat_page(p: int | None = None, want_conv: str = "", kw: str = "") -> dict | None:
    """严格模式挑豆包聊天页：只返回「会话 id 精确匹配」或「标题含关键词」的会话页。
    匹配不上返回 None（绝不退回主页——主页是『新建会话』入口，退回=弹新窗口串话的根因）。
    want_conv > kw > 无配置（无配置时返回 None，由调用方决定是否放行 probe 等只读场景）。"""
    p = port() if p is None else p
    pages = [t for t in _targets(p) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    pages = [t for t in pages if "devtools" not in (str(t.get("title", "")) + str(t.get("url", ""))).lower()]
    pages = [t for t in pages if "doubao" in (str(t.get("title", "")) + str(t.get("url", ""))).lower()] or pages
    want = os.environ.get("DAB_CHAT_TITLE", "").strip() if not (want_conv or kw) else ""
    kw = kw or want
    if want_conv:
        for t in pages:
            if _conv_of(t) == want_conv:
                return t
        return None
    if kw:
        hit = [t for t in pages if kw in str(t.get("title", "")) and _conv_of(t)]
        return hit[0] if hit else None
    return None


def _send_core(text: str, want_conv: str = "", kw: str = "", allow_home: bool = False,
               conv_wait: float = 5.0) -> tuple[bool, str, str]:
    """发送核心。返回 (ok, why, conv_after)；conv_after 仅 allow_home 首条发送成功后有意义（新会话 id，可能为空）。
    会话归属原子闸：want_conv（会话 id 精确）或 kw（标题关键词）至少给一个，
    两者都空 = ABORT_NO_CHAT_GUARD fail-closed 拒发（绝不盲发）。
    allow_home=True（仅 --newchat 首条）：目标改为「无 conv id 的首页」，发出后 conv_wait 秒内抓新 conv id。
    退避重试：仅对「确定没写进去/没点发送」的失败重试（CDP 异常、target 丢失、
    ABORT_NO_EDITOR/ABORT_NO_BTN/ABORT_TEXT_MISSING），每轮重找 target（页面刷新后 ws url 会变）。
    「已点发送但输入框有残留」绝不能整体重发（会投递两条），走补点路径。
    """
    p = port()
    if not cdp_alive(p):
        return False, (f"豆包 CDP（127.0.0.1:{p}）不在线；"
                       "python knock.py status 看指引（需带 --remote-debugging-port 重启豆包）"), ""
    if not allow_home and not want_conv and not kw:
        return False, ("ABORT_NO_CHAT_GUARD：未指定会话（want_conv/kw 均空，fail-closed 拒绝盲发）；"
                       "请用 wlb knock --chat <关键词|会话id> 或 knock.py send --chat <关键词> [--conv-id <id>]"), ""

    def _find_target():
        return find_home_page(p) if allow_home else find_chat_page(p, want_conv=want_conv, kw=kw)

    sel = {}
    if SELECTORS_FILE.exists():
        try:
            sel = json.loads(SELECTORS_FILE.read_text(encoding="utf-8")).get("picked", {})
        except Exception:  # noqa: BLE001
            sel = {}
    last_why = ""
    for attempt in range(3):
        t = _find_target()
        if not t:
            if allow_home:
                last_why = "ABORT_WRONG_CHAT：当前不在首页（home）——已经有 conv id 或页面不是新工作任务页，拒绝发送"
            else:
                last_why = (f"ABORT_WRONG_CHAT：未找到匹配的会话页（conv={want_conv or '-'} kw={kw or '-'}）；"
                            "请先在豆包里打开指定会话再重试（绝不自动新建会话）")
            time.sleep(1.5 * (attempt + 1))
            continue
        try:
            c = CDP(t["webSocketDebuggerUrl"])
        except Exception as e:  # noqa: BLE001
            last_why = f"CDP 连接失败：{type(e).__name__}: {e}"
            time.sleep(1.5 * (attempt + 1))
            continue
        try:
            raw = c.ev(_send_js(text, sel, want_conv=want_conv, kw=kw, allow_home=allow_home), await_promise=True)
        except Exception as e:  # noqa: BLE001
            last_why = f"CDP 执行失败：{type(e).__name__}: {e}"
            time.sleep(1.5 * (attempt + 1))
            continue
        finally:
            c.close()
        v = ""
        if raw:
            try:
                v = str(json.loads(raw).get("v", ""))
            except Exception:  # noqa: BLE001
                v = ""
        if v == "OK":
            # 发送后校验：输入框应被清空（滞留=未发出）；未清空则补点发送按钮，最多 3 次（绝不整体重发）
            for _ in range(3):
                time.sleep(1.0)
                try:
                    t2 = _find_target()
                    if not t2:
                        break
                    c2 = CDP(t2["webSocketDebuggerUrl"])
                    try:
                        left = c2.ev(COMPOSER_LEFT_JS)
                    finally:
                        c2.close()
                except Exception:  # noqa: BLE001
                    break
                if left != "1":
                    if allow_home:
                        newc = ""
                        t0 = time.time()
                        while time.time() - t0 < max(0.0, conv_wait):
                            newc = current_conv_id(p)
                            if newc:
                                break
                            time.sleep(0.2)
                        note = ("已发送（首页首条）" + (f"→ 新会话 conv={newc}" if newc
                                                    else f"；⚠ {conv_wait:g}s 内未抓到新 conv id"))
                        return True, note, newc
                    return True, "已发送（输入框已清空）", ""
                try:
                    t3 = _find_target()
                    if t3:
                        c3 = CDP(t3["webSocketDebuggerUrl"])
                        try:
                            c3.ev(RECLICK_JS)
                        finally:
                            c3.close()
                except Exception:  # noqa: BLE001
                    pass
            if allow_home:
                # 首页首条：补点后仍读不到「已清空」——可能已跳转成功，抓一次 conv id 再判定
                newc = ""
                t0 = time.time()
                while time.time() - t0 < max(0.0, conv_wait):
                    newc = current_conv_id(p)
                    if newc:
                        break
                    time.sleep(0.2)
                if newc:
                    return True, f"已发送（首页首条，补点后确认）→ 新会话 conv={newc}", newc
            return True, "已点发送（⚠ 输入框 3 次补点后仍有残留，请人工确认消息是否发出）", ""
        last_why = {
            "ABORT_NO_CHAT_GUARD": "ABORT_NO_CHAT_GUARD：会话归属未配置（fail-closed 拒发）",
            "ABORT_WRONG_CHAT": f"ABORT_WRONG_CHAT：当前页面不是目标会话（{str(json.loads(raw).get('conv', '')) if raw else ''}），未写入未点击",
            "ABORT_BUSY": "ABORT_BUSY：豆包正在生成（未写入未点击，稍后重试）",
            "ABORT_COMPOSER_DIRTY": "ABORT_COMPOSER_DIRTY：输入框有草稿（已保护未清空）；请让用户处理草稿后重试",
            "ABORT_NO_EDITOR": "ABORT_NO_EDITOR：未找到可见输入框（页面不在聊天界面？先 probe 校准）",
            "ABORT_TEXT_MISSING": "ABORT_TEXT_MISSING：文字没写进去（React 受控组件拦截？先 probe 校准）",
            "ABORT_NO_BTN": "ABORT_NO_BTN：未找到可用发送按钮（先 probe 校准）",
            "ABORT_BTN_DISABLED": "ABORT_BTN_DISABLED：发送按钮禁用（输入未生效或对方忙碌）",
        }.get(v, f"ABORT_UNKNOWN：{v or '空返回'}")
        # 仅这类「确定没投递」的失败才重试；BTN_DISABLED/DIRTY/WRONG_CHAT/BUSY/GUARD 语义不明或需人工，不重试
        if v not in ("ABORT_NO_EDITOR", "ABORT_NO_BTN", "ABORT_TEXT_MISSING"):
            return False, last_why, ""
        time.sleep(1.5 * (attempt + 1))
    return False, last_why, ""


def send_text(text: str, want_conv: str = "", kw: str = "") -> tuple[bool, str]:
    """把一条文本送进指定会话窗口并点发送。返回 (ok, 说明)。"""
    ok, why, _conv = _send_core(text, want_conv=want_conv, kw=kw, allow_home=False)
    return ok, why


def send_from_home(text: str, wait_conv: float = 5.0) -> tuple[bool, str, str]:
    """在首页（新工作任务，无 conv id）发首条消息。返回 (ok, 说明, 新会话 conv id)。
    ok=True 且 conv='' 表示「发出去了但 wait_conv 秒内没抓到新 conv id」——调用方必须暂停、不得重发。"""
    return _send_core(text, allow_home=True, conv_wait=wait_conv)


READ_JS_TMPL = r"""
(() => {
  // 顶层容器法 v3：豆包把每条消息（用户/助手）渲染为一个不被其它容器包含的顶层 container-*。
  // 找到含基线文本的顶层容器 → 其后到下一条用户消息（relative min-w-0 max-w-full）之间的全部拼接。
  // 基线匹配先做空白归一化再取前 40 字；同时返回「生成中」信号（停止按钮/加载态仍在）。
  const vis = el => el && el.offsetParent !== null;
  const norm = s => s.replace(/\s+/g, ' ').trim();
  const all = [...document.querySelectorAll('[class*="container-"]')].filter(vis)
    .filter(el => (el.innerText || '').trim().length > 0);
  const top = all.filter(el => !all.some(o => o !== el && o.contains(el)))
    .map(el => ({cls: String(el.className), t: (el.innerText || '').trim()}))
    .filter(x => !/guidance-input/.test(x.cls) && !/^(豆包工作|新工作任务)/.test(x.t));
  const baseline = %BASELINE_JSON%;
  const baseNorm = norm(baseline).slice(0, 40);
  const isUser = x => /relative min-w-0 max-w-full/.test(x.cls);
  let anchor = -1;
  if (baseNorm) {
    // 只在用户气泡里找基线——回复气泡可能引用 nonce/原文，从后往前会命中回复自己
    for (let i = top.length - 1; i >= 0; i--) {
      if (isUser(top[i]) && norm(top[i].t).indexOf(baseNorm) >= 0) { anchor = i; break; }
    }
  }
  if (anchor < 0) {
    // 基线气泡可能被虚拟滚动卸载；回退锚定最后一条用户气泡（就是主控刚发的那条）
    for (let i = top.length - 1; i >= 0; i--) {
      if (isUser(top[i])) { anchor = i; break; }
    }
  }
  const parts = [];
  if (anchor >= 0) {
    for (let i = anchor + 1; i < top.length; i++) {
      if (/relative min-w-0 max-w-full/.test(top[i].cls)) break;  // 下一条用户消息
      parts.push(top[i].t);
    }
  }
  const reply = parts.join('\n\n').split('\n')
    .filter(l => !/^共用时/.test(l) && !/^(今天|昨天|\d{4}-\d{2}-\d{2}) \d{1,2}:\d{1,2}/.test(l) && !/^消耗/.test(l))
    .join('\n').trim();
  // 生成中判定：只看「可见按钮的文本/aria 精确等于停止生成/停止回答」。
  // 不查 body innerText——历史气泡里出现这些字样会恒 true 卡死 read。
  const visBtns = [...document.querySelectorAll('button,[role="button"]')].filter(vis);
  const stopBtn = visBtns.find(b => {
    const s = ((b.innerText || '').trim() + ' ' + (b.getAttribute('aria-label') || '').trim()).trim();
    return s === '停止生成' || s === '停止回答';
  });
  const USE_BRK = %USE_BRK%;
  // 与 CHAT_STATE_JS 同一可见性口径（offsetParent 非空 && 尺寸 > 0），防预渲染的零尺寸隐藏节点让 generating 恒真
  const brk = USE_BRK && [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')]
    .some(e => e.offsetParent !== null && (() => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })());
  const generating = !!stopBtn || !!brk;
  return JSON.stringify({url: location.href.slice(0, 100), n: top.length, generating, reply});
})()
"""


READ_JS_TMPL = READ_JS_TMPL.replace("%USE_BRK%", _USE_BRK)


def _read_js(baseline: str) -> str:
    return READ_JS_TMPL.replace("%BASELINE_JSON%", json.dumps(baseline, ensure_ascii=False))

COMPOSER_LEFT_JS = r"""
(() => {
  // 仅认真实可见且尺寸 > 0 的编辑器（排除 tiptap 隐藏 IME textarea，否则恒判有残留）
  const realVis = el => { if (!el || el.offsetParent === null) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const eds = [...document.querySelectorAll('textarea, [contenteditable="true"]')].filter(realVis);
  const ed = eds.find(e => e.isContentEditable) || eds[eds.length - 1];
  if (!ed) return "0";  // 无输入框视为已不在编辑状态
  const t = ((ed.tagName === 'TEXTAREA' || ed.tagName === 'INPUT') ? ed.value : (ed.innerText || '')).trim();
  return t.length > 0 ? "1" : "0";
})()
"""

RECLICK_JS = r"""
(() => {
  const realVis = b => { if (!b || b.offsetParent === null) return false; const r = b.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const btn = [...document.querySelectorAll('button')].find(b =>
    (b.getAttribute('aria-label') || '') === '发送' && !b.disabled && realVis(b));
  if (btn) btn.click();
  return "1";
})()
"""


_WRONG_CHAT = "__WRONG_CHAT__"


def _read_chat(baseline: str, want_conv: str = "", kw: str = "") -> tuple[str, str]:
    """读回复的统一实现。返回 (status, text)：status ∈ ok / wrong_chat / empty / cdp_error。"""
    p = port()
    if not cdp_alive(p):
        return "cdp_error", "豆包 CDP 不在线"
    t = find_chat_page(p, want_conv=want_conv, kw=kw)
    if not t:
        return "wrong_chat", f"未找到匹配的会话页（conv={want_conv or '-'} kw={kw or '-'}）"
    c = CDP(t["webSocketDebuggerUrl"])
    try:
        raw = c.ev(_read_js(baseline))
    except Exception:  # noqa: BLE001
        return "cdp_error", ""
    finally:
        c.close()
    if not raw:
        return "cdp_error", ""
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return "cdp_error", ""
    return ("ok", str(d.get("reply", ""))) if d.get("reply") else ("empty", "")


def read_last_reply() -> tuple[bool, str]:
    """抓取豆包聊天页最新一条消息气泡（无基线模式）。返回 (ok, text)。"""
    p = port()
    if not cdp_alive(p):
        return False, f"豆包 CDP（127.0.0.1:{p}）不在线"
    t = find_any_chat_page(p)
    if not t:
        return False, "未找到豆包聊天页 target"
    c = CDP(t["webSocketDebuggerUrl"])
    try:
        raw = c.ev(_read_js(""))
    except Exception as e:  # noqa: BLE001
        return False, f"CDP 执行失败：{type(e).__name__}: {e}"
    finally:
        c.close()
    if not raw:
        return False, "页面 JS 执行失败（页面未就绪？）"
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return False, "返回解析失败"
    return bool(d.get("reply")), str(d.get("reply", ""))


def read_reply_after(baseline: str, want_conv: str = "", kw: str = "") -> tuple[bool, str]:
    """取基线消息（主控刚发出的 prompt）之后的气泡拼接，即本轮回复。
    读错窗返回 (False, _WRONG_CHAT)——调用方据此与「没回复(空串)」区分。"""
    st, txt = _read_chat(baseline, want_conv=want_conv, kw=kw)
    if st == "wrong_chat":
        return False, _WRONG_CHAT
    if st != "ok":
        return False, ""
    return True, txt


def is_generating(want_conv: str = "", kw: str = "") -> bool:
    """豆包是否仍在生成（READ_JS：data-testid=chat_input_local_break_button 或旧版文字停止按钮；不查整页文本）。"""
    p = port()
    if not cdp_alive(p):
        return False
    t = find_chat_page(p, want_conv=want_conv, kw=kw) if (want_conv or kw) else find_any_chat_page(p)
    if not t:
        return False
    c = CDP(t["webSocketDebuggerUrl"])
    try:
        raw = c.ev(_read_js(""))
    except Exception:  # noqa: BLE001
        return False
    finally:
        c.close()
    if not raw:
        return False
    try:
        return bool(json.loads(raw).get("generating"))
    except Exception:  # noqa: BLE001
        return False


def _cmd_read(a) -> int:
    p = port()
    want_conv = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    if a.baseline:
        print(f"[read] 等待豆包回复（基线 {len(a.baseline)} 字，稳定窗口 {a.stable}s，超时 {a.wait}s）…")
        deadline = time.time() + a.wait
        last_txt, stable_since = "", None
        while time.time() < deadline:
            ok, txt = read_reply_after(a.baseline, want_conv=want_conv, kw=kw)
            if ok:
                if txt == last_txt:
                    # 稳定窗口 + 非生成中 + 二次复核（隔 1.5s 再读一次仍一致）才认定完成
                    if stable_since and time.time() - stable_since >= a.stable and not is_generating(want_conv, kw):
                        time.sleep(1.5)
                        ok2, txt2 = read_reply_after(a.baseline, want_conv=want_conv, kw=kw)
                        if ok2 and txt2 == last_txt:
                            break
                else:
                    last_txt, stable_since = txt, time.time()
            elif txt == _WRONG_CHAT:
                print("[read] ✗ 当前页面不是目标会话（读错窗保护触发）；请打开指定会话或用 --chat/--conv-id 指定")
                return 4
            time.sleep(2)
        if not last_txt:
            print(f"[read] ✗ 超时未等到新回复（{a.wait}s）")
            return 2
        txt = last_txt
        if stable_since and time.time() - stable_since < a.stable:
            # 从未达到稳定窗口：极可能是被超时截断的半截回复
            if not getattr(a, "partial_ok", False):
                print(f"[read] ⚠ 超时时回复仍未稳定（可能在生成中被截断，{len(txt)} 字）。")
                print("  确认要半截文本请加 --partial-ok；否则调大 --wait 重试。")
                return 3
        elif is_generating():
            # 已稳定但退出时仍在生成态（如某版本常驻停止按钮）：提示但放行
            print("[read] ⚠ 超时退出时仍处于生成态；文本已稳定但可能未终结。", file=sys.stderr)
    else:
        ok, txt = read_last_reply()
        if not ok:
            print(f"[read] ✗ {txt}")
            return 2
    preview = txt.replace("\n", " ")[:80]
    print(f"[read] 最新回复（{len(txt)} 字）：{preview}…")
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")
        print(f"[read] 已保存 → {a.out}")
    return 0


def _cmd_send(a) -> int:
    if a.text_file == "-":
        text = sys.stdin.read()
    elif Path(a.text_file).exists():
        text = Path(a.text_file).read_text(encoding="utf-8")
    else:
        text = a.text_file
    text = text.strip()
    if not text:
        print("[send] 消息为空", file=sys.stderr)
        return 1
    if getattr(a, "nonce", False) or getattr(a, "nonce_str", ""):
        import random
        nz = getattr(a, "nonce_str", "") or time.strftime("%Y%m%d%H%M%S") + f"-{random.randint(100, 999)}"
        text = f"〔nonce:{nz}〕\n{text}"
        print(f"[send] nonce={nz}（read --baseline 请用完整首行）")
    want_conv = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    ok, why = send_text(text, want_conv=want_conv, kw=kw)
    print(f"[send] {'✓ 已发送' if ok else f'✗ {why}'}")
    print("  注意：发送成功不代表豆包已读已开工——交卷只认 DONE 文件（wlb.py wait/escort）。")
    return 0 if ok else 3


# ----------------------------------------------------------------------------- 会话管理（chat list/switch/newchat）
# 移植自 dual-ai-collab v6.0 wb_chat.py 的设计，锚点按本机豆包实测改写（勿猜测）：
#   侧栏会话项   div[data-testid="conversation-list-v2-item"][data-conversation-id="<id>"]
#                （外层 <a href="/chat/<id>" class="group/conversation-item …">）
#   选中态       item 上 data-conversation-active="true"（外层 a 另有 e2e-test-active 类）
#   当前会话 id  location.href 的 /chat/<id>；顶栏标题 = document.title 去掉「 - 豆包工作」后缀
#   生成中       可见 div[data-testid="chat_input_local_break_button"]（实测主锚点，图标无文本）
#                或可见 button 文本/aria 精确等于 停止生成/停止回答（旧版兜底）——与 READ_JS 同一判据
#   侧栏 ⟳       会话项内 .animate-spin（可能表示该会话有后台生成/本地运行在出消息；不作当前页 busy 判据）
# 设计（对齐 dual v6.0）：
#   - list 只读；先报 STATE=ready|home|loading|modal|login|unknown（非 ready rc=2 并给恢复指引），再列会话
#   - switch 真实鼠标 Input.dispatchMouseEvent；多命中/不可见/elementFromPoint 不中（被遮挡）一律拒点 rc=2
#   - 已在目标会话幂等 rc=0 不点击；点后轮询确认「conv 变到目标 且 输入框就绪」才算成功
#   - 绝不自动新建会话（newchat 是独立显式命令；同 dual 语义）
CHAT_ITEM_SEL = '[data-testid="conversation-list-v2-item"]'
CHAT_RECOVERY = {
    "home": "豆包停在首页/新工作任务页（无会话输入框归属）：用 `knock.py chat switch <会话关键词>` 切到目标会话",
    "loading": "会话页还在加载（输入框未出现）：稍候重试，或 `knock.py chat list` 看状态",
    "modal": "页面有弹窗/遮罩遮挡：先在豆包窗口关闭弹窗",
    "login": "豆包停在登录页：需要你在窗口里登录一次（登录态会保留）",
    "unknown": "页面状态无法判定：请人工检查豆包窗口",
    "no_page": "CDP 在线但没有聊天页：窗口被关 / 在登录页 / 在加载中，请人工打开候选窗口（绝不自动 newchat）",
}

# 会话项标题提取（豆包侧栏项内有绝对定位克隆 span，会让 innerText 标题出现两遍）：
#   1) 优先取「无换行的第一个 span 文本」（干净）
#   2) 退化：innerText 归一化后若恰好是「同一串重复两遍」→ 取前半
#   3) 再退化：外层 <a> 的 title 属性
_CHAT_NMOF_JS = r"""
  const nmOf = e => {
    const a = e.closest('a') || e;
    const cands = [...e.querySelectorAll('span')].map(x => (x.innerText || '').trim()).filter(t => t && t.indexOf('\n') < 0);
    if (cands.length) return norm(cands[0]).slice(0, 90);
    let t = norm(e.innerText || '');
    const parts = t.split(' ');
    if (parts.length > 1 && parts.length % 2 === 0) {
      const h = parts.slice(0, parts.length / 2).join(' ');
      if (h + ' ' + h === t) t = h;
    }
    if (!t) t = norm(a.getAttribute('title') || '');
    return t.slice(0, 90);
  };
"""

CHAT_STATE_JS = r"""
(() => {
  const realVis = el => el && el.offsetParent !== null && (() => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })();
  const shown = el => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const eds = [...document.querySelectorAll('textarea, [contenteditable="true"]')].filter(realVis);
  const dlgs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"], dialog[open]')]
    .filter(shown)
    .filter(e => !/toast|notification|message/i.test(String(e.className || '')));
  const visBtns = [...document.querySelectorAll('button,[role="button"]')].filter(e => e.offsetParent !== null);
  // 生成中判定（实测锚点）：输入区右侧圆形「停止」按钮 div[data-testid="chat_input_local_break_button"]（图标无文本）；
  // 兼容旧版：可见按钮文本/aria 精确等于「停止生成/停止回答」。
  const USE_BRK = %USE_BRK%;
  const brkEl = USE_BRK ? [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')]
    .find(e => e.offsetParent !== null && (() => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })()) : null;
  const stop = brkEl || visBtns.find(b => {
    const s = (((b.innerText || '').trim()) + ' ' + ((b.getAttribute('aria-label') || '').trim())).trim();
    return s === '停止生成' || s === '停止回答';
  });
  const href = location.href;
  const conv = (href.match(/\/chat\/(\d+)/) || [])[1] || '';
  const title = String(document.title || '').replace(/\s*-\s*豆包工作\s*$/, '');
  const txt = (document.body ? document.body.innerText : '').slice(0, 600);
  return JSON.stringify({
    href: href, conv: conv, title: title, ed: eds.length, busy: !!stop, brk: !!brkEl,
    modal: dlgs.length, modal_cls: dlgs.length ? String(dlgs[0].className || '').slice(0, 80) : '',
    login_url: /login|signin|passport/i.test(href),
    login_ui: /扫码登录|手机号登录|验证码登录|登录后即可|请先登录/.test(txt),
    ready_state: document.readyState
  });
})()
""".replace("%USE_BRK%", _USE_BRK)

CHAT_ITEMS_JS = r"""
(() => {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  %NMOF%
  const nodes = [...document.querySelectorAll('[data-testid="conversation-list-v2-item"]')];
  const path = location.pathname || '';
  let anyUrlHit = false;
  const rows = nodes.map(e => {
    const a = e.closest('a') || e;
    const href = a.getAttribute('href') || '';
    const urlHit = !!href && href === path;
    if (urlHit) anyUrlHit = true;
    return {e, a, urlHit};
  });
  const items = rows.map(({e, a, urlHit}) => {
    const r = a.getBoundingClientRect();
    const attrActive = e.getAttribute('data-conversation-active') === 'true' || /e2e-test-active/.test(String(a.className || ''));
    return {
      id: e.getAttribute('data-conversation-id') || '',
      t: nmOf(e),
      // 选中态以 URL（href == location.pathname）为准；无项命中 URL 时才退回 DOM 属性
      active: anyUrlHit ? urlHit : attrActive,
      spin: !!e.querySelector('.animate-spin, [class*="animate-spin"]'),
      x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
      visible: r.width > 0 && r.height > 0 && a.offsetParent !== null
    };
  });
  return JSON.stringify({conv: (location.href.match(/\/chat\/(\d+)/) || [])[1] || '', items: items});
})()
"""

CHAT_SCROLL_JS = r"""
((wantId, kw, exact) => {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  %NMOF%
  const nodes = [...document.querySelectorAll('[data-testid="conversation-list-v2-item"]')];
  const all = nodes.map(e => ({e, id: e.getAttribute('data-conversation-id') || '', name: nmOf(e)}));
  const kwN = norm(kw).toLowerCase();
  let hits;
  if (wantId) hits = all.filter(x => x.id === wantId);
  else hits = all.filter(x => exact ? x.name.toLowerCase() === kwN : x.name.toLowerCase().indexOf(kwN) >= 0);
  if (!hits.length) return JSON.stringify({ok: false, count: 0, names: all.map(x => x.name).slice(0, 40)});
  if (hits.length > 1) return JSON.stringify({ok: false, count: hits.length, matches: hits.map(x => x.name).slice(0, 12)});
  const t = hits[0];
  try { t.e.scrollIntoView({block: 'center'}); } catch (e) {}
  return JSON.stringify({ok: true, count: 1, id: t.id, name: t.name});
})(%CONV_JSON%, %KW_JSON%, %EXACT_JSON%)
"""

CHAT_POINT_JS = r"""
((wantId, kw, exact) => {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  %NMOF%
  const nodes = [...document.querySelectorAll('[data-testid="conversation-list-v2-item"]')];
  const all = nodes.map(e => ({e, id: e.getAttribute('data-conversation-id') || '', name: nmOf(e)}));
  const kwN = norm(kw).toLowerCase();
  let hits;
  if (wantId) hits = all.filter(x => x.id === wantId);
  else hits = all.filter(x => exact ? x.name.toLowerCase() === kwN : x.name.toLowerCase().indexOf(kwN) >= 0);
  if (hits.length !== 1) return JSON.stringify({ok: false, err: hits.length ? 'AMBIGUOUS' : 'NOT_FOUND'});
  const t = hits[0];
  const a = t.e.closest('a') || t.e;
  const r = a.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0) || a.offsetParent === null) return JSON.stringify({ok: false, err: 'NOT_VISIBLE'});
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  const inside = !!el && (a === el || a.contains(el) || t.e === el || t.e.contains(el));
  return JSON.stringify({
    ok: inside, err: inside ? '' : 'OCCLUDED', id: t.id, name: t.name, x: cx, y: cy,
    hit_tag: el ? el.tagName : '', hit_cls: el ? String(el.className || '').slice(0, 60) : ''
  });
})(%CONV_JSON%, %KW_JSON%, %EXACT_JSON%)
"""

CHAT_NEWCHAT_JS = r"""
(() => {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const els = [...document.querySelectorAll('a, div, button, [role="button"]')].filter(e => {
    if (e.offsetParent === null) return false;
    const t = norm(e.innerText || '');
    return t.indexOf('新工作任务') === 0 && t.length < 40;
  });
  const el = els.find(e => /sidebar_nav_item/.test(String(e.className || ''))) || els[els.length - 1] || null;
  if (!el) return JSON.stringify({ok: false, err: 'NO_BTN'});
  const r = el.getBoundingClientRect();
  const out = {ok: true, x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)};
  try { el.click(); out.clicked = 'js'; } catch (e) { out.clicked = ''; }
  return JSON.stringify(out);
})()
"""

# 兜底真实鼠标点击前重新定位「新工作任务」并做 elementFromPoint 命中检查（4s 前的坐标可能因布局/滚动变化点歪）
CHAT_NEWCHAT_POINT_JS = r"""
(() => {
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const els = [...document.querySelectorAll('a, div, button, [role="button"]')].filter(e => {
    if (e.offsetParent === null) return false;
    const t = norm(e.innerText || '');
    return t.indexOf('新工作任务') === 0 && t.length < 40;
  });
  const el = els.find(e => /sidebar_nav_item/.test(String(e.className || ''))) || els[els.length - 1] || null;
  if (!el) return JSON.stringify({ok: false, err: 'NO_BTN'});
  const r = el.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) return JSON.stringify({ok: false, err: 'NOT_VISIBLE'});
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const hit = document.elementFromPoint(cx, cy);
  const inside = !!hit && (hit === el || el.contains(hit) || (hit.closest && hit.closest('[class*="sidebar_nav_item"]') === el));
  return JSON.stringify({ok: inside, err: inside ? '' : 'OCCLUDED', x: cx, y: cy, hit_tag: hit ? hit.tagName : ''});
})()
"""


def _chat_js(tmpl: str) -> str:
    return tmpl.replace("%NMOF%", _CHAT_NMOF_JS)


def _chat_classify(d: dict) -> dict:
    """把 CHAT_STATE_JS 采样归类为 {ok, stage, detail, conv, title, busy}；
    stage ∈ ready / home / loading / modal / login / unknown（对齐 dual v6.0 状态机）。"""
    if not isinstance(d, dict):
        d = {}
    try:
        ed = int(d.get("ed") or 0)
    except Exception:  # noqa: BLE001
        ed = 0
    try:
        modal = int(d.get("modal") or 0)
    except Exception:  # noqa: BLE001
        modal = 0
    conv = str(d.get("conv") or "")
    title = str(d.get("title") or "")
    base = {"conv": conv, "title": title, "busy": bool(d.get("busy")), "ed": ed, "modal": modal,
            "has_conv": bool(conv)}
    if modal:
        return {**base, "ok": False, "stage": "modal",
                "detail": f"页面有弹窗/遮罩遮挡（{d.get('modal_cls') or 'dialog'}），关闭前不会发送/读取"}
    if ed and conv:
        return {**base, "ok": True, "stage": "ready", "detail": f"会话 {conv} 就绪（{title}），输入框可用"}
    if ed and not conv:
        return {**base, "ok": False, "stage": "home", "detail": "停在首页/新工作任务页（输入框在但无会话 id）"}
    if d.get("login_url") or d.get("login_ui"):
        return {**base, "ok": False, "stage": "login", "detail": "停在登录页，需要你在窗口里登录一次"}
    if conv:
        return {**base, "ok": False, "stage": "loading", "detail": f"会话 {conv} 页面还在加载（输入框未出现）"}
    return {**base, "ok": False, "stage": "unknown", "detail": "页面状态无法判定（无输入框/无会话 id）"}


def _chat_state(c) -> dict:
    try:
        raw = c.ev(CHAT_STATE_JS)
        d = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        return {"ok": False, "stage": "unknown", "detail": "页面状态采样失败", "conv": "", "title": "", "busy": False}
    return _chat_classify(d)


def _chat_items(c) -> dict:
    try:
        raw = c.ev(_chat_js(CHAT_ITEMS_JS))
        d = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        d = {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("conv", "")
    d.setdefault("items", [])
    return d


def _chat_open(p: int):
    """连到豆包聊天页（不要求 ready：list/switch 要如实报告状态）。返回 (c, page, err)。"""
    if not cdp_alive(p):
        return None, None, f"豆包 CDP（127.0.0.1:{p}）不在线；先 `python knock.py status` 看恢复指引"
    t = find_any_chat_page(p)
    if not t:
        return None, None, "未找到豆包聊天页 target（窗口未打开或停在登录页）：先 `python knock.py status` / `pages`"
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        return None, None, f"CDP 连接失败：{type(e).__name__}: {e}"
    return c, t, ""


def _chat_match_js(tmpl: str, conv_id: str, kw: str, exact: bool) -> str:
    return (_chat_js(tmpl).replace("%CONV_JSON%", json.dumps(conv_id, ensure_ascii=False))
                         .replace("%KW_JSON%", json.dumps(kw, ensure_ascii=False))
                         .replace("%EXACT_JSON%", "true" if exact else "false"))


def _chat_target_ok(st: dict, target_id: str, target_name: str, exact: bool) -> bool:
    """切换确认：页面 ready 且 conv 就是目标（无 id 时比标题）。"""
    if not st.get("ok"):
        return False
    if target_id:
        return st.get("conv") == target_id
    t = str(st.get("title") or "")
    n = str(target_name or "")
    return bool(n) and (t == n if exact else (n in t or t in n))


def _chat_cmd_list(a) -> int:
    p = port()
    c, t, err = _chat_open(p)
    as_json = bool(getattr(a, "as_json", False))
    if not c:
        state = "no_page" if "未找到豆包聊天页" in err else "offline"
        if as_json:
            print(json.dumps({"state": state, "ok": False, "error": err}, ensure_ascii=False, indent=2))
        else:
            print(f"STATE={state}")
            print(f"DETAIL: {err}")
            if state in CHAT_RECOVERY:
                print(f"  恢复：{CHAT_RECOVERY[state]}")
        return 4
    try:
        st = _chat_state(c)
        it = _chat_items(c)
        items = it.get("items") or []
        conv = st.get("conv") or it.get("conv") or ""
        if conv and not st.get("conv"):
            st["conv"] = conv
    except Exception as e:  # noqa: BLE001
        print(f"[chat] 采样失败：{type(e).__name__}: {e}")
        return 4
    finally:
        c.close()
    ok_state = bool(st.get("ok"))
    if as_json:
        out = {"state": st.get("stage"), "ok": ok_state, "conv": conv, "title": st.get("title", ""),
               "busy": bool(st.get("busy")), "detail": st.get("detail", ""),
               "count": len(items), "items": items}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ok_state else 2
    print(f"STATE={st.get('stage')}")
    if not ok_state:
        print(f"DETAIL: {st.get('detail', '')}")
        print(f"恢复：{CHAT_RECOVERY.get(str(st.get('stage')), '请检查豆包窗口')}")
    print(f"TOP: {st.get('title') or '(未读到标题)'}")
    print(f"CONV: {conv or '-'}    BUSY: {bool(st.get('busy'))}")
    print(f"===== 会话列表（{len(items)}，★=当前）=====")
    for i, x in enumerate(items):
        flag = "★" if x.get("active") else " "
        vis = "" if x.get("visible") else " (不可见)"
        spin = " ⟳" if x.get("spin") else ""
        print(f"{flag}[{i}] {x.get('id', '')}  {x.get('t', '')}{vis}{spin}")
    if getattr(a, "tail", 0) and a.tail > 0:
        try:
            ok, txt = read_last_reply()
            if ok:
                print("\n===== 最后回复尾部 =====")
                print(txt[-int(a.tail) * 200:][-4000:])
        except Exception as e:  # noqa: BLE001
            print(f"(读取尾部失败：{e})")
    return 0 if ok_state else 2


def chat_switch(conv_id: str = "", kw: str = "", exact: bool = False, timeout: float = 12.0) -> tuple[int, dict]:
    """会话切换核心（供 CLI 与 wlb.py 进程内调用）。返回 (rc, info)。
    rc: 0 成功/幂等；1 空守卫；2 找不到/多命中/不可见/被遮挡/未确认/页面 login|modal；4 通道或执行异常。
    info: {"ok": bool, "conv": str, "title": str, "already": bool}"""
    kw = (kw or "").strip()
    conv_id = (conv_id or "").strip()
    info = {"ok": False, "conv": "", "title": "", "already": False}
    if not kw and not conv_id:
        print("ABORT_NO_CHAT_GUARD: 会话关键词与 --conv-id 均为空（fail-closed，拒绝盲切）")
        return 1, info
    p = port()
    c, t, err = _chat_open(p)
    if not c:
        print(f"[chat] ✗ {err}")
        return 4, info
    try:
        st = _chat_state(c)
        if st.get("stage") in ("login", "modal"):
            print(f"[chat] ✗ 当前页面状态 {st['stage']}：{st.get('detail')}")
            print(f"  恢复：{CHAT_RECOVERY.get(str(st['stage']), '')}")
            return 2, info
        cur_conv = st.get("conv") or _conv_of(t) or ""
        items0 = (_chat_items(c).get("items") or [])
        # 幂等：已在目标会话 → 不点击
        if conv_id and cur_conv == conv_id:
            print(f"ALREADY_IN_CHAT: conv={cur_conv}")
            info.update({"ok": True, "conv": cur_conv, "title": st.get("title", ""), "already": True})
            return 0, info
        if not conv_id and kw:
            act = [it for it in items0 if it.get("active")]
            if act:
                nm = str(act[0].get("t", ""))
                hit = (nm == kw) if exact else (kw.lower() in nm.lower())
                if hit:
                    print(f"ALREADY_IN_CHAT: {nm!r}（conv={cur_conv or '-'}）")
                    info.update({"ok": True, "conv": cur_conv, "title": nm, "already": True})
                    return 0, info
        # 定位 + 滚动
        try:
            j = json.loads(c.ev(_chat_match_js(CHAT_SCROLL_JS, conv_id, kw, exact)) or "{}")
        except Exception as e:  # noqa: BLE001
            print(f"[chat] 定位会话失败：{type(e).__name__}: {e}")
            return 4, info
        if not j.get("ok"):
            cnt = int(j.get("count") or 0)
            if cnt > 1:
                print(f"AMBIGUOUS_CHAT: 关键词 {kw!r} 命中 {cnt} 个会话，请给更长关键词或加 --exact：")
                for n in (j.get("matches") or []):
                    print("  -", n)
                return 2, info
            if conv_id:
                print(f"TARGET_NOT_FOUND: 没有 conv_id={conv_id} 的会话（侧栏未见；可能不在最近列表里）")
            else:
                print(f"TARGET_NOT_FOUND: 没有标题{'等于' if exact else '包含'} {kw!r} 的会话")
            for n in (j.get("names") or [])[:15]:
                print("  -", n)
            return 2, info
        target_id = str(j.get("id") or "")
        target_name = str(j.get("name") or "")
        time.sleep(0.15)  # 等 1~2 帧，滚动后重算坐标
        try:
            pt = json.loads(c.ev(_chat_match_js(CHAT_POINT_JS, conv_id, kw, exact)) or "{}")
        except Exception as e:  # noqa: BLE001
            print(f"[chat] 命中检查异常：{type(e).__name__}: {e}（未点击）")
            return 4, info
        if not pt.get("ok"):
            print(f"REFUSE_CLICK: {pt.get('err') or 'NOT_HIT'}（未点击）：{target_name!r}"
                  + (f" hit={pt.get('hit_tag')}.{pt.get('hit_cls')}" if pt.get("hit_tag") else ""))
            return 2, info
        busy0 = bool(st.get("busy"))
        print(f"SWITCH: {pt.get('name')!r} conv={pt.get('id')} @({float(pt.get('x', 0)):.0f},"
              f"{float(pt.get('y', 0)):.0f}) 当前busy={busy0}")
        if busy0:
            print("  注意：当前页面正在生成；切换视图一般不打断后台生成，但请确认目标会话不是正在生成的那个。")
        _cdp_click(c, float(pt.get("x", 0)), float(pt.get("y", 0)))
        t0 = time.time()
        last = ""
        while time.time() - t0 <= timeout:
            time.sleep(0.4)
            st2 = _chat_state(c)
            last = f"stage={st2.get('stage')} conv={st2.get('conv') or '-'} title={st2.get('title') or '-'!r}"
            if _chat_target_ok(st2, target_id, target_name, exact):
                print(f"SWITCHED: {st2.get('title')!r} conv={st2.get('conv')}（{time.time() - t0:.1f}s）")
                info.update({"ok": True, "conv": str(st2.get("conv") or ""), "title": str(st2.get("title") or "")})
                return 0, info
        print(f"SWITCH_NOT_CONFIRMED: 点击后 {timeout:g}s 未确认到位（当前 {last}）")
        return 2, info
    finally:
        c.close()


def _chat_cmd_switch(a) -> int:
    rc, _info = chat_switch(conv_id=(getattr(a, "conv_id", "") or ""),
                            kw=(getattr(a, "keyword", "") or ""),
                            exact=bool(getattr(a, "exact", False)),
                            timeout=float(getattr(a, "timeout", 12) or 12))
    return rc


def chat_newchat(timeout: float = 15.0) -> tuple[int, dict]:
    """点「新工作任务」新建空会话。返回 (rc, info)；info: {"ok", "conv", "stage", "already_home"}。
    判据（豆包复核意见）：旧 conv 非空 → 新 conv 必须变化；旧 conv 为空（已在 home）→ 幂等 ALREADY_HOME。"""
    info = {"ok": False, "conv": "", "stage": "", "already_home": False}
    p = port()
    c, t, err = _chat_open(p)
    if not c:
        print(f"[chat] ✗ {err}")
        return 4, info
    try:
        st = _chat_state(c)
        if st.get("stage") in ("login", "modal"):
            print(f"[chat] ✗ 当前页面状态 {st['stage']}：{st.get('detail')}")
            print(f"  恢复：{CHAT_RECOVERY.get(str(st['stage']), '')}")
            return 2, info
        conv0 = st.get("conv") or ""
        if not conv0 and st.get("stage") == "home":
            print("ALREADY_HOME: 已经在首页/新工作任务页（无需再点）")
            info.update({"ok": True, "conv": "", "stage": "home", "already_home": True})
            return 0, info
        try:
            r = json.loads(c.ev(CHAT_NEWCHAT_JS) or "{}")
        except Exception as e:  # noqa: BLE001
            print(f"[chat] 点「新工作任务」执行失败：{type(e).__name__}: {e}")
            return 4, info
        if not r.get("ok"):
            print(f"[chat] ✗ 没找到「新工作任务」入口：{r.get('err') or 'NO_BTN'}")
            return 2, info
        print(f"[chat] 点「新工作任务」@({r.get('x')},{r.get('y')} {r.get('w')}x{r.get('h')}) …")

        def _moved(stn: dict) -> bool:
            # 成功判据（实测修正）：只有落到 home（有编辑器、无 conv id）才算新建成功。
            # 「ready 且 conv 变了」不算——点击瞬间 SPA 可能先回到上一个访问过的会话（实测：从 A 点新建会先闪到 B），
            # 也可能被其它会话的后台输出拉走；它们都会之后才落到 home。
            return stn.get("stage") == "home" and not (stn.get("conv") or "")

        def _waited(deadline: float):
            while time.time() < deadline:
                time.sleep(0.25)
                stn = _chat_state(c)
                if _moved(stn):
                    return stn
            return None

        stn = _waited(time.time() + min(4.0, timeout))
        if stn is None:
            # JS click 被 SPA 忽略的兜底：重新定位按钮 → 新坐标 → elementFromPoint 命中才点（不能用 4s 前的旧坐标）
            try:
                pt = json.loads(c.ev(CHAT_NEWCHAT_POINT_JS) or "{}")
            except Exception as e:  # noqa: BLE001
                pt = {"ok": False, "err": f"{type(e).__name__}: {e}"}
            if pt.get("ok"):
                _cdp_click(c, float(pt.get("x", 0)), float(pt.get("y", 0)))
                stn = _waited(time.time() + max(0.0, timeout - 4.0))
            else:
                print(f"[chat] 兜底点击跳过：按钮重新定位未通过（{pt.get('err') or 'NOT_HIT'}"
                      + (f" hit={pt.get('hit_tag')}" if pt.get("hit_tag") else "") + "）")
        if stn is None:
            lastn = _chat_state(c)
            print(f"[chat] ✗ 点了「新工作任务」但 {timeout:g}s 内没落到首页（当前 stage={lastn.get('stage')} "
                  f"conv={lastn.get('conv') or '-'} title={lastn.get('title') or '-'!r}）")
            print("  可能被其它会话的后台输出/本地任务拉回视图；等它结束再试，或先 switch 到空旷会话")
            return 2, info
        new_conv = stn.get("conv") or ""
        print(f"NEWCHAT: conv={new_conv or '(home: 尚无 conv id)'}（{stn.get('stage')}）")
        info.update({"ok": True, "conv": new_conv, "stage": str(stn.get("stage") or "")})
        return 0, info
    finally:
        c.close()


def _chat_cmd_newchat(a) -> int:
    rc, _info = chat_newchat(timeout=float(getattr(a, "timeout", 15) or 15))
    return rc


def _cmd_chat(a) -> int:
    act = (getattr(a, "action", "") or "").strip().lower()
    if act == "list":
        return _chat_cmd_list(a)
    if act == "switch":
        return _chat_cmd_switch(a)
    if act == "newchat":
        return _chat_cmd_newchat(a)
    print(f"[chat] 未知动作：{act}（支持 list / switch / newchat）")
    return 1


# ----------------------------------------------------------------------------- 页面状态机体检（ping / reply / newchat）
def page_ping(conv_id: str = "", kw: str = "") -> dict:
    """只读页面状态机体检。返回 {ok, stage, detail, conv, title, busy, ed, modal, why, url}。
    给了 conv_id/kw 时额外校验「当前页面是否锁在目标会话」（fail-closed）。"""
    p = port()
    if not cdp_alive(p):
        return {"ok": False, "stage": "offline", "detail": f"豆包 CDP（127.0.0.1:{p}）不在线",
                "conv": "", "title": "", "busy": False, "ed": 0, "modal": 0,
                "why": f"豆包 CDP（127.0.0.1:{p}）不在线；先 python knock.py status 看恢复指引", "url": ""}
    guard = bool(conv_id or kw)
    t = find_chat_page(p, want_conv=conv_id, kw=kw) if guard else find_any_chat_page(p)
    if not t:
        cur = find_any_chat_page(p)
        cur_conv = _conv_of(cur) if cur else ""
        if not guard and not cur:
            det = "CDP 在线但没有聊天页（窗口被关 / 在登录页 / 在加载中）"
            return {"ok": False, "stage": "no_page", "detail": det, "conv": "", "title": "",
                    "busy": False, "ed": 0, "modal": 0, "why": det + "；请人工打开候选窗口",
                    "url": ""}
        target = f"目标 conv={conv_id} kw={kw}" if guard else "任意聊天页"
        det = f"当前页面不在目标会话（{target}，实际 conv={cur_conv or '-'}）"
        return {"ok": False, "stage": "wrong_chat", "detail": det,
                "conv": cur_conv, "title": "", "busy": False, "ed": 0, "modal": 0,
                "why": f"未找到匹配会话页（{target}）；先 knock.py chat switch",
                "url": (cur or {}).get("url", "")}
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "error", "detail": f"CDP 连接失败：{type(e).__name__}: {e}",
                "conv": _conv_of(t), "title": "", "busy": False, "ed": 0, "modal": 0,
                "why": f"CDP 连接失败：{type(e).__name__}: {e}", "url": t.get("url", "")}
    try:
        st = _chat_state(c)
    finally:
        c.close()
    st["why"] = "" if st.get("ok") else (st.get("detail") or "页面不可用")
    st["url"] = t.get("url", "")
    return st


def _cmd_ping(a) -> int:
    conv_id = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    st = page_ping(conv_id, kw)
    if getattr(a, "as_json", False):
        print(json.dumps(st, ensure_ascii=False))
    else:
        tag = "PING ok" if st.get("ok") else "PING ✗"
        print(f"{tag} | STATE={st.get('stage')} conv={st.get('conv') or '-'} "
              f"title={st.get('title') or '-'} busy={bool(st.get('busy'))} ed={int(st.get('ed') or 0)}")
        if not st.get("ok"):
            stage = str(st.get("stage") or "")
            print(f"  {st.get('detail') or st.get('why')}")
            if stage in CHAT_RECOVERY:
                print(f"  恢复：{CHAT_RECOVERY[stage]}")
    return 0 if st.get("ok") else 2


def _cmd_reply(a) -> int:
    """读目标会话最新一条回复（只读，状态机守卫：非 ready 不读，错窗拒读）。"""
    conv_id = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    p = port()
    if not cdp_alive(p):
        print(f"[reply] ✗ 豆包 CDP（127.0.0.1:{p}）不在线")
        return 2
    t = find_chat_page(p, want_conv=conv_id, kw=kw) if (conv_id or kw) else find_any_chat_page(p)
    if not t:
        print(f"[reply] ✗ 未找到匹配会话页（conv={conv_id or '-'} kw={kw or '-'}）；先 knock.py chat switch")
        return 2
    c = CDP(t["webSocketDebuggerUrl"])
    try:
        st = _chat_state(c)
        if not st.get("ok"):
            print(f"[reply] ✗ STATE={st.get('stage')}：{st.get('detail')}")
            if st.get("stage") in CHAT_RECOVERY:
                print(f"  恢复：{CHAT_RECOVERY[st['stage']]}")
            return 2
        raw = c.ev(_read_js(""))
    except Exception as e:  # noqa: BLE001
        print(f"[reply] ✗ CDP 执行失败：{type(e).__name__}: {e}")
        return 2
    finally:
        c.close()
    try:
        d = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        d = {}
    txt = str(d.get("reply", "") or "")
    busy = bool(d.get("generating")) or bool(st.get("busy"))
    tail = int(getattr(a, "tail", 0) or 2000)
    if getattr(a, "as_json", False):
        print(json.dumps({"stage": st.get("stage"), "conv": st.get("conv"), "title": st.get("title"),
                          "busy": busy, "chars": len(txt), "text": txt}, ensure_ascii=False))
    else:
        print(f"[reply] busy={busy} ready={int(st.get('ed') or 0)} stage={st.get('stage')} "
              f"conv={st.get('conv')} title={st.get('title')} chars={len(txt)}")
        print("—— 最后一条回复 ——")
        print(txt[-tail:] if tail > 0 else txt)
    if getattr(a, "out", ""):
        Path(a.out).write_text(txt, encoding="utf-8")
        print(f"[reply] 已保存 → {a.out}")
    return 0


def _cmd_newchat(a) -> int:
    rc, info = chat_newchat(timeout=float(getattr(a, "timeout", 15) or 15))
    if getattr(a, "as_json", False):
        print(json.dumps(info, ensure_ascii=False))
    return rc


# ----------------------------------------------------------------------------- 中断（stop / interrupt）
# 豆包复核结论：普通 button 吃 JS click（dual bridge.STOP_JS 同款），失败再真实鼠标兜底（elementFromPoint 命中才点）。
# 判据：busy（data-testid=chat_input_local_break_button 或旧文字按钮）变 False，且文本再过 2.4s 不变即返回（最多 8s）。
# 其它脚本共用的「找停止按钮」JS 片段：优先实测锚点 data-testid=chat_input_local_break_button（圆形图标按钮，非 button 标签、
# 无文本无 aria）；旧版兜底：可见 button/[role=button] 文本或 aria 精确等于 停止生成/停止回答。
_STOP_FIND_JS = r"""
  const visS = el => el && el.offsetParent !== null && (() => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })();
  const USE_BRK = %USE_BRK%;
  let b = USE_BRK ? [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')].find(visS) : null;
  if (!b) {
    const btns = [...document.querySelectorAll('button,[role="button"]')].filter(e => e.offsetParent !== null);
    b = btns.find(x => {
      const s = (((x.innerText || '').trim()) + ' ' + ((x.getAttribute('aria-label') || '').trim())).trim();
      return s === '停止生成' || s === '停止回答';
    });
  }
"""

STOP_JS = r"""
(() => {
  %STOP_FIND%
  if (!b) return JSON.stringify({ok: false, err: 'NO_STOP_BTN'});
  const r = b.getBoundingClientRect();
  const out = {ok: true, w: Math.round(r.width), h: Math.round(r.height),
               via: b.getAttribute('data-testid') || 'text'};
  try { b.click(); out.clicked = 'js'; } catch (e) { out.clicked = ''; }
  return JSON.stringify(out);
})()
""".replace("%STOP_FIND%", _STOP_FIND_JS).replace("%USE_BRK%", _USE_BRK)

STOP_POINT_JS = r"""
(() => {
  %STOP_FIND%
  if (!b) return JSON.stringify({ok: false, err: 'NO_STOP_BTN'});
  const r = b.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) return JSON.stringify({ok: false, err: 'NOT_VISIBLE'});
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  const inside = !!el && (b === el || b.contains(el) || (el.closest && el.closest('[data-testid="chat_input_local_break_button"]') === b));
  return JSON.stringify({ok: inside, err: inside ? '' : 'OCCLUDED', x: cx, y: cy,
                         hit_tag: el ? el.tagName : ''});
})()
""".replace("%STOP_FIND%", _STOP_FIND_JS).replace("%USE_BRK%", _USE_BRK)


def _stop_reply_snapshot(c) -> str:
    try:
        raw = c.ev(_read_js(""))
        if not raw:
            return ""
        return str(json.loads(raw).get("reply", ""))
    except Exception:  # noqa: BLE001
        return ""


def chat_stop(conv_id: str = "", kw: str = "", wait: float = 15.0) -> tuple[bool, str]:
    """停掉豆包当前生成。返回 (ok, 说明)。
    归属 fail-closed（豆包复核 Q6：切窗后按停止会误伤别人会话的生成）+ 页面状态机守卫；
    JS click 优先 → 0.8s 内看 busy；仍 busy 用真实鼠标兜底（elementFromPoint 命中才点）；最多 2 轮。"""
    if not conv_id and not kw:
        return False, "ABORT_NO_CHAT_GUARD：未指定会话（--chat/--conv-id），fail-closed 拒绝停止"
    p = port()
    if not cdp_alive(p):
        return False, f"豆包 CDP（127.0.0.1:{p}）不在线"
    pst = page_ping(conv_id, kw)
    if not pst.get("ok"):
        stage = str(pst.get("stage") or "")
        return False, f"STATE={stage}：{pst.get('detail') or pst.get('why') or '页面不可用'}（拒绝停止非目标会话）"
    t = find_chat_page(p, want_conv=conv_id, kw=kw)
    if not t:
        return False, f"STATE=wrong_chat：未找到匹配的会话页（conv={conv_id or '-'} kw={kw or '-'}；拒绝停止非目标会话）"
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        return False, f"CDP 连接失败：{type(e).__name__}: {e}"
    try:
        if not _chat_state(c).get("busy"):
            return True, "当前不在生成（无需停止）"
        for attempt in (1, 2):
            try:
                d = json.loads(c.ev(STOP_JS) or "{}")
            except Exception:  # noqa: BLE001
                d = {}
            # JS click 后 0.8s 观察
            t0 = time.time()
            while time.time() - t0 < 0.8:
                time.sleep(0.15)
                if not _chat_state(c).get("busy"):
                    break
            if _chat_state(c).get("busy"):
                # 真实鼠标兜底：elementFromPoint 命中才点
                if d.get("ok"):
                    try:
                        pt = json.loads(c.ev(STOP_POINT_JS) or "{}")
                    except Exception:  # noqa: BLE001
                        pt = {}
                    if pt.get("ok"):
                        _cdp_click(c, float(pt.get("x", 0)), float(pt.get("y", 0)))
                t0 = time.time()
                while time.time() - t0 < wait:
                    time.sleep(0.3)
                    if not _chat_state(c).get("busy"):
                        break
            if not _chat_state(c).get("busy"):
                break
            time.sleep(0.6)
        if _chat_state(c).get("busy"):
            return False, f"连点两次（JS/鼠标）后 {wait:g}s 内仍在生成"
        # 收尾判据（豆包复核）：busy 变 False 后文本连续 2.4s 不变即返回（最多再等 8s），不必等满 wait
        last = _stop_reply_snapshot(c)
        stable_since = time.time()
        stable = False
        t_end = time.time() + 8.0
        while time.time() < t_end:
            time.sleep(0.4)
            cur = _stop_reply_snapshot(c)
            if cur != last:
                last = cur
                stable_since = time.time()
            elif time.time() - stable_since >= 2.4:
                stable = True
                break
        if stable:
            return True, f"已停止（文本 {len(last)} 字稳定）"
        return True, f"已停止（文本仍在收尾，{len(last)} 字）"
    finally:
        c.close()


def _cmd_stop(a) -> int:
    conv_id = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    if not conv_id and not kw:
        print("ABORT_NO_CHAT_GUARD: 未指定会话（--chat/--conv-id），fail-closed 拒绝")
        return 2
    ok, why = chat_stop(conv_id=conv_id, kw=kw, wait=float(getattr(a, "wait", 15) or 15))
    print(f"[stop] {'✓ ' if ok else '✗ '}{why}")
    return 0 if ok else 2


def _cmd_interrupt(a) -> int:
    """停掉当前生成后立即发送新文本（先 stop，再 send）。"""
    if a.text_file == "-":
        text = sys.stdin.read()
    elif Path(a.text_file).exists():
        text = Path(a.text_file).read_text(encoding="utf-8")
    else:
        text = a.text_file
    text = text.strip()
    if not text:
        print("[interrupt] 消息为空", file=sys.stderr)
        return 1
    conv_id = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    ok, why = chat_stop(conv_id=conv_id, kw=kw, wait=float(getattr(a, "wait", 15) or 15))
    print(f"[interrupt] 停止阶段：{'✓ ' if ok else '✗ '}{why}")
    if not ok:
        return 2
    ok2, why2 = send_text(text, want_conv=conv_id, kw=kw)
    print(f"[interrupt] 发送阶段：{'✓ 已发送' if ok2 else '✗ ' + why2}")
    return 0 if ok2 else 3


def chat_probe(conv_id: str = "", kw: str = "") -> dict:
    """只读探一下目标会话页是否可操作（escort 页面守卫用，不点击不输入）。
    返回 {"ok", "locked", "busy", "stage", "conv", "text_len", "why"}：
      ok     页面在目标会话且 ready（输入框可用）
      locked 页面确实停在目标会话（即使 stage 不是 ready）"""
    p = port()
    if not cdp_alive(p):
        return {"ok": False, "locked": False, "busy": False, "stage": "offline", "conv": "", "text_len": 0,
                "why": f"豆包 CDP（127.0.0.1:{p}）不在线"}
    t = find_chat_page(p, want_conv=conv_id, kw=kw) if (conv_id or kw) else find_any_chat_page(p)
    if not t:
        cur = find_any_chat_page(p)
        cur_conv = _conv_of(cur) if cur else ""
        return {"ok": False, "locked": False, "busy": False, "stage": "wrong_chat", "conv": cur_conv, "text_len": 0,
                "why": f"当前页面不在目标会话（目标 conv={conv_id or '-'} kw={kw or '-'}，页面 conv={cur_conv or '-'}）"}
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "locked": False, "busy": False, "stage": "error", "conv": _conv_of(t), "text_len": 0,
                "why": f"CDP 连接失败：{type(e).__name__}: {e}"}
    try:
        st = _chat_state(c)
        snap = _stop_reply_snapshot(c)
    finally:
        c.close()
    return {"ok": bool(st.get("ok")), "locked": True, "busy": bool(st.get("busy")),
            "stage": str(st.get("stage") or ""), "conv": str(st.get("conv") or ""),
            "text_len": len(snap), "why": str(st.get("detail") or "")}


# ----------------------------------------------------------------------------- 模型切换（移植自 dual-ai-collab bridge.py 的 model 设计）
# 锚点（本机豆包实测，勿硬编码猜测）：
#   触发器 button[data-testid="chat_input_action_model"]，文本 = 模型名 + 档位（如「DeepSeek V4.1 Flash 高」）
#   菜单   div[data-testid="model-menu-v4"] 内的 [role="menuitem"]（首项「自动」；名称行 + 标签行 + 倍率行）
#   当前模型项的第一个子节点里有对勾 svg；悬停弹出的第二层菜单只是说明面板（推理强度/上下文窗口），不是档位选择器
# 交互：必须走真实输入通道——鼠标 Input.dispatchMouseEvent（JS click 打不开 Radix 菜单）、Esc rawKeyDown+keyUp；
#       点击主项即选中并自动收起。所有候选按 realVis 过滤（排除零尺寸隐藏元素）。
# 设计要点（豆包复核意见已并入）：实时读 DOM 不缓存；幂等（已是目标模型 rc=0 不开菜单）；原子切（scrollIntoView →
#   等帧 → elementFromPoint 命中才点，不中 rc=2；点后 100ms 轮询回读 1.5s，不一致 rc=7 不二次点击）；
#   finally Esc 收尾 + 写 logs/model_switch.log；单飞锁 logs/model_switch.lock；计费保护默认 0.1x（读不到倍率按超限）。
MODEL_TRIGGER_SEL = 'button[data-testid="chat_input_action_model"]'
MODEL_MENU_SEL = '[data-testid="model-menu-v4"]'
MODEL_LOG = _HERE / "logs" / "model_switch.log"
MODEL_LOCK = _HERE / "logs" / "model_switch.lock"
MODEL_DEFAULT_MAX_RATE = 0.1
MODEL_READBACK_SECS = 1.5
MODEL_LOCK_STALE_SECS = 120

# 最近一次 model set/auto 的结果（供 wlb.py 进程内调用后读取 to/from/result）
_MODEL_LAST: dict = {}


class ModelError(Exception):
    """模型切换失败：rc=2 命中拒点/锁；rc=3 busy 或页面未就绪；rc=7 未找到/不支持/多命中/超阈值/回读不一致。"""

    def __init__(self, rc: int, msg: str):
        super().__init__(msg)
        self.rc = int(rc)


MODEL_STATE_JS = r"""
(() => {
  const realVis = el => { if (!el || el.offsetParent === null) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const isStop = b => { const s = ((b.innerText || '').trim() + ' ' + (b.getAttribute('aria-label') || '').trim()).trim(); return s === '停止生成' || s === '停止回答'; };
  const visBtns = [...document.querySelectorAll('button,[role="button"]')].filter(realVis);
  const editors = [...document.querySelectorAll('[contenteditable="true"], textarea')].filter(realVis);
  const ed = editors.find(e => e.isContentEditable) || editors[editors.length - 1] || null;
  const trig = document.querySelector('button[data-testid="chat_input_action_model"]');
  const out = {ok: false, busy: visBtns.some(isStop), editor: !!ed, trigger: false, triggerText: '', menuOpen: false, items: [],
               conv: (location.href.match(/chat\/(\d+)/) || [])[1] || ''};
  if (!trig || !realVis(trig)) return JSON.stringify(out);
  const r = trig.getBoundingClientRect();
  out.ok = true; out.trigger = true;
  out.triggerText = (trig.innerText || '').replace(/\s+/g, ' ').trim();
  out.triggerRect = {x: r.x, y: r.y, w: r.width, h: r.height};
  const menu = document.querySelector('[data-testid="model-menu-v4"]');
  const mr = menu ? menu.getBoundingClientRect() : null;
  out.menuOpen = !!(mr && mr.width > 0 && mr.height > 0);
  if (out.menuOpen) {
    out.items = [...menu.querySelectorAll('[role="menuitem"]')].filter(realVis).map((el, i) => {
      const r2 = el.getBoundingClientRect();
      const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
      let rate = '';
      if (lines.length > 1 && /^\d+(?:\.\d+)?\s*[xX倍]$/.test(lines[lines.length - 1])) rate = lines.pop();
      const name = lines[0] || '';
      const first = el.children[0];
      return {i: i, name: name, tags: lines.slice(1), rate: rate,
              current: !!(first && first.querySelector('svg')),
              haspopup: el.getAttribute('aria-haspopup') || '',
              txt: lines.join(' '),
              rect: {x: r2.x, y: r2.y, w: r2.width, h: r2.height}};
    });
  }
  return JSON.stringify(out);
})()
"""

# 滚动定位/命中检查共用：按「名称行精确（归一化）」找菜单项，倍率行不参与匹配
_MODEL_ITEM_JS_COMMON = r"""
  const norm = s => String(s || '').normalize('NFKC').replace(/[-_\/]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
  const realVis = el => { if (!el || el.offsetParent === null) return false; const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const items = [...document.querySelectorAll('[data-testid="model-menu-v4"] [role="menuitem"]')].filter(realVis);
  const t = items.find(el => {
    const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (lines.length > 1 && /^\d+(?:\.\d+)?\s*[xX倍]$/.test(lines[lines.length - 1])) lines.pop();
    return norm(lines[0] || '') === norm(want);
  });
"""

MODEL_SCROLL_JS = r"""
((want) => {
""" + _MODEL_ITEM_JS_COMMON + r"""
  if (!t) return JSON.stringify({ok: false, err: 'NOT_FOUND'});
  t.scrollIntoView({block: 'center'});
  const r = t.getBoundingClientRect();
  return JSON.stringify({ok: true, rect: {x: r.x, y: r.y, w: r.width, h: r.height}});
})(__NAME__)
"""

MODEL_POINT_JS = r"""
((want) => {
""" + _MODEL_ITEM_JS_COMMON + r"""
  if (!t) return JSON.stringify({ok: false, err: 'NOT_FOUND'});
  const r = t.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return JSON.stringify({ok: false, err: 'INVISIBLE'});
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  const inside = !!(el && (t === el || t.contains(el)));
  let hitName = '';
  const hit = el && el.closest ? el.closest('[role="menuitem"]') : null;
  if (hit) { const lines = (hit.innerText || '').split('\n').map(s => s.trim()).filter(Boolean); hitName = lines[0] || ''; }
  return JSON.stringify({ok: inside, err: inside ? '' : 'NOT_HIT', cx: cx, cy: cy,
                         hitName: hitName, hitTag: el ? el.tagName : ''});
})(__NAME__)
"""


def _model_norm(s) -> str:
    """模型名归一化：全半角统一（NFKC）、连字符/下划线/斜杠视作空格、折叠空白、大小写不敏感。"""
    s = unicodedata.normalize("NFKC", str(s or "")).replace("\u3000", " ")
    s = re.sub(r"[-_/]+", " ", s)
    return " ".join(s.split()).strip().lower()


def _model_rate(rate_txt) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*[xX倍]", str(rate_txt or ""))
    return float(m.group(1)) if m else None


def _split_trigger(text: str) -> tuple[str, str]:
    """触发器文本拆分：'DeepSeek V4.1 Flash 高' → ('DeepSeek V4.1 Flash', '高')。
    档位后缀枚举：高/中/低/自动（豆包部分模型默认档位显示为「自动」）。"""
    t = " ".join(str(text or "").split()).strip()
    parts = t.rsplit(" ", 1)
    if len(parts) == 2 and parts[1] in ("高", "中", "低", "自动"):
        return parts[0].strip(), parts[1]
    return t, ""


def _model_trigger_matches(trigger_text: str, name: str) -> bool:
    """回读比对：触发器文本去掉档位后缀后与目标模型名归一化完全相等（不做前缀匹配，避免「Pro」误配「Pro 高速」）。"""
    got, _eff = _split_trigger(trigger_text)
    nn = _model_norm(name)
    return bool(nn) and _model_norm(got) == nn


def _model_match(target: str, items: list) -> tuple[str, object]:
    """归一化匹配（只比名称行）：exact / substring → hit=item；multi → hit=候选列表；none → hit=[]。
    「自动」只在完全等于「自动」时命中，不参与子串匹配。"""
    nt = _model_norm(target)
    if not nt:
        return "none", []
    pairs = [(str(it.get("name") or ""), it) for it in (items or []) if str(it.get("name") or "").strip()]
    exact = [it for nm, it in pairs if _model_norm(nm) == nt]
    if len(exact) == 1:
        return "exact", exact[0]
    if len(exact) > 1:
        return "multi", exact
    if nt == "自动":
        return "none", []
    subs = [it for nm, it in pairs if _model_norm(nm) != "自动" and nt in _model_norm(nm)]
    if len(subs) == 1:
        return "substring", subs[0]
    if len(subs) > 1:
        return "multi", subs
    return "none", []


def _model_auto_rank(items: list) -> list:
    """auto 排序：倍率升序 → 同倍率 DeepSeek 优先、其次 GLM、其余按页面顺序。
    排除「自动」与倍率解析失败的项（fail-closed，不参与选型）。"""
    cand = []
    for it in items or []:
        nm = str(it.get("name") or "")
        if not nm or _model_norm(nm) == "自动":
            continue
        rate = _model_rate(it.get("rate") or "")
        if rate is None:
            continue
        n = _model_norm(nm)
        fam = 0 if ("deepseek" in n or n.startswith("ds")) else (1 if "glm" in n else 2)
        cand.append((rate, fam, int(it.get("i", 0)), it))
    cand.sort(key=lambda t: (t[0], t[1], t[2]))
    return [t[3] for t in cand]


def _model_log(rec: dict) -> None:
    try:
        MODEL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(MODEL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _model_lock_acquire() -> tuple[bool, str]:
    """单飞锁（O_EXCL 原子创建；陈旧锁 >120s 清理一次）。"""
    try:
        MODEL_LOCK.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    now = time.time()
    for _ in range(2):
        try:
            fd = os.open(str(MODEL_LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps({"pid": os.getpid(), "ts": now}))
            return True, ""
        except FileExistsError:
            try:
                age = now - MODEL_LOCK.stat().st_mtime
            except OSError:
                continue
            if age > MODEL_LOCK_STALE_SECS:
                try:
                    MODEL_LOCK.unlink()
                except OSError:
                    return False, "模型切换锁文件已存在且无法清理"
                continue
            try:
                info = json.loads(MODEL_LOCK.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                info = {}
            return False, f"另一进程正在切换模型（lock pid={info.get('pid', '?')}，{int(age)}s 前建立）"
        except OSError as e:
            return False, f"无法建立模型切换锁：{e}"
    return False, "无法获取模型切换锁（重试后仍冲突）"


def _model_lock_release() -> None:
    try:
        MODEL_LOCK.unlink()
    except OSError:
        pass


def _cdp_key_esc(c) -> None:
    for typ in ("rawKeyDown", "keyUp"):
        c.call("Input.dispatchKeyEvent", type=typ, key="Escape", code="Escape",
               windowsVirtualKeyCode=27, nativeVirtualKeyCode=27)


def _cdp_mouse(c, typ: str, x: float, y: float) -> None:
    params = {"type": typ, "x": x, "y": y}
    if typ != "mouseMoved":
        params.update({"button": "left", "buttons": 1, "clickCount": 1})
    c.call("Input.dispatchMouseEvent", **params)


def _cdp_click(c, x: float, y: float) -> None:
    _cdp_mouse(c, "mouseMoved", x, y)
    time.sleep(0.03)
    _cdp_mouse(c, "mousePressed", x, y)
    time.sleep(0.03)
    _cdp_mouse(c, "mouseReleased", x, y)


def _model_state(c) -> dict:
    try:
        raw = c.ev(MODEL_STATE_JS)
        d = json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {"ok": False}
    except Exception:  # noqa: BLE001
        return {"ok": False}


def _model_ensure_closed(c) -> bool:
    """Esc 收尾：回读菜单是否还开着，仍开则再补一次 Esc（最多 2 次）。返回是否确认关闭。"""
    try:
        if not _model_state(c).get("menuOpen"):
            return True
        for _ in range(2):
            _cdp_key_esc(c)
            for _ in range(8):
                time.sleep(0.08)
                if not _model_state(c).get("menuOpen"):
                    return True
        return not _model_state(c).get("menuOpen")
    except Exception:  # noqa: BLE001
        return False


def _model_open(c) -> dict:
    """真实鼠标点触发器打开菜单并返回状态（含 items）。打不开抛 ModelError(7)。"""
    st = _model_state(c)
    if not st.get("ok"):
        raise ModelError(7, f"未找到模型触发器锚点（{MODEL_TRIGGER_SEL}）；当前版本/皮肤可能不支持自动切换，请手动选择")
    if st.get("menuOpen") and st.get("items"):
        return st
    r = st.get("triggerRect") or {}
    cx = float(r.get("x", 0)) + float(r.get("w", 0)) / 2.0
    cy = float(r.get("y", 0)) + float(r.get("h", 0)) / 2.0
    for _attempt in range(2):
        _cdp_click(c, cx, cy)
        for _ in range(24):
            time.sleep(0.05)
            st = _model_state(c)
            if st.get("menuOpen") and st.get("items"):
                return st
        if st.get("menuOpen") and not st.get("items"):
            time.sleep(0.3)
            st = _model_state(c)
            if st.get("menuOpen") and st.get("items"):
                return st
            raise ModelError(7, "模型菜单已打开但枚举不到可见菜单项（版本/皮肤可能变化）")
        time.sleep(0.15)
    raise ModelError(7, "无法打开模型下拉（未出现 model-menu-v4 菜单项；当前版本/皮肤可能不支持自动切换）")


def _model_click_item(c, name: str) -> tuple[str, float]:
    """滚动到目标项 → 等帧 → elementFromPoint 命中才点（不中 rc=2）→ 轮询回读触发器文本 1.5s（不一致 rc=7，不二次点击）。
    点击前记下当前会话 id，回读期间若会话被切走 → rc=7（防点完落到别的会话上）。"""
    jname = json.dumps(name, ensure_ascii=False)
    conv0 = str(_model_state(c).get("conv") or "")
    try:
        sc = json.loads(c.ev(MODEL_SCROLL_JS.replace("__NAME__", jname)) or "{}")
    except Exception as e:  # noqa: BLE001
        raise ModelError(2, f"滚动定位目标项失败：{type(e).__name__}: {e}（未点击）")
    if not sc.get("ok"):
        raise ModelError(2, f"滚动定位目标项失败：{sc.get('err') or 'NOT_FOUND'}（未点击）")
    time.sleep(0.12)  # 等 1~2 帧，滚动后重算坐标
    try:
        pt = json.loads(c.ev(MODEL_POINT_JS.replace("__NAME__", jname)) or "{}")
    except Exception as e:  # noqa: BLE001
        raise ModelError(2, f"命中检查异常：{type(e).__name__}: {e}（未点击）")
    if not pt.get("ok"):
        hit = pt.get("hitName") or pt.get("hitTag") or pt.get("err") or "未知"
        raise ModelError(2, f"滚动后命中检查未通过（elementFromPoint 命中={hit!r}，err={pt.get('err') or 'NOT_HIT'}）→ 拒点，不点击")
    _cdp_click(c, float(pt.get("cx", 0)), float(pt.get("cy", 0)))
    # 回读计时从「点击完成」起算（真实点击 3 步 CDP 往返 + 页面 hover 渲染可能耗时 >1s，含在点击里会吃掉回读窗口）
    t0 = time.time()
    last = ""
    while time.time() - t0 <= MODEL_READBACK_SECS:
        st = _model_state(c)
        conv_now = str(st.get("conv") or "")
        if conv0 and conv_now and conv_now != conv0:
            raise ModelError(7, f"点击后会话发生切换（conv {conv0} → {conv_now}）；结果不可信，不做二次点击")
        last = str(st.get("triggerText") or "")
        if _model_trigger_matches(last, name) and not st.get("menuOpen"):
            return last, time.time() - t0
        time.sleep(0.1)
    st = _model_state(c)
    cur = [it.get("name") for it in (st.get("items") or []) if it.get("current")]
    raise ModelError(7, f"回读不一致（期望 {name!r}，实际 trigger={last!r}，当前菜单勾选={cur or '未知'}）；不做二次点击")


def _model_guard_and_page(a):
    """会话归属 fail-closed + 找页。返回 (rc, target_page, errmsg)；rc=0 表示成功拿到页面。
    conv_id="@home"（HOME_CONV 哨兵）表示首页（--newchat 首条发送前切模型用）。"""
    want_conv = getattr(a, "conv_id", "") or ""
    kw = getattr(a, "chat", "") or os.environ.get("DAB_CHAT_TITLE", "").strip()
    if want_conv != HOME_CONV and not want_conv and not kw:
        return 2, None, ("未指定会话（--chat/--conv-id 或环境变量 DAB_CHAT_TITLE），fail-closed 拒绝操作；"
                         "请用 knock.py model ... --chat <关键词|--conv-id <id>")
    p = port()
    if not cdp_alive(p):
        return 2, None, f"豆包 CDP（127.0.0.1:{p}）不在线；先 python knock.py status 看恢复指引"
    if want_conv == HOME_CONV:
        t = find_home_page(p)
        if not t:
            return 2, None, "当前不在豆包首页（home）——已经有 conv id 或页面不是新工作任务页，拒绝操作"
        return 0, t, ""
    t = find_chat_page(p, want_conv=want_conv, kw=kw)
    if not t:
        return 2, None, f"未找到匹配的会话页（conv={want_conv or '-'} kw={kw or '-'}），拒绝在错误窗口操作"
    return 0, t, ""


def _model_do_get(a, t) -> int:
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ CDP 连接失败：{type(e).__name__}: {e}")
        return 7
    try:
        st = _model_state(c)
        if not st.get("ok"):
            print(f"[model] ✗ 未找到模型触发器锚点（{MODEL_TRIGGER_SEL}）")
            return 7
        cur = str(st.get("triggerText") or "").strip()
        name, effort = _split_trigger(cur)
        if getattr(a, "as_json", False):
            print(json.dumps({"ok": bool(cur), "trigger": cur, "model": name, "effort": effort}, ensure_ascii=False))
        else:
            print(f"[model] 当前模型（实时读取，不缓存）：{cur or '(未读到模型名)'}")
        return 0 if cur else 7
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ 读取失败：{type(e).__name__}: {e}")
        return 7
    finally:
        c.close()


def _model_do_list(a, t) -> int:
    t0 = time.time()
    info = {"mode": "list", "from": "", "to": "", "result": "fail", "readback": "", "rate": None, "paid": None}
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ CDP 连接失败：{type(e).__name__}: {e}")
        return 7
    try:
        st = _model_state(c)
        if not st.get("ok"):
            raise ModelError(7, f"未找到模型触发器锚点（{MODEL_TRIGGER_SEL}）")
        info["from"] = str(st.get("triggerText") or "")
        if st.get("menuOpen"):
            # 残留弹层先收掉，避免枚举到脏菜单
            if not _model_ensure_closed(c):
                raise ModelError(3, "页面残留模型弹层且 Esc 关不掉，拒绝操作（请人工检查页面）")
        if st.get("busy") and not getattr(a, "unsafe_busy", False):
            raise ModelError(3, "豆包正在生成（busy），拒绝打开模型菜单（--unsafe-busy 仅限人工）")
        st = _model_open(c)
        items = st.get("items") or []
        if getattr(a, "as_json", False):
            print(json.dumps({"ok": True, "from": info["from"], "items": items}, ensure_ascii=False))
        else:
            print(f"[model] 可选模型（实时枚举，共 {len(items)} 项；当前：{info['from']}）：")
            for it in items:
                mark = "★当前" if it.get("current") else "     "
                tags = ("｜" + "｜".join(it.get("tags") or [])) if it.get("tags") else ""
                print(f"  {mark} {it.get('name', '')}  [{it.get('rate') or '无倍率'}{tags}]")
                if getattr(a, "verbose", False):
                    print(f"          raw={it.get('txt', '')!r} haspopup={it.get('haspopup', '')!r} rect={it.get('rect')}")
        info.update({"result": "list", "to": info["from"], "readback": info["from"]})
        return 0
    except ModelError as e:
        info.update({"result": "fail", "rc": e.rc, "error": str(e)})
        print(f"[model] ✗ 失败（rc={e.rc}）：{e}")
        return e.rc
    finally:
        closed = _model_ensure_closed(c)
        info["elapsed"] = round(time.time() - t0, 2)
        info["popover_closed"] = closed
        info["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _model_log(info)
        c.close()


def _model_do_set(a, t) -> int:
    target = (getattr(a, "name", "") or "").strip()
    if not target:
        print("[model] ✗ set 需要给出模型名，例如：knock.py model set \"DeepSeek V4.1 Flash\" --chat <会话>")
        return 1
    if _model_norm(target) == "自动":
        # 「自动」不是具体模型：切过去后触发器文本变成「<某模型> 自动」，回读无法比对 → 明确拒绝，引导用 auto
        print("[model] ✗ 「自动」不是具体模型，set 不支持（会被计费保护按无倍率拒绝，且回读无法比对）；"
              "请用 model auto，或先用 model list 选一个具体模型名")
        return 7
    max_rate = float(getattr(a, "max_rate", MODEL_DEFAULT_MAX_RATE))
    allow_paid = bool(getattr(a, "allow_paid", False))
    unsafe_busy = bool(getattr(a, "unsafe_busy", False))
    t0 = time.time()
    info = {"mode": "set", "target": target, "from": "", "to": "", "rate": None, "paid": None,
            "result": "fail", "readback": "", "max_rate": max_rate, "allow_paid": allow_paid}
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ CDP 连接失败：{type(e).__name__}: {e}")
        return 7
    try:
        st = _model_state(c)
        if not st.get("ok"):
            raise ModelError(7, f"未找到模型触发器锚点（{MODEL_TRIGGER_SEL}）；当前版本/皮肤可能不支持自动切换，请手动选择")
        if st.get("menuOpen"):
            # 残留弹层先 Esc 收掉（上次异常遗留）；收不掉则拒绝
            if not _model_ensure_closed(c):
                raise ModelError(3, "页面残留模型弹层且 Esc 关不掉，拒绝切换（请人工检查页面）")
            st = _model_state(c)
        cur = str(st.get("triggerText") or "").strip()
        info["from"] = cur
        # 就绪判据：输入框可见 + 触发器可见
        if not st.get("trigger") or not st.get("editor"):
            raise ModelError(3, f"页面未就绪（trigger={bool(st.get('trigger'))} editor={bool(st.get('editor'))}），拒绝切换模型")
        if st.get("busy"):
            if not unsafe_busy:
                raise ModelError(3, "豆包正在生成（busy），拒绝切换模型（--unsafe-busy 仅限人工）")
            print("[model] ⚠ 已启用 --unsafe-busy（仅限人工）：当前 busy，跳过 busy 拒绝", file=sys.stderr)
        # 幂等：触发器文本已经是目标模型 → 不开菜单不点击
        if _model_trigger_matches(cur, target):
            info.update({"to": cur, "readback": cur, "result": "noop"})
            print(f"[model] 已是目标模型：{cur}（幂等 no-op：未打开菜单、未点击）")
            return 0
        st = _model_open(c)
        items = st.get("items") or []
        act, hit = _model_match(target, items)
        if act == "multi":
            cands = "、".join(str(x.get("name")) for x in hit)
            raise ModelError(7, f"关键词 {target!r} 命中多个模型（{cands}）；请给出更完整的名称")
        if act == "none":
            names = "、".join(str(x.get("name")) for x in items) or "无"
            raise ModelError(7, f"菜单里没有匹配 {target!r} 的模型（候选：{names}）")
        item = hit
        name = str(item.get("name") or "")
        rate = _model_rate(item.get("rate") or "")
        over = (rate is None) or (rate > max_rate)
        info.update({"to": name, "rate": rate, "paid": over})
        print(f"[model] 目标：{name}  倍率：{item.get('rate') or '无倍率'}  当前：{cur}")
        # 计费保护：读不到倍率一律按超限处理（fail-closed）
        if over:
            why = "读不到倍率（按超限处理）" if rate is None else f"倍率 {rate}x 超过阈值 {max_rate}x"
            if not allow_paid:
                raise ModelError(7, f"目标 {name} {why}；默认拒绝，确需切换请显式加 --allow-paid（或用 --max-rate 调阈值）")
            print(f"[model] ⚠ 已放行 --allow-paid：目标 {name} {why}", file=sys.stderr)
        if item.get("current") and _model_trigger_matches(cur, name):
            info.update({"readback": cur, "result": "noop"})
            print(f"[model] 已是目标模型：{cur}（幂等 no-op：未点击）")
            return 0
        rb, el = _model_click_item(c, name)
        info.update({"to": name, "readback": rb, "result": "switched"})
        print(f"[model] ✓ 已切换：{cur} → {rb}（回读一致，耗时 {el:.2f}s）")
        return 0
    except ModelError as e:
        info.update({"result": "fail", "rc": e.rc, "error": str(e)})
        print(f"[model] ✗ 失败（rc={e.rc}）：{e}")
        return e.rc
    finally:
        try:
            closed = _model_ensure_closed(c)
        except Exception:  # noqa: BLE001
            closed = False
        info["elapsed"] = round(time.time() - t0, 2)
        info["popover_closed"] = closed
        info["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _model_log(info)
        _MODEL_LAST.clear()
        _MODEL_LAST.update(info)
        c.close()


def _model_do_auto(a, t) -> int:
    max_rate = float(getattr(a, "max_rate", MODEL_DEFAULT_MAX_RATE))
    allow_paid = bool(getattr(a, "allow_paid", False))
    unsafe_busy = bool(getattr(a, "unsafe_busy", False))
    dry = bool(getattr(a, "dry_run", False))
    t0 = time.time()
    info = {"mode": "auto", "from": "", "to": "", "rate": None, "paid": None,
            "result": "fail", "readback": "", "max_rate": max_rate, "allow_paid": allow_paid, "dry_run": dry}
    try:
        c = CDP(t["webSocketDebuggerUrl"])
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ CDP 连接失败：{type(e).__name__}: {e}")
        return 7
    try:
        st = _model_state(c)
        if not st.get("ok"):
            raise ModelError(7, f"未找到模型触发器锚点（{MODEL_TRIGGER_SEL}）；当前版本/皮肤可能不支持自动切换，请手动选择")
        if st.get("menuOpen"):
            if not _model_ensure_closed(c):
                raise ModelError(3, "页面残留模型弹层且 Esc 关不掉，拒绝切换（请人工检查页面）")
            st = _model_state(c)
        cur = str(st.get("triggerText") or "").strip()
        info["from"] = cur
        if not st.get("trigger") or not st.get("editor"):
            raise ModelError(3, f"页面未就绪（trigger={bool(st.get('trigger'))} editor={bool(st.get('editor'))}），拒绝切换模型")
        if st.get("busy"):
            if not unsafe_busy:
                raise ModelError(3, "豆包正在生成（busy），拒绝切换模型（--unsafe-busy 仅限人工）")
            print("[model] ⚠ 已启用 --unsafe-busy（仅限人工）：当前 busy，跳过 busy 拒绝", file=sys.stderr)
        st = _model_open(c)
        items = st.get("items") or []
        ranked = _model_auto_rank(items)
        print("[model] auto 排序（实时枚举，不缓存；已排除「自动」与倍率解析失败的项）：")
        for idx, it in enumerate(ranked, 1):
            print(f"  {idx}. {it.get('name', '')}  [{it.get('rate') or '?'}]")
        if not ranked:
            raise ModelError(7, "菜单里没有可参与 auto 选型的模型（全部无倍率或为空）")
        winner = ranked[0]
        name = str(winner.get("name") or "")
        rate = _model_rate(winner.get("rate") or "")
        over = (rate is None) or (rate > max_rate)
        info.update({"to": name, "rate": rate, "paid": over})
        if over:
            why = "读不到倍率（按超限处理）" if rate is None else f"倍率 {winner.get('rate')} 超过阈值 {max_rate}x"
            if not allow_paid:
                raise ModelError(7, f"auto 最低倍率项 {name} {why}；确需切换请加 --allow-paid 或 --max-rate")
            print(f"[model] ⚠ 已放行 --allow-paid：auto 最低倍率项 {name} {why}", file=sys.stderr)
        if dry:
            info.update({"readback": cur, "result": "dry-run"})
            print(f"[model] --dry-run：auto 将选 {name}（未切换）")
            return 0
        if _model_trigger_matches(cur, name):
            info.update({"to": name, "readback": cur, "result": "noop"})
            print(f"[model] 已是目标模型：{cur}（auto 选型 {name}；幂等 no-op：未点击）")
            return 0
        rb, el = _model_click_item(c, name)
        info.update({"to": name, "readback": rb, "result": "switched"})
        print(f"[model] ✓ 已切换（auto）：{cur} → {rb}（回读一致，耗时 {el:.2f}s）")
        return 0
    except ModelError as e:
        info.update({"result": "fail", "rc": e.rc, "error": str(e)})
        print(f"[model] ✗ 失败（rc={e.rc}）：{e}")
        return e.rc
    finally:
        try:
            closed = _model_ensure_closed(c)
        except Exception:  # noqa: BLE001
            closed = False
        info["elapsed"] = round(time.time() - t0, 2)
        info["popover_closed"] = closed
        info["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _model_log(info)
        _MODEL_LAST.clear()
        _MODEL_LAST.update(info)
        c.close()


def _cmd_model(a) -> int:
    action = a.action
    rc, t, err = _model_guard_and_page(a)
    if rc != 0:
        print(f"[model] ✗ {err}")
        return rc
    if action == "get":
        return _model_do_get(a, t)
    if action == "list":
        return _model_do_list(a, t)
    # set / auto 走单飞锁，防两个进程同时点菜单
    ok, why = _model_lock_acquire()
    if not ok:
        print(f"[model] ✗ {why}")
        return 2
    try:
        if action == "set":
            return _model_do_set(a, t)
        return _model_do_auto(a, t)
    finally:
        _model_lock_release()


def _all_doubao_pids() -> list[dict]:
    """列出全部 DoubaoWork.exe 进程（含用户主实例）。仅 converge 打印/确认用，绝不直接按此杀。"""
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='DoubaoWork.exe'\" | "
             "Select-Object ProcessId,ExecutablePath,CreationDate,CommandLine | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError):
        return []
    out = (ps.stdout or "").strip()
    if not out:
        return []
    try:
        items = json.loads(out)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(items, dict):
        items = [items]
    return [{"pid": int(it.get("ProcessId") or 0),
             "exe": str(it.get("ExecutablePath") or ""),
             "cmd": str(it.get("CommandLine") or "")[:120]} for it in items or []]


def _cmd_converge(a) -> int:
    """收敛为单实例：终止本技能拉起的第二实例，（经确认后）带调试端口重启主实例。
    按豆包审核约束：PID 精准、dry-run 明示、两次确认、确认进程全退后再启动（防 Electron 单实例锁静默失效）。"""
    p = port()
    profile = os.environ.get("DAB_DOUBAO_PROFILE",
                             str(Path.home() / ".workbuddy" / "wb-lead-collab" / "doubao-profile"))
    ours = [c for c in _doubao_pids_with(p, profile) if c.get("main")]
    all_dw = _all_doubao_pids()
    ours_pids = {c["pid"] for c in _doubao_pids_with(p, profile)}
    mains = [pid_info for pid_info in all_dw if pid_info["pid"] not in ours_pids]
    exe = find_doubao_exe()
    print("[converge] 目标：收敛为「带调试端口的主实例」单图标模式")
    print("  ⚠ 安全提醒：主实例带调试端口后，本机任意进程都能经 CDP 读写该豆包；自动化动作会发生在你眼前（抢输入框）。")
    print("  ⚠ 后果提醒：重启会丢本地草稿/未发送内容（云端聊天记录不受影响）。")
    print(f"  本技能第二实例（将被终止）：{[c['pid'] for c in ours] or '无'}")
    print(f"  普通主实例进程（需 --allow-main 才会被终止）：{[c['pid'] for c in mains] or '无'}")
    if exe:
        print(f"  将启动：\"{exe}\" --remote-debugging-port={p}（默认用户目录=你的登录态）")
    if not a.yes:
        print("  干跑结束。确认执行：python knock.py converge --yes [--allow-main]")
        print("  （若普通主实例仍在运行且未加 --allow-main，脚本会拒绝——请先手动退出主豆包，或显式加 --allow-main）")
        return 2
    # 1) 终止本技能第二实例
    for c in ours:
        subprocess.run(["taskkill", "/PID", str(c["pid"]), "/T", "/F"], capture_output=True)
        print(f"[converge] 已终止第二实例 pid={c['pid']}")
    # 2) 需要时经 --allow-main 终止普通主实例
    if mains:
        if not getattr(a, "allow_main", False):
            print(f"[converge] ✗ 普通主实例仍在运行（{[c['pid'] for c in mains]}）且未给 --allow-main，拒绝继续")
            return 2
        for c in mains:
            subprocess.run(["taskkill", "/PID", str(c["pid"]), "/T", "/F"], capture_output=True)
            print(f"[converge] 已终止主实例进程 pid={c['pid']}（--allow-main）")
    # 3) 等所有 DoubaoWork 退出（防 Electron 单实例锁静默唤起旧实例）
    for _ in range(15):
        time.sleep(1)
        if not _all_doubao_pids():
            break
    else:
        left = [c["pid"] for c in _all_doubao_pids()]
        print(f"[converge] ✗ 15s 后仍有 DoubaoWork 进程 {left}，放弃启动（请人工检查托盘/后台）")
        return 2
    # 4) 带调试端口启动主实例（默认用户目录，保留用户登录态）
    if not exe:
        print("[converge] ✗ 未找到豆包主程序（设 DAB_DOUBAO_EXE）", file=sys.stderr)
        return 1
    subprocess.Popen([exe, f"--remote-debugging-port={p}"],
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if _wait_cdp(p, 40):
        ver = {}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=3) as r:
                ver = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            pass
        npages = len([t for t in _targets(p) if t.get("type") == "page"])
        print(f"[converge] ✓ 单实例收敛完成：{ver.get('Browser', '?')}，页面 {npages} 个，端口 {p}")
        print("  建议：python knock.py probe 校准选择器；协作会话请重新打开并更新 <ws>/chat.json 的 conv_id")
        return 0
    print("[converge] ✗ 40s 内通道未就绪；检查豆包窗口（可能停在登录页）")
    return 2


def _cmd_status(a) -> int:
    p = port()
    if cdp_alive(p):
        ver = {}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{p}/json/version", timeout=TARGET_TIMEOUT) as r:
                ver = json.loads(r.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            pass
        pages = [t for t in _targets(p) if t.get("type") == "page"]
        print(f"[status] 豆包 CDP 在线 ✓（127.0.0.1:{p}，内核 {ver.get('Browser', '?')}，页面 {len(pages)} 个）")
        print(f"  下一步：probe 校准选择器 → wlb.py knock <ws> <tid> --live")
        return 0
    exe = find_doubao_exe()
    running = ""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq DoubaoWork.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=10)
        running = "豆包正在运行（但未开调试端口）" if "DoubaoWork" in (out.stdout or "") else ""
    except Exception:  # noqa: BLE001
        pass
    print(f"[status] 豆包 CDP（127.0.0.1:{p}）不在线 ✗　{running}")
    if exe:
        print(f"  豆包主程序：{exe}")
        print("  恢复方式（保活，推荐——不动当前豆包，另起第二实例）：")
        print(f'    python knock.py spawn --yes   （新窗口可能需登录一次）')
        print("  危险方式（会结束当前豆包进程、打断其会话，不推荐）：")
        print(f'    python knock.py repair --yes --restart')
    else:
        print("  未自动找到豆包主程序；请设环境变量 DAB_DOUBAO_EXE 指向 DoubaoWork.exe 后重试")
    return 2


def _spawn_second_instance(p: int, exe: str) -> None:
    """保活启动：用独立持久 profile 目录另起第二实例（绝不触碰正在运行的豆包）。"""
    profile = Path(os.environ.get("DAB_DOUBAO_PROFILE",
                                  str(Path.home() / ".workbuddy" / "wb-lead-collab" / "doubao-profile")))
    profile.mkdir(parents=True, exist_ok=True)
    # 单实例锁：排他创建 profile/spawn.lock；锁记录拉起方（Python 启动器）的 pid。
    # 有效条件 = launcher_pid 仍存活且命令行含 knock.py/wlb.py（防 PID 复用）；另有 90s 租约兜底。
    lock = profile / "spawn.lock"

    def _launcher_alive(pid: int) -> bool:
        try:
            ps = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"],
                capture_output=True, text=True, timeout=15)
        except (subprocess.TimeoutExpired, OSError):
            return True  # 查询不了时保守视为存活，避免误删别人的锁
        cl = (ps.stdout or "").strip()
        return bool(cl) and ("knock.py" in cl or "wlb.py" in cl)  # 只认脚本名防 PID 复用；慢场景靠 90s 租约兜底

    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"launcher_pid": os.getpid(),
                                     "started": time.strftime("%Y-%m-%dT%H:%M:%S")}).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                old = json.loads(lock.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                old = {}
            age = time.time() - lock.stat().st_mtime if lock.exists() else 0
            lp = int(old.get("launcher_pid") or 0)
            # 残留判定：pid 已死、或命令行不含脚本名（PID 复用）、或租约(90s)已过期
            if lp == os.getpid() or not _launcher_alive(lp) or age > 90:
                try:
                    lock.unlink()
                except OSError:
                    pass
                continue
            print(f"[spawn] 另一实例已在拉起中（launcher pid={lp}，锁龄 {age:.0f}s，{lock}），本次跳过")
            raise SystemExit(2)
    else:
        print("[spawn] 锁清理失败（两次尝试均冲突）")
        raise SystemExit(2)
    try:
        print(f"[spawn] 第二实例 profile：{profile}")
        subprocess.Popen(
            [exe, f"--remote-debugging-port={p}", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check"],
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # 等端口就绪后再释放锁（拿锁时间约等于启动等待，防止并发期第二个 spawn 撞端口）
        if _wait_cdp(p):
            print(f"[spawn] ✓ 通道在线（127.0.0.1:{p}）——主实例全程未动")
            pages = [t for t in _targets(p) if t.get("type") == "page"]
            for t in pages[:5]:
                print(f"  页面：{str(t.get('title', ''))[:40]}")
            if not pages:
                print("  （暂无 page target，稍后重试 pages 查看）")
            print("  首次使用新窗口需登录豆包账号（登录一次即可，profile 已持久化）；然后：python knock.py probe")
        else:
            print("[spawn] 40s 内通道未就绪；检查是否弹出了新的豆包窗口（可能在登录页）")
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _wait_cdp(p: int, secs: int = 40) -> bool:
    for _ in range(secs):
        time.sleep(1)
        if cdp_alive(p):
            return True
    return False


def _cmd_spawn(a) -> int:
    p = port()
    if cdp_alive(p):
        print(f"[spawn] 通道已在线（127.0.0.1:{p}），无需拉起")
        return 0
    exe = find_doubao_exe()
    if not exe:
        print("[spawn] 未找到豆包主程序（设 DAB_DOUBAO_EXE）", file=sys.stderr)
        return 1
    if not a.yes:
        print("[spawn] 干跑。真启动（保活，不影响当前豆包）加 --yes：")
        print("  python knock.py spawn --yes")
        return 2
    print(f"[spawn] 保活启动第二实例：{exe} --remote-debugging-port={p}（现有豆包不受影响）")
    try:
        _spawn_second_instance(p, exe)  # 内部已含等端口就绪 + 打印 + finally 释放锁
    except SystemExit as e:
        return int(e.code or 1)
    return 0 if cdp_alive(p) else 2


def _doubao_pids_with(port_no: int, profile: str = "") -> list[dict]:
    """列出带调试端口参数（或用我们的 profile 目录）的 DoubaoWork.exe 进程。
    绝不返回用户的普通豆包实例（无这些启动参数的）。main=命令行无 --type= 的浏览器主进程。"""
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='DoubaoWork.exe'\" | "
             "Select-Object ProcessId,ExecutablePath,CreationDate,CommandLine | ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError):
        return []
    out = (ps.stdout or "").strip()
    if not out:
        return []
    try:
        items = json.loads(out)
    except Exception:  # noqa: BLE001
        return []
    if isinstance(items, dict):
        items = [items]
    result = []
    for it in items or []:
        cl = str(it.get("CommandLine") or "")
        if f"--remote-debugging-port={port_no}" in cl or (profile and profile in cl):
            result.append({
                "pid": int(it.get("ProcessId") or 0),
                "exe": str(it.get("ExecutablePath") or ""),
                "created": str(it.get("CreationDate") or ""),
                "cmd": cl[:120],
                "main": "--type=" not in cl,
            })
    return result


def _cmd_repair(a) -> int:
    p = port()
    if cdp_alive(p) and not a.restart:
        print(f"[repair] 通道已在线，无需修复")
        return 0
    if not a.restart:
        # 默认保活路径：等价 spawn，绝不杀进程
        return _cmd_spawn(argparse.Namespace(yes=a.yes))
    # --restart：只允许杀「我们带调试端口拉起的实例」，按 PID 精准操作，绝不按镜像名全杀
    profile = str(Path(os.environ.get("DAB_DOUBAO_PROFILE",
                                      str(Path.home() / ".workbuddy" / "wb-lead-collab" / "doubao-profile"))))
    cands = _doubao_pids_with(p, profile)
    if not cands:
        print("[repair --restart] 未找到由本技能拉起的豆包实例（带调试端口/profile 参数）")
        print("  你的普通豆包窗口不受影响、也不会被本命令触碰；如需重启它请手动退出再开")
        print("  （通道未在线时直接用保活路径：python knock.py spawn --yes）")
        return 2
    print("[repair --restart] 候选实例（仅限本技能拉起的）：")
    mains = [c for c in cands if c.get("main")]
    for c in cands:
        tag = " ← 主进程（终止它即带走整棵进程树）" if c.get("main") else ""
        print(f"  pid={c['pid']}  created={c['created'][:19]}  {c['exe']}{tag}")
        print(f"    cmd: {c['cmd']}")
    if not mains:
        print("  未识别到主进程（命令行不含 --type= 的浏览器主进程），拒绝操作")
        return 2
    if not a.yes or not a.confirm_pid:
        print(f"  只允许终止主进程：python knock.py repair --yes --restart --confirm-pid={mains[0]['pid']}")
        return 2
    if a.confirm_pid not in [c["pid"] for c in cands]:
        print(f"[repair --restart] pid={a.confirm_pid} 不在候选列表里，拒绝操作")
        return 1
    if a.confirm_pid not in [c["pid"] for c in mains]:
        main_pid = mains[0]["pid"]
        print(f"[repair --restart] pid={a.confirm_pid} 是子进程（--type=），拒绝单独终止；")
        print(f"  请改用主进程 PID：--confirm-pid={main_pid}（/T 会带走整棵进程树）")
        return 1
    # kill 前用同一筛选条件再核一次（防 PID 复用窗口）
    cands2 = _doubao_pids_with(p, profile)
    if a.confirm_pid not in [c["pid"] for c in cands2]:
        print(f"[repair --restart] pid={a.confirm_pid} 已不在候选里（进程退出或 PID 复用），放弃")
        return 1
    subprocess.run(["taskkill", "/PID", str(a.confirm_pid), "/T", "/F"], capture_output=True)
    # 轮询确认进程消失且端口释放（最多 10s），再走 spawn；超时别硬起第二个实例
    gone = False
    for _ in range(10):
        time.sleep(1)
        if not _doubao_pids_with(p, profile):
            gone = True
            break
    if not gone:
        print("[repair --restart] 10s 后旧实例进程仍存在，放弃重启（请人工检查）")
        return 2
    if cdp_alive(p):
        print(f"[repair --restart] 端口 {p} 仍被监听（可能有残留子进程），放弃自动重启，请人工检查")
        return 2
    print(f"[repair --restart] 已终止 pid={a.confirm_pid} 且端口已释放；保活重启：spawn --yes")
    return _cmd_spawn(argparse.Namespace(yes=True))


def _cmd_pages(a) -> int:
    p = port()
    if not cdp_alive(p):
        print(f"[pages] CDP（127.0.0.1:{p}）不在线")
        return 2
    for t in _targets(p):
        print(f"  {t.get('type'):<6} {str(t.get('title', ''))[:40]:<40} {str(t.get('url', ''))[:70]}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="knock.py", description="豆包 CDP 敲门通道（wb-lead-collab）")
    ap.add_argument("--version", action="version", version=VERSION_LINE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("status", help="通道体检（不拉起）")
    p.set_defaults(fn=_cmd_status)
    p = sub.add_parser("pages", help="列出页面 targets")
    p.set_defaults(fn=_cmd_pages)
    p = sub.add_parser("probe", help="探测输入框/发送按钮 → doubao_selectors.json")
    p.set_defaults(fn=cmd_probe)
    p = sub.add_parser("send", help="送一条文本进豆包窗口（文件路径或直接文本；- 读 stdin）")
    p.add_argument("text_file", help="文本、文件路径，或 - （stdin）")
    p.add_argument("--nonce", action="store_true", help="首行自动加唯一 nonce（多轮协作防基线撞旧消息）")
    p.add_argument("--nonce-str", default="", help="指定 nonce 内容（如任务 ID）")
    p.add_argument("--chat", default="", help="会话标题关键词（fail-closed；或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（doubaowork://…/chat/<id>，精确匹配，优先于 --chat）")
    p.set_defaults(fn=_cmd_send)
    p = sub.add_parser("read", help="抓取豆包最新回复（--baseline 等新回复，--out 落盘）")
    p.add_argument("--chat", default="", help="会话标题关键词（fail-closed；或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--baseline", default="", help="基线文本（发送前抓取的旧回复；给出则阻塞等新回复）")
    p.add_argument("--stable", type=float, default=6.0, help="回复稳定窗口秒数（流式输出停止判定）")
    p.add_argument("--wait", type=float, default=300.0, help="等待新回复超时秒数")
    p.add_argument("--out", default="", help="回复保存路径")
    p.add_argument("--partial-ok", dest="partial_ok", action="store_true", help="超时截断的半截回复也接受（rc=0）")
    p.set_defaults(fn=_cmd_read)
    p = sub.add_parser("ping", help="只读页面状态机体检（STATE/会话/是否生成中；带 --chat 则校验会话归属）")
    p.add_argument("--chat", default="", help="会话标题关键词（fail-closed；或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.set_defaults(fn=_cmd_ping)
    p = sub.add_parser("reply", help="读当前/指定会话最后一条回复（状态机守卫；只读）")
    p.add_argument("--chat", default="", help="会话标题关键词（指定则校验会话归属）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--tail", type=int, default=2000, help="打印尾部字符数（默认 2000；0=全量）")
    p.add_argument("--out", default="", help="完整回复保存路径")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.set_defaults(fn=_cmd_reply)
    p = sub.add_parser("newchat", help="点「新工作任务」落到首页（home；可用 send_from_home 发首条）")
    p.add_argument("--timeout", type=float, default=15.0, help="等待确认秒数（默认 15）")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.set_defaults(fn=_cmd_newchat)
    p = sub.add_parser("chat", help="会话管理：list（列会话+页面状态机）/ switch（真实点击切会话）/ newchat（新工作任务）")
    p.add_argument("action", choices=["list", "switch", "newchat"], help="list / switch / newchat")
    p.add_argument("keyword", nargs="?", default="", help="switch 的目标会话标题关键词（或 --conv-id）")
    p.add_argument("--conv-id", default="", help="switch 的目标会话 id（精确匹配，优先于关键词）")
    p.add_argument("--exact", action="store_true", help="switch 时要求标题完全等于关键词（默认包含即可）")
    p.add_argument("--timeout", type=float, default=0, help="switch/newchat 等待确认秒数（switch 默认 12，newchat 默认 15）")
    p.add_argument("--tail", type=int, default=0, help="list 附带最后回复尾部字符块数（每块约 200 字）")
    p.add_argument("--json", dest="as_json", action="store_true", help="list 以 JSON 输出")
    p.set_defaults(fn=_cmd_chat)
    p = sub.add_parser("model", help="模型切换（get/list/set/auto；原子切+回读，独立 rc=7，日志 logs/model_switch.log）")
    p.add_argument("action", choices=["get", "list", "set", "auto"],
                   help="get=读当前模型；list=枚举菜单；set <名称>=切换；auto=自动选最低倍率")
    p.add_argument("name", nargs="?", default="", help="set 的目标模型名（支持唯一子串）")
    p.add_argument("--chat", default="", help="会话标题关键词（fail-closed；或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--verbose", action="store_true", help="list 时打印每项原始结构（调试/探测用）")
    p.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出结果（供程序读取）")
    p.add_argument("--allow-paid", dest="allow_paid", action="store_true",
                   help="允许切到超倍率阈值/读不到倍率的模型（默认拒绝）")
    p.add_argument("--max-rate", dest="max_rate", type=float, default=MODEL_DEFAULT_MAX_RATE,
                   help=f"允许的最高倍率（默认 {MODEL_DEFAULT_MAX_RATE}）")
    p.add_argument("--dry-run", dest="dry_run", action="store_true", help="auto 只排序不切换")
    p.add_argument("--unsafe-busy", dest="unsafe_busy", action="store_true", help="（仅人工）跳过 busy 拒绝")
    p.set_defaults(fn=_cmd_model)
    p = sub.add_parser("stop", help="中断豆包当前生成（JS click 优先 + 真实鼠标兜底）")
    p.add_argument("--chat", default="", help="会话标题关键词（或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--wait", type=float, default=15.0, help="等待停稳的最长秒数（默认 15）")
    p.set_defaults(fn=_cmd_stop)
    p = sub.add_parser("interrupt", help="中断当前生成后立即发送新文本（stop → send）")
    p.add_argument("text_file", help="文本、文件路径，或 - （stdin）")
    p.add_argument("--chat", default="", help="会话标题关键词（或环境变量 DAB_CHAT_TITLE）")
    p.add_argument("--conv-id", default="", help="会话 id（精确匹配，优先于 --chat）")
    p.add_argument("--wait", type=float, default=15.0, help="等待停稳的最长秒数（默认 15）")
    p.set_defaults(fn=_cmd_interrupt)
    p = sub.add_parser("converge", help="收敛为单实例（dry-run 打印计划；--yes 执行；--allow-main 允许终止普通主实例）")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--allow-main", dest="allow_main", action="store_true",
                   help="允许同时终止普通主实例（用户显式同意；否则主实例在跑时拒绝执行）")
    p.set_defaults(fn=_cmd_converge)
    p = sub.add_parser("spawn", help="【保活】另起带调试端口的第二实例（不动现有豆包）")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=_cmd_spawn)
    p = sub.add_parser("repair", help="通道修复（默认保活 spawn；--restart 才重启豆包）")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--restart", action="store_true", help="危险：按 PID 精准终止本技能拉起的实例（绝不碰普通豆包窗口）")
    p.add_argument("--confirm-pid", dest="confirm_pid", type=int, default=0, help="确认要终止的 PID（--restart 时必填）")
    p.set_defaults(fn=_cmd_repair)
    a = ap.parse_args(argv)
    try:
        return int(a.fn(a))
    except KeyboardInterrupt:
        print("\n[knock] 用户中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
