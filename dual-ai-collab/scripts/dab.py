#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dab.py —— 双智能体协同调度器（Doubao Agent Bridge）

定位：豆包（中枢）用一套「文件信箱 + 状态机 + 验收闸门」驱动 WorkBuddy / Loomy 等桌面
智能体干活；对话窗口只负责“敲门”，关键信息一律落盘。

典型用法：
  python dab.py init  D:\\协作\\评卷
  python dab.py send  D:\\协作\\评卷 --to workbuddy --title "32题双评" --brief brief.md --columns "密号,得分" --key 密号
  python dab.py push  D:\\协作\\评卷 T20261227-001 --live     # 把敲门语推送到对方窗口（干跑默认不发送）
  python dab.py wait  D:\\协作\\评卷 T20261227-001 --timeout 1800 --auto
  python dab.py verify D:\\协作\\评卷 T20261227-001
  python dab.py collect D:\\协作\\评卷 T20261227-001
  python dab.py compare D:\\协作\\评卷 T20261227-001 --key 密号 --value 得分 --threshold 2
  python dab.py status D:\\协作\\评卷

仅依赖 Python 标准库（psutil / requests 为可选增强）。
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import shutil
import socket
import struct
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
AGENT_LABEL = {"workbuddy": "WorkBuddy", "loomy": "Loomy"}
DEFAULT_AGENTS = ["workbuddy", "loomy"]
# v2 主动报告口：全局报告箱（bridge.py watch 默认监听它）；v4 起任务卡改用「工作区专用报告箱」防串台
REPORT_FILE = Path(__file__).resolve().parent / "报告箱" / "report.jsonl"
REPORT_PORT = 18765
# v3：任务卡里给智能体指一条“一行命令上报”的路子
BRIDGE_PATH = Path(__file__).resolve().parent / "bridge.py"


def ws_report_file(ws) -> Path:
    """v4：工作区专用报告箱（每个 ws 各有各的，任务号相同也不会串台）。"""
    return Path(ws) / "报告箱" / "report.jsonl"


# ----------------------------------------------------------------------------- 基础工具
class DabError(Exception):
    pass


def now() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def label(agent: str) -> str:
    return AGENT_LABEL.get(agent, agent)


def ws_root(ws: str) -> Path:
    return Path(ws).expanduser().resolve()


def state_path(ws: str) -> Path:
    return ws_root(ws) / "state.json"


def _atomic_write_text(p: Path, text: str) -> None:
    """v4.3（G-8）：原子写文本文件——同目录临时文件 → flush+fsync → os.replace 覆盖。
    中途崩溃/断电时原文件保持完整，不会留下半截 JSON。"""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, p)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def load_state(ws: str) -> dict:
    sp = state_path(ws)
    if not sp.exists():
        raise DabError(f"工作区尚未初始化：{sp}（先运行 dab.py init <工作区>）")
    try:
        st = json.loads(sp.read_text(encoding="utf-8"))
        if not isinstance(st, dict) or not isinstance(st.get("tasks"), dict):
            raise ValueError("缺少 tasks 字段或结构不对")
        return st
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, OSError) as e:  # noqa: PERF203
        # v4.3（G-8）：损坏时给可读报错（不再裸抛 JSONDecodeError 让所有命令 traceback）
        raise DabError(
            f"state.json 损坏或不可读：{sp}（{type(e).__name__}: {e}）；"
            f"可用最近一次保存留下的备份恢复：把 {sp.with_name('state.json.bak')} 复制为 state.json 后重试"
        )


def save_state(ws: str, st: dict) -> None:
    """v4.3（G-8）：原子写 + 保留上一版 state.json.bak 便于恢复。
    v4.4（M-1r）：.bak 也改为“临时文件 + os.replace”，避免备份本身可能是半截。"""
    sp = state_path(ws)
    try:
        if sp.exists():
            bak = sp.with_name("state.json.bak")
            tmp = bak.with_name(f"state.json.bak.tmp.{os.getpid()}")
            try:
                shutil.copyfile(sp, tmp)
                os.replace(tmp, bak)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    except OSError:
        pass
    _atomic_write_text(sp, json.dumps(st, ensure_ascii=False, indent=2))


# ----------------------------------------------------------------------------- v4.5 跨进程状态锁
_NO_SAVE = object()   # update_state 回调返回它表示“本次只读、无需写回”


@contextlib.contextmanager
def _state_lock(ws: Path, timeout: float = 10.0):
    """v4.5（P-1）：工作区级别的跨进程互斥锁（Windows msvcrt.locking / 其他平台 fcntl.flock）。
    锁文件 <ws>/state.json.lock；拿不到锁最多等 timeout 秒，超时抛可读 DabError（不挂死）。"""
    ws = Path(ws)
    lp = ws / "state.json.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    f = open(lp, "a+b")
    got = False
    deadline = time.time() + timeout
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt  # type: ignore
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl  # type: ignore
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.time() >= deadline:
                    raise DabError(
                        f"获取工作区状态锁超时（{timeout:.0f} 秒）：{lp}；可能有另一个 dab 命令正在运行，"
                        "请稍后重试；进程异常退出时操作系统会自动释放该锁，无需手动删除 state.json.lock")
                time.sleep(0.05)
        yield
    finally:
        try:
            if got:
                if os.name == "nt":
                    import msvcrt  # type: ignore
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl  # type: ignore
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            f.close()
        except OSError:
            pass


def update_state(ws, fn):
    """v4.5（P-1）：锁内完成「重读最新 state → fn(st) 改 → 原子写回」。
    fn 返回 _NO_SAVE 表示不写；返回其它值则由 update_state 原样返回给调用方。
    所有改 state 的代码都走这里，消除“读-改-写”并发丢更新。"""
    ws = ws_root(str(ws))
    with _state_lock(ws):
        st = load_state(str(ws))
        out = fn(st)
        if out is not _NO_SAVE:
            save_state(str(ws), st)
        return out


def audit(ws: str, **kw) -> None:
    p = ws_root(ws) / "logs" / "audit.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": iso(), **kw}, ensure_ascii=False) + "\n")


def log_event(ws: str, st: dict, tid: str, event: str, note: str = "") -> None:
    """v4.3（G-8）：不再把调用方手里的旧 st 整体写回（长操作期间用户 abort/revise 会被旧 state 抹掉）——
    一律重新读最新 state，只给目标任务追加一条 history 再原子写回。事件本身要改状态的请直接改 + save_state。
    v4.5（P-1）：读-追加-写全程在跨进程锁内。"""
    def _append(fresh: dict):
        if tid in fresh.get("tasks", {}):
            fresh["tasks"][tid].setdefault("history", []).append({"ts": iso(), "event": event, "note": note})
            return None
        return _NO_SAVE

    update_state(ws, _append)
    audit(ws, tid=tid, event=event, note=note)


def get_task(st: dict, tid: str) -> dict:
    if tid not in st["tasks"]:
        raise DabError(f"找不到任务 {tid}（现有：{', '.join(st['tasks']) or '无'}）")
    return st["tasks"][tid]


def next_tid(st: dict) -> str:
    day = now().strftime("%Y%m%d")
    n = 0
    for tid in st["tasks"]:
        m = re.match(r"T(\d{8})-(\d+)$", tid)
        if m and m.group(1) == day:
            n = max(n, int(m.group(2)))
    return f"T{day}-{n + 1:03d}"


def _decode_csv_bytes(raw: bytes):
    """v4.2：把结果 CSV 字节解码成文本，返回 (text, 编码名)。UTF-16 BOM → utf-16；否则 utf-8-sig → 失败回退 gb18030。
    都解不出来时抛 UnicodeDecodeError（由 verify/collect 调用方兜底）。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    try:
        return raw.decode("utf-8-sig"), "utf-8-sig"
    except UnicodeDecodeError:
        return raw.decode("gb18030"), "gb18030"   # 中文 Windows 上 Excel/PowerShell 导出的常见编码


def read_csv_rows(p: Path):
    """读结果 CSV（v4.1：兼容 UTF-8 / UTF-8 BOM / UTF-16 BOM / GB18030）。
    返回 (header, rows)；空文件返回 (None, [])；编码无法识别时抛 UnicodeDecodeError（由 verify 转成退回问题）。"""
    text, _enc = _decode_csv_bytes(p.read_bytes())
    rows = [r for r in csv.reader(io.StringIO(text, newline="")) if any(c.strip() for c in r)]
    if not rows:
        return None, []
    return [c.strip() for c in rows[0]], rows[1:]


# ----------------------------------------------------------------------------- init
def cmd_init(a) -> int:
    ws = ws_root(a.ws)
    existed = (ws / "state.json").exists()
    for d in ("tasks", "shared", "logs", "报告箱"):
        (ws / d).mkdir(parents=True, exist_ok=True)
    for ag in DEFAULT_AGENTS:
        for d in ("inbox", "outbox"):
            (ws / d / ag).mkdir(parents=True, exist_ok=True)
    if not existed:
        save_state(ws, {
            "schema": 1,
            "name": ws.name,
            "created_at": iso(),
            "agents": DEFAULT_AGENTS,
            "tasks": {},
        })
    st = load_state(ws)
    print(f"[init] 工作区：{ws}")
    print(f"  状态：{'已存在，未改动已有数据' if existed else '新建完成'}；任务数 {len(st['tasks'])}")
    print("  目录：tasks/（任务卡） inbox/<agent>/（派工单） outbox/<agent>/（产出+完成标记） shared/（归档与比对） logs/（审计日志） 报告箱/（本工作区专属进度报告）")
    return 0


# ----------------------------------------------------------------------------- send
CARD_TMPL = """# 任务卡 {tid}

| 项 | 内容 |
|---|---|
| 任务ID | {tid} |
| 派发给 | {label}（{agent}） |
| 创建时间 | {created} |
| 截止时间 | {deadline} |
| 优先级 | {priority} |

## 一、任务内容
{brief}

## 二、硬性产出（缺一不算完成）
1. **结果文件**：`{out_abs}`
   - UTF-8 编码的 CSV（首行为表头）
   - 表头必须包含：{columns}
   - 数据行数不少于 {min_rows} 行；主键列「{key}」不得为空、不得重复
2. **完成标记**：`{done_abs}`（JSON，UTF-8）
   `{{"task": "{tid}", "agent": "{agent}", "status": "ok", "rows": <结果文件数据行数>, "notes": "..."}}`
   - 无法完成时：`status` 改为 `"blocked"`，并在 `notes` 里写清卡在哪一步、需要什么支持
3. 产出写完后不要再改；被豆包退回时，按 `tasks/{tid}_退回单_*.md` 修改并重写 DONE 文件

## 三、禁止事项
- 只写上面两个文件；不要改动工作区里其他文件，也不要动任何输入文件（只读）
- 不要把结果只回复在对话里而不落盘——**没有文件即视为未完成**

## 四、进度报告（开工必须先报一条；豆包靠它确认你真的开工了）
**开工第一件事**：报一条 pct=0 的报告；之后每个阶段（read 读输入 / parse 解析 / write 写结果 / verify 自检 / 完成）各报一条。两种方式任选其一：
1. 往**本任务专用报告箱**追加一行 JSON（UTF-8，**追加**，一行一条，不要覆盖已有内容）：
   - 文件：`{report_abs}`（这个文件只归本任务用，不要写到别的报告文件里）
   - 格式：`{{"agent": "{agent}", "task": "{tid}", "pct": <0-100 的整数>, "stage": "read|parse|write|verify", "text": "一句话进展或卡点"}}`
   - 开工那条 pct 写 0、stage 写 read，text 写你打算怎么做（一句话）
2. 或直接运行一行命令（等价于方式 1，推荐）：
   `python "{bridge_abs}" report {agent} "开工：<一句话计划>" --task {tid} --pct 0 --stage read --ws "{ws_abs}"`
   （**首选方式 2 的命令行**。HTTP 仅作可选，且有前置条件：豆包必须用 `bridge.py serve --ws "{ws_abs}"` 或 `--root <父目录>` 接管过本工作区；满足时 POST `http://127.0.0.1:{report_port}/report`，body 与方式 1 的 JSON 相同并带上 `"ws": "{ws_abs}"`。若 HTTP 返回 403（未接管），不要反复重试，直接改用方式 2 的命令行或方式 1 的文件追加；服务没开也直接用文件/命令）
- 只报关键节点，不要刷屏；卡住时 pct 保持当前值，text 写清卡在哪一步、缺什么（DONE 文件仍按第二节写 blocked）
- 豆包会边护航边读这个文件，你写的每一条都会被打出来（带阶段标签）
- 注：阶段报告用于豆包观察进度/发现停滞，**不是验收必需项**；验收只认第二节的结果文件与 DONE

