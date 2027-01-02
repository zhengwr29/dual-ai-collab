#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wlb.py —— wb-lead-collab 主控调度器（WorkBuddy Lead Bridge）。

角色（与 dual-ai-collab 相反）：**WorkBuddy = 主控**，豆包 = 副手/执行方。
工作区协议与 dual-ai-collab (dab v6) 保持兼容：任务卡 / 派工单 / outbox 产物 /
DONE 完成标记 / 报告箱 / shared 归档 / 双向消息箱 全部同构，只是派发方向反转。

核心思路（比 dab 更稳的两处简化）：
  * 交卷检测只认 DONE 标记文件（sha256 指纹防旧件重放），不解析对方聊天回复；
  * 催办经 knock.py（豆包 CDP 通道）推送；通道不可用时降级为提示人工转交，不阻塞验收。

主控命令：doctor / init / send / knock / ack / status / board / wait / escort /
          verify / collect / compare / abort / revise / msg / answer / notify
仅派发给 doubao（本技能内执行方恒为豆包）。

纯 Python 标准库；Python 3.9+。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

try:
    import msgbox  # noqa: F401  同目录消息箱库（角色反转版）
except Exception as _e:  # pragma: no cover
    print(f"[wlb] 致命：无法导入同目录 msgbox.py：{_e}", file=sys.stderr)
    raise SystemExit(1)

try:
    from version import __version__, VERSION_LINE  # noqa: F401
except Exception:  # pragma: no cover
    __version__ = "1.0.0"
    VERSION_LINE = f"wb-lead-collab v{__version__}"

LEAD_AGENT = "workbuddy"       # 主控（本机 WorkBuddy）
SUB_AGENT = "doubao"           # 副手/执行方（豆包）
DEFAULT_AGENTS = [SUB_AGENT]   # 派发对象只能是豆包（与 dab 剔除 Loomy 后同风格）
AGENT_LABEL = {LEAD_AGENT: "WorkBuddy（主控）", SUB_AGENT: "豆包（副手/执行方）"}
KIND_LABELS = {"csv": "CSV", "text": "纯文本", "md": "Markdown"}
REPORT_STAGES = ("read", "parse", "write", "verify", "done")


class WlbError(Exception):
    """可读错误：CLI 捕获后打印中文信息并以 rc=1 退出，不给堆栈。"""


# ----------------------------------------------------------------------------- 基础工具
def now() -> datetime:
    return datetime.now()


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def ws_root(ws: str) -> Path:
    return Path(ws).expanduser().resolve()


def report_file(ws) -> Path:
    return Path(ws) / "报告箱" / "report.jsonl"


def load_state(ws) -> dict:
    p = ws_root(ws) / "state.json"
    if not p.exists():
        raise WlbError(f"工作区未初始化（找不到 {p}）；先运行 wlb.py init <工作区>")
    try:
        return json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception as e:  # noqa: BLE001
        raise WlbError(f"state.json 损坏：{e}；可从 state.json.bak 恢复（复制覆盖后重试）")


def save_state(ws, st: dict) -> None:
    p = ws_root(ws) / "state.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    try:
        (p.parent / "state.json.bak").write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


@contextmanager
def _state_lock(ws, timeout: float = 10.0):
    """工作区级跨进程互斥锁（msvcrt/fcntl），超时给可读报错。"""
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
                    raise WlbError(f"获取工作区状态锁超时（{timeout:.0f} 秒）：{lp}；"
                                   "可能有另一个 wlb 命令正在运行，请稍后重试")
                time.sleep(0.05)
        yield
    finally:
        if got:
            try:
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
    """锁内「重读 → 改 → 原子写回」，消除并发丢更新。"""
    with _state_lock(ws):
        st = load_state(ws)
        out = fn(st)
        save_state(ws, st)
        return out


def audit(ws, **kw) -> None:
    p = ws_root(ws) / "logs" / "audit.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": iso(), **kw}, ensure_ascii=False) + "\n")


def log_event(ws, tid: str, event: str, note: str = "") -> None:
    def _append(st: dict):
        if tid in st.get("tasks", {}):
            st["tasks"][tid].setdefault("history", []).append({"ts": iso(), "event": event, "note": note})
    update_state(ws, _append)
    audit(ws, tid=tid, event=event, note=note)


def get_task(st: dict, tid: str) -> dict:
    if tid not in st.get("tasks", {}):
        raise WlbError(f"找不到任务 {tid}（现有：{', '.join(st['tasks']) or '无'}）")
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
    """结果 CSV 解码：UTF-16 BOM → utf-16；utf-8-sig → gb18030 兜底。返回 (text, 编码名, 是否转换)。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        enc = "utf-16"
    else:
        try:
            return raw.decode("utf-8-sig"), "utf-8", False
        except UnicodeDecodeError:
            enc = "gb18030"
    return raw.decode(enc), enc, enc != "utf-8"


def read_csv_rows(p: Path):
    """读 CSV（兼容 UTF-8/GBK/UTF-16），返回 (表头, 数据行)。"""
    text, _enc, _c = _decode_csv_bytes(p.read_bytes())
    rows = list(csv.reader(io.StringIO(text)))
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        return None, []
    return rows[0], rows[1:]


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def done_fp(ws, t: dict) -> str:
    """DONE 文件内容指纹（防旧件重放：退回后不重写 DONE 就不会再次触发验收）。"""
    p = ws_root(ws) / t["done_file"]
    if not p.exists():
        return ""
    return sha256_file(p)


def _read_reports(ws, tid: str = "") -> list[dict]:
    p = report_file(ws)
    if not p.exists():
        return []
    out = []
    seen_rids = set()  # 按 rid 去重（防副手重试导致的同秒重复行）
    seen_legacy = set()  # 无 rid 的旧条目：按 (task,pct,stage,text,ts) 内容指纹去重
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            m = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if tid and str(m.get("task", "")) != tid:
            continue
        rid = str(m.get("rid", ""))
        if rid:
            if rid in seen_rids:
                continue
            seen_rids.add(rid)
        else:
            fp = (m.get("task"), m.get("pct"), m.get("stage"), m.get("text"), m.get("ts"))
            if fp in seen_legacy:
                continue
            seen_legacy.add(fp)
        out.append(m)
    return out


def _validate_report_entry(m: dict) -> tuple[dict, bool]:
    """pct 0-100 整数（越界夹取并 WARNING；非数字/小数报错）；stage 枚举。返回 (规范化条目, 是否越界告警)。"""
    raw_pct = m.get("pct")
    pct: int
    if isinstance(raw_pct, bool):
        raise WlbError(f"pct 不能是布尔值：{raw_pct!r}")
    if isinstance(raw_pct, int):
        pct = raw_pct
    elif isinstance(raw_pct, str) and re.fullmatch(r"-?\d+", raw_pct.strip()):
        pct = int(raw_pct.strip())
    else:
        raise WlbError(f"pct 必须是 0-100 的整数，收到 {raw_pct!r}")
    warned = False
    if not (0 <= pct <= 100):
        pct = max(0, min(100, pct))
        warned = True
    stage = str(m.get("stage", ""))
    if stage not in REPORT_STAGES:
        raise WlbError(f"stage 只认 {'|'.join(REPORT_STAGES)}，收到 {stage!r}")
    entry = {"agent": str(m.get("agent", "")), "task": str(m.get("task", "")), "pct": pct,
             "stage": stage, "text": str(m.get("text", "")), "ts": str(m.get("ts") or iso())}
    return entry, warned


def append_report(ws, m: dict) -> dict:
    entry, warned = _validate_report_entry(m)
    p = report_file(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
    return entry, warned


def _msgbox_assign(ws, tid: str, title: str, note: str = "") -> str:
    """send 成功后向 to_doubao 记一条 assign（同任务已有则不重复）。返回 msg_id 或空。"""
    try:
        for m in msgbox.all_msgs(ws, "to_doubao"):
            if m.get("type") == "assign" and m.get("task") == tid:
                return ""
        res = msgbox.append(ws, msgbox.make_msg(LEAD_AGENT, tid, "assign", title or "新任务", meta={"note": note}))
        return str(res["msg"].get("id", ""))
    except Exception as e:  # noqa: BLE001
        audit(ws, tid=tid, event="assign_msgbox_failed", error=f"{type(e).__name__}: {e}")
        return ""


# ----------------------------------------------------------------------------- 任务卡模板
CARD_TMPL = """# 任务卡 {tid}

| 项 | 内容 |
|---|---|
| 任务ID | {tid} |
| 派发给 | {label}（{agent}） |
| 创建时间 | {created} |
| 截止时间 | {deadline} |
| 优先级 | {priority} |
| 模型要求 | {model_req} |

## 一、任务内容
{brief}

> 产物路径：`{out_abs}`（{kind_summary}）；完成标记：`{done_abs}`

## 二、硬性产出（缺一不算完成）
1. **结果文件**：`{out_abs}`
{kind_block}
2. **完成标记**：`{done_abs}`（JSON，UTF-8）
   `{{"task": "{tid}", "agent": "{agent}", "status": "ok", "rows": <{rows_label}>, "notes": "..."}}`
   - 无法完成时：`status` 改为 `"blocked"`，并在 `notes` 里写清卡在哪一步、需要什么支持
3. 产出写完后不要再改；被主控退回时，按 `tasks/{tid}_退回单_*.md` 修改并重写 DONE 文件（内容变了才算新交卷）

## 三、禁止事项
- 只写上面两个文件；不要改动工作区里其他文件，也不要动任何输入文件（只读）
- 例外：本任务专用报告箱 `{report_abs}` 的进度报告（第四节）是唯一豁免，可以按格式追加
- 不要把结果只回复在对话里而不落盘——**没有文件即视为未完成**

## 四、进度报告（开工必须先报一条；主控靠它确认你真的开工了）
**开工第一件事**：报一条 pct=0 的报告；之后每个阶段（read 读输入 / parse 解析 / write 写结果 / verify 自检 / done 完成）各报一条。两种方式任选其一：
1. 往**本任务专用报告箱**追加一行 JSON（UTF-8，**追加**，一行一条，不要覆盖已有内容）：
   - 文件：`{report_abs}`
   - 格式：`{{"agent": "{agent}", "task": "{tid}", "pct": <0-100 的整数>, "stage": "read|parse|write|verify|done", "text": "一句话进展或卡点"}}`
2. 或直接运行一行命令（等价于方式 1，推荐）：
   `python "{sub_abs}" report "{ws_abs}" {tid} --pct 0 --stage read --text "开工：<一句话计划>"`
- 只报关键节点，不要刷屏；卡住时 pct 保持当前值，text 写清卡在哪一步、缺什么（DONE 仍按第二节写 blocked）
- 注：阶段报告用于主控观察进度/发现停滞，**不是验收必需项**；验收只认第二节的结果文件与 DONE

## 五、回执与提问（消息箱）
- 有疑问时向主控提问（阻塞等答，每任务最多 5 次）：
  `python "{sub_abs}" ask "{ws_abs}" --task {tid} --text "问题" --default "<超时默认值>" --timeout 90`
- 报风险/卡点/知会：`python "{sub_abs}" say "{ws_abs}" --task {tid} --type risk|blocked|note --text "…"`
- 主控会自动按文件验收（wlb.py verify）；回复完一轮但没有写出第二节产物时，主控会自动催办。
"""

KNOCK_TMPL = """【新任务 {tid}】{title}
1. 先完整读任务卡：{card_abs}
2. 按卡执行，产出写到卡里指定的路径
3. 完成后写 DONE 文件（格式见任务卡第二节）
4. 开工先报一条（见任务卡第四节）：`python "{sub_abs}" report "{ws_abs}" {tid} --pct 0 --stage read --text "开工：…"`
截止：{deadline} ｜ 派单：WorkBuddy（主控）
"""


def _card_kind_parts(kind: str, cols: list, key: str, min_rows: int, min_bytes: int, expect: list):
    if kind == "csv":
        block = ("   - UTF-8 编码的 CSV（首行为表头；UTF-16/GBK 会被转码，但请直接存 UTF-8）\n"
                 f"   - 表头必须包含：{'、'.join(cols)}\n"
                 f"   - 数据行数不少于 {min_rows} 行；主键列「{key}」不得为空、不得重复")
        summary = f"CSV；表头：{'、'.join(cols)}；主键：{key}；不少于 {min_rows} 行"
        return block, summary, "结果文件数据行数"
    klabel = "纯文本文件（text）" if kind == "text" else "Markdown 文件（md）"
    exp = "、".join(expect) if expect else "（无额外关键字要求，非空即可）"
    block = (f"   - UTF-8 编码的{klabel}，直接写正文（不要写成二进制或其它编码）\n"
             f"   - 文件大小不少于 {min_bytes} 字节；非空行数不少于 {min_rows} 行\n"
             f"   - 内容必须包含：{exp}")
    summary = f"{KIND_LABELS.get(kind, kind)}；不少于 {min_bytes} 字节；非空行不少于 {min_rows} 行"
    if expect:
        summary += f"；必含：{'、'.join(expect)}"
    return block, summary, "结果文件非空行数"


# ----------------------------------------------------------------------------- doctor / init
def _find_doubao_exe() -> str:
    env = os.environ.get("DAB_DOUBAO_EXE", "").strip()
    if env and Path(env).exists():
        return env
    cands = []
    for drive in ("C", "D", "E", "F"):
        cands += [
            Path(f"{drive}:/DoubaoWork/LocalDoubaoWork/Application/DoubaoWork.exe"),
            Path(f"{drive}:/DoubaoWork/Application/DoubaoWork.exe"),
        ]
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "DoubaoWork.old" / "Application" / "DoubaoWork.exe"
    cands.append(local)
    for c in cands:
        try:
            if c.exists():
                return str(c)
        except OSError:
            continue
    return ""


_DOCTOR_ANCHORS = (
    ("侧栏会话项", "conversation-list-v2-item", "knock.py"),
    ("会话 id 属性", "data-conversation-id", "knock.py"),
    ("选中态属性", "data-conversation-active", "knock.py"),
    ("滚动可见 + 命中检查", "elementFromPoint", "knock.py"),
    ("生成中停止键", "chat_input_local_break_button", "knock.py"),
    ("模型触发器", "chat_input_action_model", "knock.py"),
    ("模型菜单", "model-menu-v4", "knock.py"),
    ("新工作任务", "sidebar_nav_item", "knock.py"),
    ("气泡用户容器", "relative min-w-0 max-w-full", "knock.py"),
)


def _doctor_anchor_drift(s1: dict, s2: dict) -> tuple[bool, bool, str]:
    """两次在线采样判定锚点漂移。返回 (hard_conflict, soft_warning, 说明)。
    hard：发送键与 break 同时可见（确定冲突）；
    soft：连续两次 break 可见且回复文本长度未增长（疑似空闲态复用 testid 或客户端改版，仅告警不误判为阻塞）。"""
    if s1.get("both") or s2.get("both"):
        return True, False, "发送按钮与 break 锚点同时可见 → 锚点漂移标红；设 WB_BUSY_ANCHOR=text 回退文字按钮锚点"
    if s1.get("brk") and s2.get("brk") and int(s1.get("text_len") or 0) == int(s2.get("text_len") or 0):
        return False, True, ("连续两次（间隔 2s）break 可见且回复文本长度未增长 → 疑似空闲态仍有 break 锚点/客户端改版；"
                             "可先确认是否正在思考，或设 WB_BUSY_ANCHOR=text 回退")
    return False, False, "空闲态发送与 break 不冲突"


def _doctor_anchor_check() -> tuple[bool, list[str]]:
    """静态锚点清单 + CDP 在线时检查「空闲态发送键与 break 锚点是否同时可见」。"""
    lines = []
    all_ok = True
    srcs = {nm: Path(_HERE, nm).read_text(encoding="utf-8") for nm in ("knock.py", "wlb.py")}
    for label, anchor, fname in _DOCTOR_ANCHORS:
        ok = anchor in srcs.get(fname, "")
        all_ok = all_ok and ok
        lines.append(f"  {'✓' if ok else '✗'} {label}（{anchor} @ {fname}）")
    try:
        import knock as _kn
        p = _knock_port()
        if not _kn.cdp_alive(p):
            lines.append("  · 在线锚点自检：CDP 不在线，跳过（空闲态 break/发送 冲突检查未执行）")
            return all_ok, lines
        c, t, err = _kn._chat_open(p)
        if not c:
            lines.append(f"  · 在线锚点自检：无聊天页（{err}）")
            return all_ok, lines
        try:
            st = _kn._chat_state(c)
            js = r"""
