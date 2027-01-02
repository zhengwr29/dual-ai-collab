#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""msgbox.py —— 双向消息层（wb-lead-collab 角色反转版）：共享工作区消息箱（append-only 事件账本）。

角色约定（wb-lead-collab：WorkBuddy=主控，豆包=副手/执行方；与 dual-ai-collab 相反）：
  $ws/消息箱/to_workbuddy.jsonl   豆包（执行方）单写者：ask / blocked / risk / done / note / ping / timeout / receipt
  $ws/消息箱/to_doubao.jsonl      WorkBuddy（主控）单写者：assign / answer / stop / close / note / receipt
  $ws/消息箱/cursors/{doubao,workbuddy}.json   游标 {"offset":int,"last_id":str,"updated":ts}
  $ws/消息箱/URGENT              仅豆包（执行方）追加写：每行 {"msg_id","task","type","ts"}（不覆盖、不回写）
  $ws/消息箱/.lock               短锁（msvcrt/fcntl）：持锁只做单行追加+flush / 游标原子替换
  $ws/logs/msg_audit.jsonl       消息审计：send/receipt/timeout/duplicate/cross_task_reject/late_answer/...

注意：本文件由 dual-ai-collab v6.1.1 的 msgbox.py 角色反转而来——
  * WB_TYPES / DB_TYPES 按新角色互换且双向问答对称（assign 只主控写，risk/blocked/done 只执行方写；
    ask/answer/stop/close/note/ping/timeout/receipt 双方均可写，谁提问谁写 ask 到对方收件箱）；
  * URGENT 改由豆包（执行方）写（执行方的 ask/blocked/urgent 需要主控优先处理）；
  * 文件命名仍按「收件方」：to_workbuddy = 发给主控，to_doubao = 发给执行方。

设计要点：
  * 状态不放消息体：receipt / answer / timeout / close 都是新行（带 reply_to），读取端折叠；
  * id 全局唯一：<WB|DB>-<tid>-<ms时间36进制><4位随机hex>（同 agent 多进程安全，不靠自增）；
  * 幂等：重复 id 忽略并记 audit duplicate；
  * 游标只对活动文件 offset 生效；轮转（5000 行 / 30 天 → .1）后读取方先读活动文件，reply 匹配也读 .1；
  * 读类函数在无 消息箱/ 的旧工作区返回空（不创建目录）；写类函数由调用方先 ensure_box 或 append 自动创建。

仅依赖 Python 标准库。
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
SCHEMA = 1
BOX_NAME = "消息箱"
FILE_TO_WB = "to_workbuddy.jsonl"
FILE_TO_DB = "to_doubao.jsonl"
URGENT_NAME = "URGENT"
CURSORS_DIR = "cursors"
LOCK_NAME = ".lock"
MAX_LINE_BYTES = 2048
ROTATE_LINES = 5000
ROTATE_DAYS = 30
ASK_LIMIT_PER_TASK = 5
URGENCY = ("info", "normal", "urgent")
# 角色词汇表（wb-lead-collab 反转版）：workbuddy=主控，doubao=副手/执行方
# 命令类：assign（主控派发）、stop（主控叫停执行方；执行方不可写 stop，要表达停下用 note/blocked）；
# 问答类：ask / answer / close（谁提问谁写 ask 到对方收件箱，对方写 answer/close 回应；receipt 只挂需要回执的 ask/stop）；
# 通知类：blocked / risk / done（只执行方写）、note / ping / timeout / receipt（双向）。
WB_TYPES = ("assign", "ask", "answer", "stop", "close", "note", "ping", "timeout", "receipt")
DB_TYPES = ("ask", "answer", "close", "blocked", "risk", "done", "note", "ping", "timeout", "receipt")
LIVE_PREFIX = "[M-{mid}][task {task}][from {frm}]"


def _iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def box_dir(ws) -> Path:
    return Path(ws) / BOX_NAME


def box_exists(ws) -> bool:
    return box_dir(ws).is_dir()


def file_path(ws, which: str) -> Path:
    """which: 'to_workbuddy' | 'to_doubao'（也接受文件名）。"""
    b = box_dir(ws)
    if which in (FILE_TO_WB, "to_workbuddy", "workbuddy"):
        return b / FILE_TO_WB
    return b / FILE_TO_DB


def cursor_path(ws, agent: str) -> Path:
    return box_dir(ws) / CURSORS_DIR / f"{agent}.json"