## 五、回执
除了开工/进度报告，无需另外汇报；豆包按文件自动验收（`dab.py verify`）。回复完一轮但没有写出第二节的产物时，豆包会自动催办。
"""

KNOCK_TMPL = """【新任务 {tid}】{title}
1. 先完整读任务卡：{card_abs}
2. 按卡执行，产出写到卡里指定的路径
3. 完成后写 DONE 文件（格式见任务卡第二节）
4. 开工先报一条（见任务卡第四节）：往 {report_abs} 追加 pct=0 的 JSON，或运行 `python "{bridge_abs}" report {agent} "开工：…" --task {tid} --pct 0 --stage read --ws "{ws_abs}"`
截止：{deadline} ｜ 派单：豆包
"""


def cmd_send(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    agent = a.to.strip().lower()
    if agent not in DEFAULT_AGENTS:
        raise DabError(f"--to 只能是 {' / '.join(DEFAULT_AGENTS)}，收到 {a.to!r}")
    if a.brief == "-":
        brief = sys.stdin.read()
    else:
        bp = Path(a.brief)
        if not bp.exists():
            raise DabError(f"任务说明文件不存在：{bp}")
        brief = bp.read_text(encoding="utf-8")
    brief = brief.strip()
    if not brief:
        raise DabError("任务说明为空")

    cols = [c.strip() for c in a.columns.split(",") if c.strip()]
    if not cols:
        raise DabError("--columns 不能为空，例如 --columns \"密号,得分\"")
    key = (a.key or "").strip()
    if not key:
        raise DabError("--key 必须指定（主键列名，例如 密号）")
    if key not in cols:
        raise DabError(f"主键列「{key}」不在 columns {cols} 里")

    # v4.5（M-7）：取号 + 写任务卡/派工单 + 登记 state 整体放在同一把 _state_lock 内，
    # 并发 send 不会再出现“同 tid 后写者覆盖先到者任务卡”；冲突检查保留作断言
    with _state_lock(ws):
        st = load_state(ws)
        # v4.5（M-7）：revise 可传 _prefer_tid 指定新任务号；若被并发 send 抢先占用则退回 next_tid，
        # 并通过 a._result["tid"] 回传实际任务号（revise 据此修正 replaced_by，杜绝悬空指向）
        pre = getattr(a, "_prefer_tid", "") or ""
        if pre and pre not in st["tasks"]:
            tid = pre
        else:
            tid = next_tid(st)
        if tid in st["tasks"]:
            raise DabError(f"任务号冲突：{tid} 已被占用，请重试 send")
        rb = getattr(a, "_result", None)
        if isinstance(rb, dict):
            rb["tid"] = tid
        created = now()
        deadline = created + timedelta(minutes=a.deadline_min)

        for d in ("tasks", "inbox", "outbox"):
            (ws / d / agent).mkdir(parents=True, exist_ok=True)
        (ws / "报告箱").mkdir(parents=True, exist_ok=True)

        out_name = f"{tid}_{a.out}"
        done_name = f"{tid}_DONE.json"
        out_abs = ws / "outbox" / agent / out_name
        done_abs = ws / "outbox" / agent / done_name
        card_rel = f"tasks/{tid}.md"
        inbox_rel = f"inbox/{agent}/{tid}.md"

        card = CARD_TMPL.format(
            tid=tid, label=label(agent), agent=agent, created=iso(created),
            deadline=iso(deadline), priority=a.priority, brief=brief,
            out_abs=str(out_abs), done_abs=str(done_abs),
            columns="、".join(cols), min_rows=a.min_rows, key=key,
            report_abs=str(ws_report_file(ws)), report_port=REPORT_PORT, bridge_abs=str(BRIDGE_PATH),
            ws_abs=str(ws),
        )
        (ws / card_rel).write_text(card, encoding="utf-8")

        knock = KNOCK_TMPL.format(tid=tid, title=a.title, card_abs=str(ws / card_rel),
                                  deadline=iso(deadline), report_abs=str(ws_report_file(ws)),
                                  agent=agent, bridge_abs=str(BRIDGE_PATH), ws_abs=str(ws))
        (ws / inbox_rel).write_text(knock, encoding="utf-8")

        st["tasks"][tid] = {
            "id": tid,
            "title": a.title,
            "to": agent,
            "priority": a.priority,
            "created_at": iso(created),
            "deadline": iso(deadline),
            "status": "dispatched",
            "card": card_rel,
            "inbox": inbox_rel,
            "outputs": [{
                "name": out_name,
                "path": f"outbox/{agent}/{out_name}",
                "required_columns": cols,
                "min_rows": a.min_rows,
                "key": key,
            }],
            "done_file": f"outbox/{agent}/{done_name}",
            "attempts": 0,
            "history": [{"ts": iso(), "event": "dispatched", "note": a.note or ""}],
        }
        save_state(ws, st)
    audit(ws, tid=tid, event="dispatched", to=agent, title=a.title)

    print(f"[send] 已建任务 {tid} → {label(agent)}  截止 {iso(deadline)}")
    print(f"  任务卡：{ws / card_rel}")
    print(f"  派工单：{ws / inbox_rel}")
    print(f"  等产出：{out_abs}")
    print(f"  等标记：{done_abs}")
    print(f"  下一步：dab.py push {ws} {tid} --live   （或手动把派工单内容粘贴给对方）")
    return 0


# ----------------------------------------------------------------------------- push（敲门）
def _find_windows(keyword: str) -> list[dict]:
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as wt

    u = ctypes.windll.user32
    out: list[dict] = []
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def cb(h, _l):
        tb = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, tb, 256)
        if not tb.value:
            return True  # 没标题的多半是隐藏消息窗
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        pname = ""
        try:
            import psutil
            pname = psutil.Process(pid.value).name()
        except Exception:
            pass
        cb2 = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(h, cb2, 256)
        out.append({"hwnd": h, "pid": pid.value, "proc": pname, "title": tb.value,
                    "cls": cb2.value, "visible": bool(u.IsWindowVisible(h))})
        return True

    u.EnumWindows(CB(cb), 0)
    kw = keyword.lower()
    hits = [w for w in out if kw in w["proc"].lower() or kw in w["title"].lower()]
    hits.sort(key=lambda w: not w["visible"])
    return hits


# ---- 纯标准库迷你 WebSocket 客户端（用于 Loomy 的 CDP 9222 通道）
class _WS:
    def __init__(self, host: str, port: int, path: str, timeout: float = 8.0):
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
            chunk = self.s.recv(65536)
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
            ln = b1 & 0x7F
            masked = b1 & 0x80
            if ln == 126:
                ln = struct.unpack(">H", self._recv_n(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_n(8))[0]
            mk = self._recv_n(4) if masked else None
            payload = self._recv_n(ln)
            if mk:
                payload = bytes(b ^ mk[i % 4] for i, b in enumerate(payload))
            if opcode == 9:      # ping → pong
                self._frame(payload, 10)
                continue
            if opcode == 8:
                raise ConnectionError("WS 被关闭")
            data += payload
            if fin:
                return data.decode("utf-8", errors="replace")

    def send_text(self, text: str) -> None:
        self._frame(text.encode("utf-8"), 1)

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass


def _cdp_eval(ws_url: str, js: str, timeout: float = 8.0) -> str:
    m = re.match(r"ws://([^:/]+):(\d+)(/.*)$", ws_url)
    if not m:
        raise DabError(f"无法解析 CDP 地址：{ws_url}")
    w = _WS(m.group(1), int(m.group(2)), m.group(3), timeout)
    try:
        w.send_text(json.dumps({"id": 1, "method": "Runtime.evaluate",
                                "params": {"expression": js, "returnByValue": True, "awaitPromise": False}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(w.recv_text())
            if msg.get("id") == 1:
                r = msg.get("result", {}).get("result", {})
                if "value" in r:
                    return str(r["value"])
                return json.dumps(msg.get("result", {}), ensure_ascii=False)
        raise TimeoutError("CDP evaluate 超时")
    finally:
        w.close()


def _cdp_targets(port: int = 9222) -> list[dict]:
    try:
        import requests
    except Exception:
        return []
    try:
        r = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
        return r.json() if r.ok else []
    except Exception:
        return []


def _cdp_push(text: str, prefer: str = "", port: int = 9222) -> tuple[bool, str]:
    targets = [t for t in _cdp_targets(port) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    if not targets:
        return False, f"CDP 端口 {port} 不可达或无页面（Loomy 未开或未带调试端口）"
    t = targets[0]
    for tt in targets:
        if prefer and prefer.lower() in (str(tt.get("title", "")) + str(tt.get("url", ""))).lower():
            t = tt
            break
    ws_url = t["webSocketDebuggerUrl"]
    js_set = """
(() => {
  const ta = document.querySelector('textarea');
  if (!ta) return 'NO_TA';
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
  setter.call(ta, __MSG__);
  ta.dispatchEvent(new Event('input', {bubbles: true}));
  ta.focus();
  return 'SET len=' + ta.value.length;
})()
""".replace("__MSG__", json.dumps(text, ensure_ascii=False))
    r1 = _cdp_eval(ws_url, js_set)
    if not r1.startswith("SET"):
        return False, f"CDP 写入输入框失败：{r1}"
    js_send = """