(() => {
  const vis = el => { if (!el || el.offsetParent === null) return false;
    const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const brk = [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')].some(vis);
  const box = document.querySelector('.guidance-input-actions') || document.body;
  const send = [...box.querySelectorAll('button,[role="button"],[data-testid],#flow-end-msg-send')].filter(vis).some(b =>
    ((b.getAttribute('aria-label') || '').trim() === '发送') || ((b.innerText || '').trim() === '发送') ||
    b.getAttribute('data-testid') === 'send_message' || b.id === 'flow-end-msg-send');
  return JSON.stringify({brk, send, both: brk && send,
                         free: [...document.querySelectorAll('[data-testid="chat_input_local_break_button"]')].filter(vis).length});
})()
"""
            d = json.loads(c.ev(js) or "{}")
            s1 = {"both": bool(d.get("both")), "brk": bool(d.get("brk")),
                  "send": bool(d.get("send")), "text_len": len(_kn._stop_reply_snapshot(c))}
            time.sleep(2.0)
            d2 = json.loads(c.ev(js) or "{}")
            s2 = {"both": bool(d2.get("both")), "brk": bool(d2.get("brk")),
                  "send": bool(d2.get("send")), "text_len": len(_kn._stop_reply_snapshot(c))}
        finally:
            c.close()
        hard, soft, detail = _doctor_anchor_drift(s1, s2)
        busy = bool(st.get("busy"))
        if hard:
            all_ok = False
            lines.append(f"  ✗ 在线锚点自检：STATE={st.get('stage')} {detail}")
        elif soft:
            lines.append(f"  ⚠ 在线锚点自检：STATE={st.get('stage')} busy={busy} {detail}")
        else:
            lines.append(f"  ✓ 在线锚点自检：STATE={st.get('stage')} busy={busy} brk={s2['brk']} send={s2['send']}"
                         + ("（空闲态发送与 break 不冲突）" if s2["send"]
                            else "（空输入框未渲染发送键，break 也未出现，无冲突）"))
    except Exception as e:  # noqa: BLE001
        all_ok = False
        lines.append(f"  ✗ 在线锚点自检异常：{type(e).__name__}: {e}")
    return all_ok, lines


def _report_validate(pct_raw, stage: str, task: str) -> tuple[dict, str]:
    """报告参数校验：pct 数字整数字符串/整数，越界夹取并 warning；非数字/小数、非法 stage、缺 task 报错。"""
    if not str(task or "").strip():
        return {}, "缺少 --task（报告必须归属任务号）"
    stg = str(stage or "").strip()
    if stg not in REPORT_STAGES:
        return {}, f"--stage 只认 {'|'.join(REPORT_STAGES)}，收到 {stage!r}"
    raw = str(pct_raw).strip() if pct_raw is not None else ""
    if not raw or not (raw.lstrip("-").isdigit()):
        return {}, f"--pct 必须是整数（数字字符串可），收到 {pct_raw!r}"
    pct = int(raw)
    warn = ""
    if not (0 <= pct <= 100):
        pct = max(0, min(100, pct))
        warn = f"pct 越界已夹取到 {pct}"
    return {"pct": pct, "stage": stg, "warning": warn}, ""


def _append_report(ws, agent: str, task: str, pct: int, stage: str, text: str, warning: str = "") -> dict:
    entry = {"rid": uuid.uuid4().hex[:12], "agent": agent, "task": task, "pct": pct,
             "stage": stage, "text": str(text or ""), "ts": iso()}
    if warning:
        entry["limit_warning"] = warning
    p = report_file(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
    return entry


def cmd_report(a) -> int:
    """主控补写进度报告（agent=workbuddy，与 sub.py report 的 agent=doubao 区分）。"""
    ws = ws_root(a.ws)
    v, err = _report_validate(getattr(a, "pct", None), getattr(a, "stage", ""), getattr(a, "task", ""))
    if err:
        raise WlbError(err)
    e = _append_report(ws, LEAD_AGENT, str(a.task).strip(), v["pct"], v["stage"],
                       getattr(a, "text", ""), v["warning"])
    if v["warning"]:
        print(f"[report] WARNING：{v['warning']}")
    print(f"[report] 已写（agent={LEAD_AGENT}）：pct={e['pct']} stage={e['stage']} rid={e['rid']}")
    print(f"  文件：{report_file(ws)}")
    return 0


def cmd_reports(a) -> int:
    ws = ws_root(a.ws)
    try:
        n = int(getattr(a, "n", 20))
    except (TypeError, ValueError):
        raise WlbError("--count 必须是整数")
    n = max(1, min(1000, n))
    items = _read_reports(ws)[-n:]
    if bool(getattr(a, "as_json", False)):
        print(json.dumps({"ws": str(ws), "count": len(items), "reports": items}, ensure_ascii=False))
        return 0
    if not items:
        print(f"[reports] 暂无报告：{report_file(ws)}")
        return 0
    print(f"[reports] 最近 {len(items)} 条（共 {len(_read_reports(ws))} 条）：")
    for m in items:
        print(f"  {m.get('ts', '')}  {m.get('agent', '')}  {m.get('task', '')}  "
              f"pct={m.get('pct')} stage={m.get('stage')}  {str(m.get('text', ''))[:100]}")
    return 0


def cmd_doctor(a) -> int:
    print(f"[doctor] {VERSION_LINE}")
    print(f"  Python：{sys.version.split()[0]}（需 3.9+）")
    # 豆包 CDP 通道
    port = _knock_port()
    online = False
    try:
        import knock as _knock
        online = bool(_knock.cdp_alive(port))
    except Exception as e:  # noqa: BLE001
        print(f"  knock.py 加载失败：{e}")
    print(f"  豆包 CDP 通道（127.0.0.1:{port}）：{'在线 ✓' if online else '不在线 ✗（knock.py status 看详情；--repair 看拉起指引）'}")
    exe = _find_doubao_exe()
    print(f"  豆包程序（DoubaoWork.exe）：{exe or '未找到（可用环境变量 DAB_DOUBAO_EXE 指定）'}")
    # 消息箱库自检
    try:
        _ = msgbox.make_msg(LEAD_AGENT, "T0", "note", "ping")
        print("  消息箱库 msgbox.py：加载正常（角色反转版）")
    except Exception as e:  # noqa: BLE001
        print(f"  消息箱库异常：{e}")
    if bool(getattr(a, "anchors", False)):
        ok_a, lines = _doctor_anchor_check()
        print("  [anchors] 锚点自检" + (" ✓" if ok_a else " ✗"))
        for ln in lines:
            print(ln)
        if not ok_a:
            print("  结论：锚点自检发现问题，先按上面提示修复/回退再操作 CDP 通道。")
            return 2
    print("  结论：文件协议随时可用；CDP 敲门通道不在线时走「手动转交派工单」降级路径（knock 干跑会打印内容）。")
    return 0


def cmd_init(a) -> int:
    ws = ws_root(a.ws)
    existed = (ws / "state.json").exists()
    for d in ("tasks", "shared", "logs", "报告箱", "消息箱"):
        (ws / d).mkdir(parents=True, exist_ok=True)
    for ag in (LEAD_AGENT, SUB_AGENT):
        for d in ("inbox", "outbox"):
            (ws / d / ag).mkdir(parents=True, exist_ok=True)
    if not existed:
        save_state(ws, {"schema": 1, "name": ws.name, "created_at": iso(),
                        "agents": [LEAD_AGENT, SUB_AGENT], "tasks": {}})
    st = load_state(ws)
    print(f"[init] 工作区：{ws}")
    print(f"  状态：{'已存在，未改动已有数据' if existed else '新建完成'}；任务数 {len(st['tasks'])}")
    print("  目录：tasks/（任务卡）  inbox/doubao/（派工单）  outbox/doubao/（豆包产物+DONE）  shared/（归档与比对）  报告箱/（进度报告）  消息箱/（双向消息）  logs/（审计）")
    return 0


# ----------------------------------------------------------------------------- send
def _parse_send_common(a):
    if a.brief == "-":
        brief = sys.stdin.read()
    else:
        bp = Path(a.brief)
        if not bp.exists():
            raise WlbError(f"任务说明文件不存在：{bp}")
        brief = bp.read_text(encoding="utf-8")
    brief = brief.strip()
    if not brief:
        raise WlbError("任务说明为空")
    kind = str(getattr(a, "out_kind", "") or "csv").strip().lower()
    if kind not in ("csv", "text", "md"):
        raise WlbError(f"--out-kind 只能是 csv / text / md，收到 {kind!r}")
    cols, key = [], ""
    if kind == "csv":
        cols = [c.strip() for c in str(getattr(a, "columns", "") or "").split(",") if c.strip()]
        if not cols:
            raise WlbError('--columns 不能为空，例如 --columns "密号,得分"（仅 --out-kind csv 必填）')
        key = (getattr(a, "key", "") or "").strip()
        if not key:
            raise WlbError("--key 必须指定（主键列名；仅 --out-kind csv 必填）")
        if key not in cols:
            raise WlbError(f"主键列「{key}」不在 columns {cols} 里")
    min_rows = int(getattr(a, "min_rows", 1) or 0)
    min_bytes = int(getattr(a, "min_bytes", 0) or 0)
    if min_rows < 0 or min_bytes < 0:
        raise WlbError("--min-rows / --min-bytes 不能为负数")
    raw_expect = getattr(a, "expect", None) or []
    if isinstance(raw_expect, str):
        raw_expect = [raw_expect]
    expect = []
    for x in raw_expect:
        s = str(x)
        if not s:
            raise WlbError("--expect 不能为空字符串")
        if s not in expect:
            expect.append(s)
    return brief, kind, cols, key, min_rows, min_bytes, expect


def cmd_send(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    agent = SUB_AGENT  # 本技能执行方恒为豆包
    brief, kind, cols, key, min_rows, min_bytes, expect = _parse_send_common(a)

    with _state_lock(ws):
        st = load_state(ws)
        tid = next_tid(st)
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

        kind_block, kind_summary, rows_label = _card_kind_parts(kind, cols, key, min_rows, min_bytes, expect)
        sub_abs = _HERE / "sub.py"
        model_req = str(getattr(a, "model", "") or "").strip()
        card = CARD_TMPL.format(
            tid=tid, label=AGENT_LABEL[agent], agent=agent, created=iso(created), deadline=iso(deadline),
            priority=a.priority, model_req=(model_req or "不指定（沿用窗口当前模型）"),
            brief=brief, out_abs=str(out_abs), done_abs=str(done_abs),
            kind_block=kind_block, kind_summary=kind_summary, rows_label=rows_label,
            report_abs=str(report_file(ws)), sub_abs=str(sub_abs), ws_abs=str(ws))
        (ws / card_rel).write_text(card, encoding="utf-8")

        knock_text = KNOCK_TMPL.format(tid=tid, title=a.title, card_abs=str(ws / card_rel),
                                       deadline=iso(deadline), sub_abs=str(sub_abs), ws_abs=str(ws))
        (ws / inbox_rel).write_text(knock_text, encoding="utf-8")

        st["tasks"][tid] = {
            "id": tid, "title": a.title, "to": agent, "priority": a.priority,
            "created_at": iso(created), "deadline": iso(deadline), "status": "dispatched",
            "card": card_rel, "inbox": inbox_rel,
            "model_required": model_req, "allow_paid_model": bool(getattr(a, "allow_paid_model", False)),
            "outputs": [{"name": out_name, "path": f"outbox/{agent}/{out_name}", "kind": kind,
                         "required_columns": cols, "min_rows": min_rows, "key": key,
                         "min_bytes": min_bytes, "expect": list(expect)}],
            "done_file": f"outbox/{agent}/{done_name}",
            "attempts": 0, "done_fp": "", "history": [{"ts": iso(), "event": "dispatched", "note": a.note or ""}],
        }
        save_state(ws, st)
    audit(ws, tid=tid, event="dispatched", to=agent, title=a.title)
    asg_id = _msgbox_assign(ws, tid, a.title, a.note or "")

    print(f"[send] 已建任务 {tid} → {AGENT_LABEL[agent]}  截止 {iso(deadline)}")
    print(f"  任务卡：{ws / card_rel}")
    print(f"  派工单：{ws / inbox_rel}")
    print(f"  等产出：{out_abs}")
    print(f"  等标记：{done_abs}")
    print(f"  产物类型：{kind}（{kind_summary}）")
    if model_req:
        print(f"  模型要求：{model_req}" + ("（已允许超倍率 --allow-paid-model）" if getattr(a, "allow_paid_model", False) else "（默认倍率阈值 0.1x）"))
    print(f"  下一步：python wlb.py knock {ws} {tid} --live   （CDP 不在线会打印手动转交指引）")
    print(f"  之后：python wlb.py escort {ws} {tid}（自动验收+归档+催办）或 wait / board")
    if asg_id:
        print(f"  消息箱：assign 已记入 to_doubao（{asg_id}）")
    return 0


# ----------------------------------------------------------------------------- knock（敲门）
def _knock_port() -> int:
    try:
        return int(os.environ.get("DAB_DOUBAO_PORT", "9222"))
    except ValueError:
        return 9222


def resolve_chat(ws, cli_chat: str = "", cli_conv: str = "") -> tuple[str, str]:
    """解析会话归属配置：(want_conv, kw)。优先级：CLI > <ws>/chat.json > 环境 DAB_CHAT_TITLE。
    全部缺失返回 ("", "") ——调用方必须 fail-closed 拒发。"""
    kw = (cli_chat or "").strip()
    conv = (cli_conv or "").strip()
    if not conv and not kw:
        cj = Path(ws) / "chat.json"
        if cj.exists():
            try:
                cfg = json.loads(cj.read_text(encoding="utf-8"))
                conv = str(cfg.get("conv_id", "") or "").strip()
                kw = str(cfg.get("title_keyword", "") or "").strip()
            except Exception as e:  # noqa: BLE001
                print(f"[chat] ⚠ chat.json 解析失败：{e}", file=sys.stderr)
    if not conv and not kw:
        kw = os.environ.get("DAB_CHAT_TITLE", "").strip()
    return conv, kw


def _knock_text_with_nonce(ws, text: str, tid: str = "") -> str:
    """tid 非空时首行加唯一 nonce（防基线撞旧消息），并落盘 logs/knock_<tid>_last.txt 供 read 基线使用。"""
    if not tid:
        return text
    import random
    nz = f"{tid}·{iso()}·{random.randint(100, 999)}"
    text = f"〔nonce:{nz}〕\n{text}"
    try:
        logp = Path(ws) / "logs" / f"knock_{tid}_last.txt"
        logp.parent.mkdir(parents=True, exist_ok=True)
        logp.write_text(text, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[knock] ⚠ nonce 文本落盘失败（不影响发送）：{e}", file=sys.stderr)
    return text


def _knock_send(ws, text: str, tid: str = "", chat: tuple[str, str] = ("", "")) -> tuple[bool, str]:
    """经 knock.py 把敲门语送进豆包窗口（指定会话）。"""
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        return False, f"knock.py 加载失败：{e}"
    text = _knock_text_with_nonce(ws, text, tid)
    return _knock.send_text(text, want_conv=chat[0], kw=chat[1])


def _knock_send_home(ws, text: str, tid: str = "") -> tuple[bool, str, str]:
    """经 knock.py 在首页（新工作任务）发首条。返回 (ok, why, 新 conv id)；发出去抓不到 conv 时 ok=True、conv=''。"""
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        return False, f"knock.py 加载失败：{e}", ""
    text = _knock_text_with_nonce(ws, text, tid)
    return _knock.send_from_home(text, wait_conv=5.0)


def _ensure_model(tid: str, req: str, chat: tuple, allow_paid: bool = False) -> tuple[int, dict]:
    """发送前把豆包模型切到任务要求（req=模型名 或 auto）。返回 (rc, info)；rc=0 即就绪（含幂等 no-op）。
    info 来自 knock._MODEL_LAST（mode/from/to/result/readback/error）。"""
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        return 7, {"error": f"knock.py 加载失败：{e}"}
    req_s = (req or "").strip()
    is_auto = req_s.lower() == "auto"
    ns = argparse.Namespace(
        action=("auto" if is_auto else "set"), name=("" if is_auto else req_s),
        chat=(chat[1] if len(chat) > 1 else ""), conv_id=(chat[0] if chat else ""),
        verbose=False, as_json=False,
        allow_paid=bool(allow_paid), max_rate=_knock.MODEL_DEFAULT_MAX_RATE,
        dry_run=False, unsafe_busy=False)
    rc, page, err = _knock._model_guard_and_page(ns)
    if rc != 0:
        return rc, {"error": err}
    ok, why = _knock._model_lock_acquire()
    if not ok:
        return 2, {"error": why}
    try:
        if is_auto:
            rc = _knock._model_do_auto(ns, page)
        else:
            rc = _knock._model_do_set(ns, page)
    finally:
        _knock._model_lock_release()
    info = dict(getattr(_knock, "_MODEL_LAST", {}) or {})
    if rc != 0 and not info.get("error"):
        info["error"] = f"model {'auto' if is_auto else 'set'} 失败（rc={rc}）"
    return rc, info


def _knock_once(ws, tid: str, chat: tuple[str, str], model_req: str = "", allow_paid: bool = False,
                allow_home: bool = False) -> tuple[int, str, str]:
    """一次「模型联动 + 经 CDP 敲门」。返回 (rc, 说明, 新 conv id)。
    rc: 0 已送达；7 模型未就绪（未发送、不计催办）；2 发送失败（说明带 ABORT_* 原因）。
    allow_home=True：在首页（home）发首条（run --newchat 用）；模型在首页切（哨兵 @home）。
    模型校验在发送前完成；发送前先看任务是否已归档/作废（不重复投递）。"""
    st = load_state(ws)
    t = get_task(st, tid)
    if str(t.get("status")) in ("collected", "aborted"):
        raise WlbError(f"任务 {tid} 已 {t.get('status')}，不再敲门")
    inbox_path = ws / t["inbox"]
    if not inbox_path.exists():
        raise WlbError(f"派工单不存在：{inbox_path}")
    text = inbox_path.read_text(encoding="utf-8")
    # 页面状态机贯穿：发送/切模型前先看页面是否 ready 且锁在目标会话（home 首条模式放行）
    if not allow_home and (chat[0] or chat[1]):
        try:
            import knock as _knock
            pst = _knock.page_ping(chat[0], chat[1])
            if not pst.get("ok"):
                why = f"STATE={pst.get('stage')}：{pst.get('detail') or pst.get('why') or '页面不可用'}"
                log_event(ws, tid, "knock_failed", note=why)
                return 2, why, ""
            if pst.get("busy"):
                why = "ABORT_BUSY：豆包正在生成中，拒绝敲门（避免插话/串单）"
                log_event(ws, tid, "knock_failed", note=why)
                return 2, why, ""
        except Exception as e:  # noqa: BLE001
            why = f"页面状态采样失败：{type(e).__name__}: {e}"
            log_event(ws, tid, "knock_failed", note=why)
            return 2, why, ""
    req_model = str(t.get("model_required") or "").strip() or str(model_req or "").strip()
    if req_model:
        mchat = ("@home", "") if allow_home else chat
        allow = bool(t.get("allow_paid_model", False)) or bool(allow_paid)
        mrc, minfo = _ensure_model(tid, req_model, mchat, allow_paid=allow)
        if mrc != 0:
            msg = str(minfo.get("error") or f"模型切换失败（rc={mrc}）")
            log_event(ws, tid, "model_failed", note=msg)
            print(f"[knock] ✗ 模型要求「{req_model}」未就绪（rc={mrc}）：{msg}")
            print("  未发送（rc=7，不计催办次数）。可先手动看：python wlb.py model <ws> list")
            return 7, msg, ""
        res = str(minfo.get("result") or "")
        if res == "noop":
            print(f"[knock] 模型已是目标：{minfo.get('to') or req_model}（幂等 no-op）")
        elif res == "switched":
            print(f"[knock] 已切换模型：{minfo.get('from', '')} → {minfo.get('to', '')}（回读一致）")
        _record_model(ws, tid, minfo)
    if allow_home:
        ok, why, newc = _knock_send_home(ws, text, tid=tid)
    else:
        ok, why = _knock_send(ws, text, tid=tid, chat=chat)
        newc = ""
    if ok:
        log_event(ws, tid, "knocked", note=("经 CDP 敲门（首页首条）" if allow_home else "经 CDP 敲门"))
        return 0, why, newc
    log_event(ws, tid, "knock_failed", note=why)
    return 2, why, ""


def cmd_knock(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    t = get_task(st, a.tid)
    inbox_path = ws / t["inbox"]
    if not inbox_path.exists():
        raise WlbError(f"派工单不存在：{inbox_path}")
    text = inbox_path.read_text(encoding="utf-8")
    if not a.live:
        print(f"[knock] 干跑（未发送）。派工单内容如下（可手动粘贴给豆包）：\n{'-' * 46}")
        print(text, end="" if text.endswith("\n") else "\n")
        print("-" * 46)
        print(f"  真发：python wlb.py knock {ws} {a.tid} --live")
        return 0
    chat = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
    if not chat[0] and not chat[1]:
        print("[knock] ✗ ABORT_NO_CHAT_GUARD：未配置会话归属（--chat/--conv-id 或 <ws>/chat.json），拒绝盲发")
        print("  先在豆包里打开协作会话，然后：python wlb.py knock <ws> <tid> --live --chat <会话标题关键词>")
        print("  或一次性写入 <ws>/chat.json：{\"conv_id\": \"<会话id>\", \"title_keyword\": \"<关键词>\"}")
        return 2
    # 模型与任务联动 + 发送：失败 rc=7（模型未就绪）不发送、不消耗催办配额；rc=2 给降级指引
    rc, msg, _newc = _knock_once(ws, a.tid, chat,
                                 model_req=str(getattr(a, "model", "") or ""),
                                 allow_paid=bool(getattr(a, "allow_paid_model", False)))
    if rc == 0:
        print(f"[knock] 已送进豆包窗口 ✓（任务 {a.tid}）")
        print(f"  接着守：python wlb.py escort {ws} {a.tid}  或  board {ws}")
        return 0
    if rc == 7:
        return 7
    print(f"[knock] CDP 敲门失败：{msg}")
    print("  降级路径（二选一，都不影响验收协议）：")
    print(f"  ① 手动转交：把下面派工单内容粘贴给豆包 →\n{'-' * 46}")
    print(text, end="" if text.endswith("\n") else "\n")
    print("-" * 46)
    print(f"  ② 修复通道：python knock.py status → 按指引带调试端口重启豆包 → python knock.py probe 校准 → 重试 --live")
    return 2


def _record_model(ws, tid: str, info: dict) -> None:
    """把模型切换结果写进 state：任务 model_switched + 顶层 last_model（老 state 自动补字段）。"""
    to = str((info or {}).get("to") or "")
    if not to:
        return
    ts = iso()

    def _fn(fresh: dict):
        rec = {"ts": ts, "from": info.get("from", ""), "to": to, "mode": info.get("mode", ""),
               "result": info.get("result", ""), "readback": info.get("readback", "")}
        tt = (fresh.get("tasks") or {}).get(tid)
        if tt is not None:
            tt["model_switched"] = rec
        fresh["last_model"] = {"name": to, "ts": ts, "task": tid, "from": info.get("from", ""), "to": to}
        return None

    try:
        update_state(ws, _fn)
    except WlbError as e:
        print(f"[model] 写 state 失败（不影响已完成的切换）：{e}")


# ----------------------------------------------------------------------------- ack / status / board
def cmd_ack(a) -> int:
    ws = ws_root(a.ws)
    log_event(ws, a.tid, "acknowledged", note="手动标记已接单")

    def _set(st: dict):
        if a.tid in st["tasks"] and st["tasks"][a.tid]["status"] == "dispatched":
            st["tasks"][a.tid]["status"] = "acknowledged"
    update_state(ws, _set)
    print(f"[ack] {a.tid} 已标记接单")
    return 0


def _task_row(ws, st: dict, tid: str) -> dict:
    t = st["tasks"][tid]
    done_p = ws / t["done_file"]
    out_p = ws / t["outputs"][0]["path"]
    reps = _read_reports(ws, tid)
    last = reps[-1] if reps else None
    row = {"id": tid, "title": t["title"], "to": t["to"], "status": t["status"],
           "deadline": t.get("deadline", ""), "done": done_p.exists(), "output": out_p.exists()}
    if last:
        row["last_report"] = {"pct": last.get("pct"), "stage": last.get("stage"), "ts": last.get("ts"), "text": str(last.get("text", ""))[:80]}
    return row


def _page_brief() -> dict:
    """页面状态机只读快照（供 status/board 展示；CDP 不在线时返回 offline 而不抛异常）。"""
    try:
        import knock as _knock
        return _knock.page_ping()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "stage": "error", "detail": f"{type(e).__name__}: {e}",
                "conv": "", "title": "", "busy": False}


def _page_line(pg: dict) -> str:
    return (f"[页面] STATE={pg.get('stage')} conv={pg.get('conv') or '-'} "
            f"title={pg.get('title') or '-'} busy={bool(pg.get('busy'))}")


def cmd_status(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    rows = [_task_row(ws, st, tid) for tid in st["tasks"]]
    pg = _page_brief()
    if a.json:
        print(json.dumps({"ws": str(ws), "tasks": rows, "page": pg}, ensure_ascii=False, indent=1))
        return 0
    if not rows:
        print(f"[status] 工作区暂无任务：{ws}")
        print("  " + _page_line(pg))
        return 0
    print(f"[status] {ws}")
    print("  " + _page_line(pg))
    for r in rows:
        line = f"  {r['id']}  {r['status']:<12}  {'DONE✓' if r['done'] else '    '}  {r['title']}"
        if "last_report" in r:
            lr = r["last_report"]
            line += f"  ｜ 报告 pct={lr['pct']} stage={lr['stage']}（{lr['ts']}）"
        print(line)
    return 0


def _lead_digest(ws) -> dict:
    """主控侧消息箱概况：to_workbuddy（豆包→主控）未处理项 + URGENT 待处理。"""
    try:
        items = msgbox.unread(ws, "to_workbuddy", task="", allow_other_task=True, audit_cross=False)
    except Exception:  # noqa: BLE001
        items = []
    pending_ask = sum(1 for it in items if it.get("type") == "ask")
    unread_ids = {str(it.get("id")) for it in items if it.get("id")}
    urgent = pending_urgent = 0
    up = Path(ws) / "消息箱" / "URGENT"
    if up.exists():
        for ln in up.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            urgent += 1
            if str(d.get("msg_id") or "") in unread_ids:
                pending_urgent += 1
    return {"unread": len(items), "pending_ask": pending_ask, "urgent": urgent, "pending_urgent": pending_urgent}


def cmd_board(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    stale = max(30, int(a.stale_sec))
    tasks = []
    now_ts = time.time()
    for tid in st["tasks"]:
        t = st["tasks"][tid]
        row = _task_row(ws, st, tid)
        flags = []
        if t["status"] in ("dispatched", "acknowledged", "returned") and not row["done"]:
            reps = _read_reports(ws, tid)
            if reps:
                try:
                    last_ts = datetime.fromisoformat(str(reps[-1].get("ts")))
                    age = now_ts - last_ts.timestamp()
                except Exception:  # noqa: BLE001
                    age = None
                if age is not None and age > stale:
                    flags.append(f"[红] ⚠ 报告停滞 {int(age)}s（可能卡住/未开工）")
            else:
                flags.append("[黄] 尚无进度报告（可能未开工或不会报）")
        if row["done"] and t["status"] not in ("collected", "aborted"):
            flags.append("DONE 已就绪 → verify / wait --auto")
        if t["status"] == "returned":
            flags.append("已退回待返工（重写 DONE 后再验收）")
        row["flags"] = flags
        tasks.append(row)
    dg = _lead_digest(ws)
    pg = _page_brief()
    if a.json:
        print(json.dumps({"ws": str(ws), "tasks": tasks, "msgbox": dg, "page": pg}, ensure_ascii=False, indent=1))
        return 0
    print(f"[board] {ws}（{iso()}）")
    print("  " + _page_line(pg))
    for r in tasks:
        print(f"  {r['id']}  {r['status']:<12}  {'DONE✓' if r['done'] else '----'}  {r['title']}")
        lr = r.get("last_report")
        if lr:
            print(f"        报告 pct={lr['pct']} stage={lr['stage']}（{lr['ts']}）{lr['text']}")
        for f_ in r["flags"]:
            print(f"        {f_}")
    if dg:
        print(f"  [board] 消息箱：未读 {dg.get('unread', 0)}（待回 ask {dg.get('pending_ask', 0)}）"
              f"｜ URGENT 累计 {dg.get('urgent', 0)}（待处理 {dg.get('pending_urgent', 0)}）（只读提示）")
    return 0


# ----------------------------------------------------------------------------- verify
def _parse_expect_sha(s: str):
    rules = []
    for part in (s or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            nm, hx = part.split("=", 1)
            rules.append((nm.strip(), hx.strip().lower()))
        elif re.fullmatch(r"[0-9a-fA-F]{64}", part):
            rules.append(("*", part.lower()))
        else:
            raise WlbError(f"--expect-sha256 片段不合法：{part!r}（应为 64 位 hex 或 文件名=hex）")
    return rules


def _write_return_sheet(ws, t: dict, problems: list) -> Path:
    ts = now().strftime("%Y%m%d_%H%M%S")
    p = ws / "tasks" / f"{t['id']}_退回单_{ts}.md"
    lines = [f"# 退回单 {t['id']}（{iso()}）", "", f"- 任务：{t['title']}", "- 退回原因（验收未过）："]
    lines += [f"  {i + 1}. {x}" for i, x in enumerate(problems)]
    lines += ["", "## 返工要求", "- 按上面逐条修正；", f"- 修改结果文件后**必须重写** DONE 文件 `{ws / t['done_file']}`（内容变了才算新交卷）；",
              "- 重写 DONE 后主控会重新验收（wait / escort / verify）。"]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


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
    problems, ok_lines = [], []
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
            # blocked：写阻塞说明，独立状态，不出退回单
            note = str(done.get("notes", ""))
            (ws / "tasks" / f"{a.tid}_阻塞说明.md").write_text(
                f"# 阻塞说明 {a.tid}（{iso()}）\n\n对方报告无法完成：\n\n{note}\n", encoding="utf-8")
            def _blocked(st2: dict):
                tt = st2["tasks"][a.tid]
                tt["status"] = "blocked"
                tt.setdefault("history", []).append({"ts": iso(), "event": "blocked", "note": note[:200]})
            update_state(ws, _blocked)
            print(f"[verify] {a.tid} 对方报告 blocked（已阻塞待人工）：{note}")
            print(f"  说明已写：{ws / 'tasks' / (a.tid + '_阻塞说明.md')}；返回码 5")
            return 5
        if str(done.get("status", "")).lower() != "ok":
            problems.append(f"DONE status 应为 ok，实际 {done.get('status')!r}")

    rows_actual = None
    digest_rows = []
    alias_by_name = {}
    for o in t["outputs"]:
        p = ws / o["path"]
        kind = str(o.get("kind") or "csv").strip().lower()
        if not p.exists():
            problems.append(f"结果文件不存在：{p}")
            continue
        raw = p.read_bytes()
        if not raw:
            problems.append(f"结果文件是空文件：{p}")
            continue
        digest_rows.append({"name": o["name"], "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        alias_by_name[o["name"]] = p.name
        if kind == "csv":
            try:
                header, data = read_csv_rows(p)
            except (UnicodeDecodeError, csv.Error, OSError) as e:  # noqa: BLE001
                problems.append(f"结果文件编码/格式无法解析（需 UTF-8/GBK/UTF-16 CSV）：{p.name} — {type(e).__name__}: {e}")
                continue
            if header is None:
                problems.append(f"结果文件没有任何内容：{p.name}")
                continue
            local = []
            if len(set(header)) != len(header):
                local.append(f"表头有重复列：{header}")
            miss = [c for c in (o.get("required_columns") or []) if c not in header]
            if miss:
                local.append(f"表头缺少必需列：{miss}；实际表头：{header}")
            else:
                min_r = int(o.get("min_rows") or 0)
                if len(data) < min_r:
                    local.append(f"数据行数 {len(data)} 少于要求 {min_r}")
                key_col = str(o.get("key") or "")
                key_i = header.index(key_col) if key_col in header else -1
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
                        local.append(f"主键列「{key_col}」有 {empty} 行为空")
                    if dup:
                        local.append(f"主键列「{key_col}」有重复：{dup[:8]}")
                    if badw:
                        local.append(f"有 {badw} 行列数与表头（{len(header)} 列）不一致")
                rows_actual = len(data)
                if not local:
                    ok_lines.append(f"结果文件 {p.name}：{len(data)} 行数据，表头齐全，主键「{key_col}」唯一性已查")
            problems.extend(local)
        else:
            local = []
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError as e:  # noqa: BLE001
                problems.append(f"结果文件编码无法解析（需 UTF-8 的 {kind}）：{p.name} — {type(e).__name__}: {e}")
                continue
            if not text.strip():
                problems.append(f"结果文件没有有效内容：{p.name}")
                continue
            n_lines = len([ln for ln in text.splitlines() if ln.strip()])
            min_b = int(o.get("min_bytes") or 0)
            if min_b and len(raw) < min_b:
                local.append(f"结果文件 {p.name} 大小 {len(raw)} 字节，少于要求的 {min_b} 字节")
            min_r = int(o.get("min_rows") or 0)
            if min_r and n_lines < min_r:
                local.append(f"结果文件 {p.name} 非空行数 {n_lines}，少于要求的 {min_r} 行")
            exp_list = [str(x) for x in (o.get("expect") or []) if str(x)]
            miss_x = [s for s in exp_list if s not in text]
            if miss_x:
                local.append(f"结果文件 {p.name} 缺少必需内容（--expect）：{miss_x}")
            if local:
                problems.extend(local)
            else:
                rows_actual = n_lines
                ok_lines.append(f"结果文件 {p.name}（{KIND_LABELS.get(kind, kind)}）：{len(raw)} 字节，{n_lines} 个非空行，UTF-8 可解码")

    expect_sha = _parse_expect_sha(str(getattr(a, "expect_sha256", "") or ""))
    if expect_sha:
        if not digest_rows:
            problems.append("--expect-sha256 无法校验：没有可读取的结果文件")
        for d in digest_rows:
            wants = [hx for nm, hx in expect_sha if nm == "*" or nm in (d["name"], alias_by_name.get(d["name"], ""))]
            if not wants:
                problems.append(f"--expect-sha256 缺少针对 {d['name']} 的期望值")
            elif d["sha256"] not in wants:
                exp_s = "/".join(h[:16] + "…" for h in wants)
                problems.append(f"结果文件 {d['name']} sha256 与期望不一致：期望 {exp_s}，实际 {d['sha256']}")
            else:
                ok_lines.append(f"--expect-sha256 校验通过：{d['name']} 期望={wants[0]} 实际={d['sha256']}")

    if isinstance(done, dict) and done.get("rows") is not None and rows_actual is not None:
        try:
            if int(done["rows"]) != rows_actual:
                problems.append(f"DONE 里 rows={done['rows']} 与实际数据行数 {rows_actual} 不一致")
        except (TypeError, ValueError):
            problems.append(f"DONE 里 rows 不是整数：{done.get('rows')!r}")

    fp = done_fp(ws, t)
    if problems:
        sheet = _write_return_sheet(ws, t, problems)
        def _returned(st2: dict):
            tt = st2["tasks"][a.tid]
            tt["status"] = "returned"
            tt["done_fp"] = fp
            tt["attempts"] = int(tt.get("attempts", 0)) + 1
            tt.setdefault("history", []).append({"ts": iso(), "event": "verify_failed", "note": "；".join(problems)[:300]})
        update_state(ws, _returned)
        audit(ws, tid=a.tid, event="verify_failed", problems=len(problems))
        print(f"[verify] ✗ {a.tid} 验收未过（{len(problems)} 项）：")
        for x in problems:
            print(f"  - {x}")
        print(f"  退回单：{sheet}")
        print(f"  （DONE 指纹已记录，豆包不重写 DONE 就不会再次触发验收）")
        return 1

    def _passed(st2: dict):
        tt = st2["tasks"][a.tid]
        tt["status"] = "passed"
        tt["done_fp"] = ""          # 通过清指纹（重验同 DONE 直接幂等放行）
        tt["verified_digests"] = digest_rows
        # actual_model：记 state（不改 DONE/outbox 产物，保住哈希指纹与「产物只读」）
        lm = st2.get("last_model") or {}
        if isinstance(lm, dict) and lm.get("name") and (not lm.get("task") or lm.get("task") == a.tid):
            tt["actual_model"] = str(lm.get("name"))
        elif tt.get("model_switched"):
            tt["actual_model"] = str((tt.get("model_switched") or {}).get("to") or "")
        tt.setdefault("history", []).append({"ts": iso(), "event": "verify_passed"})
    update_state(ws, _passed)
    audit(ws, tid=a.tid, event="verify_passed")
    print(f"[verify] ✓ {a.tid} 验收通过")
    for x in ok_lines:
        print(f"  + {x}")
    print(f"  下一步：python wlb.py collect {ws} {a.tid}")
    return 0


# ----------------------------------------------------------------------------- collect
def _archive_summary(ws, t: dict, manifest: dict) -> str:
    L = [f"# 验收摘要 · {t['id']}（{iso()}）", "",
         f"- 任务：{t['title']}",
         f"- 执行方：{AGENT_LABEL.get(t['to'], t['to'])}",
         f"- 派单时间：{t.get('created_at', '')}　截止：{t.get('deadline', '')}",
         f"- 验收口径：{KIND_LABELS.get(t['outputs'][0].get('kind', 'csv'), '')}（详见任务卡第二节）",
         f"- 模型要求：{t.get('model_required') or '未指定'}　实际模型：{t.get('actual_model') or '未记录'}",
         "", "## 归档文件", ]
    for f_ in manifest["files"]:
        note = f"（源 {f_['source_encoding']}，已转码为 UTF-8）" if f_.get("converted") else ""
        L.append(f"- `{f_['name']}`　{f_['bytes']} 字节　sha256={f_['sha256'][:16]}…{note}")
    done_notes = ""
    done_p = ws / t["done_file"]
    if done_p.exists():
        try:
            done_notes = str(json.loads(done_p.read_text(encoding="utf-8-sig")).get("notes", "") or "")
        except Exception:  # noqa: BLE001
            pass
    if done_notes:
        L += ["", f"## 执行方备注\n\n{done_notes}"]
    L += ["", f"- 报告条数：{len(_read_reports(ws, t['id']))}（详见 报告箱/report.jsonl）",
          f"- 审计：logs/audit.jsonl（verify_passed / collected）"]
    return "\n".join(L) + "\n"


def cmd_collect(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    t = get_task(st, a.tid)
    if t["status"] == "collected":
        print(f"[collect] {a.tid} 已归档，幂等返回")
        print(f"  归档目录：{ws / 'shared' / a.tid}")
        return 0
    if t["status"] != "passed":
        raise WlbError(f"{a.tid} 状态为 {t['status']}，需先 verify 通过（passed）才能归档")
    # --expect-sha256：外部期望（裸 hex 或 文件名=hex，统一小写去空白）；失败不改 passed/DONE、不归档
    expect_sha = _parse_expect_sha(str(getattr(a, "expect_sha256", "") or ""))
    if expect_sha:
        alias_by_name = {}
        for o in t["outputs"]:
            alias_by_name.setdefault(o["name"], o["path"])
        for o in t["outputs"]:
            p = ws / o["path"]
            if not p.exists():
                raise WlbError(f"--expect-sha256 无法读取结果文件：{p}")
            cur = hashlib.sha256(p.read_bytes()).hexdigest()
            wants = [hx for nm, hx in expect_sha if nm == "*" or nm in (p.name, o["name"], alias_by_name.get(p.name, ""))]
            if not wants:
                raise WlbError(f"--expect-sha256 缺少针对 {p.name} 的期望值（实际 sha256={cur}）")
            if cur not in wants:
                raise WlbError(f"{p.name} sha256 与期望不一致：期望 {'/'.join(wants)}，实际 {cur}"
                               "（状态仍 passed，DONE 未改动，可修正后重跑 verify/collect）")
            print(f"[collect] --expect-sha256 校验通过：{p.name} 期望={wants[0]} 实际={cur}")
    # 归档前比对 verified_digests（防归档瞬间文件被改）
    for d in (t.get("verified_digests") or []):
        p = ws / "outbox" / t["to"] / d["name"]
        if not p.exists():
            raise WlbError(f"结果文件已消失，拒绝归档：{p}")
        cur = hashlib.sha256(p.read_bytes()).hexdigest()
        if cur != d["sha256"]:
            raise WlbError(f"结果文件 {d['name']} 与验收时摘要不一致：期望 {d['sha256'][:16]}…，实际 {cur[:16]}…；"
                           "保持 passed，可重跑 verify 刷新后归档")
    staging = ws / "shared" / f".{a.tid}.staging.{os.getpid()}"
    final = ws / "shared" / a.tid
    if final.exists():
        raise WlbError(f"归档目录已存在：{final}（旧任务未清理？请人工确认后处理）")
    try:
        staging.mkdir(parents=True)
        files_meta = []
        for o in t["outputs"]:
            src = ws / o["path"]
            raw = src.read_bytes()
            name = o["name"]
            dst = staging / name
            converted = False
            enc = "utf-8"
            if str(o.get("kind")) == "csv":
                text, enc, converted = _decode_csv_bytes(raw)
                dst.write_text(text, encoding="utf-8", newline="")
            else:
                # text/md：去 BOM 归档
                dst.write_bytes(raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw)
            files_meta.append({"name": name, "bytes": dst.stat().st_size,
                               "sha256": hashlib.sha256(dst.read_bytes()).hexdigest(),
                               "source_encoding": enc, "converted": converted})
        manifest = {"task": a.tid, "title": t["title"], "collected_at": iso(),
                    "files": files_meta, "lead": LEAD_AGENT, "executor": t["to"],
                    "actual_model": str(t.get("actual_model") or ""),
                    "model_required": str(t.get("model_required") or "")}
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        (staging / "验收摘要.md").write_text(_archive_summary(ws, t, manifest), encoding="utf-8")
        os.replace(staging, final)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(staging, ignore_errors=True)
        raise WlbError(f"归档失败（已清理暂存，不留半成品）：{type(e).__name__}: {e}")
    def _collected(st2: dict):
        st2["tasks"][a.tid]["status"] = "collected"
        st2["tasks"][a.tid].setdefault("history", []).append({"ts": iso(), "event": "collected"})
    update_state(ws, _collected)
    audit(ws, tid=a.tid, event="collected")
    print(f"[collect] ✓ {a.tid} 已归档：{final}")
    print(f"  manifest + 验收摘要.md 已生成")
    return 0


# ----------------------------------------------------------------------------- compare（双评比对，仅 CSV）
def cmd_compare(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    ta, tb = get_task(st, a.tid_a), get_task(st, a.tid_b)
    for t in (ta, tb):
        o = t["outputs"][0]
        if str(o.get("kind")) != "csv":
            raise WlbError(f"compare 只支持 CSV 产物：{t['id']} 的产物是 {o.get('kind')}")
        if t["status"] != "collected":
            raise WlbError(f"{t['id']} 尚未归档（{t['status']}）；先 verify+collect 再 compare")
    def _rows(t):
        p = ws / "shared" / t["id"] / t["outputs"][0]["name"]
        header, data = read_csv_rows(p)
        if header is None:
            raise WlbError(f"归档 CSV 为空：{p}")
        ki, vi = header.index(a.key), header.index(a.value)
        return {r[ki].strip(): r[vi].strip() for r in data if len(r) == len(header) and r[ki].strip()}
    ra, rb = _rows(ta), _rows(tb)
    common = sorted(set(ra) & set(rb))
    diffs = [{"密号": k, f"{a.tid_a}_{a.value}": ra[k], f"{tb['id']}_{a.value}": rb[k]}
             for k in common if ra[k] != rb[k]]
    outdir = ws / "shared" / f"对比_{a.tid_a}_{a.tid_b}"
    outdir.mkdir(parents=True, exist_ok=True)
    with (outdir / "分歧清单.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["密号", f"{a.tid_a}_{a.value}", f"{a.tid_b}_{a.value}"])
        for d in diffs:
            w.writerow([d["密号"], d[f"{a.tid_a}_{a.value}"], d[f"{a.tid_b}_{a.value}"]])
    only_a, only_b = sorted(set(ra) - set(rb)), sorted(set(rb) - set(ra))
    (outdir / "比对报告.md").write_text(
        f"# 比对报告 {a.tid_a} vs {a.tid_b}（{iso()}）\n\n"
        f"- 主键：{a.key}　比对列：{a.value}\n"
        f"- 共同条目：{len(common)}；分歧：{len(diffs)}（阈值 {a.threshold}）\n"
        f"- 仅 {a.tid_a} 有：{len(only_a)} 条；仅 {a.tid_b} 有：{len(only_b)} 条\n"
        f"- 结论：{'达到阈值，建议人工复核' if len(diffs) >= a.threshold else '分歧未达阈值'}\n", encoding="utf-8")
    print(f"[compare] 共同 {len(common)} 条，分歧 {len(diffs)} 条（阈值 {a.threshold}）")
    print(f"  输出：{outdir / '分歧清单.csv'} 与 比对报告.md")
    return 4 if len(diffs) >= a.threshold else 0


# ----------------------------------------------------------------------------- abort / revise
def cmd_abort(a) -> int:
    ws = ws_root(a.ws)
    def _do(st: dict):
        t = get_task(st, a.tid)
        if t["status"] == "collected":
            raise WlbError("已归档任务不可作废")
        t["status"] = "aborted"
        t.setdefault("history", []).append({"ts": iso(), "event": "aborted", "note": a.reason or ""})
    update_state(ws, _do)
    log_event(ws, a.tid, "aborted", note=a.reason or "")
    try:
        msgbox.append(ws, msgbox.make_msg(LEAD_AGENT, a.tid, "stop", a.reason or "任务作废"))
    except Exception:  # noqa: BLE001
        pass
    print(f"[abort] {a.tid} 已作废（{a.reason or '未填原因'}）；消息箱已记 stop")
    return 0


def cmd_revise(a) -> int:
    ws = ws_root(a.ws)
    bp = Path(a.brief)
    if not bp.exists():
        raise WlbError(f"新任务说明不存在：{bp}")
    old_tid = a.tid
    do_stop = bool(getattr(a, "stop", False) or getattr(a, "live", False))
    if do_stop:
        chat_s = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
        try:
            import knock as _knock
            s_ok, s_why = _knock.chat_stop(conv_id=chat_s[0], kw=chat_s[1],
                                           wait=float(getattr(a, "wait", 15) or 15))
        except Exception as e:  # noqa: BLE001
            s_ok, s_why = False, f"{type(e).__name__}: {e}"
        print(f"[revise] 中断旧生成：{'✓ ' if s_ok else '✗ '}{s_why}")
        try:
            audit(ws, tid=old_tid, event="revise_stop", trigger=("live" if getattr(a, "live", False) else "stop"),
                  ok=bool(s_ok), note=str(s_why)[:200])
        except Exception:  # noqa: BLE001
            pass
        if not s_ok and s_why and "不在线" in s_why:
            print("[revise] ⚠ 通道不在线：旧生成可能仍在跑；继续派新卡（新卡不会自动发）")
    with _state_lock(ws):
        st = load_state(ws)
        get_task(st, old_tid)
        t_old = st["tasks"][old_tid]
        if t_old["status"] == "collected":
            raise WlbError("已归档任务不可 revise（请另派新任务）")
        t_old["status"] = "aborted"
        t_old["replaced_by"] = ""
        t_old.setdefault("history", []).append({"ts": iso(), "event": "aborted_by_revise", "note": a.reason or ""})
        save_state(ws, st)
    # 复用 send 的落盘逻辑：先 abort 旧，再 send 新（tid 序号顺延；_result 回传实际任务号）
    ns = argparse.Namespace(ws=str(ws), title=a.title or f"revise 自 {old_tid}", brief=a.brief,
                            out="result.md", out_kind="md", columns="", key="",
                            min_rows=1, min_bytes=0, expect=None,
                            deadline_min=60, priority="normal", note=f"revise 自 {old_tid}：{a.reason or ''}",
                            model=str(getattr(a, "model", "") or ""),
                            allow_paid_model=bool(getattr(a, "allow_paid_model", False)),
                            _result={})
    rc = cmd_send(ns)
    if rc != 0:
        return rc
    new_tid = str(ns._result.get("tid", ""))

    def _link(st2: dict):
        if old_tid in st2["tasks"] and new_tid in st2["tasks"]:
            st2["tasks"][old_tid]["replaced_by"] = new_tid
            st2["tasks"][new_tid]["history"].append({"ts": iso(), "event": "revised_from", "note": old_tid})
    update_state(ws, _link)
    try:
        msgbox.append(ws, msgbox.make_msg(LEAD_AGENT, old_tid, "stop", f"任务已改为 {new_tid}"))
    except Exception:  # noqa: BLE001
        pass
    print(f"[revise] {old_tid} → 新任务 {new_tid}（消息箱已记 stop）")
    if getattr(a, "live", False):
        chat = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
        if not chat[0] and not chat[1]:
            print("[revise] ✗ --live 需要会话归属（--chat/--conv-id 或 chat.json），fail-closed 未敲门（新卡已建）")
            print(f"  稍后补敲：python wlb.py knock {ws} {new_tid} --live --chat <关键词>")
            return 2
        rc2, why2, _n = _knock_once(ws, new_tid, chat, model_req=str(getattr(a, "model", "") or ""),
                                    allow_paid=bool(getattr(a, "allow_paid_model", False)))
        if rc2 != 0:
            print(f"[revise] ⚠ 新卡 {new_tid} 已建但敲门失败（rc={rc2}）：{why2}")
            print(f"  重试：python wlb.py knock {ws} {new_tid} --live")
            return 7 if rc2 == 7 else 2
        print(f"[revise] 新卡 {new_tid} 已推送（--live）")
        return 0
    print(f"[revise] 下一步：python wlb.py knock {ws} {new_tid} --live")
    return 0


# ----------------------------------------------------------------------------- wait / escort
def _new_done(ws, t: dict) -> bool:
    """DONE 存在且指纹与记录不同（退回后重写才算新交卷）。"""
    if not (ws / t["done_file"]).exists():
        return False
    cur = done_fp(ws, t)
    return bool(cur) and cur != t.get("done_fp", "")


def cmd_wait(a) -> int:
    ws = ws_root(a.ws)
    deadline = time.time() + a.timeout
    told_ask = False
    while time.time() < deadline:
        st = load_state(ws)
        t = get_task(st, a.tid)
        if t["status"] in ("aborted",):
            print(f"[wait] {a.tid} 已作废，停止等待")
            return 6
        if t["status"] == "collected":
            print(f"[wait] {a.tid} 已归档，直接返回")
            return 0
        if t["status"] == "blocked":
            print(f"[wait] {a.tid} 处于 blocked（见 tasks/{a.tid}_阻塞说明.md）")
            return 5
        if _new_done(ws, t):
            print(f"[wait] {a.tid} 发现新交卷（DONE 指纹已变化）")
            if not a.auto:
                return 0
            rc = cmd_verify(argparse.Namespace(ws=str(ws), tid=a.tid, expect_sha256=""))
            if rc == 0:
                return cmd_collect(argparse.Namespace(ws=str(ws), tid=a.tid))
            if rc == 5:
                return 5
            return rc
        if not told_ask:
            try:
                dg = _lead_digest(ws)
                if dg.get("pending_ask"):
                    print(f"[wait] 提示：消息箱有 {dg['pending_ask']} 条待回 ask（wlb.py msg 查看 / answer 答复）")
            except Exception:  # noqa: BLE001
                pass
            told_ask = True
        time.sleep(max(0.5, a.interval))
    print(f"[wait] 超时（{a.timeout}s）：{a.tid} 仍未交新卷")
    st = load_state(ws)
    t = get_task(st, a.tid)
    reps = _read_reports(ws, a.tid)
    if reps:
        print(f"  最后报告：pct={reps[-1].get('pct')} stage={reps[-1].get('stage')}（{reps[-1].get('ts')}）{reps[-1].get('text', '')}")
    else:
        print("  对方尚未报任何进度——可能没收到派工单（knock 是否成功？）")
    print(f"  可继续等（调大 --timeout）或催办（knock --live / 手动转交）")
    return 2


def _pid_alive(pid) -> bool:
    """pid 存活判定（Windows 不用 os.kill(pid, 0)：那会 TerminateProcess！改走 OpenProcess）。"""
    try:
        pid = int(pid)
    except Exception:  # noqa: BLE001
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes
            import ctypes.wintypes as wt
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return ctypes.get_last_error() == 5  # 拒绝访问 = 进程存在
            try:
                code = wt.DWORD()
                return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
            finally:
                k.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return False


def _escort_lock(ws, tid: str):
    """护航单实例锁：同 pid 可重入、存活异 pid 拒绝、死 pid 接管。"""
    lp = ws / "logs" / f"escort_{tid}.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    if lp.exists():
        try:
            old = json.loads(lp.read_text(encoding="utf-8"))
            old_pid = int(old.get("pid", 0))
            if old_pid and old_pid != os.getpid() and _pid_alive(old_pid):
                raise WlbError(f"任务 {tid} 已有护航实例在跑（pid={old_pid}，锁 {lp}）")
        except WlbError:
            raise
        except (OSError, ValueError, json.JSONDecodeError):
            pass  # 死 pid / 损坏锁 → 接管
    lp.write_text(json.dumps({"pid": os.getpid(), "started": iso()}), encoding="utf-8")
    return lp


def _page_fail(why: str) -> bool:
    """发送失败是否属于「页面状态问题」（忙/切窗/编辑器/草稿/会话守卫/CDP 不可用）——这类不消耗催办配额。"""
    w = why or ""
    return any(k in w for k in ("ABORT_BUSY", "ABORT_WRONG_CHAT", "ABORT_NO_EDITOR", "ABORT_COMPOSER_DIRTY",
                                "ABORT_NO_CHAT_GUARD", "不在线", "CDP"))


def cmd_escort(a) -> int:
    ws = ws_root(a.ws)
    lp = _escort_lock(ws, a.tid)
    deadline = time.time() + a.timeout
    nudges = 0
    last_nudge_ts = 0.0
    start = time.time()
    summary = []
    chat_strict = bool(getattr(a, "chat_strict", False))
    allow_any = bool(getattr(a, "allow_any_chat", False))
    auto_stop = bool(getattr(a, "auto_stop", False))
    report_stale_sec = float(getattr(a, "report_stale_sec", 180.0) or 180.0)
    inbox_on = bool(getattr(a, "inbox", False))
    chat_wait_cap = float(getattr(a, "chat_wait_sec", 300.0) or 300.0)
    chat = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
    check_chat = bool(chat[0] or chat[1]) and not allow_any
    blocked_since = 0.0
    inbox_last = None

    def _probe() -> dict:
        if not check_chat:
            return {"ok": True, "locked": True, "busy": False, "stage": "-", "conv": "", "text_len": 0, "why": ""}
        try:
            import knock as _knock
            return _knock.chat_probe(chat[0], chat[1])
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "locked": False, "busy": False, "stage": "error", "conv": "", "text_len": 0,
                    "why": str(e)}

    try:
        print(f"[escort] 护航 {a.tid}（timeout={a.timeout}s interval={a.interval}s max-nudges={a.max_nudges}）")
        # 首轮页面核查：短重试 2 次（各 0.5s）仍不可用 → 立即 rc=2（不熬到超时）
        if check_chat:
            pr0 = _probe()
            for _ in range(2):
                if pr0.get("ok"):
                    break
                time.sleep(0.5)
                pr0 = _probe()
            if not pr0.get("ok"):
                print(f"[escort] ✗ 首轮页面不可用（stage={pr0.get('stage')}）：{pr0.get('why')}")
                print(f"  恢复：python wlb.py chat {ws} list ｜ python wlb.py chat {ws} switch <会话关键词>")
                summary.append("首轮页面不可用")
                return 2
        while time.time() < deadline:
            st = load_state(ws)
            t = get_task(st, a.tid)
            if t["status"] in ("aborted",):
                print(f"[escort] {a.tid} 已作废，退出（rc=6）")
                summary.append("任务被作废")
                return 6
            if t["status"] == "blocked":
                print(f"[escort] {a.tid} blocked（待人工），退出（rc=5）")
                summary.append("对方阻塞，升级人工")
                return 5
            if t["status"] == "collected":
                print(f"[escort] {a.tid} 已归档，退出（rc=0）")
                return 0
            if _new_done(ws, t):
                print(f"[escort] 发现新交卷 → 自动验收")
                rc = cmd_verify(argparse.Namespace(ws=str(ws), tid=a.tid, expect_sha256=""))
                if rc == 0:
                    rc2 = cmd_collect(argparse.Namespace(ws=str(ws), tid=a.tid))
                    summary.append("验收+归档完成" if rc2 == 0 else "验收过但归档失败")
                    return rc2
                if rc == 5:
                    summary.append("blocked 升级")
                    return 5
                # 验收失败：已写退回单；催办（页面状态问题不消耗催办次数）
                if nudges < a.max_nudges:
                    sheet = sorted((ws / "tasks").glob(f"{a.tid}_退回单_*.md"))[-1]
                    nudge = (f"【催办 {a.tid}】验收未过，请按退回单返工：{sheet}\n"
                             f"产物路径：{ws / t['outputs'][0]['path']}；改完重写 DONE（内容变了才算新交卷）。")
                    ok, why = _knock_send(ws, nudge, chat=chat)
                    if ok:
                        nudges += 1
                        last_nudge_ts = time.time()
                        print(f"[escort] 已退回并催办 ✓")
                        summary.append(f"退回（第 {nudges} 次催办成功）")
                    elif _page_fail(why):
                        print(f"[escort] 退回催办被页面状态拒绝（{why}）；不消耗催办次数，20s 后重试")
                        last_nudge_ts = time.time() - max(0.0, max(60, a.stuck_sec // 2) - 20)
                    else:
                        nudges += 1
                        last_nudge_ts = time.time()
                        print(f"[escort] 已退回但催办失败（{why}）→ 请人工转交退回单")
                        summary.append(f"退回（第 {nudges} 次催办失败）")
                else:
                    print(f"[escort] 催办次数用尽（{a.max_nudges}），退出（rc=4）")
                    summary.append("催办用尽")
                    return 4
            else:
                # 页面守卫：被切窗/非 ready 不算停滞、不耗催办次数；连续超限（默认 300s）暂停 rc=3
                pr = _probe()
                if not pr.get("ok") and not (pr.get("locked") and pr.get("busy")):
                    if not blocked_since:
                        blocked_since = time.time()
                        print(f"[escort] ⚠ 页面不可用（stage={pr.get('stage')}）：{pr.get('why')}；"
                              "等恢复（不消耗催办次数）")
                    if chat_strict:
                        print("[escort] --chat-strict：页面不可用 → 立即暂停（rc=3）")
                        summary.append("页面不可用（chat-strict 暂停）")
                        return 3
                    if time.time() - blocked_since > chat_wait_cap:
                        print(f"[escort] ✗ 页面持续不可用超过 {chat_wait_cap:g}s → 暂停（rc=3）")
                        summary.append("页面持续不可用暂停")
                        return 3
                    time.sleep(max(0.5, a.interval))
                    continue
                if blocked_since:
                    print(f"[escort] 页面已恢复（stage={pr.get('stage')} conv={pr.get('conv')}）")
                    blocked_since = 0.0
                if inbox_on:
                    try:
                        dg = _lead_digest(ws)
                        key_mb = (dg.get("pending_ask"), dg.get("unread"))
                        if any(key_mb) and key_mb != inbox_last:
                            inbox_last = key_mb
                            print(f"[escort] [inbox] 待回 ask {dg.get('pending_ask')} ｜ 未处理 {dg.get('unread')}"
                                  f"（只读提示：wlb.py msg {ws} 查看 / answer 答复）")
                    except Exception:  # noqa: BLE001
                        pass
                # 无新卷：报告停滞检查 + 周期性催办
                reps = _read_reports(ws, a.tid)
                stale = ""
                if reps:
                    try:
                        age = time.time() - datetime.fromisoformat(str(reps[-1].get("ts"))).timestamp()
                        if age > report_stale_sec:
                            stale = f"报告停滞 {int(age)}s（pct={reps[-1].get('pct')}）"
                    except Exception:  # noqa: BLE001
                        pass
                elif time.time() - start > a.stuck_sec:
                    stale = f"从未报告且已等 {int(time.time() - start)}s"
                if stale and nudges < a.max_nudges and time.time() - last_nudge_ts > max(60, a.stuck_sec // 2):
                    # --auto-stop：至少已催过一次仍无进展才自动停（豆包意见）；audit 记 stop 事件
                    if auto_stop and nudges >= 1:
                        pr2 = _probe()
                        try:
                            import knock as _knock
                            ok_s, w_s = _knock.chat_stop(conv_id=chat[0], kw=chat[1], wait=15.0)
                        except Exception as e:  # noqa: BLE001
                            ok_s, w_s = False, f"{type(e).__name__}: {e}"
                        print(f"[escort] --auto-stop：{w_s}")
                        audit(ws, tid=a.tid, event="auto_stop", trigger="escort",
                              busy_before=bool(pr2.get("busy")), text_len=int(pr2.get("text_len") or 0),
                              ok=bool(ok_s), note=w_s[:200])
                    nudge = (f"【催办 {a.tid}】{stale}。若已开工请继续报进度；"
                             f"产物：{ws / t['outputs'][0]['path']}；DONE：{ws / t['done_file']}。")
                    ok, why = _knock_send(ws, nudge, chat=chat)
                    if ok:
                        nudges += 1
                        last_nudge_ts = time.time()
                        print(f"[escort] {stale} → 已催办 ✓")
                        summary.append(f"停滞催办 x{nudges}")
                    elif _page_fail(why):
                        print(f"[escort] {stale} → 催办被页面状态拒绝（{why}）；不消耗催办次数，20s 后重试")
                        last_nudge_ts = time.time() - max(0.0, max(60, a.stuck_sec // 2) - 20)
                    else:
                        nudges += 1
                        last_nudge_ts = time.time()
                        print(f"[escort] {stale} → 催办失败（{why}）→ 请人工过问")
                        summary.append(f"停滞催办失败 x{nudges}")
            time.sleep(max(0.5, a.interval))
        print(f"[escort] 超时（{a.timeout}s）退出（rc=2）")
        summary.append("护航超时")
        return 2
    finally:
        try:
            lp.unlink()
        except OSError:
            pass
        line = f"- {iso()} escort {a.tid} 退出：{'；'.join(summary) or '正常'}（催办 {nudges} 次）"
        try:
            with (ws / "进度.md").open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


# ----------------------------------------------------------------------------- run（串行任务队列）
# 返回码：0 全部归档｜1 用法/配置错误｜2 真失败｜4 通道异常｜6 暂停（可 --resume）｜130 用户中断
def _queue_path(ws) -> Path:
    return ws / "logs" / "queue_state.json"


def _queue_save(ws, qs: dict) -> None:
    p = _queue_path(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    qs["updated_at"] = iso()
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(qs, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _queue_load(ws) -> dict | None:
    p = _queue_path(ws)
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _is_channel_fail(why: str) -> bool:
    """发送失败是否属于通道本身不可用（CDP 不在线/连接断开），而非页面状态拒绝。"""
    w = why or ""
    return any(k in w for k in ("不在线", "CDP 连接失败", "CDP 执行失败", "knock.py 加载失败"))


def _safe_probe(conv_id: str, kw: str) -> dict:
    try:
        import knock as _knock
        return _knock.chat_probe(conv_id, kw)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": str(e)}


def _record_task_conv(ws, tid: str, conv: str) -> None:
    """run --newchat 抓到新会话 id 后记进任务 state（history + conv_id 字段）。"""
    def _fn(fresh: dict):
        tt = (fresh.get("tasks") or {}).get(tid)
        if tt is not None:
            tt["conv_id"] = conv
            tt.setdefault("history", []).append({"ts": iso(), "event": "newchat_conv", "note": conv})
        return None

    try:
        update_state(ws, _fn)
    except WlbError as e:
        print(f"[run] ⚠ 写任务 conv_id 失败（不影响继续）：{e}")


def _run_lock(ws):
    """run 单飞锁：同一 ws 同时只允许一个 run（防双写 queue_state.json / 双发敲门）；同 pid 可重入、活 pid 拒绝、死 pid 接管。"""
    lp = ws / "logs" / "run.lock"
    lp.parent.mkdir(parents=True, exist_ok=True)
    if lp.exists():
        try:
            old = json.loads(lp.read_text(encoding="utf-8"))
            old_pid = int(old.get("pid", 0))
            if old_pid and old_pid != os.getpid() and _pid_alive(old_pid):
                raise WlbError(f"同一工作区已有 run 实例在跑（pid={old_pid}，锁 {lp}）；等它结束（或确认后删锁）再试")
        except WlbError:
            raise
        except (OSError, ValueError, json.JSONDecodeError):
            pass  # 死 pid / 损坏锁 → 接管
    lp.write_text(json.dumps({"pid": os.getpid(), "started": iso()}), encoding="utf-8")
    return lp


def cmd_run(a) -> int:
    ws = ws_root(a.ws)
    lp = _run_lock(ws)
    try:
        return _cmd_run_body(a)
    finally:
        try:
            lp.unlink()
        except OSError:
            pass


def _cmd_run_body(a) -> int:
    ws = ws_root(a.ws)
    st = load_state(ws)
    tasks_state = st.get("tasks") or {}
    resume = bool(getattr(a, "resume", False))
    dry = bool(getattr(a, "dry_run", False))
    mode_newchat = bool(getattr(a, "newchat", False))

    prev = _queue_load(ws) if resume else None
    if resume and str(getattr(a, "tasks", "") or "").strip():
        print("[run] 注意：--resume 忽略 --tasks（按 logs/queue_state.json 的 pending 续跑）")
    if resume and not prev:
        raise WlbError("没有可续跑的队列：logs/queue_state.json 不存在（先跑 run <ws> --tasks ...）")
    if resume and prev.get("rc") == 0:
        print(f"[run] 上次队列 {prev.get('run_id')} 已全部完成（rc=0），无需 --resume")
        return 0

    skipped: list[dict] = []
    done: list[str] = []
    if resume:
        run_id = str(prev.get("run_id") or ("RUN-" + now().strftime("%Y%m%d-%H%M%S")))
        planned = [str(x) for x in (prev.get("pending") or [])]
        done = [str(x) for x in (prev.get("done") or [])]
        skipped = list(prev.get("skipped") or [])
        progress = dict(prev.get("progress") or {})
        resume_round = int(prev.get("resume_count") or 0) + 1
        if str(prev.get("mode") or "") == "newchat":
            mode_newchat = True
        # 校验 planned（豆包复核意见）：已归档/已作废/不存在的任务不按旧快照重发，跳过并打印
        keep = []
        for tid in planned:
            t = tasks_state.get(tid)
            if not t:
                print(f"[run] ⚠ 任务 {tid} 不在 state 中 → 跳过")
                skipped.append({"tid": tid, "why": "missing"})
                continue
            stt = str(t.get("status") or "")
            if stt == "collected":
                print(f"[run] {tid} 已归档（collected）→ 记入 done 跳过")
                if tid not in done:
                    done.append(tid)
                progress.pop(tid, None)
                continue
            if stt == "aborted":
                print(f"[run] {tid} 已作废（aborted）→ 跳过")
                skipped.append({"tid": tid, "why": "aborted"})
                progress.pop(tid, None)
                continue
            keep.append(tid)
        planned = keep
    else:
        tasks_arg = str(getattr(a, "tasks", "") or "").strip()
        if tasks_arg:
            planned = [x.strip() for x in tasks_arg.replace("，", ",").split(",") if x.strip()]
        else:
            planned = sorted(tid for tid, t in tasks_state.items()
                             if str(t.get("status") or "") in ("dispatched", "acknowledged"))
        if not planned:
            print("[run] 没有待跑任务（--tasks 为空且 state 中没有 dispatched/acknowledged 任务）")
            return 1
        missing = [tid for tid in planned if tid not in tasks_state]
        if missing:
            raise WlbError(f"任务不存在：{', '.join(missing)}")
        progress = {}
        run_id = "RUN-" + now().strftime("%Y%m%d-%H%M%S")
        resume_round = 0

    chat = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
    if not mode_newchat and not chat[0] and not chat[1]:
        print("[run] ✗ 未配置会话归属（--chat/--conv-id 或 <ws>/chat.json），fail-closed 拒绝（rc=1）")
        print(f"  修复：python wlb.py chat {ws} switch <会话关键词>  ｜  或加 --newchat（每条任务新开会话）")
        return 1

    mode_txt = ("newchat（每条任务新开会话）" if mode_newchat
                else f"复用会话 conv={chat[0] or '-'} kw={chat[1] or '-'}")
    print(f"[run] 队列 {run_id}（第 {resume_round + 1} 轮）：{len(planned)} 条 → {', '.join(planned) or '(空)'}")
    print(f"[run] 模式：{mode_txt}；timeout={a.timeout}s max-nudges={a.max_nudges} stuck={a.stuck_sec}s")
    if resume:
        print("[run] 续跑：每条任务的 escort 催办计数 / 无活动计时按本次重新起算（不继承上轮次数）")
    if dry or not planned:
        for tid in planned:
            t = tasks_state.get(tid) or {}
            ph = (progress.get(tid) or {}).get("phase", "new")
            print(f"  - {tid}  status={t.get('status')}  phase={ph}  title={t.get('title', '')}")
        if not planned:
            print("[run] 校验后没有剩余可跑任务 → 全部完成/跳过（rc=0）")
            return 0
        print("[run] --dry-run：只打印计划，未发送、未改动 queue_state")
        return 0

    qs = {
        "run_id": run_id, "ws": str(ws),
        "started_at": (prev or {}).get("started_at") or iso(),
        "mode": ("newchat" if mode_newchat else "reuse"),
        "planned": list(planned), "done": done, "skipped": skipped, "pending": list(planned),
        "progress": progress, "current": "", "paused_at": "", "pause_reason": "", "rc": None,
        "resume_count": resume_round,
        "history": list((prev or {}).get("history") or []),
    }

    def _hist(ev: str, tid: str = "", note: str = "") -> None:
        qs["history"].append({"ts": iso(), "tid": tid, "event": ev, "note": str(note)[:300]})
        if len(qs["history"]) > 500:
            del qs["history"][:-500]

    def _sync() -> None:
        qs["done"] = list(done)
        qs["skipped"] = list(skipped)
        qs["progress"] = progress
        qs["pending"] = [x for x in planned
                         if x not in done and not any(s.get("tid") == x for s in skipped)]

    def _finish(rc: int, reason: str = "") -> int:
        _sync()
        qs["rc"] = rc
        qs["current"] = ""
        if rc == 6:
            qs["paused_at"] = iso()
            qs["pause_reason"] = reason
            _hist("paused", note=reason)
        else:
            _hist("finished", note=f"rc={rc} {reason}")
        _queue_save(ws, qs)
        return rc

    def _pause(reason: str, note: str = "") -> int:
        print(f"[run] ⏸ 暂停（{reason}）；队列已存 {_queue_path(ws)}")
        if note:
            print(f"  {note}")
        print(f"  续跑：python wlb.py run {ws} --resume")
        return _finish(6, reason)

    _queue_save(ws, qs)
    gap = float(getattr(a, "idle_wait", 2.0) or 0.0)
    total = len(planned)
    model_req_q = str(getattr(a, "model", "") or "")
    allow_paid_q = bool(getattr(a, "allow_paid_model", False))
    try:
        for idx, tid in enumerate(planned):
            t = get_task(load_state(ws), tid)
            stt = str(t.get("status") or "")
            if stt == "collected":
                if tid not in done:
                    done.append(tid)
                progress.pop(tid, None)
                _sync()
                _hist("collected", tid, "已归档，无需再跑")
                _queue_save(ws, qs)
                continue
            if stt == "aborted":
                skipped.append({"tid": tid, "why": "aborted"})
                progress.pop(tid, None)
                _sync()
                _queue_save(ws, qs)
                continue
            if stt == "blocked":
                return _pause("TASK_BLOCKED",
                              f"{tid} 处于 blocked（待人工）：先解决阻塞；若需换口径请 revise 出新卡（或 abort 后新派）再 --resume，"
                              "否则会在此反复暂停")
            qs["current"] = tid
            _queue_save(ws, qs)
            pr = progress.get(tid) or {}
            phase = str(pr.get("phase") or "new")
            conv_eff, kw_eff = chat[0], chat[1]
            if phase == "sent":
                conv_eff = str(pr.get("conv") or "") or chat[0]
                kw_eff = "" if conv_eff else (str(pr.get("kw") or "") or chat[1])
            if phase == "unknown_conv":
                # 上轮在首页已发出但没抓到新 conv id：若用户已把 chat.json / --conv-id 指到新会话，视为已解决（不重发）
                old_conv = str(pr.get("old_conv") or "")
                if chat[0] and chat[0] != old_conv:
                    phase = "sent"
                    conv_eff, kw_eff = chat[0], ""
                    progress[tid] = {"phase": "sent", "conv": conv_eff, "sent_at": pr.get("sent_at", "")}
                    audit(ws, tid=tid, event="resume_assume_conv", conv=conv_eff,
                          note="此前首页首条发出结果未确认；本次只护航不重发（若确实没送到请 revise/新卡）")
                    print(f"[run] {tid} 此前发送结果未确认 → 本次只护航（不重发）conv={conv_eff}；若确实没送到请用 revise / 新卡")
                else:
                    return _pause("NO_CONV_AFTER_HOME",
                                  f"{tid} 在首页已发出但未确认落在哪个会话（不重发）；请 python wlb.py chat {ws} list "
                                  f"找到新会话 → chat {ws} switch --conv-id <id> 锁定 → --resume")

            if phase != "sent":
                # 1) 敲门（模型联动 + 发送）
                if mode_newchat:
                    try:
                        import knock as _knock
                        old_conv = chat[0]
                        print(f"[run] ({idx + 1}/{total}) {tid} 新开会话（newchat）…")
                        nrc, _ninfo = _knock.chat_newchat(timeout=15.0)
                    except Exception as e:  # noqa: BLE001
                        print(f"[run] ✗ newchat 异常：{type(e).__name__}: {e}")
                        return _finish(4, "NEWCHAT_ERROR")
                    if nrc != 0:
                        print(f"[run] ✗ newchat 失败（rc={nrc}）：未发送，任务保持 pending")
                        return _pause("NEWCHAT_FAILED", "页面被模态/登录态挡住或通道异常；处理好页面后 --resume")
                    log_event(ws, tid, "from_home", note="--newchat：首页首条发送（from_home=true）")
                    _hist("from_home", tid, "在首页（home）发首条")
                    _queue_save(ws, qs)
                    rc, msg, newc = _knock_once(ws, tid, ("", ""), model_req=model_req_q,
                                                allow_paid=allow_paid_q, allow_home=True)
                    if rc == 7:
                        return _pause("MODEL_NOT_READY", msg)
                    if rc != 0:
                        if _is_channel_fail(msg):
                            return _finish(4, "CDP_OFFLINE")
                        return _pause("SEND_REJECTED", f"首页首条被拒：{msg}")
                    if not newc:
                        progress[tid] = {"phase": "unknown_conv", "old_conv": old_conv,
                                         "home_sent": True, "sent_at": iso()}
                        _sync()
                        _queue_save(ws, qs)
                        return _pause("NO_CONV_AFTER_HOME",
                                      "首页首条已发出但 5s 内没抓到新 conv id（不回滚、不重发）")
                    _sync_chat_json(ws, newc, title_keyword="", source="run --newchat")
                    _record_task_conv(ws, tid, newc)
                    chat = (newc, "")
                    conv_eff, kw_eff = newc, ""
                    progress[tid] = {"phase": "sent", "conv": newc, "sent_at": iso(), "from_home": True}
                    _sync()
                    _hist("new_conv", tid, newc)
                    _queue_save(ws, qs)
                    print(f"[run] {tid} 首页首条已发 → 新会话 {newc}（已写回 chat.json）")
                else:
                    print(f"[run] ({idx + 1}/{total}) {tid} 敲门（模型联动 + 发送）…")
                    rc, msg, _n = _knock_once(ws, tid, chat, model_req=model_req_q, allow_paid=allow_paid_q)
                    if rc == 7:
                        return _pause("MODEL_NOT_READY", msg)
                    if rc != 0:
                        if _is_channel_fail(msg):
                            return _finish(4, "CDP_OFFLINE")
                        print(f"[run] 敲门被拒：{msg}")
                        return _pause("SEND_REJECTED", f"发送被拒（页面状态）：{msg}")
                    progress[tid] = {"phase": "sent", "conv": chat[0], "kw": chat[1], "sent_at": iso()}
                    conv_eff, kw_eff = chat[0], chat[1]
                    _sync()
                    _hist("sent", tid, "经 CDP 敲门")
                    _queue_save(ws, qs)

            # 2) 护航（自动验收 + 归档 + 催办）
            print(f"[run] ({idx + 1}/{total}) {tid} 护航（conv={conv_eff or '-'} kw={kw_eff or '-'}）…")
            esc = argparse.Namespace(
                ws=str(ws), tid=tid, timeout=a.timeout, interval=a.interval, max_nudges=a.max_nudges,
                stuck_sec=a.stuck_sec, report_stale_sec=float(getattr(a, "report_stale_sec", 180.0) or 180.0),
                chat=kw_eff, conv_id=conv_eff,
                chat_strict=bool(getattr(a, "chat_strict", False)), allow_any_chat=False,
                chat_wait_sec=float(getattr(a, "chat_wait_sec", 300.0) or 300.0),
                auto_stop=bool(getattr(a, "auto_stop", False)), inbox=False)
            erc = cmd_escort(esc)
            if erc == 0:
                if tid not in done:
                    done.append(tid)
                progress.pop(tid, None)
                _sync()
                _hist("collected", tid, "")
                _queue_save(ws, qs)
                print(f"[run] {tid} ✓ 归档完成（{len(done)}/{total}）")
                if idx < total - 1 and gap > 0:
                    time.sleep(gap)
                continue
            if erc == 6:   # 任务被外部作废
                skipped.append({"tid": tid, "why": "aborted"})
                progress.pop(tid, None)
                _sync()
                _queue_save(ws, qs)
                print(f"[run] {tid} 已作废，跳过")
                continue
            reason = {5: "TASK_BLOCKED", 4: "NUDGE_EXHAUSTED", 3: "CHAT_UNAVAILABLE"}.get(erc)
            if erc == 2:
                probe = _safe_probe(conv_eff, kw_eff)
                reason = "CHAT_UNAVAILABLE" if not probe.get("ok") else "TIMEOUT"
            if reason is None:
                print(f"[run] {tid} ✗ escort 异常退出（rc={erc}）")
                return _finish(2, f"ESCORT_RC_{erc}")
            return _pause(reason, f"{tid} 护航退出（escort rc={erc}）；任务保持 pending，处理后 --resume 继续")
    except KeyboardInterrupt:
        print("\n[run] 用户中断（Ctrl+C）；队列已保留，可 --resume 续跑")
        _sync()
        qs["current"] = ""
        qs["rc"] = 130
        qs["paused_at"] = iso()
        qs["pause_reason"] = "INTERRUPTED"
        _hist("paused", note="INTERRUPTED")
        _queue_save(ws, qs)
        return 130

    _sync()
    all_done = all((x in done) or any(s.get("tid") == x for s in skipped) for x in planned)
    if all_done:
        print(f"[run] ✓ 队列完成：{len(done)} 条归档，{len(skipped)} 条跳过")
        return _finish(0, "")
    return _finish(0, "")


def _live_send(ws, text: str, a, tid: str = "") -> tuple[int, str]:
    """统一 --live 投递到豆包窗口（经 knock.py）：会话归属 fail-closed + 页面状态机守卫。
    rc=0 成功 / 3 缺会话·被切窗·页面不可用 / 2 其他失败（或参数错）。"""
    conv, kw = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
    allow_any = bool(getattr(a, "allow_any_chat", False))
    if not conv and not kw and not allow_any:
        det = ("ABORT_NO_CHAT_GUARD：缺少会话归属（--chat/--conv-id 或 <ws>/chat.json），"
               "fail-closed 拒绝盲发；仅显式 --allow-any-chat 锁定当前页")
        print(f"[live] ✗ {det}")
        return 3, det
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        det = f"knock.py 加载失败：{e}"
        print(f"[live] ✗ {det}")
        return 2, det
    locked_current = False
    if not conv and not kw:
        # 豆包复核 B1：--allow-any-chat = 跳过 chat.json 配置，但必须锁定当前真实 ready 且带 conv id 的会话页；绝不盲发
        cur = _knock.page_ping()
        if not cur.get("ok") or not str(cur.get("conv") or "").strip():
            det = (f"STATE={cur.get('stage')}：{cur.get('detail') or cur.get('why') or '页面不可用'}"
                   "（--allow-any-chat 也要求当前页 ready 且带 conv id，拒绝盲发）")
            print(f"[live] ✗ {det}")
            return 3, det
        conv, kw, locked_current = str(cur.get("conv")), "", True
        print(f"[live] WARNING: --allow-any-chat：跳过 chat.json 归属，临时锁定当前页 conv={conv}"
              "（仅本次调用，不回写 chat.json）")
    # 页面状态机守卫：非 ready / 错窗不投递，也不写「已送达」假象
    if conv or kw:
        try:
            st = _knock.page_ping(conv, kw)
        except Exception as e:  # noqa: BLE001
            det = f"页面状态采样失败：{type(e).__name__}: {e}"
            print(f"[live] ✗ {det}")
            return 3, det
        if not st.get("ok"):
            stage = str(st.get("stage") or "")
            det = f"STATE={stage}：{st.get('detail') or st.get('why') or '页面不可用'}"
            print(f"[live] ✗ {det}")
            if stage in _knock.CHAT_RECOVERY:
                print(f"  恢复：{_knock.CHAT_RECOVERY[stage]}")
            return 3, det
        if st.get("busy") and not bool(getattr(a, "allow_busy", False)):
            det = "ABORT_BUSY：豆包正在生成中，--live 拒绝插入新消息"
            print(f"[live] ✗ {det}")
            return 3, det
    try:
        ok, det = _knock.send_text(text, want_conv=conv, kw=kw)
    except Exception as e:  # noqa: BLE001
        ok, det = False, f"{type(e).__name__}: {e}"
    print(("[live] 已投递：" if ok else "[live·失败] ") + det, flush=True)
    if locked_current:
        try:
            audit(ws, event="allow_any_chat", used=True, conv=conv, task=tid, ok=bool(ok))
        except Exception:  # noqa: BLE001
            pass
    if ok:
        return 0, det
    if "ABORT_WRONG_CHAT" in det or "ABORT_NO_CHAT_GUARD" in det or _page_fail(det):
        if bool(getattr(a, "chat_strict", False)):
            print("[live] --chat-strict：遇页面守卫失败不重试，直接 rc=3")
        return 3, det
    return 2, det


def _msg_line(m: dict, status: str = "") -> str:
    parts = [f"[{m.get('type', '')}] {m.get('id', '')}", f"task={m.get('task', '')}",
             f"from={m.get('from', '')}", f"urgency={m.get('urgency', '')}", f"ts={m.get('ts', '')}"]
    if str(m.get("urgency", "")).lower() == "urgent":
        parts.append("[URGENT]")
    if status:
        parts.append(f"status={status}")
    if m.get("reply_to"):
        parts.append(f"reply_to={m.get('reply_to')}")
    if m.get("type") == "ask":
        if m.get("options"):
            parts.append("options=" + "/".join(str(x) for x in m.get("options")))
        if m.get("default"):
            parts.append(f"default={m.get('default')}")
        if m.get("deadline"):
            parts.append(f"deadline={m.get('deadline')}")
    txt = str(m.get("text", "")).replace("\n", " ")[:160]
    return "- " + " ".join(parts) + " :: " + txt


def _wb_msg_summary(ws, task: str = "") -> dict:
    """主控视角（to_workbuddy 方向）消息箱摘要。"""
    if not msgbox.box_exists(ws):
        return {"box": False, "unread": 0, "pending_ask": 0, "unacked": 0, "urgent": 0, "pending_urgent": 0}
    items = msgbox.unread(ws, "to_workbuddy", task="", allow_other_task=True, audit_cross=False)
    if task:
        items = [it for it in items if it.get("task") == task]
    pending_ask = sum(1 for it in items if it.get("type") == "ask")
    unacked = sum(1 for it in items if it.get("type") != "ask")
    unread_ids = {str(it.get("id") or "") for it in items}
    up = msgbox.box_dir(ws) / msgbox.URGENT_NAME
    urgent_n, pending_urgent_ids = 0, set()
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


def _msg_watch(ws, a, task: str, allow_other: bool) -> int:
    """--watch：等 to_workbuddy 游标之后的新事件；rc=0 有新事件 / 2 超时 / 1 参数错。"""
    timeout = float(getattr(a, "timeout", 240.0))
    interval = float(getattr(a, "interval", 2.0))
    if not math.isfinite(timeout) or not math.isfinite(interval):
        raise WlbError("--watch --timeout/--interval 必须是有限数字")
    if interval <= 0:
        interval = 0.05
    end = time.time() + max(0.0, timeout)
    seen_bad = set()
    seen_cross = set()
    if allow_other:
        msgbox.audit(ws, "allow_other_task", cmd="msg-watch", task=task)
    while True:
        raw, cur, reset, reset_reason = msgbox.read_new_ex(ws, LEAD_AGENT)
        kept = []
        for m in raw:
            if m.get("from") != SUB_AGENT:
                continue
            if m.get("to") != LEAD_AGENT:
                mid = str(m.get("id") or "")
                if mid not in seen_bad:
                    seen_bad.add(mid)
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), reason="bad_to",
                                 got_to=m.get("to"), want_to=LEAD_AGENT, cmd="msg-watch")
                continue
            if task and not allow_other and m.get("task") != task:
                mid = str(m.get("id") or "")
                if mid not in seen_cross:
                    seen_cross.add(mid)
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), task=m.get("task"),
                                 want=task, cmd="msg-watch")
                continue
            kept.append(m)
        if kept:
            if getattr(a, "ack", False):
                for m in kept:
                    if m.get("type") not in ("receipt", "timeout"):
                        msgbox.write_receipt(ws, LEAD_AGENT, m, text="主控已读")
                cur = msgbox.advance_cursor(ws, LEAD_AGENT)
            if getattr(a, "as_json", False):
                print(json.dumps({"ws": str(ws), "task": task, "mode": "watch", "count": len(kept),
                                  "messages": kept, "cursor": cur, "reset": reset,
                                  "reset_reason": reset_reason}, ensure_ascii=False))
            else:
                print(f"[msg] 新事件 {len(kept)} 条" + (f"（task={task}）" if task else ""))
                for m in kept:
                    print(_msg_line(m))
            return 0
        if time.time() >= end:
            if not getattr(a, "as_json", False):
                print(f"[msg] --watch 超时（{timeout:g}s），无新事件")
            return 2
        time.sleep(min(interval, max(0.02, end - time.time())))


def cmd_msg(a) -> int:
    """主控查收豆包消息（to_workbuddy）。默认只读；--new/--unread/--summary/--watch；--ack 才回执并推进游标。"""
    ws = ws_root(a.ws)
    task = str(getattr(a, "task", "") or "").strip()
    allow_other = bool(getattr(a, "allow_other_task", False))
    if getattr(a, "watch", False):
        return _msg_watch(ws, a, task, allow_other)
    if allow_other:
        msgbox.audit(ws, "allow_other_task", cmd="msg", task=task)
    msgbox.scan_late_answers(ws)
    as_json = bool(getattr(a, "as_json", False))
    box = msgbox.box_exists(ws)
    summary = _wb_msg_summary(ws, task)
    cur = msgbox.read_cursor(ws, LEAD_AGENT) if box else {"offset": 0, "last_id": "", "updated": ""}
    reset, reset_reason = False, ""
    mode = "unread"
    items = []
    if getattr(a, "new", False):
        mode = "new"
        if box:
            raw, cur, reset, reset_reason = msgbox.read_new_ex(ws, LEAD_AGENT)
            for m in raw:
                if m.get("from") != SUB_AGENT or m.get("to") != LEAD_AGENT:
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), reason="bad_from_or_to",
                                 cmd="msg-new")
                    continue
                if task and not allow_other and m.get("task") != task:
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), task=m.get("task"),
                                 want=task, cmd="msg-new")
                    continue
                items.append(dict(m))
        if getattr(a, "unread", False):
            un = {m.get("id") for m in msgbox.unread(ws, "to_workbuddy", task=task,
                                                     allow_other_task=allow_other, audit_cross=False)}
            items = [m for m in items if m.get("id") in un]
    else:
        items = msgbox.unread(ws, "to_workbuddy", task=task,
                              allow_other_task=allow_other, audit_cross=True)
    idx = msgbox.build_index(ws) if box else {"replies": {}}
    for it in items:
        if not it.get("status"):
            it["status"] = msgbox.derive_status(it, idx.get("replies", {}))
    acked = 0
    old_off = int((cur or {}).get("offset", 0))
    cursor_warning = ""
    if getattr(a, "ack", False) and box and items:
        for m in items:
            if m.get("type") in ("receipt", "timeout"):
                continue
            if msgbox.write_receipt(ws, LEAD_AGENT, m, text="主控已读"):
                acked += 1
        cur = msgbox.advance_cursor(ws, LEAD_AGENT)
        blocked = str((cur or {}).get("blocked_by") or "")
        if blocked and int((cur or {}).get("offset", 0)) <= old_off:
            cursor_warning = f"[msg] WARNING：游标未前进，被未处理消息 {blocked} 挡住（先处理它，或确认 --allow-other-task）"
    if as_json:
        print(json.dumps({"ws": str(ws), "task": task, "mode": mode, "box": box, "count": len(items),
                          "messages": items, "summary": summary, "acked": acked, "cursor": cur,
                          "reset": reset, "reset_reason": reset_reason}, ensure_ascii=False))
        return 0
    if not box:
        print("[msg] 无消息箱（旧工作区）：0 条")
        if getattr(a, "summary", False):
            print("[msg] 摘要：未读 0 ｜ 待回 ask 0 ｜ URGENT 累计 0（待处理 0）")
        return 0
    if reset_reason:
        print(f"[msg] 游标已重置（{reset_reason}）：从 0 重放")
    if getattr(a, "summary", False):
        print(f"[msg] 摘要：未读 {summary['unread']} ｜ 待回 ask {summary['pending_ask']} ｜ "
              f"未回执 {summary['unacked']} ｜ URGENT 累计 {summary['urgent']}（待处理 {summary['pending_urgent']}）")
    if not items and not getattr(a, "summary", False):
        print("[msg] 没有未处理消息（豆包→主控方向）"
              + (f"（task={task}）" if task else "")
              + f" ｜ 游标 offset={(cur or {}).get('offset', 0)}")
    else:
        head = {"all": "未处理", "new": "新事件", "unread": "未处理"}.get(mode, "未处理")
        print(f"[msg] {head} {len(items)} 条" + (f"（task={task}）" if task else "")
              + f" ｜ 游标 offset={(cur or {}).get('offset', 0)}")
    for m in items:
        print(_msg_line(m, str(m.get("status", ""))))
        if m.get("type") == "ask" and m.get("options"):
            print(f"    选项：{m.get('options')}　默认：{m.get('default')}")
        if m.get("type") == "ask":
            print(f"    答复：python wlb.py answer {ws} {m.get('id')} \"答复内容\"")
    if getattr(a, "ack", False):
        print(f"[msg] 已回执 {acked} 条；主控游标 offset={(cur or {}).get('offset', 0)}")
        if cursor_warning:
            print(cursor_warning)
    elif items:
        print("  （未写回执；--ack 才写 receipt 并推进游标）")
    return 0


def _live_text(mid: str, tid: str, frm: str, text: str) -> str:
    """投递到豆包窗口的消息统一带消息箱 ID 前缀，便于双向对账。"""
    return f"{msgbox.live_prefix({'id': mid, 'task': tid, 'from': frm})} {text}"


def cmd_answer(a) -> int:
    """主控答复豆包发来的 ask（to_workbuddy 中的 ask → 写 answer 到 to_doubao；--live 可选投递到豆包窗口）。"""
    ws = ws_root(a.ws)
    mid = str(getattr(a, "msg_id", "") or "").strip()
    text = str(getattr(a, "text", "") or "").strip()
    task = str(getattr(a, "task", "") or "").strip()
    allow_other = bool(getattr(a, "allow_other_task", False))
    if not mid:
        raise WlbError("answer 需要 <msg_id>")
    if not text:
        raise WlbError("answer 需要非空答复文本")
    if not msgbox.box_exists(ws):
        print(f"[answer] 无消息箱（旧工作区或尚未收到消息），找不到 {mid}")
        return 1
    target = msgbox.find_by_id(ws, "to_workbuddy", mid)
    if target is None or target.get("from") != SUB_AGENT:
        print(f"[answer] 找不到豆包发来的消息 {mid}（to_workbuddy）")
        return 1
    if target.get("type") != "ask":
        msgbox.audit(ws, "answer_reject", cmd="answer", msg_id=mid, reason="not_ask",
                     got_type=target.get("type"), task=target.get("task"), want=task)
        print(f"[answer] 目标 {mid} 类型为 {target.get('type')}，仅可答复 ask → 拒绝（rc=1）")
        return 1
    if task and target.get("task") != task:
        if not allow_other:
            msgbox.audit(ws, "cross_task_reject", cmd="answer", msg_id=mid,
                         task=target.get("task"), want=task)
            print(f"[answer] 消息 {mid} 属于任务 {target.get('task')}，与 --task {task} 不符 → 拒答"
                  "（仅 --allow-other-task 放行）")
            return 1
        msgbox.audit(ws, "allow_other_task", cmd="answer", msg_id=mid,
                     task=target.get("task"), want=task)
    if msgbox.find_close(ws, mid) is not None:
        msgbox.audit(ws, "answer_after_close", cmd="answer", msg_id=mid,
                     task=target.get("task", ""), want=task)
        print(f"[answer] 消息 {mid} 已关闭（close），不能再答复 → 拒绝（rc=1）")
        return 1
    old = msgbox.find_answer(ws, mid)
    if old is not None:
        print(f"[answer] 警告：{mid} 已答过（answer {old.get('id')}，{old.get('ts')}）→ 不重复追加（rc=1）")
        return 1
    msg = msgbox.make_msg(LEAD_AGENT, str(target.get("task", "")), "answer", text,
                          reply_to=mid, urgency=str(getattr(a, "urgency", "normal") or "normal"))
    try:
        res = msgbox.append(ws, msg)
    except Exception as e:  # noqa: BLE001
        print(f"[answer] 写入消息箱失败：{e}")
        return 2
    if res.get("duplicate"):
        print(f"[answer] 警告：{mid} 已答过（并发幂等命中）→ 不重复追加（rc=1）")
        return 1
    amsg = res["msg"]
    audit(ws, event="answer", reply_to=mid, task=target.get("task", ""))
    try:
        msgbox.advance_cursor(ws, LEAD_AGENT)
    except Exception:  # noqa: BLE001
        pass
    print(f"[answer] 已写入答复 {amsg.get('id')}（reply_to {mid}，task={target.get('task', '')}）→ to_doubao")
    if not getattr(a, "live", False):
        return 0
    rc, _det = _live_send(ws, _live_text(str(amsg.get("id", "")), str(target.get("task", "")), LEAD_AGENT, text), a,
                          tid=str(target.get("task", "")))
    if rc != 0:
        print("[answer] 答复已写入消息箱（文件已答，不回滚）；--live 未成功投递")
    return rc


def cmd_notify(a) -> int:
    """主控通知豆包（stop/note/close → to_doubao；--live 可选投递到豆包窗口）。"""
    ws = ws_root(a.ws)
    tid = str(getattr(a, "task", "") or "").strip()
    mtype = str(getattr(a, "type", "") or "").strip().lower()
    text = str(getattr(a, "text", "") or "").strip()
    urg = str(getattr(a, "urgency", "normal") or "normal").strip().lower()
    if not tid:
        raise WlbError("notify 需要 --task <任务号>")
    if mtype not in ("stop", "note", "close"):
        raise WlbError("notify --type 只能是 stop / note / close")
    if not text:
        raise WlbError("notify 需要非空 --text")
    if urg not in msgbox.URGENCY:
        raise WlbError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    reply_to = str(getattr(a, "reply_to", "") or "").strip()
    if mtype == "close":
        if not reply_to:
            # 自动挂该任务最新一条未关闭的 ask（to_doubao 方向：主控发出的 ask）
            cand = [m for m in msgbox.all_msgs(ws, "to_doubao")
                    if m.get("from") == LEAD_AGENT and m.get("type") == "ask"
                    and m.get("task") == tid
                    and not any(msgbox.has_reply(ws, str(m.get("id")), rt)
                                for rt in ("answer", "close", "timeout"))]
            if not cand:
                raise WlbError(f"任务 {tid} 没有未关闭的 ask 可关（可用 --reply-to 指定）")
            reply_to = str(cand[-1].get("id", ""))
        t0 = msgbox.find_by_id(ws, "to_doubao", reply_to)
        if not t0 or t0.get("from") != LEAD_AGENT or t0.get("type") != "ask":
            raise WlbError(f"close 目标 {reply_to} 不存在或不是主控发出的 ask")
        if str(t0.get("task", "")) != tid:
            raise WlbError(f"close 目标属于任务 {t0.get('task')}，与 --task {tid} 不一致")
        if msgbox.has_reply(ws, reply_to, "close"):
            raise WlbError(f"ask {reply_to} 已关闭")
    msg = msgbox.make_msg(LEAD_AGENT, tid, mtype, text, reply_to=reply_to or "", urgency=urg)
    try:
        res = msgbox.append(ws, msg, force=bool(getattr(a, "force", False)))
    except Exception as e:  # noqa: BLE001
        print(f"[notify] 写入消息箱失败：{e}")
        return 2
    nm = res["msg"]
    if res.get("duplicate"):
        print(f"[notify] 10 分钟内相同通知已存在（{nm.get('id')}）→ 幂等跳过（确需重发加 --force）")
        return 0
    audit(ws, event="notify", type=mtype, reply_to=reply_to, task=tid)
    try:
        msgbox.advance_cursor(ws, SUB_AGENT)
    except Exception:  # noqa: BLE001
        pass
    print(f"[notify] {mtype} 已写入 to_doubao（{nm.get('id')}）"
          + (f" reply_to={reply_to}" if reply_to else ""))
    if not getattr(a, "live", False):
        return 0
    rc, _det = _live_send(ws, _live_text(str(nm.get("id", "")), tid, LEAD_AGENT, text), a, tid=tid)
    if rc != 0:
        print(f"[notify] 消息已落盘（{nm.get('id')}，文件事实不变）；--live 未成功投递")
        print("  不要自动重试 --live：先 `python wlb.py msg <ws> --new` 确认是否已送达；"
              "确需重投请加 --force（10 分钟内内容指纹去重）")
    return rc


def _write_blocked_done(ws, tid: str, ask_text: str, ask_id: str) -> Path:
    st = load_state(ws)
    t = get_task(st, tid)
    done_p = ws / t["done_file"]
    try:
        old = json.loads(done_p.read_text(encoding="utf-8-sig")).get("status", "") if done_p.exists() else ""
        if str(old).lower() in ("ok", "blocked"):
            return done_p
    except Exception:  # noqa: BLE001
        pass
    payload = {"task": tid, "agent": LEAD_AGENT, "status": "blocked", "rows": None,
               "notes": f"提问超时未获答复，已阻塞待人工：{ask_text}", "ask_id": ask_id, "ask_text": ask_text}
    done_p.parent.mkdir(parents=True, exist_ok=True)
    done_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return done_p


def cmd_ask(a) -> int:
    """主控向豆包提问并阻塞等答（默认 live 投递到豆包窗口；stdout 只输出 JSON）。
    rc=0 已答或按默认继续；rc=3 超时阻塞或 live 投递失败；rc=1 参数/限额错。"""
    ws = ws_root(a.ws)
    tid = str(getattr(a, "task", "") or "").strip()
    text = str(getattr(a, "text", "") or "").strip()
    if not tid:
        raise WlbError("ask 需要 --task <任务号>")
    if not text:
        raise WlbError("ask 需要非空 --text")
    default_raw = str(getattr(a, "default", "") or "").strip()
    dl = default_raw.lower()
    on_to = str(getattr(a, "on_timeout", "") or "").strip().lower()
    if on_to and on_to not in ("continue", "blocked"):
        raise WlbError("--on-timeout 只能是 continue / blocked")
    if not on_to:
        if dl == "blocked":
            on_to = "blocked"
        elif default_raw:
            on_to = "continue"
    if not on_to:
        raise WlbError("ask 需要 --default <值|continue|blocked>（仅 --on-timeout blocked 时可省略）")
    if on_to == "continue" and not default_raw:
        raise WlbError("--on-timeout continue 需要 --default <值|continue>")
    raw_to = getattr(a, "timeout", 90.0)
    timeout = 90.0 if raw_to is None else float(raw_to)
    if not math.isfinite(timeout) or timeout < 0 or timeout > 600:
        raise WlbError("--timeout 必须是 0～600 之间的有限数字")
    urg = str(getattr(a, "urgency", "normal") or "normal").strip().lower()
    if urg not in msgbox.URGENCY:
        raise WlbError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    options = []
    for x in str(getattr(a, "options", "") or "").split("|"):
        x = x.strip()
        if x and x not in options:
            options.append(x)
    if default_raw and options and default_raw not in options and dl not in ("continue", "blocked"):
        print(f"[ask] WARNING: --default {default_raw!r} 不在 --options 中（按自由输入继续）", file=sys.stderr)
    st = load_state(ws)
    t = get_task(st, tid)
    if t.get("status") in ("aborted", "collected"):
        raise WlbError(f"任务 {tid} 状态为「{t.get('status')}」，不能 ask")
    used = msgbox.ask_count(ws, tid, from_agent=LEAD_AGENT)
    if used >= msgbox.ASK_LIMIT_PER_TASK:
        msgbox.audit(ws, "ask_limit_exceeded", task=tid, count=used, limit=msgbox.ASK_LIMIT_PER_TASK)
        print(f"[ask] 任务 {tid} 已提问 {used} 次，达到每任务上限 {msgbox.ASK_LIMIT_PER_TASK} 次 → 改走 notify/默认/人工确认")
        return 1
    deadline_iso = (now() + timedelta(seconds=timeout)).isoformat(timespec="seconds")
    ask = msgbox.make_msg(LEAD_AGENT, tid, "ask", text, urgency=urg, options=options,
                          default=default_raw, deadline=deadline_iso,
                          meta={"on_timeout": on_to, "timeout_sec": timeout})
    try:
        res = msgbox.append(ws, ask)
    except Exception as e:  # noqa: BLE001
        fb = "" if dl == "continue" else default_raw
        msgbox.audit(ws, "ask_write_failed", task=tid, error=f"{type(e).__name__}: {e}",
                     on_timeout=on_to, fallback="continue", fallback_answer=fb)
        print(json.dumps({"ask_id": "", "answered": False, "used_default": True,
                          "answer_text": fb, "fallback": True}, ensure_ascii=False))
        return 0
    ask_id = str(res["msg"].get("id", ""))
    audit(ws, event="ask_sent", msg_id=ask_id, task=tid)
    if getattr(a, "live", True):
        hint = ""
        if options:
            hint += f"（选项：{'/'.join(options)}）"
        if default_raw:
            hint += f"（默认：{default_raw}）"
        rc, det = _live_send(ws, _live_text(ask_id, tid, LEAD_AGENT, text + hint), a, tid=tid)
        if rc != 0:
            # 豆包复核 Q2：ask 行已落盘但 live 未送达 → 立刻补 timeout 收尾，防 pending 永久挡游标
            tm0 = msgbox.make_msg(LEAD_AGENT, tid, "timeout",
                                  f"ask {ask_id} live 投递失败，未送达：{det}",
                                  reply_to=ask_id, urgency="urgent")
            try:
                msgbox.append_quiet(ws, tm0)
            except Exception:  # noqa: BLE001
                pass
            msgbox.audit(ws, "ask_live_failed", msg_id=ask_id, task=tid, detail=det, on_timeout=on_to)
            blocked = on_to == "blocked"
            if blocked:
                _write_blocked_done(ws, tid, text, ask_id)
            print(json.dumps({"ask_id": ask_id, "answered": False,
                              "used_default": (not blocked),
                              "answer_text": "" if dl == "continue" else default_raw,
                              "live_failed": True, "blocked": blocked,
                              "reason": "ask_live_failed", "detail": det}, ensure_ascii=False))
            return 3
    end = time.time() + timeout
    ans = closed = None
    while True:
        closed = msgbox.find_close(ws, ask_id)
        if closed is not None:
            break
        ans = msgbox.find_answer(ws, ask_id)
        if ans is not None:
            break
        left = end - time.time()
        if left <= 0:
            break
        time.sleep(min(0.2, max(0.02, left)))
    if closed is not None:
        msgbox.audit(ws, "ask_closed", msg_id=ask_id, task=tid)
        print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": True,
                          "answer_text": "", "closed": True}, ensure_ascii=False))
        return 0
    if ans is not None:
        try:
            msgbox.write_receipt(ws, LEAD_AGENT, ans, text="已收到答复")
        except Exception:  # noqa: BLE001
            pass
        print(json.dumps({"ask_id": ask_id, "answered": True, "used_default": False,
                          "answer_text": str(ans.get("text", ""))}, ensure_ascii=False))
        return 0
    # 超时
    tm = msgbox.make_msg(LEAD_AGENT, tid, "timeout", f"ask {ask_id} 超时未答", reply_to=ask_id, urgency="urgent")
    try:
        msgbox.append_quiet(ws, tm)
    except Exception:  # noqa: BLE001
        pass
    msgbox.audit(ws, "ask_timeout", msg_id=ask_id, task=tid, on_timeout=on_to)
    if on_to == "blocked":
        p = _write_blocked_done(ws, tid, text, ask_id)
        print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": False,
                          "blocked": True, "reason": "ask_timeout_blocked",
                          "done_file": str(p)}, ensure_ascii=False))
        return 3
    print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": True,
                      "answer_text": "" if dl == "continue" else default_raw}, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------------------- watch / serve / guard / autostart
def _file_tail(p: Path, off: int) -> tuple[list[dict], int]:
    """读文件 offset 之后新增的 JSON 行；返回 (新增对象列表, 新 offset)。文件被截断则从 0 重放。"""
    if not p.exists():
        return [], 0
    try:
        raw = p.read_bytes()
    except OSError:
        return [], off
    if off > len(raw) or (off > 0 and raw[off - 1:off] != b"\n"):
        off = 0
    chunk = raw[off:].decode("utf-8", "replace")
    out = []
    for ln in chunk.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = json.loads(ln)
            if isinstance(d, dict):
                out.append(d)
        except Exception:  # noqa: BLE001
            pass
    return out, len(raw)


def _emit_event(ev: dict, a, out_f) -> None:
    line = json.dumps(ev, ensure_ascii=False)
    if bool(getattr(a, "as_json", False)):
        print(line, flush=True)
    else:
        k = ev.get("kind")
        d = ev.get("data") or {}
        if k == "report":
            print(f"[watch] 报告 {d.get('ts', '')} {d.get('agent', '')} {d.get('task', '')} "
                  f"pct={d.get('pct')} stage={d.get('stage')} {str(d.get('text', ''))[:80]}", flush=True)
        elif k == "message":
            print(f"[watch] 消息 [{d.get('type', '')}] {d.get('id', '')} {d.get('task', '')} "
                  f"{str(d.get('text', ''))[:80]}", flush=True)
        elif k == "page":
            print(f"[watch] 页面 STATE={d.get('stage')} conv={d.get('conv') or '-'} busy={bool(d.get('busy'))}", flush=True)
    if out_f:
        try:
            with out_f.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
        except OSError as e:  # noqa: BLE001
            print(f"[watch] ⚠ 事件落盘失败：{e}", file=sys.stderr)


def cmd_watch(a) -> int:
    """长驻事件流：默认只监听报告箱新增 + to_workbuddy.jsonl 新增（零 CDP 开销）；
    --with-page 可选接入页面状态机（状态变化且间隔 ≥5s 才 ping 一次，仅状态变化时输出）。"""
    ws = ws_root(a.ws)
    duration = float(getattr(a, "duration", 60.0) or 0)
    interval = float(getattr(a, "interval", 1.0) or 1.0)
    if duration < 0 or interval <= 0 or not math.isfinite(duration) or not math.isfinite(interval):
        raise WlbError("--duration 需 ≥0、--interval 需 >0 且均为有限数字")
    out_f = Path(a.out) if getattr(a, "out", "") else None
    p_rep, p_msg = report_file(ws), msgbox.file_path(ws, "to_workbuddy")
    off_rep = p_rep.stat().st_size if p_rep.exists() else 0
    off_msg = p_msg.stat().st_size if p_msg.exists() else 0
    last_stage, last_page_ts = "", 0.0
    end = time.time() + duration if duration > 0 else float("inf")
    try:
        while time.time() < end:
            reps, off_rep = _file_tail(p_rep, off_rep)
            for d in reps:
                _emit_event({"kind": "report", "ws": str(ws), "data": d}, a, out_f)
            msgs, off_msg = _file_tail(p_msg, off_msg)
            for d in msgs:
                _emit_event({"kind": "message", "ws": str(ws), "data": d}, a, out_f)
            if bool(getattr(a, "with_page", False)) and time.time() - last_page_ts >= 5.0:
                last_page_ts = time.time()
                try:
                    import knock as _kn
                    st = _kn.page_ping()
                except Exception:  # noqa: BLE001
                    st = {"stage": "error", "conv": "", "busy": False}
                stage = str(st.get("stage") or "")
                if stage != last_stage:
                    last_stage = stage
                    _emit_event({"kind": "page", "ws": str(ws), "data": st}, a, out_f)
            time.sleep(min(interval, max(0.02, end - time.time())) if math.isfinite(end) else interval)
    except KeyboardInterrupt:
        print("\n[watch] 用户中断", file=sys.stderr)
        return 130
    return 0


def _norm_ws(s: str) -> str:
    try:
        return os.path.normcase(os.path.realpath(str(s)))
    except OSError:
        return os.path.normcase(str(s))


def _served_workspaces(ws_list: list[str], root: str) -> list[str]:
    out = []
    for w in ws_list or []:
        p = Path(w).expanduser().resolve()
        if p not in out:
            out.append(p)
    if root:
        rp = Path(root).expanduser().resolve()
        if rp.is_dir():
            for child in sorted(rp.iterdir()):
                if child.is_dir() and ((child / "state.json").exists() or (child / "报告箱").is_dir()):
                    if child not in out:
                        out.append(child)
    return out


def cmd_serve(a) -> int:
    """本地报告口（默认仅 127.0.0.1）：POST /report 写报告箱；GET /reports?ws= 读报告；未接管 ws 一律 403。"""
    import http.server
    port = int(getattr(a, "port", 18765))
    allow_remote = bool(getattr(a, "allow_remote", False))
    bind = "0.0.0.0" if allow_remote else "127.0.0.1"
    served = _served_workspaces(list(getattr(a, "ws", None) or []), str(getattr(a, "root", "") or ""))
    served_norm = {_norm_ws(w) for w in served}

    def _is_served(ws_q: str) -> bool:
        return bool(ws_q) and _norm_ws(ws_q) in served_norm

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A002
            pass

        def _json(self, code: int, obj: dict):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            if u.path in ("/", "/health"):
                return self._json(200, {"ok": True, "bind": bind, "boxes": [str(w) for w in served]})
            if u.path == "/reports":
                ws_q = (q.get("ws") or [""])[0]
                if ws_q and not _is_served(ws_q):
                    return self._json(403, {"ok": False, "error": "ws not served", "ws": ws_q,
                                            "hint": "用 serve --ws <工作区> 或 --root <父目录> 接管后再请求"})
                try:
                    n = max(1, min(1000, int((q.get("n") or ["20"])[0])))
                except ValueError:
                    return self._json(400, {"ok": False, "error": "bad n"})
                target = Path(ws_q).expanduser().resolve() if ws_q else (served[0] if served else None)
                items = _read_reports(target)[-n:] if target else []
                return self._json(200, {"ok": True, "ws": str(target) if target else "", "reports": items})
            return self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            if u.path != "/report":
                return self._json(404, {"ok": False, "error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                d = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:  # noqa: BLE001
                return self._json(400, {"ok": False, "error": "bad json"})
            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "body must be object"})
            ws_q = str(d.get("ws") or "").strip()
            if ws_q and not _is_served(ws_q):
                return self._json(403, {"ok": False, "error": "ws not served", "ws": ws_q,
                                        "hint": "用 serve --ws <工作区> 或 --root <父目录> 接管后再上报"})
            agent = str(d.get("agent") or "doubao").strip()
            if agent not in (LEAD_AGENT, SUB_AGENT):
                return self._json(400, {"ok": False, "error": "bad agent", "want": f"{LEAD_AGENT}|{SUB_AGENT}"})
            v, err = _report_validate(d.get("pct"), d.get("stage", ""), d.get("task", ""))
            if err:
                return self._json(400, {"ok": False, "error": err})
            if not ws_q and len(served) != 1:
                return self._json(403, {"ok": False, "error": "ws required",
                                        "hint": f"接管了 {len(served)} 个工作区，POST 必须显式带 ws"})
            target = Path(ws_q).expanduser().resolve() if ws_q else served[0]
            e = _append_report(target, agent, str(d.get("task")).strip(), v["pct"], v["stage"],
                               str(d.get("text") or ""), v["warning"])
            if v["warning"]:
                audit(target, event="report_limit", rid=e["rid"], warning=v["warning"], via="serve")
            resp = {"ok": True, "rid": e["rid"], "pct": e["pct"], "stage": e["stage"]}
            if v["warning"]:
                resp["warning"] = v["warning"]
            return self._json(200, resp)

    try:
        srv = http.server.ThreadingHTTPServer((bind, port), _Handler)
    except OSError as e:  # noqa: BLE001
        print(f"[serve] 无法监听 {bind}:{port}：{e}")
        return 2
    print(f"[serve] 报告口已开：http://{bind}:{port}/report（POST JSON: agent/task/pct/stage/text/ws）")
    print(f"[serve] 接管工作区：{[str(w) for w in served] or '（无；带 ws 请求一律 403）'}")
    if not served:
        print("[serve] ⚠ 未接管任何工作区：带 ws 的 HTTP 上报/查询一律 403；请带 --ws/--root 重启")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[serve] 已停止")
    finally:
        srv.server_close()
    return 0


_GUARD_BACKOFF = (60.0, 120.0, 300.0)


def _guard_log(logp: Path, msg: str) -> None:
    logp.parent.mkdir(parents=True, exist_ok=True)
    line = f"{iso()}  {msg}"
    with logp.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
    print(f"[guard] {msg}", flush=True)


def cmd_guard(a) -> int:
    """显式通道拉起/巡检：仅「端口未开/CDP 不在线」时 knock.py spawn（保活）；
    login/modal/home/loading 只告警一次，绝不杀进程重拉；失败退避 60→120→300s ±20% 抖动。"""
    import knock as _kn
    interval = max(1.0, float(getattr(a, "interval", 20.0) or 20.0))
    logp = Path(getattr(a, "log", "") or (Path.home() / ".workbuddy" / "wb-lead-collab" / "guard.log"))
    watch = bool(getattr(a, "watch", False))
    warned = set()
    backoff_idx, next_retry = 0, 0.0
    last_stage = ""
    no_page_cnt = 0
    while True:
        now_ts = time.time()
        st = _kn.page_ping()
        stage = str(st.get("stage") or "unknown")
        log_msg = f"probe stage={stage} conv={st.get('conv') or '-'} busy={bool(st.get('busy'))}"
        if stage == "no_page":
            no_page_cnt += 1
        else:
            no_page_cnt = 0
        if stage == "offline":
            if now_ts < next_retry:
                if watch:
                    _guard_log(logp, log_msg + f"；退避中（{max(0, next_retry - now_ts):.0f}s）")
            else:
                r = subprocess.run([PY, "-X", "utf8", str(_HERE / "knock.py"), "spawn", "--yes"],
                                   capture_output=True, text=True, encoding="utf-8", timeout=120)
                ok = r.returncode == 0
                _guard_log(logp, log_msg + f"；动作=spawn → {'成功' if ok else '失败 rc=' + str(r.returncode)}"
                           + ("" if ok else " :: " + ((r.stdout or "") + (r.stderr or ""))[-200:].replace("\n", " ")))
                if ok:
                    backoff_idx, next_retry = 0, 0.0
                else:
                    base = _GUARD_BACKOFF[min(backoff_idx, len(_GUARD_BACKOFF) - 1)]
                    backoff_idx += 1
                    jitter = base * (0.8 + 0.4 * (__import__("random").random()))
                    next_retry = time.time() + jitter
                    _guard_log(logp, f"退避 {jitter:.0f}s 后重试（不杀主窗口）")
                if not watch:
                    return 0 if ok else 2
        elif stage in ("login", "modal", "home", "loading", "no_page"):
            rec = _kn.CHAT_RECOVERY.get(stage, "请人工检查豆包窗口")
            if stage == "no_page" and no_page_cnt >= 3:
                _guard_log(logp, "ERROR " + log_msg + f"；连续 {no_page_cnt} 次无聊天页："
                           + rec + "（端口已开，不 spawn、不自动 newchat）")
                if not watch:
                    return 2
            elif stage not in warned or (watch and stage != last_stage):
                warned.add(stage)
                _guard_log(logp, "WARN " + log_msg + f"；仅告警不拉起、不杀进程：{rec}")
                if not watch:
                    return 2
        else:  # ready
            backoff_idx, next_retry = 0, 0.0
            if watch and stage != last_stage:
                _guard_log(logp, log_msg + "；通道就绪")
            elif not watch:
                _guard_log(logp, log_msg + "；通道就绪")
                return 0
        last_stage = stage
        if not watch:
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[guard] 用户中断", file=sys.stderr)
            return 130


_AUTOSTART_MARK = "wb-lead-collab"


def _autostart_path() -> Path:
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        raise WlbError("仅 Windows 支持开机自启（找不到 APPDATA）")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "wb-lead-collab-guard.cmd"


def _autostart_content() -> str:
    return (f"@echo off\r\n"
            f"rem {_AUTOSTART_MARK} guard autostart (managed by wlb.py autostart)\r\n"
            f'"{sys.executable}" -X utf8 "{_HERE / "wlb.py"}" guard --watch\r\n')


def cmd_autostart(a) -> int:
    """开机自启守护：仅 install/uninstall/status，绝不默认开启；uninstall 只删带本技能标记的文件。"""
    act = str(getattr(a, "action", "") or "").strip().lower()
    if act not in ("install", "uninstall", "status"):
        raise WlbError("autostart 只支持 install / uninstall / status")
    p = _autostart_path()
    exists = p.exists()
    if act == "status":
        first = ""
        if exists:
            try:
                first = p.read_text(encoding="utf-8", errors="replace").splitlines()[:2]
                first = first[1] if len(first) > 1 else (first[0] if first else "")
            except OSError:
                first = "（读取失败）"
        print(f"[autostart] 启动项：{p}")
        print(f"  存在：{'是' if exists else '否'}  ｜ 本技能标记：{'有' if _AUTOSTART_MARK in first else '无/未安装'}")
        if first:
            print(f"  内容首行：{first}")
        return 0
    if act == "install":
        if exists:
            old = p.read_text(encoding="utf-8", errors="replace")
            if _AUTOSTART_MARK not in old:
                raise WlbError(f"启动项路径已存在且不含 {_AUTOSTART_MARK} 标记，拒绝覆盖用户文件：{p}")
            print(f"[autostart] 已是本技能托管启动项（幂等）：{p}")
            return 0
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_autostart_content(), encoding="utf-8")
        print(f"[autostart] 已安装（未默认启用守护；重启后生效）：{p}")
        return 0
    # uninstall
    if not exists:
        print(f"[autostart] 未安装：{p}")
        return 0
    old = p.read_text(encoding="utf-8", errors="replace")
    if _AUTOSTART_MARK not in old:
        raise WlbError(f"启动项不含 {_AUTOSTART_MARK} 标记，可能是用户自己的文件，拒绝删除：{p}")
    p.unlink()
    print(f"[autostart] 已卸载：{p}")
    return 0


# ----------------------------------------------------------------------------- CLI
def _add_send_args(p):
    p.add_argument("--title", required=True, help="任务标题")
    p.add_argument("--brief", required=True, help="任务说明 md 文件路径（- 读 stdin）")
    p.add_argument("--out", default="result.csv", help="结果文件名（不含任务号前缀）")
    p.add_argument("--out-kind", default="csv", choices=["csv", "text", "md"], help="产物类型（默认 csv）")
    p.add_argument("--columns", default="", help="csv 表头必需列（逗号分隔；csv 必填）")
    p.add_argument("--key", default="", help="csv 主键列名（csv 必填）")
    p.add_argument("--min-rows", type=int, default=1, help="最少数据行/非空行（默认 1）")
    p.add_argument("--min-bytes", type=int, default=0, help="text/md 最少字节数（默认 0）")
    p.add_argument("--expect", action="append", help="text/md 必含子串（可多次）")
    p.add_argument("--deadline-min", type=int, default=60, help="截止分钟数（默认 60）")
    p.add_argument("--priority", default="normal", help="优先级标记")
    p.add_argument("--note", default="", help="派单备注（写入 history）")
    p.add_argument("--model", default="", help="模型要求：具体模型名或 auto（写入任务卡/state；knock --live 发送前自动切换；空=不碰当前模型）")
    p.add_argument("--allow-paid-model", dest="allow_paid_model", action="store_true",
                   help="允许切到超倍率阈值（默认 0.1x）的模型（默认拒绝，rc=7）")


def cmd_model(a) -> int:
    """模型切换（复用 knock.py model 实现）：会话归属取 chat.json/--chat/--conv-id，未配置 fail-closed rc=2。"""
    ws = ws_root(a.ws)
    conv, kw = resolve_chat(ws, getattr(a, "chat", ""), getattr(a, "conv_id", ""))
    if not conv and not kw:
        print("[model] ✗ 未配置会话归属（--chat/--conv-id 或 <ws>/chat.json），fail-closed 拒绝操作")
        print("  例：python wlb.py model <ws> get  ｜  set \"DeepSeek V4.1 Flash\"  ｜  auto --dry-run")
        return 2
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        print(f"[model] ✗ knock.py 加载失败：{e}")
        return 7
    ns = argparse.Namespace(
        action=a.action, name=getattr(a, "name", ""), chat=kw, conv_id=conv,
        verbose=bool(getattr(a, "verbose", False)), as_json=bool(getattr(a, "as_json", False)),
        allow_paid=bool(getattr(a, "allow_paid", False)),
        max_rate=(getattr(a, "max_rate", None) if getattr(a, "max_rate", None) is not None else _knock.MODEL_DEFAULT_MAX_RATE),
        dry_run=bool(getattr(a, "dry_run", False)), unsafe_busy=bool(getattr(a, "unsafe_busy", False)),
    )
    return _knock._cmd_model(ns)


# ----------------------------------------------------------------------------- chat（会话管理）
def _sync_chat_json(ws, conv_id: str = "", title_keyword: str | None = None, home: bool = False,
                    source: str = "") -> Path:
    """把当前锁定的会话写回 <ws>/chat.json（chat switch / run --newchat 抓到新 conv 时同步）。
    home=True：清空 conv_id/title_keyword 并记 home=true（未锁定，后续 knock 会 fail-closed）。"""
    cj = Path(ws) / "chat.json"
    cfg: dict = {}
    if cj.exists():
        try:
            raw = json.loads(cj.read_text(encoding="utf-8-sig"))
            cfg = raw if isinstance(raw, dict) else {}
        except Exception as e:  # noqa: BLE001
            print(f"[chat] ⚠ 原 chat.json 解析失败（将覆盖）：{e}", file=sys.stderr)
            cfg = {}
    if home:
        cfg["conv_id"] = ""
        cfg["title_keyword"] = ""
        cfg["home"] = True
    else:
        cfg["conv_id"] = str(conv_id or "")
        if title_keyword is not None:
            cfg["title_keyword"] = str(title_keyword or "")
        cfg["home"] = False
    cfg["updated_at"] = iso()
    if source:
        cfg["source"] = source
    cj.parent.mkdir(parents=True, exist_ok=True)
    cj.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cj


def cmd_chat(a) -> int:
    """会话管理：list / switch / newchat（复用 knock.py chat；switch/newchat 同步 <ws>/chat.json）。"""
    ws = ws_root(a.ws)
    try:
        import knock as _knock
    except Exception as e:  # noqa: BLE001
        print(f"[chat] ✗ knock.py 加载失败：{e}")
        return 4
    act = str(getattr(a, "action", "") or "").lower()
    if act == "list":
        ns = argparse.Namespace(as_json=bool(getattr(a, "as_json", False)), tail=int(getattr(a, "tail", 0) or 0))
        return _knock._chat_cmd_list(ns)
    if act == "switch":
        kw = (getattr(a, "keyword", "") or "").strip()
        conv = (getattr(a, "conv_id", "") or "").strip()
        if not kw and not conv:
            print("[chat] ✗ 需要会话标题关键词（位置参数）或 --conv-id；fail-closed 拒绝盲切（rc=1）")
            print(f"  例：python wlb.py chat {ws} list  ｜  python wlb.py chat {ws} switch 通道测试")
            return 1
        rc, info = _knock.chat_switch(conv_id=conv, kw=kw, exact=bool(getattr(a, "exact", False)),
                                      timeout=float(getattr(a, "timeout", 0) or 12.0))
        if rc == 0:
            new_conv = str(info.get("conv") or "")
            new_title = str(info.get("title") or "")
            _sync_chat_json(ws, new_conv, title_keyword=(kw or new_title), source="wlb chat switch")
            print(f"[chat] 已锁定到 {new_conv or '-'}（{new_title or kw or conv}）→ {ws / 'chat.json'}")
            if info.get("already"):
                print("[chat] （本来就在该会话，幂等未点击）")
        return rc
    if act == "newchat":
        rc, _info = _knock.chat_newchat(timeout=float(getattr(a, "timeout", 0) or 15.0))
        if rc == 0:
            _sync_chat_json(ws, home=True, source="wlb chat newchat")
            print(f"[chat] 已在首页（home，未锁定会话）；chat.json 已置 home：{ws / 'chat.json'}")
            print(f"[chat] 首条发送：python wlb.py run {ws} --newchat （发首条后 5s 内自动抓新 conv id 并回写 chat.json）")
            print(f"[chat] 回到旧会话：python wlb.py chat {ws} switch <关键词>  ｜  --conv-id <id>")
        return rc
    print(f"[chat] 未知动作：{act}（支持 list / switch / newchat）")
    return 1


class _WlbParser(argparse.ArgumentParser):
    """统一返回码：argparse 参数错 rc=1（与 WlbError 一致），不用标准库默认 rc=2。"""
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: 错误：{message}", file=sys.stderr)
        raise SystemExit(1)


def build_parser() -> argparse.ArgumentParser:
    ap = _WlbParser(prog="wlb.py", description="wb-lead-collab 主控调度器（WorkBuddy 主控 · 豆包副手）")
    ap.add_argument("--version", action="version", version=VERSION_LINE)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("doctor", help="环境自检（通道/豆包程序/消息箱库；--anchors 查 CDP 锚点）")
    p.add_argument("--anchors", action="store_true", help="静态+在线锚点自检（含空闲态 send/break 冲突判据）")
    p.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("init", help="建工作区")
    p.add_argument("ws")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("send", help="建任务卡+派工单（派给豆包）")
    p.add_argument("ws")
    _add_send_args(p)
    p.set_defaults(fn=cmd_send)

    p = sub.add_parser("knock", help="敲门：把派工单送进豆包（默认干跑）")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--live", action="store_true", help="真发（经豆包 CDP；失败给手动转交指引）")
    p.add_argument("--chat", default="", help="会话标题关键词（fail-closed；其次读 <ws>/chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id 精确匹配（优先于 --chat）")
    p.add_argument("--model", default="", help="本次临时覆盖模型要求（名称或 auto；默认读任务卡 model_required）")
    p.add_argument("--allow-paid-model", dest="allow_paid_model", action="store_true",
                   help="允许切到超倍率阈值（默认 0.1x）的模型")
    p.set_defaults(fn=cmd_knock)

    p = sub.add_parser("ack", help="手动标记已接单")
    p.add_argument("ws")
    p.add_argument("tid")
    p.set_defaults(fn=cmd_ack)

    p = sub.add_parser("status", help="任务简表")
    p.add_argument("ws")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("board", help="实时看板（停滞标红 + 消息箱摘要）")
    p.add_argument("ws")
    p.add_argument("--json", action="store_true")
    p.add_argument("--stale-sec", type=int, default=180)
    p.set_defaults(fn=cmd_board)

    p = sub.add_parser("wait", help="轮询等交卷")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--interval", type=float, default=2)
    p.add_argument("--auto", action="store_true", help="发现 DONE 自动 verify+collect")
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("escort", help="护航：等卷/自动验收归档/自动催办")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--interval", type=float, default=2)
    p.add_argument("--max-nudges", type=int, default=2)
    p.add_argument("--stuck-sec", type=int, default=300, help="无活动阈值（秒）：从未报告起算 / 催办间隔")
    p.add_argument("--report-stale-sec", dest="report_stale_sec", type=float, default=180.0,
                   help="报告停滞阈值（秒，默认 180；与 --stuck-sec 分离）")
    p.add_argument("--chat", default="", help="会话标题关键词（默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id 精确匹配（优先于 --chat）")
    p.add_argument("--chat-strict", dest="chat_strict", action="store_true",
                   help="页面被切窗/不可用 → 立即暂停 rc=3（默认等待恢复）")
    p.add_argument("--allow-any-chat", dest="allow_any_chat", action="store_true",
                   help="显式放行：不做页面会话归属检查（仅人工确认时用）")
    p.add_argument("--chat-wait-sec", dest="chat_wait_sec", type=float, default=300.0,
                   help="页面不可用最多等多少秒后暂停（默认 300；--chat-strict 时立刻暂停）")
    p.add_argument("--auto-stop", dest="auto_stop", action="store_true",
                   help="已催过一次仍无进展 → 自动停掉豆包当前生成再催（audit 记 auto_stop）")
    p.add_argument("--inbox", action="store_true", help="每轮只读提示消息箱待处理项（不改返回码）")
    p.set_defaults(fn=cmd_escort)

    p = sub.add_parser("verify", help="验收闸门")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--expect-sha256", default="", help="外部期望 sha（裸 hex 或 文件名=hex，逗号分隔）")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("collect", help="归档到 shared/<tid>/")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--expect-sha256", dest="expect_sha256", default="",
                   help="可选外部期望 sha256（裸 hex 作用于全部结果文件，或 文件名=hex，逗号分隔）")
    p.set_defaults(fn=cmd_collect)

    p = sub.add_parser("compare", help="双评比对（仅 CSV）")
    p.add_argument("ws")
    p.add_argument("tid_a")
    p.add_argument("tid_b")
    p.add_argument("--key", required=True)
    p.add_argument("--value", required=True)
    p.add_argument("--threshold", type=int, default=1)
    p.set_defaults(fn=cmd_compare)

    p = sub.add_parser("abort", help="作废任务")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--reason", default="")
    p.set_defaults(fn=cmd_abort)

    p = sub.add_parser("revise", help="作废旧任务并派新卡（默认 csv 产物；要换口径请直接 send 新任务）")
    p.add_argument("ws")
    p.add_argument("tid")
    p.add_argument("--brief", required=True, help="新任务说明 md")
    p.add_argument("--title", default="", help="新任务标题（缺省：revise 自 <旧tid>）")
    p.add_argument("--reason", default="")
    p.add_argument("--stop", action="store_true", help="先中断豆包当前生成（knock.chat_stop），再派新卡（不自动发）")
    p.add_argument("--live", action="store_true", help="中断 + 派新卡 + 立即经 CDP 推送新派工单")
    p.add_argument("--model", default="", help="新任务模型要求（名称或 auto；空=不指定）")
    p.add_argument("--allow-paid-model", dest="allow_paid_model", action="store_true")
    p.add_argument("--chat", default="", help="会话标题关键词（--stop/--live 用；默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id 精确匹配（优先于 --chat）")
    p.add_argument("--wait", type=float, default=15.0, help="--stop 等停止生成的秒数（默认 15）")
    p.set_defaults(fn=cmd_revise)

    p = sub.add_parser("msg", help="主控查收豆包消息（ask/risk/blocked/done/note/ping；--new/--unread/--summary/--watch）")
    p.add_argument("ws")
    p.add_argument("--task", default="", help="只看本任务（他任务消息不消费并记 audit）")
    p.add_argument("--new", action="store_true", dest="new", help="游标之后的新事件（只读，不推进游标、不回执）")
    p.add_argument("--unread", action="store_true", help="折叠后未处理项（只读；与 --new 同用则过滤新事件；--ack 才回执推进）")
    p.add_argument("--summary", action="store_true", help="打印消息箱摘要（只读，不推进游标）")
    p.add_argument("--watch", action="store_true", help="等游标后新事件（默认只读；--ack 才回执推进；rc=0 有新事件 / 2 超时）")
    p.add_argument("--timeout", type=float, default=240.0, help="--watch 最长等待秒数（默认 240）")
    p.add_argument("--interval", type=float, default=2.0, help="--watch 轮询间隔秒数（默认 2）")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument("--ack", action="store_true", help="写 receipt 并推进游标")
    p.add_argument("--allow-other-task", action="store_true", dest="allow_other_task")
    p.set_defaults(fn=cmd_msg)

    p = sub.add_parser("ask", help="主控向豆包提问并阻塞等答（默认 live 投递；stdout 只输出 JSON）")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--default", default="", help="超时默认：<值>|continue|blocked（仅 --on-timeout blocked 时可省略）")
    p.add_argument("--options", default="", help="可选项，用 | 分隔，例如 \"A|B\"")
    p.add_argument("--timeout", type=float, default=90.0, help="等答秒数（默认 90，硬上限 600）")
    p.add_argument("--on-timeout", default="", dest="on_timeout", choices=["", "continue", "blocked"],
                   help="超时动作：continue（按 default 继续，rc=0）/ blocked（写 blocked DONE，rc=3）")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.add_argument("--no-live", dest="live", action="store_false", help="只写消息箱，不投递到豆包窗口")
    p.add_argument("--chat", default="", help="会话关键词（live 投递；默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id（live 投递；优先于 --chat）")
    p.add_argument("--allow-any-chat", dest="allow_any_chat", action="store_true")
    p.add_argument("--chat-strict", dest="chat_strict", action="store_true")
    p.set_defaults(live=True, fn=cmd_ask)

    p = sub.add_parser("answer", help="答复豆包的 ask（默认只写文件；--live 可选投递到豆包窗口）")
    p.add_argument("ws")
    p.add_argument("msg_id")
    p.add_argument("text")
    p.add_argument("--task", default="", help="声明当前任务号；与消息 task 不符则拒答（除非 --allow-other-task）")
    p.add_argument("--allow-other-task", dest="allow_other_task", action="store_true")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.add_argument("--live", action="store_true", help="同时投递到豆包窗口（失败不回滚「文件已答」）")
    p.add_argument("--chat", default="", help="会话关键词（live 投递；默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id（live 投递；优先于 --chat）")
    p.add_argument("--allow-any-chat", dest="allow_any_chat", action="store_true")
    p.add_argument("--chat-strict", dest="chat_strict", action="store_true")
    p.set_defaults(fn=cmd_answer)

    p = sub.add_parser("notify", help="主控通知豆包（stop/note/close；--live 可选投递到豆包窗口）")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--type", required=True, choices=["stop", "note", "close"])
    p.add_argument("--text", required=True)
    p.add_argument("--reply-to", default="", dest="reply_to")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.add_argument("--live", action="store_true", help="同时投递到豆包窗口（失败不回滚文件已写）")
    p.add_argument("--chat", default="", help="会话关键词（live 投递；默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id（live 投递；优先于 --chat）")
    p.add_argument("--allow-any-chat", dest="allow_any_chat", action="store_true")
    p.add_argument("--chat-strict", dest="chat_strict", action="store_true")
    p.add_argument("--force", action="store_true", help="绕过 10 分钟内容指纹去重（确需重复发通知时用）")
    p.set_defaults(fn=cmd_notify)

    p = sub.add_parser("model", help="豆包模型切换（get/list/set/auto；会话取 chat.json/--chat；原子切+回读，rc=7 独立失败码）")
    p.add_argument("ws")
    p.add_argument("action", choices=["get", "list", "set", "auto"])
    p.add_argument("name", nargs="?", default="", help="set 的目标模型名（支持唯一子串）")
    p.add_argument("--chat", default="")
    p.add_argument("--conv-id", default="")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument("--allow-paid", dest="allow_paid", action="store_true")
    p.add_argument("--max-rate", dest="max_rate", type=float, default=None)
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.add_argument("--unsafe-busy", dest="unsafe_busy", action="store_true")
    p.set_defaults(fn=cmd_model)

    p = sub.add_parser("chat", help="会话管理：list / switch / newchat（switch/newchat 同步写回 <ws>/chat.json）")
    p.add_argument("ws")
    p.add_argument("action", choices=["list", "switch", "newchat"])
    p.add_argument("keyword", nargs="?", default="", help="switch：会话标题关键词")
    p.add_argument("--conv-id", default="", help="switch：会话 id 精确匹配（优先于关键词）")
    p.add_argument("--exact", action="store_true", help="switch：标题精确等于关键词")
    p.add_argument("--timeout", type=float, default=0.0, help="switch 默认 12s / newchat 默认 15s")
    p.add_argument("--tail", type=int, default=0, help="list：附最后回复尾部")
    p.add_argument("--json", dest="as_json", action="store_true", help="list：JSON 输出")
    p.set_defaults(fn=cmd_chat)

    p = sub.add_parser("run", help="串行任务队列（敲门→护航→归档；暂停/失败分码，可 --resume）")
    p.add_argument("ws")
    p.add_argument("--tasks", default="", help="逗号分隔任务号（缺省：state 中 dispatched/acknowledged 全部，按号序）")
    p.add_argument("--timeout", type=int, default=1800, help="每条任务 escort 超时（秒）")
    p.add_argument("--interval", type=float, default=2)
    p.add_argument("--max-nudges", type=int, default=2)
    p.add_argument("--stuck-sec", type=int, default=300)
    p.add_argument("--report-stale-sec", dest="report_stale_sec", type=float, default=180.0)
    p.add_argument("--idle-wait", dest="idle_wait", type=float, default=2.0, help="上一条归档后到下一条开始的间隔（秒）")
    p.add_argument("--resume", action="store_true", help="读 logs/queue_state.json 的 pending 续跑（校验各任务当前 state）")
    p.add_argument("--newchat", dest="newchat", action="store_true",
                   help="每条任务新开会话（newchat→home 发首条→5s 内抓新 conv id 回写 chat.json；抓不到暂停不重发）")
    p.add_argument("--no-newchat", dest="newchat", action="store_false", help="（默认）复用 chat.json 锁定的会话")
    p.add_argument("--chat", default="", help="会话标题关键词（默认读 chat.json）")
    p.add_argument("--conv-id", default="", help="会话 id 精确匹配（优先于 --chat）")
    p.add_argument("--model", default="", help="队列级模型要求覆盖（缺省读各任务 model_required）")
    p.add_argument("--allow-paid-model", dest="allow_paid_model", action="store_true")
    p.add_argument("--chat-strict", dest="chat_strict", action="store_true", help="页面被切窗/忙时立即暂停（rc=6）")
    p.add_argument("--chat-wait-sec", dest="chat_wait_sec", type=float, default=300.0)
    p.add_argument("--auto-stop", dest="auto_stop", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="只打印队列计划，不发不跑")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("report", help="主控补写进度报告（agent=workbuddy → <ws>/报告箱/report.jsonl）")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--pct", required=True, help="0-100 整数（越界夹取并 WARNING；非数字/小数 rc=1）")
    p.add_argument("--stage", required=True, choices=list(REPORT_STAGES))
    p.add_argument("--text", default="")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("reports", help="查看最近 N 条进度报告（N 限幅 1..1000）")
    p.add_argument("ws")
    p.add_argument("n", nargs="?", default="20")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.set_defaults(fn=cmd_reports)

    p = sub.add_parser("watch", help="事件流：报告箱新增 + to_workbuddy 新增（--with-page 可选接入页面状态机）")
    p.add_argument("ws")
    p.add_argument("--duration", type=float, default=60.0, help="持续秒数（0=直到 Ctrl-C；默认 60）")
    p.add_argument("--interval", type=float, default=1.0, help="轮询间隔秒数（默认 1）")
    p.add_argument("--with-page", dest="with_page", action="store_true",
                   help="可选接入页面状态机（状态变化且间隔≥5s 才 ping 一次，仅状态变化时输出）")
    p.add_argument("--out", default="", help="JSONL 事件落盘路径")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("serve", help="本地报告口（默认仅 127.0.0.1；未接管 ws 一律 403）")
    p.add_argument("--port", type=int, default=18765)
    p.add_argument("--ws", action="append", default=[], help="接管的工作区（可多次）")
    p.add_argument("--root", default="", help="自动发现该目录下的工作区（含 state.json 或 报告箱/）")
    p.add_argument("--allow-remote", dest="allow_remote", action="store_true", help="允许绑定 0.0.0.0（默认仅本机）")
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("guard", help="显式通道拉起/巡检（仅 offline 才 spawn 保活，绝不杀主窗口）")
    p.add_argument("--watch", action="store_true", help="常驻巡检")
    p.add_argument("--interval", type=float, default=20.0, help="巡检间隔秒数（默认 20）")
    p.add_argument("--log", default="", help="守护日志路径（默认 ~/.workbuddy/wb-lead-collab/guard.log）")
    p.set_defaults(fn=cmd_guard)

    p = sub.add_parser("autostart", help="开机自启守护管理（install/uninstall/status；不默认开启）")
    p.add_argument("action", choices=["install", "uninstall", "status"])
    p.set_defaults(fn=cmd_autostart)

    return ap


def main(argv=None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    try:
        return int(a.fn(a))
    except WlbError as e:
        print(f"[wlb] 错误：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[wlb] 用户中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