def ensure_box(ws) -> Path:
    """写类命令用：自动创建目录、游标目录与两个 jsonl 文件（已存在则不动）。"""
    b = box_dir(ws)
    (b / CURSORS_DIR).mkdir(parents=True, exist_ok=True)
    for p in (b / FILE_TO_WB, b / FILE_TO_DB):
        if not p.exists():
            with open(p, "a", encoding="utf-8"):
                pass
    return b


# ----------------------------------------------------------------------------- 审计
def audit(ws, event: str, **kw) -> None:
    """写 $ws/logs/msg_audit.jsonl（失败静默，不影响消息主流程）。"""
    try:
        p = Path(ws) / "logs" / "msg_audit.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": _iso(), "event": event, **kw}
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------------- 短锁
@contextlib.contextmanager
def file_lock(box: Path, timeout: float = 5.0):
    """消息箱短锁（$ws/消息箱/.lock）：msvcrt（Windows）/fcntl（其它）。拿不到锁抛 TimeoutError。"""
    box = Path(box)
    box.mkdir(parents=True, exist_ok=True)
    lp = box / LOCK_NAME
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
                    raise TimeoutError(f"获取消息箱短锁超时（{timeout:.1f}s）：{lp}")
                time.sleep(0.02)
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


# ----------------------------------------------------------------------------- 消息构造
def new_id(from_agent: str, tid: str) -> str:
    """全局唯一 id：<WB|DB>-<tid>-<ms十六进制><4位随机hex>；同 agent 多进程不靠自增。"""
    pre = "WB" if from_agent == "workbuddy" else "DB"
    t = str(tid or "na")
    stamp = format(int(time.time() * 1000), "x")
    return f"{pre}-{t}-{stamp}{secrets.token_hex(2)}"


def live_prefix(msg: dict) -> str:
    """--live 实时投递的统一前缀（方案 v2 §3）：[M-<id>][task <tid>][from doubao]。"""
    return LIVE_PREFIX.format(mid=msg.get("id", ""), task=msg.get("task", ""), frm=msg.get("from", ""))


def make_msg(from_agent: str, task: str, mtype: str, text: str, reply_to: str = "",
             urgency: str = "normal", options=None, default: str = "", deadline: str = "",
             meta=None, msg_id: str | None = None) -> dict:
    """构造一条标准消息（schema=1，字段齐全）。from_agent: workbuddy|doubao。"""
    from_agent = str(from_agent).strip().lower()
    if from_agent == "workbuddy":
        to_agent = "doubao"
        if mtype not in WB_TYPES:
            raise ValueError(f"WorkBuddy 不能写类型 {mtype!r}（允许：{', '.join(WB_TYPES)}）")
    elif from_agent == "doubao":
        to_agent = "workbuddy"
        if mtype not in DB_TYPES:
            raise ValueError(f"豆包不能写类型 {mtype!r}（允许：{', '.join(DB_TYPES)}）")
    else:
        raise ValueError(f"from 只能是 workbuddy / doubao，收到 {from_agent!r}")
    urg = str(urgency or "normal").strip().lower()
    if urg not in URGENCY:
        urg = "normal"
    mid = msg_id or new_id(from_agent, task)
    return {
        "schema": SCHEMA,
        "id": mid,
        "ts": _iso(),
        "from": from_agent,
        "to": to_agent,
        "task": str(task or ""),
        "type": str(mtype),
        "reply_to": str(reply_to or ""),
        "text": str(text or ""),
        "urgency": urg,
        "options": list(options or []),
        "default": str(default or ""),
        "deadline": str(deadline or ""),
        "meta": dict(meta or {}),
    }


MAX_ID_BYTES = 256
MAX_TASK_CHARS = 120
MAX_DEFAULT_CHARS = 100