(() => {
  const btn = [...document.querySelectorAll('button')].find(b => {
    const n = (b.getAttribute('aria-label') || b.title || b.innerText || '').trim();
    return n === '发送' || n === 'Send' || n === '提交';
  });
  if (!btn) return 'NO_BTN';
  btn.click();
  return 'SEND_CLICKED';
})()
"""
    r2 = _cdp_eval(ws_url, js_send)
    if r2 != "SEND_CLICKED":
        return False, f"找发送按钮失败：{r2}（文字已填入输入框，可手动点发送）"
    time.sleep(0.8)
    left = _cdp_eval(ws_url, "(document.querySelector('textarea')||{value:''}).value.length")
    return True, f"CDP 已发送（标题：{t.get('title', '')}；输入框残留 {left} 字）"


def _set_clipboard_text(text: str) -> None:
    if os.name != "nt":
        raise DabError("剪贴板仅支持 Windows")
    import ctypes
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    k.GlobalAlloc.restype = ctypes.c_void_p
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalLock.argtypes = [ctypes.c_void_p]
    k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = (text + "\0").encode("utf-16-le")
    for _ in range(15):
        if u.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        raise DabError("剪贴板被占用，无法写入")
    try:
        u.EmptyClipboard()
        h = k.GlobalAlloc(0x0002, len(data))
        p = k.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        k.GlobalUnlock(h)
        u.SetClipboardData(13, h)  # CF_UNICODETEXT
    finally:
        u.CloseClipboard()


def _keyboard_push(hwnd: int, text: str) -> tuple[bool, str]:
    import ctypes
    u = ctypes.windll.user32
    u.ShowWindow(hwnd, 9)  # SW_RESTORE
    u.SetForegroundWindow(hwnd)
    time.sleep(0.6)
    _set_clipboard_text(text)
    VK_CONTROL, VK_V, VK_RETURN = 0x11, 0x56, 0x0D
    u.keybd_event(VK_CONTROL, 0, 0, 0)
    time.sleep(0.05)
    u.keybd_event(VK_V, 0, 0, 0)
    time.sleep(0.05)
    u.keybd_event(VK_V, 0, 2, 0)
    u.keybd_event(VK_CONTROL, 0, 2, 0)
    time.sleep(0.8)   # 等粘贴完成
    u.keybd_event(VK_RETURN, 0, 0, 0)
    time.sleep(0.05)
    u.keybd_event(VK_RETURN, 0, 2, 0)
    time.sleep(0.5)
    return True, "已聚焦窗口 → 粘贴 → 回车（请目视确认对方已收到）"


def _shot_window(hwnd: int, out_png: Path) -> bool:
    try:
        import ctypes
        import ctypes.wintypes as wt
        from PIL import ImageGrab

        u = ctypes.windll.user32
        r = wt.RECT()
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r))  # DWMWA_EXTENDED_FRAME_BOUNDS
        box = (r.left, r.top, r.right, r.bottom)
        if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
            return False
        out_png.parent.mkdir(parents=True, exist_ok=True)
        ImageGrab.grab(bbox=box).save(out_png)
        return True
    except Exception:
        return False


def cmd_push(a) -> int:
    ws = ws_root(a.ws)
    quiet = bool(getattr(a, "quiet", False))   # v4.3（J-3）：run 忙等轮询传 quiet=True，每轮只由 run 打一行等待提示
    st = load_state(ws)
    t = get_task(st, a.tid)
    agent = t["to"]
    if agent not in DEFAULT_AGENTS:
        raise DabError(f"任务 {a.tid} 的派发对象「{agent}」不认识（只支持 {' / '.join(DEFAULT_AGENTS)}）；请作废后重新 send")
    msg = (ws / t["inbox"]).read_text(encoding="utf-8").strip()
    if not quiet:
        print(f"[push] {a.tid} → {label(agent)}")
        print("  —— 敲门语 ——")
        for line in msg.splitlines():
            print("   " + line)
        print("  —— 以上 ——")

    # 后台通道：bridge.py（CDP 9223 WorkBuddy / 9222 Loomy）
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import bridge  # type: ignore
    except Exception as e:  # noqa: BLE001
        print(f"[失败] 载入后台通道 bridge.py 失败：{e}")
        return 2

    st_ch = bridge.check(agent)
    if not quiet or not st_ch["ok"]:
        print(f"[通道] {label(agent)}：{'可用' if st_ch['ok'] else '不可用'} — {st_ch['detail']}")
    if not st_ch["ok"]:
        if not a.live:
            # v4.1（G-5）：干跑只探测，不自动拉起——WorkBuddy 是单实例锁，拉起=杀旧进程重启，会打断它正在跑的任务
            print("[干跑] 通道不可用，干跑不自动拉起（要拉起请加 --live，或先跑 bridge.py status）")
            print("  请手动把上面敲门语粘进对方窗口，或检查对方是否停在登录页。")
            return 2
        # 端口没开就尝试带调试端口拉起
        ok_up, why = bridge.ensure_agent(agent)
        print(f"[通道] 自动拉起：{'成功' if ok_up else '失败'} — {why}")
        st_ch = bridge.check(agent)
        print(f"[通道] 复检：{'可用' if st_ch['ok'] else '不可用'} — {st_ch['detail']}")
    if not st_ch["ok"]:
        print("  请手动把上面敲门语粘进对方窗口，或检查对方是否停在登录页。")
        return 2
    if not a.live:
        print("[干跑] 未实际发送（加 --live 才真正推送）")
        return 0
    # v4.3（G-8）：发送前重读 state——通道准备（ensure_agent）期间任务若被作废，不再把旧派工单发出去
    st_now = load_state(ws)
    if st_now["tasks"].get(a.tid, {}).get("status") == "aborted":
        print(f"[push] {a.tid} 已在推送期间被作废 → 不再发送旧派工单")
        return 2
    if not getattr(a, "force", False):
        try:
            st_busy = bridge.get_state(agent)
            if st_busy.get("busy"):
                if not quiet:
                    print(f"[push] 对方正在生成中（busy=True），这条派工单没有发出，避免塞进正在生成的对话。")
                    print(f"  处理：先 python bridge.py stop {agent} 停手，或等它跑完；确要硬塞加 --force")
                return 3
        except Exception as e:  # noqa: BLE001
            # v4.4（J-4/Gate4）：查不到忙闲不再默认放行——夜间生成中 CDP 求值超时若照发，会把敲门语塞进正在生成的对话
            # v4.5（J-4r）：返回独立码 8（无法确认忙闲），与 3（对方真忙/超截止）区分；quiet 下由调用方（run）统一打一行
            if not quiet:
                print(f"[push] 查对方忙闲失败：{e}")
                print("[push] 无法确认对方忙闲，已拒发（避免塞进正在生成的对话）；稍后重试，确要硬发请加 --force")
            return 8
    ok, detail = bridge.send_text(agent, msg)
    print(("[完成] " if ok else "[失败] ") + detail)
    log_event(ws, st, a.tid, "pushed" if ok else "push_failed", detail)
    return 0 if ok else 2


# ----------------------------------------------------------------------------- abort / revise（v2.1：任务中途立即改目标）
def _abort_task(ws: Path, st: dict, t: dict, reason: str, replaced_by: str = "") -> None:
    """v4.5（P-1）：作废在跨进程锁内重读后落盘（不再拿调用方旧 st 整包回写）。"""
    tid = t["id"]
    ws = ws_root(str(ws))
    box: dict = {}

    def _fn(fresh: dict):
        ft = fresh["tasks"].get(tid)
        if ft is None:
            raise DabError(f"找不到任务 {tid}（可能已被另一进程处理）")
        if ft["status"] == "collected":
            raise DabError(f"{tid} 已归档，不能作废")
        ft["status"] = "aborted"
        if replaced_by:
            ft["replaced_by"] = replaced_by
        note = reason + (f"（改按 {replaced_by} 执行）" if replaced_by else "")
        ft["history"].append({"ts": iso(), "event": "aborted", "note": note})
        box["t"] = json.loads(json.dumps(ft, ensure_ascii=False))
        return None

    update_state(ws, _fn)
    t.clear()
    t.update(box["t"])
    audit(str(ws), tid=tid, event="aborted", note=reason, replaced_by=replaced_by or None)
    notice = ws / "tasks" / f"{tid}_作废通知.md"
    notice.write_text(
        f"# 任务作废通知：{tid}\n\n"
        f"- 原任务：{tid}（{t['title']}），派给 {label(t['to'])}\n"
        f"- 作废时间：{iso()}\n"
        f"- 作废原因：{reason}\n"
        f"- 后续：{'改按新任务卡 ' + replaced_by + ' 执行' if replaced_by else '暂不重派'}\n"
        f"- 要求：立即停止该任务的全部工作；旧卡 tasks/{tid}.md 作废；已写出的 {tid}_* 产出不再验收、不得混入新任务\n",
        encoding="utf-8",
    )


def cmd_abort(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    t = get_task(st, a.tid)
    if t["status"] == "collected":
        raise DabError(f"{a.tid} 已归档，不能作废；直接 dab.py send 发新卡即可")
    if t["status"] == "aborted":
        print(f"[abort] {a.tid} 已经是作废状态")
        return 0
    reason = (a.reason or "").strip() or "人工作废"
    _abort_task(ws, st, t, reason)
    print(f"[abort] {a.tid} 已作废（{reason}）；作废通知：{ws / 'tasks' / (a.tid + '_作废通知.md')}")
    return 0


def cmd_revise(a) -> int:
    """任务中途改目标：作废旧任务 → 建新任务卡（注明原任务作废）→（--stop/--live）中断对方当前生成 →（--live）推送新派工单。"""
    ws = ws_root(a.ws)
    st = load_state(ws)
    old = get_task(st, a.tid)
    if old["status"] == "collected":
        raise DabError(f"{a.tid} 已归档，不能改派；直接 dab.py send 发新卡")
    if old["status"] == "aborted":
        raise DabError(f"{a.tid} 已经作废了，请对它的替代任务操作，或直接 dab.py send 发新卡")
    agent = old["to"]

    if a.brief == "-":
        brief = sys.stdin.read()
    else:
        bp = Path(a.brief)
        if not bp.exists():
            raise DabError(f"新任务说明文件不存在：{bp}")
        brief = bp.read_text(encoding="utf-8")
    brief = brief.strip()
    if not brief:
        raise DabError("新任务说明为空")
    reason = (a.reason or "").strip() or "任务目标变更"
    new_tid = next_tid(st)
    new_title = (a.title or "").strip() or (old["title"] + "·改")
    out0 = old["outputs"][0]
    prefix = a.tid + "_"
    out_suffix = out0["name"][len(prefix):] if out0["name"].startswith(prefix) else "result.csv"

    # 1) 旧任务立刻作废（先落盘：不管后面发没发出去，旧卡都不再有效）
    _abort_task(ws, st, old, reason, replaced_by=new_tid)
    print(f"[revise] 已作废 {a.tid}（原因：{reason}）→ 改按新任务 {new_tid}")

    # 2) 新任务说明：开头写清“旧任务作废，改按本卡”
    full_brief = (f"【任务变更】原任务 {a.tid}（{old['title']}）即刻作废，已开始的工作立即停手，改按本卡执行。\n"
                  f"变更原因：{reason}\n"
                  f"（旧任务 {a.tid} 的任何产出不再验收，本任务只认下面指定的新产出文件。）\n\n{brief}")
    chg_name_tid = new_tid   # v4.8（P2-6）：记录写变更说明时用的首选任务号
    chg = ws / "tasks" / f"{new_tid}_变更说明.md"
    chg.write_text(full_brief, encoding="utf-8")

    # 3) 建新任务卡 + 派工单（复用 send 的全部校验与状态登记）
    res_revise: dict = {}
    send_args = argparse.Namespace(
        ws=a.ws, to=agent, title=new_title, brief=str(chg),
        out=(a.out or out_suffix), columns=",".join(out0["required_columns"]), key=out0["key"],
        min_rows=(a.min_rows or out0["min_rows"]), deadline_min=(a.deadline_min or 240),
        priority=(a.priority or old.get("priority") or "普通"),
        note=f"替换 {a.tid}：{reason}", live=False,
        _prefer_tid=new_tid, _result=res_revise,
    )
    rc = cmd_send(send_args)
    if rc != 0:
        return rc
    actual_tid = res_revise.get("tid") or new_tid
    if actual_tid != new_tid:
        # M-7：并发抢号落败 → 旧任务 replaced_by 同步改成实际新任务号，作废通知也重写
        def _fix_replaced(fresh: dict):
            fo = fresh["tasks"].get(a.tid)
            if fo is not None:
                fo["replaced_by"] = actual_tid
                for h in reversed(fo.get("history", [])):
                    if h.get("event") == "aborted":
                        h["note"] = f"{reason}（改按 {actual_tid} 执行）"
                        break
            return None
        update_state(ws, _fix_replaced)
        new_tid = actual_tid
        # v4.8（P2-6）：并发抢号落败时，变更说明文件改挂实际任务号，避免文件与任务号错位/被覆盖
        old_chg = ws / "tasks" / f"{chg_name_tid}_变更说明.md"
        new_chg = ws / "tasks" / f"{actual_tid}_变更说明.md"
        if old_chg.exists() and old_chg != new_chg:
            try:
                os.replace(old_chg, new_chg)
            except Exception as e:  # noqa: BLE001
                print(f"[revise] 变更说明改名失败（不影响任务）：{e}")
        notice_p = ws / "tasks" / f"{a.tid}_作废通知.md"
        # 重写作废通知里的替换指向（按模板整份重写）
        notice_p.write_text(
            f"# 任务作废通知：{a.tid}\n\n"
            f"- 原任务：{a.tid}（{old['title']}），派给 {label(old['to'])}\n"
            f"- 作废时间：{iso()}\n"
            f"- 作废原因：{reason}\n"
            f"- 后续：改按新任务卡 {new_tid} 执行\n"
            f"- 要求：立即停止该任务的全部工作；旧卡 tasks/{a.tid}.md 作废；已写出的 {a.tid}_* 产出不再验收、不得混入新任务\n",
            encoding="utf-8")
    st2 = load_state(ws)
    nt = st2["tasks"][new_tid]

    # v4.5（P-1）：本次 revise 的“替换关系”在锁内重读后写入，不拿旧 st2 整包覆盖
    def _mark_replaces(fresh: dict):
        ft = fresh["tasks"].get(new_tid)
        if ft is None:
            raise DabError(f"找不到新任务 {new_tid}")
        ft["replaces"] = a.tid
        ft["history"].append({"ts": iso(), "event": "replaces", "note": f"替换作废任务 {a.tid}"})
        return None

    update_state(ws, _mark_replaces)
    nt = load_state(ws)["tasks"][new_tid]

    # 4) 派工单首行改成“任务变更·立即停手”，比普通新卡更醒目
    inbox_p = ws / nt["inbox"]
    knock = inbox_p.read_text(encoding="utf-8").strip()
    inbox_p.write_text(
        f"【任务变更·立即停手】原任务 {a.tid} 作废（{reason}），手头原任务立刻停手，改做新任务 {new_tid}：{new_title}\n" + knock,
        encoding="utf-8",
    )

    # 5) 停掉对方正在进行的生成（--stop 或 --live 时）
    if a.stop or a.live:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import bridge  # type: ignore
        except Exception as e:  # noqa: BLE001
            print(f"[stop] 载入 bridge.py 失败：{e}（请手动在对方窗口点停止）")
            return 2
        ok_s, det_s = bridge.stop_agent(agent, wait=15)
        print(("[stop] " if ok_s else "[stop·失败] ") + f"{label(agent)}：{det_s}")
        log_event(str(ws), load_state(ws), new_tid, "old_stopped" if ok_s else "stop_failed", det_s)

    # 6) 推送新派工单
    if a.live:
        return cmd_push(argparse.Namespace(ws=a.ws, tid=new_tid, live=True, force=getattr(a, "force", False)))
    print(f"下一步：dab.py push {ws} {new_tid} --live   （或重跑 dab.py revise {ws} {a.tid} … --live）")
    return 0


# ----------------------------------------------------------------------------- escort（v3 自动护航 / v4 修退回死循环 + blocked 升级 + 实时进度 + 卡住检测）
def _decode_report_text(raw: bytes) -> str:
    """v4.7（Gate3）：报告箱统一解码（UTF-16 BOM / UTF-8 BOM / 普通 UTF-8）。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace")
    return raw.decode("utf-8", "replace")


def _report_stage(r: dict) -> str:
    return str((r or {}).get("stage") or "").strip()


def _last_report_sig(reps: list[dict]):
    """v4.7（Gate3）：本任务报告进度指纹——(条数, 最后一条 ts, pct, stage)；任何新报告都会改变它。"""
    if not reps:
        return (0, "", None, "")
    lr = reps[-1]
    return (len(reps), str(lr.get("ts", "")), lr.get("pct"), _report_stage(lr))


def _task_reports(ws, tid: str) -> list[dict]:
    """v4：只读本工作区专用报告箱（<ws>/报告箱/report.jsonl），按任务号过滤。
    每个工作区各有各的报告箱 → 不同工作区任务号都叫 T…-001 也不会串台。
    v4.7（Gate3）：与 bridge.py 同一套解码规则（UTF-8 BOM / UTF-16 BOM 都能读），行首 BOM 清理。"""
    out = []
    try:
        p = ws_report_file(ws_root(str(ws)))
        if not p.exists():
            return []
        text = _decode_report_text(p.read_bytes())
        for line in text.splitlines():
            line = line.strip().lstrip("\ufeff").strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict) and str(rec.get("task", "")) == tid:
                out.append(rec)
    except Exception:
        pass
    return out


def _done_info(ws: Path, t: dict):
    """读 DONE 文件内容（不存在/坏 JSON 返回 None）。"""
    p = ws / t["done_file"]
    try:
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _done_sig(ws: Path, t: dict) -> str:
    """DONE 文件指纹（大小:修改时间ns:sha256 前 16 位）—— 判断退回后对方是否真的重写了 DONE。"""
    p = ws / t["done_file"]
    try:
        if not p.exists():
            return ""
        b = p.read_bytes()
        return f"{len(b)}:{p.stat().st_mtime_ns}:{hashlib.sha256(b).hexdigest()[:16]}"
    except Exception:
        return ""


def _escort_nudge(ws: Path, t: dict) -> str:
    outs = "\n".join(f"   - 结果文件：{ws / o['path']}" for o in t["outputs"])
    return ("【催办】任务 {tid}：你这一轮回复完了，但豆包还没看到任务卡第二节要求的产物：\n{outs}\n"
            "   - 完成标记：{done}\n"
            "请现在按任务卡写这两份文件（不要只在对话里回复）；若卡住了，把 DONE 的 status 写成 \"blocked\"，并在 notes 写清卡在哪一步、缺什么。"
            ).format(tid=t["id"], outs=outs, done=ws / t["done_file"])


def _escort_resume(ws: Path, t: dict) -> str:
    outs = "\n".join(f"   - 结果文件：{ws / o['path']}" for o in t["outputs"])
    return ("【续跑】任务 {tid}：你刚才那一轮被停手了，豆包还没看到任务卡第二节要求的产物：\n{outs}\n"
            "   - 完成标记：{done}\n"
            "请重新看任务卡，从停下的地方接着做（已经做完的部分不用重做），写出这两份文件后回复；"
            "若确实卡住，把 DONE 的 status 写成 \"blocked\"，并在 notes 写清卡在哪一步、缺什么。"
            ).format(tid=t["id"], outs=outs, done=ws / t["done_file"])