def _jline(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _jbytes(obj: dict) -> int:
    return len(_jline(obj).encode("utf-8"))


def _encode_fit(msg: dict):
    """序列化为单行 JSON，保证 ≤2KB 且始终是合法 JSON。
    - id / reply_to 过长 fail-fast（抛 ValueError，避免截断破坏幂等/答复匹配）；
    - task 超长截到 120 字符并标记 truncated；
    - text 按 UTF-8 字节预算精确截断（追加 …），不劈坏多字节字符；
    - 仍超限时依次清空 meta/options、截断 default；再超限抛错不落盘。
    返回 (msg, line, truncated)。"""
    m = dict(msg)
    truncated = False
    for key in ("id", "reply_to"):
        val = str(m.get(key, "") or "")
        if len(val.encode("utf-8")) > MAX_ID_BYTES:
            raise ValueError(f"{key} 过长（{len(val.encode('utf-8'))} 字节 > {MAX_ID_BYTES}），拒绝写入")
    task = str(m.get("task", "") or "")
    if len(task) > MAX_TASK_CHARS:
        m["task"] = task[:MAX_TASK_CHARS - 1] + "…"
        truncated = True
    line = _jline(m)
    if len(line.encode("utf-8")) <= MAX_LINE_BYTES:
        return m, line, truncated
    orig_text = str(m.get("text", "") or "")
    # 先看其余字段能否装下（必要时清 meta/options、截 default）
    m["text"] = ""
    if _jbytes(m) > MAX_LINE_BYTES:
        if m.get("meta") or m.get("options"):
            m["meta"] = {}
            m["options"] = []
            truncated = True
        if len(str(m.get("default", "") or "")) > MAX_DEFAULT_CHARS:
            m["default"] = str(m.get("default", ""))[:MAX_DEFAULT_CHARS]
            truncated = True
        if _jbytes(m) > MAX_LINE_BYTES:
            raise ValueError("消息编码后超过 2KB（非正文字段过长），拒绝写入")
    # 精确按 UTF-8 字节预算截正文：二分最大前缀 + …
    if orig_text:
        m["text"] = orig_text
        if _jbytes(m) <= MAX_LINE_BYTES:
            line = _jline(m)
            return m, line, truncated
        truncated = True
        lo, hi = 0, len(orig_text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            cand = orig_text[:mid].rstrip()
            m["text"] = (cand + "…") if cand else "…"
            if _jbytes(m) <= MAX_LINE_BYTES:
                lo = mid
            else:
                hi = mid - 1
        cand = orig_text[:lo].rstrip()
        m["text"] = (cand + "…") if cand else "…"
        if _jbytes(m) > MAX_LINE_BYTES:
            # 极端：预算连省略号都放不下 → 放弃正文但要保证合法
            m["text"] = ""
            if _jbytes(m) > MAX_LINE_BYTES:
                raise ValueError("消息编码后超过 2KB，拒绝写入")
    line = _jline(m)
    if len(line.encode("utf-8")) > MAX_LINE_BYTES:
        raise ValueError("消息编码后超过 2KB，拒绝写入")
    try:
        if not isinstance(json.loads(line), dict):
            raise ValueError("not dict")
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"消息序列化自校验失败：{e}") from e
    return m, line, truncated


# ----------------------------------------------------------------------------- 文件读取
def rotate_path(p: Path) -> Path:
    return p.with_name(p.name + ".1")


def file_variants(p: Path) -> list[Path]:
    """读取顺序：先 .1（更早）再活动文件。"""
    return [rotate_path(p), p]


def maybe_rotate(p: Path, max_lines: int | None = None, max_age_days: float | None = None,
                 force: bool = False) -> bool:
    """轮转：活动文件超过 max_lines 行或超过 max_age_days 天 → 改名为 .1（覆盖旧 .1）。
    返回是否发生轮转。调用方负责持锁。max_lines/max_age_days 省略时取模块常量（调用时解析）。"""
    if max_lines is None:
        max_lines = ROTATE_LINES
    if max_age_days is None:
        max_age_days = ROTATE_DAYS
    p = Path(p)
    if not p.exists():
        return False
    try:
        st = p.stat()
    except OSError:
        return False
    do = bool(force)
    if not do and max_age_days and max_age_days > 0:
        if time.time() - st.st_mtime > max_age_days * 86400:
            do = True
    if not do and max_lines and max_lines > 0 and st.st_size > 1000:
        try:
            with open(p, "rb") as f:
                n = sum(1 for _ in f)
            if n > max_lines:
                do = True
        except OSError:
            return False
    if not do:
        return False
    try:
        os.replace(p, rotate_path(p))
        return True
    except OSError:
        return False


def _file_entries(p: Path):
    """逐行解析 jsonl，返回 [(start_off, end_off, obj|None)]；坏行 obj=None 并 audit bad_line。文件不存在返回 []。"""
    out = []
    try:
        raw = Path(p).read_bytes()
    except OSError:
        return out
    pos = 0
    n = len(raw)
    p = Path(p)
    while pos < n:
        nl = raw.find(b"\n", pos)
        end = n if nl == -1 else nl + 1
        chunk = raw[pos:end].strip()
        obj = None
        bad = ""
        if chunk:
            try:
                d = json.loads(chunk.decode("utf-8", "replace"))
                if isinstance(d, dict):
                    obj = d
                else:
                    bad = "not_object"
            except Exception as e:  # noqa: BLE001
                bad = type(e).__name__
        if bad:
            try:
                ws = p.parent.parent
                audit_once(ws, "bad_line", f"{p.name}:{pos}", file=p.name, offset=pos,
                           reason=bad, snippet=chunk.decode("utf-8", "replace")[:80])
            except Exception:  # noqa: BLE001
                pass
        out.append((pos, end, obj))
        pos = end
    return out


def read_path(p: Path) -> list[dict]:
    return [m for _, _, m in _file_entries(p) if m is not None]


def all_msgs(ws, which: str) -> list[dict]:
    """读某文件全部消息：先 .1 再活动文件（时间顺序），按 id 去重保留最早一条。"""
    p = file_path(ws, which)
    seen = set()
    out = []
    for v in file_variants(p):
        for m in read_path(v):
            mid = m.get("id")
            if mid:
                if mid in seen:
                    continue
                seen.add(mid)
            out.append(m)
    return out


def find_by_id(ws, which: str, msg_id: str):
    for m in all_msgs(ws, which):
        if m.get("id") == msg_id:
            return m
    return None


def find_answer(ws, ask_id: str):
    """答复匹配（wb-lead 反转版）：双向扫描两个箱（含 .1）中 reply_to=ask_id 的 answer，
    只认文件顺序第一条（多条 answer 只取第一条）。"""
    for which in ("to_workbuddy", "to_doubao"):
        for m in all_msgs(ws, which):
            if m.get("type") == "answer" and m.get("reply_to") == ask_id:
                return m
    return None


def find_close(ws, ask_id: str):
    for which in ("to_workbuddy", "to_doubao"):
        for m in all_msgs(ws, which):
            if m.get("type") == "close" and m.get("reply_to") == ask_id:
                return m
    return None


def has_reply(ws, msg_id: str, rtype: str) -> bool:
    for which in ("to_workbuddy", "to_doubao"):
        for m in all_msgs(ws, which):
            if m.get("type") == rtype and m.get("reply_to") == msg_id:
                return True
    return False


def ask_count(ws, tid: str, from_agent: str = "workbuddy") -> int:
    """某方向某任务已发 ask 次数（含已答与超时；读 .1+活动文件）。
    默认统计主控（workbuddy→to_doubao）；执行方 sub.py ask 传 from_agent='doubao' 统计自己发出的 ask，
    防止任一方向突破每任务 5 次限额。"""
    from_agent = "doubao" if from_agent == "doubao" else "workbuddy"
    which = "to_workbuddy" if from_agent == "doubao" else "to_doubao"
    return sum(1 for m in all_msgs(ws, which)
               if m.get("type") == "ask" and m.get("from") == from_agent and m.get("task") == tid)


# ----------------------------------------------------------------------------- 事件折叠
def build_index(ws) -> dict:
    """读两文件并建索引：msgs / by_id / replies（reply_to → 回复消息列表，含跨文件）。"""
    wb = all_msgs(ws, "to_workbuddy")
    db = all_msgs(ws, "to_doubao")
    by_id = {}
    for m in wb + db:
        if m.get("id"):
            by_id.setdefault(m["id"], m)
    replies: dict[str, list[dict]] = {}
    for m in wb + db:
        rt = m.get("reply_to")
        if rt:
            replies.setdefault(str(rt), []).append(m)
    return {"to_workbuddy": wb, "to_doubao": db, "by_id": by_id, "replies": replies}


def derive_status(m: dict, replies: dict) -> str:
    """由事件折叠出消息状态：pending / acked / answered / closed / timeout / receipt。"""
    reps = replies.get(m.get("id", ""), [])
    types = [r.get("type") for r in reps]
    tp = m.get("type")
    if tp == "ask":
        if "close" in types:
            return "closed"
        if "answer" in types:
            return "answered"
        if "timeout" in types:
            return "timeout"
        if "receipt" in types:
            return "acked"
        return "pending"
    if tp == "receipt":
        return "receipt"
    if "receipt" in types:
        return "acked"
    return "pending"


def unread(ws, which: str, task: str = "", allow_other_task: bool = False,
           audit_cross: bool = True) -> list[dict]:
    """折叠后的未处理项（只读，不创建目录、不写回执）。
    which='to_doubao'（豆包侧 inbox）：WorkBuddy 发来的待回 ask（未答/未关/未超时，含已读未答）
      与其它未回执消息（blocked/risk/done/note/ping）；跳过 receipt/timeout。
    which='to_workbuddy'（WB 侧 check）：豆包发来的未回执消息（assign/answer/stop/close/note）；跳过 receipt。
    task 非空且未 allow_other_task：其他 task 的消息不消费并记 audit cross_task_reject。
    """
    ws = Path(ws)
    if not box_exists(ws):
        return []
    idx = build_index(ws)
    key = "to_doubao" if which in ("to_doubao", "doubao") else "to_workbuddy"
    expect_from, expect_to = ("workbuddy", "doubao") if key == "to_doubao" else ("doubao", "workbuddy")
    cmdname = "inbox" if key == "to_doubao" else "check"
    res = []
    for m in idx[key]:
        if m.get("from") != expect_from:
            continue
        if m.get("to") != expect_to:
            if audit_cross:
                audit(ws, "cross_task_reject", msg_id=m.get("id"), reason="bad_to",
                      got_to=m.get("to"), want_to=expect_to, cmd=cmdname)
            continue
        tp = m.get("type")
        if tp == "receipt":
            continue
        st = derive_status(m, idx["replies"])
        if key == "to_doubao":
            if tp == "timeout":
                continue
            if tp == "ask":
                if st in ("answered", "closed", "timeout"):
                    continue
            elif st != "pending":
                continue
        else:
            if st != "pending":
                continue
        if task and m.get("task") != task:
            if not allow_other_task:
                if audit_cross:
                    audit(ws, "cross_task_reject", msg_id=m.get("id"), task=m.get("task"),
                          want=task, cmd=cmdname)
                continue
        item = dict(m)
        item["status"] = st
        res.append(item)
    return res


def digest(ws, task: str = "") -> dict:
    """消息箱概况（只读、不创建目录）：供 board / escort --inbox / wait / inbox --summary 用。
    task 非空时只统计该任务的消息与 URGENT 行。
    urgent=URGENT 历史累计条数；pending_urgent=其中仍处于未处理（unread）的条数。"""
    ws = Path(ws)
    b = box_dir(ws)
    if not b.is_dir():
        return {"box": False, "unread": 0, "pending_ask": 0, "unacked": 0, "urgent": 0, "pending_urgent": 0}
    items = unread(ws, "to_doubao", task="", allow_other_task=True, audit_cross=False)
    if task:
        items = [it for it in items if it.get("task") == task]
    pending_ask = sum(1 for it in items if it.get("type") == "ask")
    unacked = sum(1 for it in items if it.get("type") != "ask")
    unread_ids = {str(it.get("id")) for it in items if it.get("id")}
    urgent_n = 0
    pending_urgent_ids = set()
    up = b / URGENT_NAME
    if up.exists():
        try:
            for ln in up.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                try:
                    d = json.loads(ln)
                except Exception:  # noqa: BLE001
                    continue
                if task and d.get("task") != task:
                    continue
                urgent_n += 1
                mid = str(d.get("msg_id") or "")
                if mid and mid in unread_ids:
                    pending_urgent_ids.add(mid)
        except OSError:
            pass
    return {"box": True, "unread": pending_ask + unacked, "pending_ask": pending_ask,
            "unacked": unacked, "urgent": urgent_n, "pending_urgent": len(pending_urgent_ids)}


# ----------------------------------------------------------------------------- 追加写入
def append(ws, msg: dict, force: bool = False) -> dict:
    """追加一条消息（幂等；自动创建消息箱目录/文件；必要时轮转；豆包的 urgent/ask/blocked 追加 URGENT）。
    force=False 时对 note/stop/close 做 10 分钟内容指纹去重（from+to+task+type+text+reply_to 全同即返回原 msg_id，
    审计记 duplicate），防主控自动重试造成重复通知；显式 force=True 绕过。
    返回 {"msg": 实际落盘/已存在消息, "written": bool, "duplicate": bool, "truncated": bool}。"""
    ws = Path(ws)
    b = ensure_box(ws)
    m = dict(msg)
    mtype = m.get("type")
    frm = m.get("from")
    if frm not in ("workbuddy", "doubao"):
        raise ValueError(f"消息 from 非法：{frm!r}")
    if frm == "workbuddy" and mtype not in WB_TYPES:
        raise ValueError(f"WorkBuddy 不能写类型 {mtype!r}")
    if frm == "doubao" and mtype not in DB_TYPES:
        raise ValueError(f"豆包不能写类型 {mtype!r}")
    m, line, trunc = _encode_fit(m)
    which = "to_workbuddy" if m.get("to") == "workbuddy" else "to_doubao"
    try:
        with file_lock(b):
            p = file_path(ws, which)
            if maybe_rotate(p):
                audit(ws, "rotate", file=p.name)
            existing = all_msgs(ws, which)
            for old in existing:
                if old.get("id") == m.get("id"):
                    audit(ws, "duplicate", msg_id=m.get("id"), file=p.name, task=m.get("task"), type=mtype)
                    return {"msg": old, "written": False, "duplicate": True, "truncated": trunc}
            # 通知幂等：note/stop/close 10 分钟内完全相同内容直接返回原 id（防 notify --live 重试双投）
            if not force and mtype in ("note", "stop", "close"):
                _dup = None
                for old in existing:
                    if all(old.get(k) == m.get(k) for k in ("from", "to", "task", "type", "text", "reply_to")):
                        try:
                            age = (datetime.now(TZ) - datetime.fromisoformat(str(old.get("ts", "")))).total_seconds()
                        except Exception:  # noqa: BLE001
                            age = 1e9
                        if 0 <= age < 600:
                            _dup = old
                            break
                if _dup is not None:
                    audit(ws, "duplicate", msg_id=_dup.get("id"), reason="notify_dedup",
                          file=p.name, task=m.get("task"), type=mtype, frm=frm)
                    return {"msg": _dup, "written": False, "duplicate": True, "truncated": trunc}
            # 业务唯一性：同文件内 receipt/answer 对同一 reply_to 只保留第一条（锁内判定，防并发重复）
            if mtype in ("receipt", "answer") and m.get("reply_to"):
                for old in existing:
                    if (old.get("type") == mtype and old.get("from") == frm
                            and old.get("reply_to") == m.get("reply_to")):
                        try:
                            audit_once(ws, "unique_reply", f"{mtype}:{frm}:{m.get('reply_to')}",
                                       existing_id=old.get("id"), rejected_id=m.get("id"),
                                       reply_to=m.get("reply_to"), task=m.get("task"), type=mtype)
                        except Exception:  # noqa: BLE001
                            pass
                        return {"msg": old, "written": False, "duplicate": True, "truncated": trunc}
            with open(p, "a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            audit(ws, "send", msg_id=m.get("id"), task=m.get("task"), type=mtype, frm=frm,
                  to=m.get("to"), reply_to=m.get("reply_to", ""), urgency=m.get("urgency", ""))
            if trunc:
                audit(ws, "truncated", msg_id=m.get("id"))
            # URGENT 仅豆包（执行方）写：ask / blocked / urgency=urgent；追加写不覆盖
            if frm == "doubao" and (m.get("urgency") == "urgent" or mtype in ("ask", "blocked")):
                up = b / URGENT_NAME
                rec = {"msg_id": m.get("id"), "task": m.get("task", ""), "type": mtype, "ts": m.get("ts", _iso())}
                with open(up, "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f.flush()
                audit(ws, "urgent", msg_id=m.get("id"), task=m.get("task", ""), type=mtype)
    except TimeoutError as e:
        raise OSError(str(e))
    return {"msg": m, "written": True, "duplicate": False, "truncated": trunc}


def append_quiet(ws, msg: dict):
    """append 的容错版：写失败记 audit append_failed 并返回 None（用于超时收尾等不阻塞主流程的补记）。"""
    try:
        return append(ws, msg)
    except Exception as e:  # noqa: BLE001
        audit(ws, "append_failed", msg_id=msg.get("id", ""), type=msg.get("type", ""),
              task=msg.get("task", ""), error=f"{type(e).__name__}: {e}")
        return None


def audit_seen(ws, event: str, msg_id: str) -> bool:
    """msg_audit.jsonl 里是否已有同 (event,msg_id) 记录（用于迟到答复等只记一次的审计）。"""
    p = Path(ws) / "logs" / "msg_audit.jsonl"
    if not p.exists():
        return False
    try:
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                d = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(d, dict) and d.get("event") == event and d.get("msg_id") == msg_id:
                return True
    except OSError:
        return False
    return False


def audit_once(ws, event: str, msg_id: str, **kw) -> bool:
    """同一 (event,msg_id) 只记一次。返回是否新写入。"""
    if not msg_id or audit_seen(ws, event, msg_id):
        return False
    audit(ws, event, msg_id=msg_id, **kw)
    return True


def scan_late_answers(ws) -> int:
    """扫描 to_workbuddy 里的 answer：若其 reply_to 的 ask 已有 timeout 回复 → 记 late_answer（每条一次）。"""
    ws = Path(ws)
    if not box_exists(ws):
        return 0
    idx = build_index(ws)
    n = 0
    for m in idx["to_workbuddy"]:
        if m.get("type") != "answer":
            continue
        rt = str(m.get("reply_to") or "")
        if not rt:
            continue
        if not any(r.get("type") == "timeout" for r in idx["replies"].get(rt, [])):
            continue
        if audit_once(ws, "late_answer", str(m.get("id") or ""), reply_to=rt,
                      task=m.get("task", ""), by="scan"):
            n += 1
    return n


def write_receipt(ws, from_agent: str, target: dict, text: str = "已读"):
    """为 target 写一条 receipt（幂等：同一 from_agent 对同一 target 只写一次）。返回 receipt 消息或 None。"""
    ws = Path(ws)
    tid = target.get("id", "")
    if not tid:
        return None
    idx = build_index(ws)
    for r in idx["replies"].get(tid, []):
        if r.get("type") == "receipt" and r.get("from") == from_agent:
            return None
    msg = make_msg(from_agent, target.get("task", ""), "receipt", text, reply_to=tid,
                   urgency="info", meta={"ack_of": target.get("type", "")})
    res = append(ws, msg)
    if res.get("duplicate"):
        return None
    audit(ws, "receipt", msg_id=msg["id"], reply_to=tid, by=from_agent, task=target.get("task", ""))
    return res["msg"]


# ----------------------------------------------------------------------------- 游标
def _cursor_zero() -> dict:
    return {"offset": 0, "last_id": "", "updated": ""}


def _line_id_before_offset(raw: bytes, offset: int) -> str:
    """返回 offset 之前最后一个可解析消息行的 id（跳过尾随坏行）；找不到返回 ''。"""
    end = offset
    while end > 0:
        if raw[end - 1:end] == b"\n":
            end -= 1
        if end <= 0:
            break
        start = raw.rfind(b"\n", 0, end) + 1
        chunk = raw[start:end].strip()
        if chunk:
            try:
                d = json.loads(chunk.decode("utf-8", "replace"))
                if isinstance(d, dict) and d.get("id"):
                    return str(d.get("id"))
            except Exception:  # noqa: BLE001
                pass
        end = start
    return ""


def _read_cursor_ex(ws, agent: str):
    """读游标并校验：返回 (cur, reset_reason)。校验顺序：corrupt → offset_overflow → offset_not_boundary → last_id。"""
    ws = Path(ws)
    b = box_dir(ws)
    if not b.is_dir():
        return _cursor_zero(), ""
    cp = cursor_path(ws, agent)
    cur = _cursor_zero()
    if cp.exists():
        try:
            d = json.loads(cp.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                raise ValueError("not dict")
            off = int(d.get("offset", 0))
            if off < 0:
                raise ValueError("offset<0")
            cur = {"offset": off, "last_id": str(d.get("last_id", "") or ""),
                   "updated": str(d.get("updated", "") or "")}
        except Exception as e:  # noqa: BLE001
            audit(ws, "cursor_reset", agent=agent, reason="corrupt", error=f"{type(e).__name__}: {e}")
            return _cursor_zero(), "corrupt"
    which = "to_workbuddy" if agent == "workbuddy" else "to_doubao"
    p = file_path(ws, which)
    raw = b""
    if p.exists():
        try:
            raw = p.read_bytes()
        except OSError:
            raw = b""
    size = len(raw)
    if cur["offset"] > size:
        audit(ws, "cursor_reset", agent=agent, reason="offset_overflow", offset=cur["offset"], size=size)
        return _cursor_zero(), "offset_overflow"
    if cur["offset"] > 0:
        off = cur["offset"]
        if off > len(raw) or raw[off - 1:off] != b"\n":
            audit(ws, "cursor_reset", agent=agent, reason="offset_not_boundary", offset=off)
            return _cursor_zero(), "offset_not_boundary"
        lid = cur["last_id"]
        actual = _line_id_before_offset(raw, off)
        if not lid:
            audit(ws, "cursor_reset", agent=agent, reason="last_id_missing", offset=off, actual_id=actual)
            return _cursor_zero(), "last_id_missing"
        if not actual or actual != lid:
            audit(ws, "cursor_reset", agent=agent, reason="last_id_mismatch", offset=off,
                  expected_last_id=lid, actual_id=actual)
            return _cursor_zero(), "last_id_mismatch"
    return cur, ""


def read_cursor(ws, agent: str) -> dict:
    """读游标（只读）。缺失/损坏/越界/非换行边界/last_id 不一致 → 归零并记 audit（cursor_reset）。"""
    return _read_cursor_ex(ws, agent)[0]


def write_cursor(ws, agent: str, offset: int, last_id: str = "") -> dict:
    ws = Path(ws)
    off = int(offset)
    lid = str(last_id or "").strip()
    if off < 0:
        off = 0
    if off > 0 and not lid:
        audit(ws, "cursor_reset", agent=agent, reason="last_id_missing", offset=off)
        off, lid = 0, ""
    b = ensure_box(ws)
    data = {"offset": off, "last_id": lid, "updated": _iso()}
    with file_lock(b):
        cp = cursor_path(ws, agent)
        tmp = cp.with_name(cp.name + f".tmp.{os.getpid()}")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(data, ensure_ascii=False))
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
            os.replace(tmp, cp)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    return data


def read_new_ex(ws, agent: str):
    """读游标之后的「新事件」。返回 (msgs, cur, reset, reset_reason)；不推进游标。"""
    ws = Path(ws)
    cur, reason = _read_cursor_ex(ws, agent)
    which = "to_workbuddy" if agent == "workbuddy" else "to_doubao"
    p = file_path(ws, which)
    if not p.exists():
        return [], cur, bool(reason), reason
    try:
        raw = p.read_bytes()
    except OSError:
        return [], cur, bool(reason), reason
    off = cur["offset"]
    reset = bool(reason)
    if off > len(raw):
        off = 0
        reset = True
        reason = reason or "offset_overflow"
    if off > 0 and raw[off - 1:off] != b"\n":
        off = 0
        reset = True
        reason = reason or "offset_not_boundary"
    msgs = []
    # 解析 offset 之后的片段（直接按行切，不依赖整文件 _file_entries，避免前面坏行影响）
    pos = off
    n = len(raw)
    while pos < n:
        nl = raw.find(b"\n", pos)
        end = n if nl == -1 else nl + 1
        chunk = raw[pos:end].strip()
        if chunk:
            bad = ""
            try:
                d = json.loads(chunk.decode("utf-8", "replace"))
                if isinstance(d, dict):
                    msgs.append(d)
                else:
                    bad = "not_object"
            except Exception as e:  # noqa: BLE001
                bad = type(e).__name__
            if bad:
                try:
                    audit_once(ws, "bad_line", f"{p.name}:{pos}", file=p.name, offset=pos,
                               reason=bad, snippet=chunk.decode("utf-8", "replace")[:80])
                except Exception:  # noqa: BLE001
                    pass
        pos = end
    if reset:
        cur = dict(cur)
        cur["offset"] = off
    return msgs, cur, reset, reason


def read_new(ws, agent: str):
    """读游标之后的「新事件」。返回 (msgs, cur, reset)；不推进游标。"""
    msgs, cur, reset, _reason = read_new_ex(ws, agent)
    return msgs, cur, reset


def _cursor_consumed(m: dict, replies: dict, agent: str) -> bool:
    tp = m.get("type")
    if tp == "receipt":
        return True
    if tp == "timeout":
        return True  # 超时通知是终态事件（wb-lead 反转版：任一方写的 timeout 读取方都可直接越过）
    reps = replies.get(m.get("id", ""), [])
    if agent == "workbuddy":
        return any(r.get("type") == "receipt" and r.get("from") == "workbuddy" for r in reps)
    return any(r.get("from") == "doubao" and r.get("type") in ("receipt", "answer", "close") for r in reps)


def advance_cursor(ws, agent: str) -> dict:
    """按「事件折叠」推进游标：只越过已处理（receipt/answer/close/timeout）的最长前缀，遇到未处理即停。
    游标写加锁 + 原子替换。返回新游标（附 blocked_by：卡住游标的第一条未处理消息 id，全部消费时为空串）。"""
    ws = Path(ws)
    b = box_dir(ws)
    if not b.is_dir():
        data = _cursor_zero()
        data["blocked_by"] = ""
        return data
    idx = build_index(ws)
    which = "to_workbuddy" if agent == "workbuddy" else "to_doubao"
    p = file_path(ws, which)
    offset, last_id, blocked_by = 0, "", ""
    for _, end, m in _file_entries(p) if p.exists() else []:
        if m is None:
            offset = end
            continue
        if not _cursor_consumed(m, idx["replies"], agent):
            blocked_by = str(m.get("id") or "")
            break
        offset = end
        last_id = str(m.get("id") or "")
    data = write_cursor(ws, agent, offset, last_id)
    data["blocked_by"] = blocked_by
    return data