def cmd_escort(a) -> int:
    """自动护航（v4）：盯 WorkBuddy 每一轮回复结束 → 看 DONE 文件 → 有就自动验收+归档，没有就自动催办。
    v4 修正/增强：
      - 退回后旧 DONE 不再被当“新交卷”（_sync 用 DONE 指纹），【退回待返工】真的发得出去；
      - DONE status=blocked → 不催返工，直接升级（返回码 5）；
      - 实时播报本工作区报告箱里新写的进度报告（[进度] pct=…）；
      - 卡住检测：busy 且卡片 N 秒没变化 → 告警；--auto-stop 时自动停手并发【续跑】；
      - 临近超时（80%）/ 超过截止时间 各提醒一次。
    """
    ws = ws_root(a.ws)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import bridge  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise DabError(f"载入 bridge.py 失败：{e}")
    stuck_sec = float(getattr(a, "stuck_sec", 300.0) or 0)
    report_stale_sec = float(getattr(a, "report_stale_sec", 180.0) or 0)
    auto_stop = bool(getattr(a, "auto_stop", False))
    st = load_state(ws)
    t = get_task(st, a.tid)
    if t["status"] == "aborted":
        print(f"[escort] {t['id']} 已作废，无需护航")
        return 0
    if t["status"] in ("passed", "collected"):
        print(f"[escort] {t['id']} 已是「{STATUS_TEXT[t['status']]}」")
        return 0
    if t["status"] == "blocked":
        # v4.3（G-9）：blocked 是独立状态，不催办不护航；对方重写 DONE（指纹变了）后 _sync 才会放回待验收
        print(f"[escort] {t['id']} 已阻塞待人工（对方 notes：{str(t.get('blocked_notes', ''))[:140]}）→ 不催办；"
              f"处理好后让对方重写 DONE 再护航")
        return 5
    agent = t["to"]
    _sync(ws, st, t)
    if agent != "workbuddy":
        print(f"[escort] 自动护航目前只支持 WorkBuddy（结构化读回复）；{label(agent)} 请用 dab.py wait --auto")
        return 1
    base_id = ""
    # v4.1（S-1）：不论进来时是什么状态（含 done_pending_verify），都先记下“当前最后一张回复卡片 id”作为基线；
    # 否则退回待返工后，上一轮的旧“已完成”卡片会被当成“新回复”而误发一条【催办】。
    # v4.2（N-3）：读状态失败时，若 DONE 已就绪（done_pending_verify）仍走纯文件验收归档，不因 CDP 不可达而卡住；
    # v4.2（N-4）：只有“不忙且回复已就绪”的卡片才当基线；对方正在生成时把基线留空，完成后才能判为新回复去催办。
    try:
        ag_st = bridge.get_state("workbuddy")
    except Exception as e:  # noqa: BLE001
        print(f"[escort] 读 WorkBuddy 状态失败：{e}")
        if t["status"] == "done_pending_verify":
            print("[escort] 但 DONE 已就绪 → 先走纯文件验收（不需要读 WorkBuddy 卡片）", flush=True)
        else:
            return 2
    else:
        if not ag_st.get("busy") and bridge.wb_reply_ready(ag_st):
            base_id = bridge._wb_last_id(ag_st)
        print(f"[escort] 护航 {t['id']} → {label(agent)}：起始回复卡片 id={base_id or '无'}；每 {a.interval} 秒看一次，最长 {int(a.timeout)} 秒，最多催办 {a.max_nudges} 次", flush=True)

    seen: set[str] = set()
    nudges = 0
    t0 = time.time()
    reps_init = _task_reports(ws, a.tid)
    rep_seen = len(reps_init)
    if rep_seen:
        lr0 = reps_init[-1]
        print(f"[escort] 报告箱已有 {rep_seen} 条本任务进度报告（只播报新写的；最后 pct={lr0.get('pct')} 阶段={_report_stage(lr0) or '-'}）", flush=True)
    stuck_key = None
    stuck_since = 0.0
    stuck_warned = False
    # v4.7（Gate3）：报告停滞预警状态
    last_rep_key = _last_report_sig(reps_init)
    rep_since = time.time()
    rep_stale_warned = False
    last_page_key = None
    page_changed_flag = False
    prev_busy = False
    prev_reps_sig = _last_report_sig(reps_init)
    warned_time = False
    warned_deadline = False
    skip_next_nudge = False
    while time.time() - t0 < a.timeout:
        st = load_state(ws)
        t = get_task(st, a.tid)
        if t["status"] == "aborted":
            print("[escort] 任务已作废，退出")
            return 0
        _sync(ws, st, t)
        if t["status"] == "blocked":
            # v4.3（G-9）：blocked 独立状态，不催返工、不空转，直接升级请人工介入
            print(f"[escort] {a.tid} 已阻塞待人工（notes：{str(t.get('blocked_notes', ''))[:140]}）→ 不催办，退出，请人工介入", flush=True)
            return 5
        reps_now = _task_reports(ws, a.tid)
        if len(reps_now) < rep_seen:
            # v4.8（P2-4）：报告箱被截断/重写变少 → 重置已播报条数，后续从新文件继续播报
            print(f"[escort] 报告箱被重写（条数 {rep_seen}→{len(reps_now)}），后续按新内容播报", flush=True)
            rep_seen = len(reps_now)
        if len(reps_now) > rep_seen:
            for r in reps_now[rep_seen:]:
                pct = r.get("pct")
                stg = _report_stage(r)
                print(f"[escort] [进度] pct={pct if pct is not None else '-'}"
                      f"{(' 阶段=' + stg) if stg else ''} :: {str(r.get('text', ''))[:140]}", flush=True)
            rep_seen = len(reps_now)
        elif len(reps_now) == rep_seen and reps_now and _last_report_sig(reps_now) != prev_reps_sig:
            # v4.8（P2-4）：条数没变但最后一条被改写/改编码 → 也把最新一条播报出来
            lr = reps_now[-1]
            pct = lr.get("pct")
            stg = _report_stage(lr)
            print(f"[escort] [进度] 报告箱内容被改写｜pct={pct if pct is not None else '-'}"
                  f"{(' 阶段=' + stg) if stg else ''} :: {str(lr.get('text', ''))[:140]}", flush=True)
        prev_reps_sig = _last_report_sig(reps_now)
        # v4：blocked → 直接升级，不催返工
        di = _done_info(ws, t)
        blocked = bool(di and str(di.get("status", "")).lower() == "blocked")
        if t["status"] == "done_pending_verify":
            print(f"[escort] 看到 DONE 文件 → 开始验收 {a.tid}", flush=True)
            rc = cmd_verify(argparse.Namespace(ws=a.ws, tid=a.tid))
            if rc == 0:
                cmd_collect(argparse.Namespace(ws=a.ws, tid=a.tid))
                print(f"[escort] {a.tid} 验收通过并已归档", flush=True)
                return 0
            if rc == 5 or blocked:
                # v4.3（G-9）：verify 对 blocked 已置独立状态 blocked（不增 attempts、不出退回单）
                print(f"[escort] 对方报告 blocked（notes：{str(di.get('notes', ''))[:140]}）→ 不催返工，已升级，请人工介入", flush=True)
                return 5
            continue   # 验收不过 → returned（DONE 指纹已记下），下一轮走退回催办
        if t["status"] == "returned":
            if blocked:
                print(f"[escort] 对方此前报告 blocked（notes：{str(di.get('notes', ''))[:140]}）→ 不再催办，请人工介入", flush=True)
                return 5
            rkey = f"returned:{t.get('attempts')}"
            if rkey not in seen:
                if nudges >= a.max_nudges:
                    print("[escort] 催办次数已用完，退出（请看板/人工介入）")
                    return 4
                seen.add(rkey)
                rp = ws / "tasks" / (a.tid + f"_退回单_{t.get('attempts')}.md")
                msg = (f"【退回待返工】任务 {a.tid} 验收没通过（第 {t.get('attempts')} 次），退回单：{rp}\n"
                       f"任务卡：{ws / t.get('card', 'tasks/' + a.tid + '.md')}\n"
                       "请按退回单逐条改完，重新写 DONE 文件后回复。")
                ok, det = bridge.send_text("workbuddy", msg)
                nudges += 1
                print(f"[escort] 已发退回催办（第 {nudges}/{a.max_nudges} 次）：{'成功' if ok else '失败'} — {det}", flush=True)
                if not ok:
                    return 2
                time.sleep(a.interval)
                continue
        # 看有没有新的回复卡片（结构化）
        try:
            ag_st = bridge.get_state("workbuddy")
        except Exception as e:  # noqa: BLE001
            print(f"[escort] 读 WorkBuddy 状态出错（继续）：{e}")
            time.sleep(a.interval)
            continue
        last = ag_st.get("last") or {}
        rid = last.get("id") or ""
        # v4：卡住检测（busy 且卡片 id/状态/标题/正文长度长时间不变）
        # v4.7（Gate3）：卡住指纹纳入本任务报告进度（条数/最后 ts/pct/stage）——对方按阶段报了新报告就重置计时
        now_t = time.time()
        rep_key_now = _last_report_sig(reps_now)
        if rep_key_now != last_rep_key:
            last_rep_key = rep_key_now
            rep_since = now_t
            rep_stale_warned = False
            page_changed_flag = False
        if ag_st.get("busy"):
            if not prev_busy:
                # v4.8（P2-1）：空闲→忙 跳变：报告停滞计时从本轮 busy 开始重新算，避免长空闲后一开工就误报
                rep_since = now_t
                rep_stale_warned = False
                page_changed_flag = False
                last_page_key = None
            prev_busy = True
            page_key = (rid, last.get("status") or "", last.get("title") or "",
                        len(last.get("text") or ""), int(ag_st.get("len") or 0))
            if last_page_key is not None and page_key != last_page_key:
                page_changed_flag = True
            last_page_key = page_key
            key = (page_key, rep_key_now)
            if key != stuck_key:
                stuck_key, stuck_since, stuck_warned = key, now_t, False
            elif stuck_sec > 0 and not stuck_warned and (now_t - stuck_since) >= stuck_sec:
                stuck_warned = True
                lr_ = reps_now[-1] if reps_now else {}
                print(f"[escort] ⚠ 疑似卡住：WorkBuddy 已 busy {int(now_t - stuck_since)} 秒，回复卡片、页面内容和进度报告都没有变化"
                      f"（title={last.get('title') or '无'}，正文 {len(last.get('text') or '')} 字，页面 {int(ag_st.get('len') or 0)} 字，"
                      f"最后报告 pct={lr_.get('pct', '-')} 阶段={_report_stage(lr_) or '-'}）", flush=True)
                if auto_stop:
                    ok_s, det_s = bridge.stop_agent("workbuddy", wait=15)
                    print(f"[escort] --auto-stop：{'已停手' if ok_s else '停手失败'} — {det_s}", flush=True)
                    if ok_s:
                        if nudges >= a.max_nudges:
                            print("[escort] 催办次数已用完，退出（请人工介入）", flush=True)
                            return 4
                        ok_m, det_m = bridge.send_text("workbuddy", _escort_resume(ws, t))
                        nudges += 1
                        print(f"[escort] 已发续跑指令（第 {nudges}/{a.max_nudges} 次）：{'成功' if ok_m else '失败'} — {det_m}", flush=True)
                        if not ok_m:
                            return 2
                        skip_next_nudge = True
                        stuck_key = None
                        stuck_warned = False
            # v4.7（Gate3）：页面仍在变化但报告久无新增 → 只打一行“报告停滞”预警，不触发 auto-stop
            if (report_stale_sec > 0 and not rep_stale_warned and page_changed_flag
                    and (now_t - rep_since) >= report_stale_sec):
                rep_stale_warned = True
                lr_ = reps_now[-1] if reps_now else {}
                print(f"[escort] ⚠ 报告停滞：WorkBuddy 本轮 busy 已 {int(now_t - rep_since)} 秒无新报告"
                      f"（本轮 busy 期间页面曾有变化；最后 pct={lr_.get('pct', '-')} 阶段={_report_stage(lr_) or '-'}）→ 仅预警，不自动停手", flush=True)
        else:
            stuck_key, stuck_since, stuck_warned = None, 0.0, False
            last_page_key = None
            page_changed_flag = False
            prev_busy = False
            # v4.8（P2-1）：空闲期间不累计报告停滞时间
            rep_since = now_t
            rep_stale_warned = False
        if rid and rid != base_id and rid not in seen and bridge.wb_reply_ready(ag_st):
            seen.add(rid)
            title = last.get("title") or ""
            txt = last.get("text") or ""
            print(f"[escort] WorkBuddy 新回复结束（{title}，{len(txt)} 字）：{txt[:80]!r}", flush=True)
            st = load_state(ws)
            t = get_task(st, a.tid)
            _sync(ws, st, t)
            if t["status"] in ("done_pending_verify", "aborted"):
                continue
            if t["status"] == "blocked":
                print(f"[escort] {a.tid} 已阻塞待人工（notes：{str(t.get('blocked_notes', ''))[:140]}）→ 不催办，请人工介入", flush=True)
                return 5
            if skip_next_nudge:
                skip_next_nudge = False
                print("[escort] 这轮是响应续跑指令的回复，先不重复催办", flush=True)
            elif nudges >= a.max_nudges:
                print("[escort] 催办次数已用完仍没看到 DONE，退出（请人工介入）", flush=True)
                return 4
            else:
                ok, det = bridge.send_text("workbuddy", _escort_nudge(ws, t))
                nudges += 1
                print(f"[escort] 没看到任务产物 → 已发催办（第 {nudges}/{a.max_nudges} 次）：{'成功' if ok else '失败'} — {det}", flush=True)
                if not ok:
                    return 2
        # v4：超时 / 截止提醒（各一次）
        if not warned_time and (time.time() - t0) >= a.timeout * 0.8:
            warned_time = True
            print(f"[escort] 提醒：已过 {int(time.time() - t0)} 秒 / 最长 {int(a.timeout)} 秒，仍未验收通过（当前：{STATUS_TEXT.get(t['status'], t['status'])}）", flush=True)
        if not warned_deadline and now() > datetime.fromisoformat(t["deadline"]):
            warned_deadline = True
            print(f"[escort] 提醒：已超过任务截止时间 {t['deadline']}（仍未验收通过）", flush=True)
        time.sleep(a.interval)
    cur = STATUS_TEXT.get(load_state(ws)["tasks"][a.tid]["status"], "?")
    print(f"[escort] 超时 {int(a.timeout)} 秒仍未验收通过（当前：{cur}）")
    return 2


# ----------------------------------------------------------------------------- ack / status
def _sync_one(ws: Path, fresh: dict, tid: str):
    """v4.5（P-1）：必须在 _state_lock/update_state 的锁内调用；只改 fresh，返回新任务快照或 _NO_SAVE。"""
    ft = fresh["tasks"].get(tid)
    if ft is None:
        return _NO_SAVE
    if ft["status"] in ("dispatched", "acked", "returned", "blocked"):
        p = ws / ft["done_file"]
        if p.exists():
            if ft["status"] == "returned":
                old_sig = ft.get("returned_done_sig") or ""
                if old_sig and _done_sig(ws, ft) == old_sig:
                    return _NO_SAVE   # 还是退回时看过的那份旧 DONE，不算新交卷
            if ft["status"] == "blocked":
                # v4.3（G-9）：blocked 只在对方重写 DONE（指纹变化）后才回到待验收
                old_sig = ft.get("blocked_done_sig") or ""
                if old_sig and _done_sig(ws, ft) == old_sig:
                    return _NO_SAVE   # 还是被 blocked 的那份 DONE → 继续阻塞待人工
            ft["status"] = "done_pending_verify"
            ft["history"].append({"ts": iso(), "event": "done_detected", "note": "发现 DONE 文件"})
            return json.loads(json.dumps(ft, ensure_ascii=False))
    return _NO_SAVE


def _sync(ws: Path, st: dict, t: dict) -> None:
    """根据文件事实刷新状态（发件人侧自动感知）。
    v4：returned 状态只认“新的 DONE”——退回时把当时的 DONE 指纹记进 returned_done_sig，
    之后 DONE 没变就不准再升格回 done_pending_verify（否则 verify 失败 → returned → 又见旧 DONE
    → 再 verify 的死循环，退回催办永远发不出去）。对方重写了 DONE（内容/时间变了）才会重新进验收。
    v4.5（P-1）：锁内重读最新 state 再判再写——并发 abort 的结果不会被旧快照的 _sync 覆盖复活。"""
    ws = ws_root(str(ws))
    tid = t["id"]
    snap = update_state(ws, lambda fresh: _sync_one(ws, fresh, tid))
    if isinstance(snap, dict):
        t.clear()
        t.update(snap)
        audit(str(ws), tid=tid, event="done_detected")


def cmd_ack(a) -> int:
    ws = ws_root(a.ws)

    def _fn(fresh: dict):
        ft = fresh["tasks"].get(a.tid)
        if ft is None:
            return _NO_SAVE
        if ft["status"] == "dispatched":
            ft["status"] = "acked"
            # v4.3（G-8）：状态变更自己落盘（log_event 只追加 history，不再替调用方写状态）
            ft["history"].append({"ts": iso(), "event": "acked", "note": a.note or ""})
            return "acked"
        return "noop"

    res = update_state(ws, _fn)
    if res == "acked":
        audit(ws, tid=a.tid, event="acked", note=a.note or "")
    print(f"[ack] {a.tid} 状态：{load_state(ws)['tasks'][a.tid]['status']}")
    return 0


STATUS_TEXT = {
    "dispatched": "已派单",
    "acked": "已接单",
    "done_pending_verify": "已交卷待验收",
    "passed": "已验收",
    "returned": "已退回待返工",
    "blocked": "已阻塞待人工",
    "collected": "已归档",
    "aborted": "已作废",
}


def _deadline_text(t: dict) -> str:
    dl = datetime.fromisoformat(t["deadline"])
    delta = (dl - now()).total_seconds()
    if delta >= 0:
        return f"剩 {int(delta // 60)} 分"
    return f"超时 {int(-delta // 60)} 分"


def cmd_status(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    for t in st["tasks"].values():
        _sync(ws, st, t)
    if a.json:
        print(json.dumps(st["tasks"], ensure_ascii=False, indent=2))
        return 0
    if not st["tasks"]:
        print("[status] 暂无任务")
        return 0
    print(f"{'任务ID':<16}{'派给':<11}{'标题':<20}{'状态':<14}{'截止':<12}{'产出'}")
    for tid in sorted(st["tasks"]):
        t = st["tasks"][tid]
        has_out = all((ws / o["path"]).exists() for o in t["outputs"])
        title = t["title"] if len(t["title"]) <= 18 else t["title"][:17] + "…"
        print(f"{tid:<16}{label(t['to']):<11}{title:<20}{STATUS_TEXT.get(t['status'], t['status']):<14}"
              f"{_deadline_text(t):<12}{'有' if has_out else '无'}")
        if t["status"] == "blocked":
            print(f"{'':<16}↳ 阻塞说明：{str(t.get('blocked_notes', ''))[:80]}")
    return 0


# ----------------------------------------------------------------------------- wait
def cmd_wait(a) -> int:
    ws = ws_root(a.ws)
    t0 = time.time()
    while True:
        st = load_state(ws)
        t = get_task(st, a.tid)
        _sync(ws, st, t)
        if t["status"] == "done_pending_verify":
            print(f"[wait] {a.tid} 已交卷（用时 {int(time.time() - t0)} 秒）")
            break
        if t["status"] == "collected":
            # v4.2（N-2）：已归档就直接返回，--auto 也不能再触发 verify/collect（否则覆盖归档或副本删了崩）
            print(f"[wait] {a.tid} 已归档（collected），无需再等待/验收")
            return 0
        if t["status"] == "passed":
            print(f"[wait] {a.tid} 已经是「已验收」")
            break
        if t["status"] == "blocked":
            # v4.3（G-9）：blocked 独立状态 → 不再傻等到超时，直接返回 5（对方重写 DONE 后重跑 wait）
            print(f"[wait] {a.tid} 已阻塞待人工（{str(t.get('blocked_notes', ''))[:120]}）→ 不再等待，请人工介入")
            return 5
        if t["status"] == "aborted":
            rep = t.get("replaced_by")
            print(f"[wait] {a.tid} 已作废（{'改按 ' + rep + ' 执行' if rep else '人工作废'}），不再等待")
            return 0
        if now() > datetime.fromisoformat(t["deadline"]):
            print(f"[wait] {a.tid} 已超过截止时间 {t['deadline']}，仍未交卷。建议：催办 / 检查对方状态 / 重派。")
            return 3
        if time.time() - t0 > a.timeout:
            print(f"[wait] 等待超时（{a.timeout} 秒），{a.tid} 状态：{STATUS_TEXT.get(t['status'], t['status'])}")
            return 2
        time.sleep(a.interval)
    if a.auto:
        t_now = load_state(ws)["tasks"][a.tid]
        if t_now["status"] == "collected":
            return 0
        if t_now["status"] == "passed":
            # 已验收未归档：--auto 只补归档，不重跑 verify
            # v4.3（M-1）：归档前 outbox 被清理/移走时给可读报错并返回 2，不再 traceback 中断批处理
            try:
                return cmd_collect(argparse.Namespace(ws=a.ws, tid=a.tid))
            except (DabError, OSError) as e:
                print(f"[wait] 自动归档失败：{e}")
                return 2
        # v4.4（M-1r）：新交卷路径同 passed 分支——验收/归档失败（DabError/OSError）给可读报错并返回 2
        try:
            rc = cmd_verify(argparse.Namespace(ws=a.ws, tid=a.tid))
            if rc == 0:
                cmd_collect(argparse.Namespace(ws=a.ws, tid=a.tid))
            return rc   # v4.1（G-7）：自动验收不过（rc=1）要如实返回，不再固定返回 0
        except (DabError, OSError) as e:
            print(f"[wait] 自动验收/归档失败：{e}")
            return 2
    return 0


# ----------------------------------------------------------------------------- verify
def cmd_verify(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    t = get_task(st, a.tid)
    if t["status"] == "aborted":
        rep = t.get("replaced_by")
        print(f"[verify] {a.tid} 已作废，不再验收；{'请验收替代任务 ' + rep if rep else '该任务未重派'}")
        return 1
    if t["status"] == "collected":
        print(f"[verify] {a.tid} 已归档（collected），无需重验；要重评请另派新任务")
        return 0
    problems: list[str] = []
    ok_lines: list[str] = []
    info: dict = {}

    done_p = ws / t["done_file"]
    done = None
    if not done_p.exists():
        problems.append(f"缺少完成标记文件：{done_p}")
    else:
        try:
            done = json.loads(done_p.read_text(encoding="utf-8-sig"))
        except Exception as e:  # noqa: BLE001
            problems.append(f"完成标记不是合法 JSON：{e}")
    if isinstance(done, dict):
        if str(done.get("task", "")) != a.tid:
            problems.append(f"DONE 里的 task={done.get('task')!r} 与 {a.tid} 不一致（可能串单）")
        if str(done.get("agent", "")).strip().lower() != t["to"]:
            problems.append(f"DONE 里的 agent={done.get('agent')!r} 与派发对象 {t['to']} 不一致")
        if str(done.get("status", "")).lower() == "blocked":
            problems.append(f"对方报告无法完成（blocked）：{done.get('notes', '')}")
        elif str(done.get("status", "")).lower() != "ok":
            problems.append(f"DONE status 应为 ok，实际 {done.get('status')!r}")

    rows_actual = None
    for o in t["outputs"]:
        p = ws / o["path"]
        if not p.exists():
            problems.append(f"结果文件不存在：{p}")
            continue
        if p.stat().st_size == 0:
            problems.append(f"结果文件是空文件：{p}")
            continue
        try:
            header, data = read_csv_rows(p)
        except (UnicodeDecodeError, csv.Error, OSError) as e:  # noqa: PERF203
            problems.append(f"结果文件编码/格式无法解析（需 UTF-8 CSV）：{p.name} — {type(e).__name__}: {e}")
            continue
        if header is None:
            problems.append(f"结果文件没有任何内容：{p.name}")
            continue
        if len(set(header)) != len(header):
            problems.append(f"表头有重复列：{header}")
        miss = [c for c in o["required_columns"] if c not in header]
        if miss:
            problems.append(f"表头缺少必需列：{miss}；实际表头：{header}")
        else:
            if len(data) < o["min_rows"]:
                problems.append(f"数据行数 {len(data)} 少于要求 {o['min_rows']}")
            key_i = header.index(o["key"]) if o["key"] in header else -1
            if key_i >= 0:
                seen, dup, empty, badw = set(), [], 0, 0
                for r in data:
                    if len(r) != len(header):
                        badw += 1
                        continue
                    k = r[key_i].strip()
                    if not k:
                        empty += 1
                        continue
                    if k in seen:
                        dup.append(k)
                    seen.add(k)
                if empty:
                    problems.append(f"主键列「{o['key']}」有 {empty} 行为空")
                if dup:
                    problems.append(f"主键列「{o['key']}」有重复：{dup[:8]}")
                if badw:
                    problems.append(f"有 {badw} 行列数与表头（{len(header)} 列）不一致")
            rows_actual = len(data)
            ok_lines.append(f"结果文件 {p.name}：{len(data)} 行数据，表头齐全，主键「{o['key']}」唯一性已查")

    if isinstance(done, dict) and done.get("rows") is not None and rows_actual is not None:
        try:
            if int(done["rows"]) != rows_actual:
                problems.append(f"DONE 里 rows={done['rows']} 与实际数据行数 {rows_actual} 不一致")
        except Exception:  # noqa: BLE001
            problems.append(f"DONE 里 rows 不是整数：{done['rows']!r}")
    if isinstance(done, dict) and rows_actual is not None and done.get("rows") is None:
        ok_lines.append("DONE 未填 rows，已跳过行数比对")

    reps = _task_reports(ws, a.tid)
    if reps:
        lr = reps[-1]
        ok_lines.append(f"进度报告：收到 {len(reps)} 条（最后 pct={lr.get('pct')}"
                        f"{(' 阶段=' + _report_stage(lr)) if _report_stage(lr) else ''}：{str(lr.get('text', ''))[:40]}）")

    print(f"[验收] {a.tid}（{label(t['to'])}）")
    for s in ok_lines:
        print("  [通过] " + s)
    if not reps:
        print("  [提示] 本工作区报告箱里没找到该任务的进度报告（任务卡第四节要求开工先报 pct=0）")
    is_blocked = isinstance(done, dict) and str(done.get("status", "")).lower() == "blocked"
    if problems:
        print("  [问题] 共 %d 项：" % len(problems))
        for i, s in enumerate(problems, 1):
            print(f"    {i}. {s}")
        # v4.3（G-8）：落盘前重读最新 state——验收期间任务若被作废/归档，不拿旧 st 回写覆盖
        # v4.5（P-1）：重读+判断+写回全程在跨进程锁内完成（update_state）
        box: dict = {}

        def _finish_problems(fresh: dict):
            ft = get_task(fresh, a.tid)
            if ft["status"] == "aborted":
                box["action"] = "aborted"
                return _NO_SAVE
            if ft["status"] == "collected":
                box["action"] = "collected"
                return _NO_SAVE
            if is_blocked:
                # v4.3（G-9）：blocked 独立状态——不出退回单、不增 attempts、不催返工，直接升级
                ft["status"] = "blocked"
                ft["blocked_notes"] = str(done.get("notes", ""))[:300]
                ft["blocked_done_sig"] = _done_sig(ws, ft)
                ft.pop("returned_done_sig", None)
                ft["history"].append({"ts": iso(), "event": "blocked", "note": ft["blocked_notes"]})
                box["action"] = "blocked"
                box["notes"] = ft["blocked_notes"]
                box["to"] = ft["to"]
                return None
            ft["attempts"] = int(ft.get("attempts", 0)) + 1
            ft["status"] = "returned"
            # v4：记下这次退回时看过的 DONE 指纹 → 对方没重写 DONE 前不会再被 _sync 当“新交卷”
            ft["returned_done_sig"] = _done_sig(ws, ft)
            ft.pop("blocked_notes", None)
            ft.pop("blocked_done_sig", None)
            ft["history"].append({"ts": iso(), "event": "returned", "note": "; ".join(problems)[:500]})
            box["action"] = "returned"
            box["attempts"] = ft["attempts"]
            return None

        update_state(ws, _finish_problems)
        if box.get("action") == "aborted":
            print(f"  结论：{a.tid} 在验收期间已被作废 → 放弃本次验收结果，不落盘")
            return 1
        if box.get("action") == "collected":
            print(f"  结论：{a.tid} 已归档 → 忽略本次验收结果")
            return 0
        if box.get("action") == "blocked":
            audit(str(ws), tid=a.tid, event="blocked", problems=problems, notes=box["notes"])
            bp = ws / "tasks" / f"{a.tid}_阻塞说明.md"
            bp.write_text("\n".join([
                f"# 阻塞说明 {a.tid}", "",
                f"- 报告方：{label(box['to'])}", f"- 时间：{iso()}",
                f"- 对方说明：{done.get('notes', '')}（status=blocked）", "",
                "## 验收时看到的问题", "",
                *[f"{i}. {s}" for i, s in enumerate(problems, 1)], "",
                "## 后续怎么办", "",
                "- 任务已标记「已阻塞待人工」：不会自动催办、不计退回次数（attempts 不变）。",
                "- 补齐缺的东西后，让对方重写 DONE（status=ok）并回复，再跑 dab.py verify / escort 即可继续验收。", ""]),
                encoding="utf-8")
            print(f"  结论：对方报告无法完成（blocked）→ 已标记「已阻塞待人工」，不催返工、不计退回次数。阻塞说明：{bp}")
            print("  处理：人工补齐缺的东西后让对方重写 DONE（status=ok）再验收；escort / run / wait 遇到 blocked 会直接返回 5 升级。")
            return 5
        audit(str(ws), tid=a.tid, event="returned", problems=problems)
        attempts = box.get("attempts", 1)
        rp = ws / "tasks" / f"{a.tid}_退回单_{attempts}.md"
        lines = [f"# 退回单（第 {attempts} 次） {a.tid}", "",
                 f"- 退回给：{label(t['to'])}", f"- 退回时间：{iso()}", "",
                 "## 需要修正的问题", ""]
        lines += [f"{i}. {s}" for i, s in enumerate(problems, 1)]
        lines += ["", "## 改完怎么办", "",
                  "修完产出后，重新写 DONE 文件（rows 填实际行数），等豆包再次验收。", ""]
        rp.write_text("\n".join(lines), encoding="utf-8")
        print(f"  结论：未通过 → 已退回。退回单：{rp}")
        return 1
    # v4.4（M-3）：通过分支同样先重读最新 state，防验收期间的作废被旧 st 覆盖
    # v4.5（P-1）：重读+判断+写回全程在跨进程锁内完成
    pbox: dict = {}

    def _finish_pass(fresh: dict):
        ft = get_task(fresh, a.tid)
        if ft["status"] == "aborted":
            pbox["action"] = "aborted"
            return _NO_SAVE
        # v4.4（M-3）：验收期间别处已归档，不再降级回 passed、不追加 history
        if ft["status"] == "collected":
            pbox["action"] = "collected"
            return _NO_SAVE
        ft["status"] = "passed"
        ft.pop("blocked_notes", None)
        ft.pop("blocked_done_sig", None)
        ft.pop("returned_done_sig", None)   # 通过后清掉退回时的指纹（与 README 8.1 一致）
        ft["history"].append({"ts": iso(), "event": "passed", "note": ""})
        pbox["action"] = "passed"
        return None

    update_state(ws, _finish_pass)
    if pbox.get("action") == "aborted":
        print(f"  结论：{a.tid} 在验收期间已被作废 → 放弃本次验收结果，不落盘")
        return 1
    if pbox.get("action") == "collected":
        print(f"  结论：{a.tid} 已归档 → 忽略本次验收结果")
        return 0
    audit(str(ws), tid=a.tid, event="passed")
    print("  结论：通过。下一步：dab.py collect")
    return 0


# ----------------------------------------------------------------------------- collect
def cmd_collect(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    t = get_task(st, a.tid)
    if t["status"] == "collected":
        # v4.2（N-2）：已归档幂等——不重拷、不重写 manifest/摘要，防止覆盖审计归档
        print(f"[collect] {a.tid} 已归档，无需重复归档")
        return 0
    if t["status"] != "passed":
        raise DabError(f"{a.tid} 当前「{STATUS_TEXT.get(t['status'], t['status'])}」，先验收通过（dab.py verify）才能归档")
    sdir = ws / "shared" / a.tid
    # v4.3（M-1）：passed 之后 outbox 被清理/移走 → 给可读报错（不再 copy2 抛 FileNotFoundError traceback）
    missing = [str(ws / o["path"]) for o in t["outputs"] if not (ws / o["path"]).is_file()]
    if missing:
        raise DabError("结果文件不存在，无法归档：" + "；".join(missing)
                       + "（可能被清理或移走；放回原文件，或让对方重新生成后再 collect）")
    # v4.4（M-4）：先解码/校验全部结果文件，再创建归档目录；编码识别不出就拒绝归档——
    # 不再 raw-fallback 把非 UTF-8 文件送进 shared（下游 compare 按 UTF-8 读会当场崩）
    # v4.5（M-5）：不管什么编码都先过一遍 csv.reader 解析校验（超长字段等 csv.Error 在此拦下），
    # 保证任何进入 shared/ 的文件都能被 compare 读
    prepared = []
    try:
        for o in t["outputs"]:
            src = ws / o["path"]
            dst_name = f"{t['to']}__{o['name']}"
            # v4.3（M-2）：source_encoding 语义写清楚：utf-8 / utf-8-bom / gb18030 / utf-16；
            # 非 UTF-8 源在归档时统一转成 UTF-8（converted=True），下游 compare 只认 UTF-8 也能读（N-1）
            raw = src.read_bytes()
            converted = False
            try:
                text, enc = _decode_csv_bytes(raw)
                rows = [r for r in csv.reader(io.StringIO(text, newline="")) if any(c.strip() for c in r)]
            except (UnicodeDecodeError, csv.Error) as e:  # noqa: PERF203
                raise DabError(f"结果文件编码/格式无法解析，无法归档：{src.name}（{type(e).__name__}: {e}）；"
                               f"请让对方重新生成 UTF-8 结果文件，重新 verify 后再 collect")
            if enc == "utf-16":
                src_enc = "utf-16"
            elif enc == "gb18030":
                src_enc = "gb18030"
            elif raw.startswith(b"\xef\xbb\xbf"):
                src_enc = "utf-8-bom"
            else:
                src_enc = "utf-8"
            payload = None
            if src_enc not in ("utf-8", "utf-8-bom"):
                buf = io.StringIO(newline="")
                csv.writer(buf).writerows(rows)
                payload = buf.getvalue()
                converted = True
            prepared.append((src, dst_name, src_enc, converted, payload))
    except OSError as e:
        raise DabError(f"归档失败（读取结果文件出错）：{type(e).__name__}: {e}")
    # v4.5（M-6）：写到同盘暂存目录 shared/.<tid>.staging.<pid>/，全部写完+摘要+锁内校验状态仍 passed
    # 后再 os.replace 原子改名为 shared/<tid>/；任何失败清理暂存目录，不留“看起来像已归档”的半成品
    staging = ws / "shared" / f".{a.tid}.staging.{os.getpid()}"
    files = []
    box: dict = {}
    try:
        if sdir.exists():
            raise DabError(f"归档失败：归档目录已存在：{sdir}，但任务状态仍是 passed（可能是上次失败残留）→ 请检查后手动清理该目录再 collect")
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        for src, dst_name, src_enc, converted, payload in prepared:
            dst = staging / dst_name
            if payload is None:
                shutil.copy2(src, dst)
            else:
                with open(dst, "w", encoding="utf-8", newline="") as wf:
                    wf.write(payload)
            h = hashlib.sha256(dst.read_bytes()).hexdigest()
            files.append({"name": dst.name, "bytes": dst.stat().st_size, "sha256": h,
                          "source_encoding": src_enc, "converted": converted})
        man = {"task": a.tid, "agent": t["to"], "collected_at": iso(), "files": files}
        (staging / f"manifest_{t['to']}.json").write_text(json.dumps(man, ensure_ascii=False, indent=2), encoding="utf-8")
    except DabError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    except OSError as e:
        shutil.rmtree(staging, ignore_errors=True)
        raise DabError(f"归档失败（写入暂存归档目录出错）：{type(e).__name__}: {e}")

    def _finalize(fresh: dict):
        # v4.5（P-1）：锁内重读状态 → 写摘要到暂存 → 原子改名 → 置 collected，一气呵成
        ft = get_task(fresh, a.tid)
        if ft["status"] != "passed":
            box["err"] = (f"{a.tid} 归档期间状态变成了「{STATUS_TEXT.get(ft['status'], ft['status'])}」"
                          "→ 放弃本次归档落盘")
            return _NO_SAVE
        try:
            _write_accept_summary(ws, ft, files, out_dir=staging)
            if sdir.exists():
                raise OSError(f"归档目录已存在：{sdir}")
            os.replace(staging, sdir)
        except OSError as e:
            box["err"] = f"归档失败（移入归档目录出错）：{type(e).__name__}: {e}"
            return _NO_SAVE
        ft["status"] = "collected"
        ft["shared_dir"] = f"shared/{a.tid}"
        ft["history"].append({"ts": iso(), "event": "collected", "note": ""})
        return None

    try:
        update_state(ws, _finalize)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if box.get("err"):
        raise DabError(box["err"])
    audit(str(ws), tid=a.tid, event="collected")
    summary_p = sdir / "验收摘要.md"
    for f in files:
        conv = f"（源编码 {f['source_encoding']}，归档时已转码为 UTF-8）" if f.get("converted") else f"（源编码 {f['source_encoding']}）"
        print(f"[collect] 已归档 {f['name']}（{f['bytes']} 字节，sha256 {f['sha256'][:16]}…）{conv}")
    print(f"  目录：{sdir}")
    print(f"  摘要：{summary_p}")
    return 0


def _write_accept_summary(ws: Path, t: dict, files: list[dict], out_dir: Path | None = None) -> Path:
    """v4：归档时生成 shared/<tid>/验收摘要.md（v4.5：可指定 out_dir 先写进暂存目录）。"""
    sdir = Path(out_dir) if out_dir is not None else ws / "shared" / t["id"]
    reps = _task_reports(ws, t["id"])
    lines = [f"# 验收摘要 {t['id']}", "",
             f"- 标题：{t['title']}",
             f"- 执行方：{label(t['to'])}（{t['to']}）",
             f"- 任务创建：{t.get('created_at', '')}；截止：{t.get('deadline', '')}",
             f"- 归档时间：{iso()}；验收/退回次数：attempts={t.get('attempts', 0)}",
             "", "## 产出文件", ""]
    for f in files:
        # v4.3（M-2）：写清源编码；转码过的明确标注
        if f.get("converted"):
            enc_note = f"（源编码 {f.get('source_encoding', '?')}，归档时已转码为 UTF-8）"
        else:
            enc_note = f"（源编码 {f.get('source_encoding', '?')}）"
        lines.append(f"- `{f['name']}`：{f['bytes']} 字节，sha256 `{f['sha256']}`{enc_note}")
    lines += ["", f"## 进度报告（共 {len(reps)} 条，来自本工作区报告箱）", ""]
    if reps:
        for r in reps:
            pct = r.get("pct")
            stg = _report_stage(r)
            lines.append(f"- {r.get('ts', '')} pct={pct if pct is not None else '-'}"
                         f"{(' 阶段=' + stg) if stg else ''}：{r.get('text', '')}")
    else:
        lines.append("- （无）")
    hist = t.get("history", [])[-12:]
    lines += ["", "## 事件轨迹（最近 12 条）", ""]
    for h in hist:
        note = str(h.get("note", ""))[:160]
        lines.append(f"- {h.get('ts', '')} {h.get('event', '')}{('：' + note) if note else ''}")
    p = sdir / "验收摘要.md"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ----------------------------------------------------------------------------- compare
def _parse_val(v: str):
    v = (v or "").strip()
    try:
        return float(v)
    except Exception:  # noqa: BLE001
        return v


def cmd_compare(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    if len(a.tids) != 2:
        raise DabError("compare 需要两个任务号：dab.py compare <工作区> <任务甲> <任务乙> --key 密号 --value 得分")
    tA, tB = get_task(st, a.tids[0]), get_task(st, a.tids[1])
    for t in (tA, tB):
        if t["status"] not in ("collected",):
            raise DabError(f"{t['id']} 当前「{STATUS_TEXT.get(t['status'], t['status'])}」，先 verify + collect 再比对")

    def find(t: dict) -> Path:
        sdir = ws / "shared" / t["id"]
        cands = sorted(sdir.glob(f"{t['to']}__*.csv"))
        if not cands:
            raise DabError(f"找不到 {label(t['to'])} 的归档结果（{sdir}/{t['to']}__*.csv）")
        return cands[0]

    pa, pb = find(tA), find(tB)
    out_dir = ws / "shared" / f"对比_{tA['id']}_{tB['id']}"
    out_dir.mkdir(parents=True, exist_ok=True)
    agents = [tA["to"], tB["to"]]

    def read_map(p: Path):
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            rd = csv.DictReader(f)
            cols = rd.fieldnames or []
            cols = [c.strip() for c in cols]
            out = {}
            n = 0
            for r in rd:
                r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
                n += 1
                k = r.get(a.key, "")
                if k == "":
                    continue
                out[k] = r.get(a.value, "")
            return cols, out, n

    cols_a, ma, na = read_map(pa)
    cols_b, mb, nb = read_map(pb)
    for nm, cols in ((agents[0], cols_a), (agents[1], cols_b)):
        for need in (a.key, a.value):
            if need not in cols:
                raise DabError(f"{label(nm)} 的结果里没有列「{need}」，实际列：{cols}")

    only_a = sorted(set(ma) - set(mb))
    only_b = sorted(set(mb) - set(ma))
    common = sorted(set(ma) & set(mb))
    diffs = []
    for k in common:
        va, vb = _parse_val(ma[k]), _parse_val(mb[k])
        if isinstance(va, float) and isinstance(vb, float):
            d = round(abs(va - vb), 6)
            is_diff = d > 1e-9
        else:
            is_diff = str(va) != str(vb)
            d = ""
        if is_diff:
            diffs.append({"key": k, "a": ma[k], "b": mb[k], "diff": d,
                          "hit": (isinstance(d, float) and d >= a.threshold)})
    diffs.sort(key=lambda x: (-(x["diff"] if isinstance(x["diff"], (int, float)) else -1), x["key"]))
    hits = [x for x in diffs if x["hit"]]

    out_csv = out_dir / "分歧清单.csv"
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([a.key, f"{label(agents[0])}值", f"{label(agents[1])}值", "差值", f"达到阈值{a.threshold}"])
        for x in diffs:
            w.writerow([x["key"], x["a"], x["b"], x["diff"], "是" if x["hit"] else "否"])
        for k in only_a:
            w.writerow([k, ma[k], "（缺）", "", "缺行"])
        for k in only_b:
            w.writerow([k, "（缺）", mb[k], "", "缺行"])

    rep = out_dir / "比对报告.md"
    L = [f"# 双评比对报告 {tA['id']} × {tB['id']}", "",
         f"- 比对时间：{iso()}",
         f"- 甲：{label(tA['to'])}（任务 {tA['id']}，{na} 行） ｜ 乙：{label(tB['to'])}（任务 {tB['id']}，{nb} 行）",
         f"- 主键：{a.key} ｜ 比列：{a.value} ｜ 分歧阈值：≥{a.threshold}",
         "",
         "## 汇总", "",
         "| 项目 | 数量 |", "|---|---|",
         f"| 共同密号 | {len(common)} |",
         f"| 完全一致 | {len(common) - len(diffs)} |",
         f"| 存在差异 | {len(diffs)} |",
         f"| 差值 ≥ {a.threshold}（需人工终裁） | {len(hits)} |",
         f"| 仅 {label(agents[0])} 有 | {len(only_a)} |",
         f"| 仅 {label(agents[1])} 有 | {len(only_b)} |",
         "",
         f"## 差值 ≥ {a.threshold} 的卷（待老师终裁）", ""]
    if hits:
        L += [f"| {a.key} | {label(agents[0])} | {label(agents[1])} | 差值 |", "|---|---|---|---|"]
        L += [f"| {x['key']} | {x['a']} | {x['b']} | {x['diff']} |" for x in hits]
    else:
        L.append("无。")
    L += ["", f"## 其余差异（差值 < {a.threshold}，共 {len(diffs) - len(hits)} 条）", ""]
    rest = [x for x in diffs if not x["hit"]]
    if rest:
        L += [f"| {a.key} | {label(agents[0])} | {label(agents[1])} | 差值 |", "|---|---|---|---|"]
        L += [f"| {x['key']} | {x['a']} | {x['b']} | {x['diff']} |" for x in rest]
    else:
        L.append("无。")
    if only_a or only_b:
        L += ["", "## 缺行", ""]
        if only_a:
            L.append(f"- 仅 {label(agents[0])} 有：{', '.join(only_a)}")
        if only_b:
            L.append(f"- 仅 {label(agents[1])} 有：{', '.join(only_b)}")
    L += ["", "> 本报告只列分歧，不改分；任何改分须老师拍板。" , ""]
    rep.write_text("\n".join(L), encoding="utf-8")

    audit(str(ws), tid=f"{tA['id']}×{tB['id']}", event="compared", threshold=a.threshold,
          hits=len(hits), diffs=len(diffs))
    print(f"[compare] {tA['id']} × {tB['id']}：共同 {len(common)} 卷，一致 {len(common) - len(diffs)}，差异 {len(diffs)}，差值≥{a.threshold} 共 {len(hits)} 卷")
    if hits:
        for x in hits[:15]:
            print(f"    {x['key']}: {label(agents[0])}={x['a']}  {label(agents[1])}={x['b']}  差 {x['diff']}")
    print(f"  分歧清单：{out_csv}")
    print(f"  比对报告：{rep}")
    return 4 if hits else 0


# ----------------------------------------------------------------------------- run（v4：串行任务队列）
class _Tee:
    """把输出同时写到屏幕和日志文件。"""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st_ in self.streams:
            try:
                st_.write(s)
            except Exception:
                pass
        return len(s)

    def flush(self):
        for st_ in self.streams:
            try:
                st_.flush()
            except Exception:
                pass


def _queue_tasks(st: dict, spec: str) -> list[str]:
    """队列选任务：spec 空 → 工作区全部任务（按任务号排序）；否则按给定顺序。"""
    all_ids = sorted(st["tasks"].keys())
    if not spec:
        return all_ids
    want = [x.strip() for x in re.split(r"[,\s]+", spec) if x.strip()]
    for x in want:
        get_task(st, x)   # 不存在会抛 DabError
    return want


def _queue_state_write(ws: Path, qs: dict) -> None:
    """v4.3（J-3）：把本轮队列进度写到 ws/logs/queue_state.json（供 --resume 断点续跑/人工排查）。"""
    p = ws / "logs" / "queue_state.json"
    qs["updated_at"] = iso()
    try:
        _atomic_write_text(p, json.dumps(qs, ensure_ascii=False, indent=2))
    except OSError as e:
        print(f"[run] 写 queue_state.json 失败（忽略）：{e}")


def _run_body(a) -> int:
    """v4 串行任务队列：逐任务「新建会话(默认，--no-newchat 关) → push --live → escort」，
    完成一个自动跑下一个；遇到 blocked（rc=5）/ 催办次数用完（rc=4）/ 超时（rc=2）/ 通道异常 就暂停，
    不跳过当前任务去跑后面的。屏幕输出同时追加到 ws/logs/run_<日期>.log。
    v4.3（J-3/G-9）：
      - 默认队列（不带 --tasks）自动跳过「已阻塞待人工」任务；--tasks 显式点名才重试它；
      - 每步进度写 ws/logs/queue_state.json；--resume 从上次 pending 处接着跑；
      - push 忙等降噪：每轮只打一行等待提示（quiet 模式不再每轮刷整段敲门语）。
    v4.5（P-4/P-2r/J-4r）：默认队列也跳过「已退回待返工且 DONE 未重写」；push rc=8（无法确认忙闲）与 rc=3（真忙）分开记。"""
    ws = ws_root(a.ws)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import bridge  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise DabError(f"载入 bridge.py 失败：{e}")
    qs_p = ws / "logs" / "queue_state.json"
    st = load_state(ws)
    # v4.4（P-2）：计划前先按文件事实刷新全部任务状态（blocked 后对方重写了 DONE → 待验收；
    # 已写 DONE 还没人跑过 status/verify → 待验收），不再按旧状态跳过或重新 newchat+push
    for t_ in st["tasks"].values():
        _sync(ws, st, t_)
    spec = getattr(a, "tasks", "") or ""
    explicit = bool(spec.strip())
    resume = bool(getattr(a, "resume", False))
    if resume:
        prev = None
        try:
            if qs_p.exists():
                prev = json.loads(qs_p.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"[run] 读 queue_state.json 失败，按普通队列开始：{e}")
        if prev is not None:
            pending_prev = [x for x in (prev.get("pending") or []) if x in st["tasks"]]
            dropped = [x for x in (prev.get("pending") or []) if x not in st["tasks"]]
            if dropped:
                print(f"[run] 忽略已不存在的任务：{', '.join(dropped)}")
            if not pending_prev:
                prev_rc = prev.get("rc")
                # v4.4（P-3）：上次队列是“仅剩 blocked 待人工”早退（rc=5 / 无 planned）→ 如实返回 5，不再误报 0
                if prev_rc == 5 or (not prev.get("planned") and prev.get("skipped_blocked")):
                    print(f"[run] 上次队列（{prev.get('run_id', '?')}）没有待续跑任务，但有已阻塞待人工任务："
                          f"{', '.join(prev.get('skipped_blocked') or []) or str(prev.get('paused_at') or '见 pause_reason')}"
                          " → 请人工处理（返回 5）")
                    return 5
                # v4.5（P-2r2）：上次停在“已退回待返工”或跑完其它任务只剩 skipped_returned →
                # 重新把已退回任务过一遍 plan：DONE 已重写的变待验收进 plan 归档，未重写的再次 skip 并 rc=2
                sr = [x for x in (prev.get("skipped_returned") or []) if x in st["tasks"]]
                if sr and prev_rc in (0, 2):
                    print(f"[run] 上次队列（{prev.get('run_id', '?')}）停在「{prev.get('pause_reason') or '—'}」"
                          f"→ 重新检查已退回任务：{', '.join(sr)}（DONE 已重写则验收归档，未重写仍等返工）")
                    tids = sr
                else:
                    print(f"[run] 上次队列（{prev.get('run_id', '?')}）没有待续跑任务 → 退出")
                    return int(prev_rc) if prev_rc not in (None, 0) else 0
            else:
                print(f"[run] 断点续跑：上次 {prev.get('run_id', '?')} 停在「{prev.get('paused_at') or '—'}」"
                      f"（{prev.get('pause_reason') or '无'}），待续跑 {len(pending_prev)} 个：{', '.join(pending_prev)}")
                tids = pending_prev
        else:
            print("[run] 没有可用的 queue_state.json → 按普通队列开始")
            tids = _queue_tasks(st, spec)
    else:
        tids = _queue_tasks(st, spec)
    plan: list[str] = []
    skipped_blocked: list[str] = []
    skipped_returned: list[str] = []
    for tid in tids:
        t = st["tasks"][tid]
        if t["status"] in ("passed", "collected", "aborted"):
            print(f"[run] 跳过 {tid}（已是「{STATUS_TEXT[t['status']]}」）")
            continue
        if t["to"] != "workbuddy":
            print(f"[run] 跳过 {tid}（派给 {label(t['to'])}；队列只自动护航 WorkBuddy）")
            continue
        if t["status"] == "blocked" and not explicit:
            # v4.3（J-3）：默认队列跳过 blocked 任务，不让它永远卡住后面的任务；要重试请 --tasks 点名
            print(f"[run] 跳过 {tid}（已阻塞待人工：{str(t.get('blocked_notes', ''))[:60]}；要重试请用 --tasks {tid} 显式点名）")
            skipped_blocked.append(tid)
            continue
        if t["status"] == "returned" and not explicit:
            # v4.5（P-2r）：已退回待返工且 DONE 尚未重写 → 不重开会话、不重推敲门语、不重复发退回通知
            print(f"[run] 跳过 {tid}（已退回待返工第 {t.get('attempts', 1)} 次，DONE 尚未重写 → 不重开会话/不重推，等对方按退回单改完）")
            skipped_returned.append(tid)
            continue
        plan.append(tid)
    if not plan:
        print("[run] 队列为空：没有要跑的 WorkBuddy 任务")
        # v4.4（P-3）：早退也写 queue_state.json——否则上一次的旧 qs 原样残留，--resume 会误报 0 掩盖本次 blocked
        rc_early = 5 if skipped_blocked else (2 if skipped_returned else 0)
        if skipped_blocked:
            print(f"[run] 队列里只剩已阻塞待人工的任务：{', '.join(skipped_blocked)}（需人工处理）")
        elif skipped_returned:
            print(f"[run] 队列里只剩已退回待返工的任务：{', '.join(skipped_returned)}（等对方重写 DONE 后再跑）")
        if skipped_blocked:
            early_reason = "仅剩已阻塞待人工"
            early_paused = skipped_blocked[0]
        elif skipped_returned:
            early_reason = "仅剩已退回待返工（DONE 未重写）"
            early_paused = skipped_returned[0]
        else:
            early_reason = "队列为空（无可运行任务）"
            early_paused = ""
        qs_early = {"run_id": now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}", "started_at": iso(),
                    "updated_at": iso(), "planned": [], "skipped_blocked": list(skipped_blocked),
                    "skipped_returned": list(skipped_returned),
                    "done": [], "pending": [], "paused_at": early_paused,
                    "pause_reason": early_reason,
                    "rc": rc_early}
        _queue_state_write(ws, qs_early)
        return rc_early

    run_id = now().strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    qs = {"run_id": run_id, "started_at": iso(), "updated_at": iso(), "planned": list(plan),
          "skipped_blocked": list(skipped_blocked), "skipped_returned": list(skipped_returned),
          "done": [], "pending": list(plan),
          "paused_at": "", "pause_reason": "", "rc": None}
    _queue_state_write(ws, qs)
    skipped_all = list(skipped_blocked)

    def pause(cur_tid: str, reason: str, code: int, idx: int) -> int:
        qs.update({"paused_at": cur_tid, "pause_reason": reason, "rc": code, "done": list(done),
                   "pending": [x for x in plan[idx - 1:] if x not in skipped_all]})
        _queue_state_write(ws, qs)
        return code

    log_path = Path(a.log) if getattr(a, "log", "") else (ws / "logs" / f"run_{now().strftime('%Y%m%d')}.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    done: list[str] = []
    overall = 0
    with open(log_path, "a", encoding="utf-8") as lf:
        tee = _Tee(sys.stdout, lf)
        with contextlib.redirect_stdout(tee):
            print(f"\n===== [run] {iso()} 队列开始：{len(plan)} 个任务（{' → '.join(plan)}）；日志 {log_path} =====", flush=True)
            if skipped_blocked:
                print(f"[run] 已跳过（阻塞待人工）：{', '.join(skipped_blocked)}", flush=True)
            for i, tid in enumerate(plan, 1):
                st = load_state(ws)
                t = st["tasks"][tid]
                # v4.4（P-2）：每轮开始先按 DONE 刷新状态；已交卷待验收的任务不新建会话、不重推，直接进 escort 验收
                _sync(ws, st, t)
                if t["status"] in ("passed", "collected", "aborted"):
                    print(f"[run] ({i}/{len(plan)}) 跳过 {tid}（已是「{STATUS_TEXT[t['status']]}」）")
                    continue
                if t["status"] == "blocked" and not explicit:
                    print(f"[run] ({i}/{len(plan)}) 跳过 {tid}（已阻塞待人工）")
                    skipped_all.append(tid)
                    qs["skipped_blocked"] = list(skipped_all)
                    _queue_state_write(ws, qs)
                    continue
                need_push = t["status"] not in ("done_pending_verify", "returned")
                if not need_push and t["status"] == "returned":
                    print(f"[run] ({i}/{len(plan)}) {tid} 已退回待返工（显式点名）→ 不新建会话、不重推，直接交 escort 按退回单处理", flush=True)
                elif not need_push:
                    print(f"[run] ({i}/{len(plan)}) {tid} 已交卷待验收（DONE 已就绪）→ 不新建会话、不重推，直接验收归档", flush=True)
                else:
                    print(f"[run] ({i}/{len(plan)}) {tid} 「{t['title']}」", flush=True)
                # 1. 任务专用会话 + 2. push（已交卷待验收的任务跳过这两步）
                if need_push:
                    if getattr(a, "newchat", True):
                        ok_nc, det_nc = bridge.new_chat("workbuddy")
                        print(f"[run] 新建任务会话：{'成功' if ok_nc else '失败'} — {det_nc}", flush=True)
                        if not ok_nc:
                            print("[run] 新建会话失败 → 队列暂停（可加 --no-newchat 续用当前会话）")
                            overall = pause(tid, "新建会话失败", 2, i)
                            break
                    # 2. push（遇忙就等，最多 --idle-wait 秒；quiet 模式每轮只打一行等待提示）
                    pushed = False
                    rc_p = -1
                    busy_n = 0
                    t_wait = time.time()
                    idle_limit = getattr(a, "idle_wait", 300)
                    while True:
                        rc_p = cmd_push(argparse.Namespace(ws=a.ws, tid=tid, live=True, force=False, quiet=True))
                        if rc_p == 0:
                            pushed = True
                            print(f"[run] {tid} 派工单已发出 → WorkBuddy", flush=True)
                            break
                        if rc_p in (3, 8):
                            # v4.5（J-4r）：3=对方确实忙；8=查不到忙闲（CDP 异常），日志与暂停原因分开写
                            busy_n += 1
                            waited = time.time() - t_wait
                            kind = "无法确认对方忙闲（CDP 异常）" if rc_p == 8 else "对方忙"
                            if waited >= idle_limit:
                                print(f"[run] 等了 {idle_limit} 秒{kind} → 队列暂停")
                                break
                            print(f"[run] {tid} {kind}，等待重试（第 {busy_n} 次，已等 {int(waited)}s / {idle_limit}s）", flush=True)
                            time.sleep(max(1.0, float(a.interval)))
                            continue
                        print(f"[run] {tid} push 失败（rc={rc_p}）")
                        break
                    if not pushed:
                        print("[run] push 没成功 → 队列暂停")
                        if rc_p == 8:
                            reason = f"无法确认对方忙闲超时（{idle_limit}s，CDP 异常）"
                        elif rc_p == 3:
                            reason = f"对方忙超时（{idle_limit}s）"
                        else:
                            reason = f"push 失败（rc={rc_p}）"
                        overall = pause(tid, reason, 2, i)
                        break
                # 3. escort
                rc_e = cmd_escort(argparse.Namespace(
                    ws=a.ws, tid=tid, timeout=a.timeout, interval=a.interval, max_nudges=a.max_nudges,
                    stuck_sec=getattr(a, "stuck_sec", 300.0), auto_stop=getattr(a, "auto_stop", False),
                    report_stale_sec=getattr(a, "report_stale_sec", 180.0)))
                if rc_e == 0:
                    # v4.1（G-4）：escort 遇作废任务也返回 0，但不是“完成”——只有真的归档/已通过才算完成
                    st_after = load_state(ws)
                    t_after = st_after["tasks"][tid]
                    if t_after["status"] in ("collected", "passed"):
                        done.append(tid)
                        qs.update({"done": list(done), "pending": [x for x in plan if x not in done and x not in skipped_all]})
                        _queue_state_write(ws, qs)
                        print(f"[run] {tid} 完成（{len(done)}/{len(plan)}）", flush=True)
                        continue
                    reason = f"escort 退出但状态是「{STATUS_TEXT.get(t_after['status'], t_after['status'])}」，未归档"
                    print(f"[run] {tid} {reason} → 不计完成，队列暂停")
                    overall = pause(tid, reason, 6, i)
                    break
                if rc_e == 5:
                    print(f"[run] {tid} 对方 blocked → 需人工介入 → 队列暂停（重跑队列会跳过它继续后面的任务）")
                    overall = pause(tid, "对方 blocked（待人工介入）", 5, i)
                    break
                if rc_e == 4:
                    print(f"[run] {tid} 催办次数用完仍无产物 → 队列暂停（人工介入或重跑队列）")
                    overall = pause(tid, "催办次数用完仍无产物", 4, i)
                    break
                print(f"[run] {tid} 护航异常结束（rc={rc_e}）→ 队列暂停")
                overall = pause(tid, f"护航异常结束（rc={rc_e}）", rc_e or 2, i)
                break
            left = [x for x in plan if x not in done and x not in skipped_all]
            qs.update({"done": list(done), "pending": left, "skipped_blocked": list(skipped_all),
                       "skipped_returned": list(skipped_returned),
                       "rc": overall, "paused_at": qs.get("paused_at", "") if overall != 0 else "",
                       "pause_reason": qs.get("pause_reason", "") if overall != 0 else ""})
            _queue_state_write(ws, qs)
            print(f"===== [run] 结束：完成 {len(done)}/{len(plan)}（{', '.join(done) or '无'}）；未完成：{', '.join(left) or '无'}；退出码 {overall} =====", flush=True)
    return overall


def _pid_alive(pid) -> bool:
    """v4.5：判断 pid 是否还活着（Windows 不用 os.kill(pid,0)——它会 TerminateProcess！改走 OpenProcess）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return bool(ok) and code.value == 259   # STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return True   # 查不到就保守当还活着
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _acquire_run_lock(ws: Path):
    """v4.5（P-4）：logs/run.lock（O_CREAT|O_EXCL，含 pid/started_at）。过期（进程已退出）自动回收。
    返回 (锁文件路径, 是否拿到)。"""
    lp = ws / "logs" / "run.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid(), "started_at": iso()}
    for _ in range(4):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                try:
                    lp.unlink()
                except OSError:
                    pass
                raise
            return lp, True
        except FileExistsError:
            info = {}
            # v4.5（P-4r）：O_EXCL 建出文件到写完 payload 之间有极短空窗口——读不到内容时先短暂重读，
            # 不立刻当过期锁删掉（否则可能双开）
            for _try in range(12):
                try:
                    info = json.loads(lp.read_text(encoding="utf-8"))
                    if info:
                        break
                except Exception:  # noqa: BLE001
                    info = {}
                time.sleep(0.05)
            pid = info.get("pid")
            if not info:
                # 重读 0.6s 仍没有内容/损坏：可能是被强杀留下的坏锁 → 回收重试一次
                print(f"[run] run.lock 内容为空或损坏（可能上次被强杀）→ 回收：{lp}")
                try:
                    lp.unlink()
                except OSError:
                    pass
                continue
            if _pid_alive(pid):
                print(f"[run] 已有另一个 run 在跑（pid={pid}，started_at={info.get('started_at', '?')}）"
                      f"→ 拒绝并发，退出；锁文件：{lp}")
                return lp, False
            print(f"[run] 发现过期 run.lock（pid={pid}，started_at={info.get('started_at', '?')}，进程已退出）→ 回收")
            try:
                lp.unlink()
            except OSError:
                pass
            continue
        except OSError as e:
            raise DabError(f"创建运行锁失败：{lp}（{e}）")
    print(f"[run] 无法获取运行锁：{lp}（可能被另一 run 占用）→ 退出")
    return lp, False


def cmd_run(a) -> int:
    """v4.5（P-4）：进入队列前先抢 logs/run.lock（含 pid/started_at，过期锁自动回收）防同 ws 并发 run；
    捕获 Ctrl-C（KeyboardInterrupt）→ 把 queue_state.json 写成 rc=130 / paused_at=当前任务 /
    pause_reason="用户中断（Ctrl-C）" 后返回 130（--resume 可续跑；DONE 已写的任务不再 newchat/push）。"""
    ws = ws_root(a.ws)
    lp, ok = _acquire_run_lock(ws)
    if not ok:
        return 1
    try:
        return _run_body(a)
    except KeyboardInterrupt:
        qs_p = ws / "logs" / "queue_state.json"
        try:
            qs = (json.loads(qs_p.read_text(encoding="utf-8")) if qs_p.exists()
                  else {"run_id": "interrupted", "planned": [], "done": [], "pending": []})
            pend = qs.get("pending") or []
            qs.update({"rc": 130, "pause_reason": "用户中断（Ctrl-C）",
                       "paused_at": (pend[0] if pend else "")})
            _queue_state_write(ws, qs)
        except Exception:  # noqa: BLE001
            pass
        print("[run] 用户中断（Ctrl-C）→ 已写 queue_state（rc=130），可用 --resume 续跑", flush=True)
        return 130
    except Exception as e:  # noqa: BLE001
        # v4.5（P-4r）：非 Ctrl-C 的未处理异常也把 qs 记成异常态（仍可 --resume），再原样抛出
        try:
            qs_p = ws / "logs" / "queue_state.json"
            qs = (json.loads(qs_p.read_text(encoding="utf-8")) if qs_p.exists()
                  else {"run_id": "exception", "planned": [], "done": [], "pending": []})
            pend = qs.get("pending") or []
            qs.update({"rc": 1, "pause_reason": f"未处理异常：{type(e).__name__}: {e}"[:300],
                       "paused_at": (pend[0] if pend else "")})
            _queue_state_write(ws, qs)
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        try:
            cur = json.loads(lp.read_text(encoding="utf-8"))
            if cur.get("pid") == os.getpid():
                lp.unlink()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------- doctor
def cmd_doctor(a) -> int:
    print(f"[doctor] Python {sys.version.split()[0]}，平台 {sys.platform}")
    procs = []
    try:
        import psutil
        for p in psutil.process_iter(["name", "pid"]):
            nm = (p.info["name"] or "").lower()
            if nm.startswith(("workbuddy", "loomy")):
                procs.append((p.info["name"], p.info["pid"]))
    except Exception as e:  # noqa: BLE001
        print(f"  进程检查跳过：{e}")
    names = sorted({n for n, _ in procs})
    print(f"  进程：{names or '未发现 WorkBuddy / Loomy 在运行'}")
    for ag in ("workbuddy", "loomy"):
        ws_ = _find_windows(ag)
        if ws_:
            print(f"  {label(ag)} 窗口：" + "; ".join(f"[{w['title']}] {w['cls']}" for w in ws_[:3]))
        else:
            print(f"  {label(ag)} 窗口：未找到")
    tg = _cdp_targets(9222)
    print(f"  CDP 9222：{'可用，页面 ' + str(len(tg)) + ' 个' if tg else '不可达（仅 Loomy 调试端口打开时可用）'}")
    if a.ws:
        st = load_state(a.ws)
        print(f"  工作区 {ws_root(a.ws)}：{len(st['tasks'])} 个任务")
    return 0


# ----------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dab.py", description="双智能体协同调度器（豆包中枢 → WorkBuddy / Loomy）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="初始化协作工作区")
    s.add_argument("ws")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("send", help="新建任务卡并写入对方信箱")
    s.add_argument("ws")
    s.add_argument("--to", required=True, help="workbuddy 或 loomy")
    s.add_argument("--title", required=True)
    s.add_argument("--brief", required=True, help="任务说明文件路径；'-' 表示从标准输入读")
    s.add_argument("--out", default="result.csv", help="结果文件名（默认 result.csv）")
    s.add_argument("--columns", default="", help='结果 CSV 必须包含的列，逗号分隔，如 "密号,得分"')
    s.add_argument("--key", default="", help="主键列名")
    s.add_argument("--min-rows", type=int, default=1, dest="min_rows")
    s.add_argument("--deadline-min", type=int, default=240, dest="deadline_min", help="截止时间（从现在起多少分钟）")
    s.add_argument("--priority", default="普通")
    s.add_argument("--note", default="")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("push", help="把派工单敲门语送进对方窗口（默认干跑，加 --live 才真发）")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--live", action="store_true")
    s.add_argument("--force", action="store_true", help="对方正在生成中也硬发（默认遇到忙会拒发，返回码 3）")
    s.set_defaults(func=cmd_push)

    s = sub.add_parser("abort", help="作废任务（旧卡立即失效、不再验收；不重派）")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--reason", default="", help="作废原因")
    s.set_defaults(func=cmd_abort)

    s = sub.add_parser("revise", help="任务中途改目标：作废旧任务+建新卡；--stop 中断对方当前生成；--live 中断并推送新派工单")
    s.add_argument("ws")
    s.add_argument("tid", help="要作废的旧任务号")
    s.add_argument("--brief", required=True, help="新任务说明文件；'-' 从标准输入读")
    s.add_argument("--title", default="", help="新任务标题（默认 旧标题·改）")
    s.add_argument("--reason", default="", help="变更原因（写进任务卡与作废通知）")
    s.add_argument("--out", default="", help="新结果文件名后缀（默认沿用旧任务的）")
    s.add_argument("--deadline-min", type=int, default=0, dest="deadline_min")
    s.add_argument("--min-rows", type=int, default=0, dest="min_rows")
    s.add_argument("--priority", default="")
    s.add_argument("--stop", action="store_true", help="只中断对方当前生成（不推送新派工单）")
    s.add_argument("--live", action="store_true", help="中断对方当前生成并立即推送新派工单")
    s.add_argument("--force", action="store_true", help="推送时不检查对方是否忙")
    s.set_defaults(func=cmd_revise)

    s = sub.add_parser("escort", help="自动护航：WorkBuddy 每轮回复结束就查 DONE → 有自动验收归档，没有自动催办")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--timeout", type=int, default=1800, help="最长护航秒数（默认 1800）")
    s.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒数（默认 2）")
    s.add_argument("--max-nudges", type=int, default=2, dest="max_nudges", help="最多催办几次（默认 2）")
    s.add_argument("--stuck-sec", type=float, default=300.0, dest="stuck_sec",
                   help="卡住检测：busy 且回复卡片连续这么多秒没变化就告警（默认 300；0=不检测）")
    s.add_argument("--auto-stop", action="store_true", dest="auto_stop",
                   help="检测到卡住时自动停手并发【续跑】（默认只告警不动手）")
    s.add_argument("--report-stale-sec", type=float, default=180.0, dest="report_stale_sec",
                   help="报告停滞预警：busy 且页面在变化但报告这么久没新增 → 只打一行预警不自动停手（默认 180；0=不检测）")
    s.set_defaults(func=cmd_escort)

    s = sub.add_parser("run", help="串行任务队列：逐任务「新建会话→push→escort」，完成一个跑下一个；blocked/催尽/超时暂停")
    s.add_argument("ws")
    s.add_argument("--tasks", default="", help="要跑的任务号（逗号或空格分隔）；省略=工作区里所有未完成/未作废的 WorkBuddy 任务")
    s.add_argument("--timeout", type=int, default=1800, help="每个任务最长护航秒数（默认 1800）")
    s.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒数（默认 2）")
    s.add_argument("--max-nudges", type=int, default=2, dest="max_nudges", help="每个任务最多催办几次（默认 2）")
    s.add_argument("--stuck-sec", type=float, default=300.0, dest="stuck_sec", help="卡住检测秒数（默认 300；0=不检测）")
    s.add_argument("--auto-stop", action="store_true", dest="auto_stop", help="卡住时自动停手并发【续跑】")
    s.add_argument("--report-stale-sec", type=float, default=180.0, dest="report_stale_sec",
                   help="报告停滞预警秒数（默认 180；0=不检测；只预警不自动停手）")
    s.add_argument("--no-newchat", action="store_false", dest="newchat", default=True,
                   help="不新建任务会话，沿用 WorkBuddy 当前对话（默认每个任务都先新建空对话）")
    s.add_argument("--idle-wait", type=int, default=300, dest="idle_wait", help="push 时对方正忙：最多等多少秒（默认 300）")
    s.add_argument("--resume", action="store_true", help="断点续跑：读 logs/queue_state.json 的上次 pending 接着跑（默认跳过 blocked 任务）")
    s.add_argument("--log", default="", help="日志文件（追加）；省略=写 ws/logs/run_<日期>.log")
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("ack", help="手动标记已接单")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--note", default="")
    s.set_defaults(func=cmd_ack)

    s = sub.add_parser("status", help="查看任务看板")
    s.add_argument("ws")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("wait", help="轮询等对方交卷")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--timeout", type=int, default=1800)
    s.add_argument("--interval", type=int, default=5)
    s.add_argument("--auto", action="store_true", help="交卷后自动验收，通过则自动归档")
    s.set_defaults(func=cmd_wait)

    s = sub.add_parser("verify", help="验收闸门：查 DONE 与结果文件，不合格出退回单")
    s.add_argument("ws")
    s.add_argument("tid")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("collect", help="把验收通过的结果归档到 shared/<task>/")
    s.add_argument("ws")
    s.add_argument("tid")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("compare", help="比对两方已归档结果，输出分歧清单与报告（需两个任务号）")
    s.add_argument("ws")
    s.add_argument("tids", nargs="+", help="两个已 collect 的任务号，例如 T20261227-001 T20261227-002")
    s.add_argument("--key", required=True)
    s.add_argument("--value", required=True)
    s.add_argument("--threshold", type=float, default=2.0)
    s.set_defaults(func=cmd_compare)

    s = sub.add_parser("doctor", help="环境自检：进程、窗口、CDP 端口")
    s.add_argument("ws", nargs="?", default="")
    s.set_defaults(func=cmd_doctor)
    return p


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except DabError as e:
        print(f"[错误] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())