#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dab.py —— 双智能体协同调度器（Doubao Agent Bridge）

定位：豆包（中枢）用一套「文件信箱 + 状态机 + 验收闸门」驱动 WorkBuddy 桌面
智能体干活；对话窗口只负责“敲门”，关键信息一律落盘。
说明：2026-12-30 起已剔除 Loomy，只对接 WorkBuddy 一个执行方。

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
import contextlib
import csv
import hashlib
import inspect
import io
import json
import math
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
try:  # v6.0（P1-4）：单一版本源
    from version import VERSION_LINE, WB_MIN, WB_TESTED, __version__  # noqa: F401
except Exception:  # pragma: no cover
    __version__ = "6.1.1"
    WB_TESTED = "5.14.3"
    WB_MIN = "5.14.2"
    VERSION_LINE = f"dual-ai-collab-doubao-lead v{__version__} (WorkBuddy {WB_TESTED} tested, >={WB_MIN})"
import msgbox  # v6.1：双向消息箱（$ws/消息箱/，append-only 事件账本；仅标准库）

TZ = timezone(timedelta(hours=8))
AGENT_LABEL = {"workbuddy": "WorkBuddy"}
DEFAULT_AGENTS = ["workbuddy"]
# v2 主动报告口：全局报告箱（bridge.py watch 默认监听它）；v4 起任务卡改用「工作区专用报告箱」防串台
REPORT_FILE = Path(__file__).resolve().parent / "报告箱" / "report.jsonl"
REPORT_PORT = 18765
# v6.0（P1-9）：模型切换失败独立返回码（与验收/催办区分，不被 run/escort 当产物缺失去催办）
RC_MODEL_FAIL = 7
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


def _ver_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)
    except Exception:  # noqa: BLE001
        return (0,)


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
3. 产出写完后不要再改；被豆包退回时，按 `tasks/{tid}_退回单_*.md` 修改并重写 DONE 文件

## 三、禁止事项
- 只写上面两个文件；不要改动工作区里其他文件，也不要动任何输入文件（只读）
- 例外：本任务专用报告箱 `{report_abs}` 的进度报告（第四节）是唯一豁免，可以按格式追加，不要写到别的文件里
- 不要把结果只回复在对话里而不落盘——**没有文件即视为未完成**

## 四、进度报告（开工必须先报一条；豆包靠它确认你真的开工了）
**开工第一件事**：报一条 pct=0 的报告；之后每个阶段（read 读输入 / parse 解析 / write 写结果 / verify 自检 / 完成）各报一条。两种方式任选其一：
1. 往**本任务专用报告箱**追加一行 JSON（UTF-8，**追加**，一行一条，不要覆盖已有内容）：
   - 文件：`{report_abs}`（这个文件只归本任务用，不要写到别的报告文件里）
   - 格式：`{{"agent": "{agent}", "task": "{tid}", "pct": <0-100 的整数>, "stage": "read|parse|write|verify|done", "text": "一句话进展或卡点"}}`
     （pct 必须是 0–100 整数，超出会被夹取、非数字直接报错；stage 只认 read/parse/write/verify/done，非法值直接报错）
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

KIND_LABELS = {"csv": "CSV", "text": "纯文本", "md": "Markdown"}


def _card_kind_parts(kind: str, out_abs, cols: list[str], key: str, min_rows: int,
                     min_bytes: int, expect: list[str]) -> tuple[str, str, str]:
    """v6.0（P1-2）：按产物类型生成任务卡第二节的验收口径、第一节摘要与 DONE rows 口径。"""
    if kind == "csv":
        block = ("   - UTF-8 编码的 CSV（首行为表头）\n"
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
        raise DabError(f"--to 只能是 {' / '.join(DEFAULT_AGENTS)}，收到 {a.to!r}（Loomy 支持已剔除）")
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

    # v6.0（P1-2）：通用产物类型 csv|text|md；--columns/--key 仅 csv 必填；text/md 用 --min-bytes/--expect
    kind = str(getattr(a, "out_kind", "") or "csv").strip().lower()
    if kind not in ("csv", "text", "md"):
        raise DabError(f"--out-kind 只能是 csv / text / md，收到 {kind!r}")
    cols: list[str] = []
    key = ""
    if kind == "csv":
        cols = [c.strip() for c in str(getattr(a, "columns", "") or "").split(",") if c.strip()]
        if not cols:
            raise DabError("--columns 不能为空，例如 --columns \"密号,得分\"（仅 --out-kind csv 必填）")
        key = (getattr(a, "key", "") or "").strip()
        if not key:
            raise DabError("--key 必须指定（主键列名，例如 密号；仅 --out-kind csv 必填）")
        if key not in cols:
            raise DabError(f"主键列「{key}」不在 columns {cols} 里")
    min_rows = int(getattr(a, "min_rows", 1) or 0)
    min_bytes = int(getattr(a, "min_bytes", 0) or 0)
    if min_rows < 0:
        raise DabError("--min-rows 不能为负数")
    if min_bytes < 0:
        raise DabError("--min-bytes 不能为负数")
    raw_expect = getattr(a, "expect", None) or []
    if isinstance(raw_expect, str):
        raw_expect = [raw_expect]
    expect: list[str] = []
    for x in raw_expect:
        s = str(x)
        if s == "":
            raise DabError("--expect 不能为空字符串（要校验必含内容请给非空子串）")
        if s not in expect:
            expect.append(s)
    # v6.0（P0-1 / P1-9）：send 时把会话关键词与模型要求记进 state/任务卡
    chat = str(getattr(a, "chat", "") or "").strip()
    model_req = str(getattr(a, "model", "") or "").strip()
    if model_req and model_req.lower() != "auto" and len(model_req) > 80:
        raise DabError("--model 过长（应填模型名称，如 DeepSeek-V4.1-Flash，或 auto）")
    model_text = ("不指定（沿用当前会话模型）" if not model_req
                  else ("auto（推送前按「免费/低倍率优先，同倍率 DeepSeek > GLM」实时选型）" if model_req.lower() == "auto"
                        else model_req))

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

        kind_block, kind_summary, rows_label = _card_kind_parts(
            kind, out_abs, cols, key, min_rows, min_bytes, expect)
        card = CARD_TMPL.format(
            tid=tid, label=label(agent), agent=agent, created=iso(created),
            deadline=iso(deadline), priority=a.priority, brief=brief,
            out_abs=str(out_abs), done_abs=str(done_abs),
            columns="、".join(cols), min_rows=min_rows, key=key,
            kind_block=kind_block, kind_summary=kind_summary, rows_label=rows_label,
            report_abs=str(ws_report_file(ws)), report_port=REPORT_PORT, bridge_abs=str(BRIDGE_PATH),
            ws_abs=str(ws), model_req=model_text,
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
                "kind": kind,
                "required_columns": cols,
                "min_rows": min_rows,
                "key": key,
                "min_bytes": min_bytes,
                "expect": list(expect),
            }],
            "done_file": f"outbox/{agent}/{done_name}",
            "attempts": 0,
            "chat": chat,
            "model_required": model_req,
            "history": [{"ts": iso(), "event": "dispatched", "note": a.note or ""}],
        }
        if chat:
            st["chat"] = chat            # 工作区默认会话关键词（push/escort/run 缺省读取）
        st.setdefault("last_model", None)  # v6.0（P1-9）：state 顶层保留上次已知模型（老 state 兼容默认 None）
        save_state(ws, st)
    audit(ws, tid=tid, event="dispatched", to=agent, title=a.title)
    asg_id = _msgbox_assign(ws, tid, a.title, chat, via="send")

    print(f"[send] 已建任务 {tid} → {label(agent)}  截止 {iso(deadline)}")
    print(f"  任务卡：{ws / card_rel}")
    print(f"  派工单：{ws / inbox_rel}")
    print(f"  等产出：{out_abs}")
    print(f"  等标记：{done_abs}")
    print(f"  产物类型（--out-kind）：{kind}（{kind_summary}）")
    if chat:
        print(f"  会话关键词（--chat）：{chat}")
    if model_req:
        print(f"  模型要求（--model）：{model_req}")
    print(f"  下一步：dab.py push {ws} {tid} --live（+ --chat \"<会话关键词>\"）   （或手动把派工单内容粘贴给对方）")
    if asg_id:
        print(f"  消息箱：assign 已记入 to_workbuddy（{asg_id}）")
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


def _cdp_targets(port: int = 9223) -> list[dict]:
    try:
        import requests
    except Exception:
        return []
    try:
        r = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=1.5)
        return r.json() if r.ok else []
    except Exception:
        return []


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


# ----------------------------------------------------------------------------- v6.0：会话关键词 / 模型切换透传工具
def _load_bridge():
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    import bridge  # type: ignore
    return bridge


def _resolve_chat(a, st: dict, tid: str = "") -> tuple[str, bool, str]:
    """v6.0（P0-1）：解析会话标题关键词。优先级：--chat > 任务 chat > state 默认 chat。
    默认必须显式有值（fail-closed）；没有且未显式 --allow-any-chat → 返回 err（调用方拒绝 rc=3）。"""
    chat = str(getattr(a, "chat", "") or "").strip()
    allow_any = bool(getattr(a, "allow_any_chat", False))
    if not chat:
        tasks = st.get("tasks") or {}
        if tid and tid in tasks:
            chat = str(tasks[tid].get("chat") or "").strip()
        if not chat:
            chat = str(st.get("chat") or "").strip()
    if not chat:
        if not allow_any:
            return "", False, ("缺少会话关键词 --chat（fail-closed 拒绝盲发）：请加 --chat \"<会话标题关键词>\"，"
                               "或先用 dab.py send --chat 写入 state；仅显式 --allow-any-chat 才放行")
        print("[chat] WARNING: 未提供 --chat 且显式 --allow-any-chat：跳过会话归属校验（仅限人工确认）", flush=True)
    return chat, allow_any, ""


def _bridge_send(agent: str, text: str, expected_chat: str = "", allow_any_chat: bool = False,
                 bridge_mod=None):
    """调 bridge.send_text（带 expected_chat 原子闸）；兼容离线测试里以 2 参 (agent, text) 打桩的实现。"""
    mod = bridge_mod or _load_bridge()
    fn = mod.send_text
    try:
        params = inspect.signature(fn).parameters
        wide = "expected_chat" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        wide = True
    if wide:
        return fn(agent, text, expected_chat=expected_chat, allow_any_chat=allow_any_chat)
    return fn(agent, text)


def _state_last_model(st: dict) -> str:
    """兼容老 state（缺字段/None/字符串/dict）。"""
    lm = (st or {}).get("last_model")
    if isinstance(lm, dict):
        return str(lm.get("name") or lm.get("to") or "")
    if isinstance(lm, str):
        return lm
    return ""


def _record_model(ws, tid: str, info: dict) -> None:
    """把模型切换结果（from→to）写进 state：任务 model_switched + 顶层 last_model（老 state 自动补字段）。"""
    if not isinstance(info, dict) or not info.get("to"):
        return
    now_s = iso()

    def _fn(fresh: dict):
        rec = {"ts": now_s, "from": info.get("from", ""), "to": info.get("to", ""),
               "mode": info.get("mode", ""), "result": info.get("result", ""),
               "readback": info.get("readback", "")}
        ft = (fresh.get("tasks") or {}).get(tid)
        if ft is not None:
            ft["model_switched"] = rec
        fresh["last_model"] = {"name": info.get("to", ""), "ts": now_s, "task": tid,
                               "from": info.get("from", ""), "to": info.get("to", "")}
        return None

    try:
        update_state(ws, _fn)
    except DabError as e:
        print(f"[model] 写 state 失败（不影响已完成的切换）：{e}")


def cmd_push(a) -> int:
    ws = ws_root(a.ws)
    quiet = bool(getattr(a, "quiet", False))   # v4.3（J-3）：run 忙等轮询传 quiet=True，每轮只由 run 打一行等待提示
    st = load_state(ws)
    t = get_task(st, a.tid)
    agent = t["to"]
    if agent not in DEFAULT_AGENTS:
        raise DabError(f"任务 {a.tid} 的派发对象「{agent}」不认识（只支持 {' / '.join(DEFAULT_AGENTS)}）；请作废后重新 send")
    msg = (ws / t["inbox"]).read_text(encoding="utf-8").strip()
    # v6.0（P0-1 / P1-9）：会话关键词与模型要求
    chat, allow_any, chat_err = _resolve_chat(a, st, a.tid)
    model_req = (str(getattr(a, "model", "") or "").strip() or str(t.get("model_required") or "").strip())
    if not quiet:
        print(f"[push] {a.tid} → {label(agent)}")
        print("  —— 敲门语 ——")
        for line in msg.splitlines():
            print("   " + line)
        print("  —— 以上 ——")
        print(f"[push] 会话关键词：{chat or '(未提供)'}" + ("（--allow-any-chat）" if allow_any and not chat else ""))
        if model_req:
            print(f"[push] 模型要求：{model_req}")
    if a.live and chat_err:
        print(f"[push] {chat_err}")
        return 3

    # 后台通道：bridge.py（CDP 9223 WorkBuddy）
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
        # v6.0（P1-1）：首页/加载/弹窗态给出明确恢复指引（首页提示 newchat；绝不杀进程重拉）
        stg = str(st_ch.get("stage") or "")
        if stg == "home":
            print("[push] WorkBuddy 停在首页（无会话输入框，stage=home）→ 请先运行 `python bridge.py newchat workbuddy` 新建任务会话（或在窗口点「新建任务」）再推送")
        elif stg == "modal":
            print("[push] 页面有弹窗/遮罩遮挡（stage=modal）→ 请先在 WorkBuddy 窗口关闭弹窗再推送")
        elif stg == "loading":
            print("[push] 页面正在加载/切换会话（stage=loading）→ 稍候重试，或运行 `python bridge.py newchat workbuddy` 新建会话")
        elif stg == "login":
            print("[push] WorkBuddy 停在登录页 → 请先在窗口扫码/登录后再推送")
        if not a.live:
            # v4.1（G-5）：干跑只探测，不自动拉起——WorkBuddy 是单实例锁，拉起=杀旧进程重启，会打断它正在跑的任务
            print("[干跑] 通道不可用，干跑不自动拉起（要拉起请加 --live，或先跑 bridge.py status）")
            print("  请手动把上面敲门语粘进对方窗口，或检查对方是否停在登录页。")
            return 2
        # v6.0（P0-2）：ensure_agent 默认 relaunch=False——--live 也不再隐式杀进程拉起；
        # 端口未开时如实失败并提示人工运行 bridge.py status --repair / guard（显式拉起）
        ok_up, why = bridge.ensure_agent(agent)
        print(f"[通道] 再确认：{'在线' if ok_up else '仍不可用'} — {why}")
        if not ok_up:
            print("[通道] 通道暂不可达（默认不自动杀进程拉起）；可先运行 bridge.py status --repair 或 bridge.py guard 显式恢复")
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
    # v6.0（P0-1 / P1-9）：会话归属原子闸（expected_chat 必填逻辑已在上面校验）；
    # 有模型要求时用 send_text_with_model 在同一 CDP 连接内「先切模型（原子/回读/日志）再发送」，失败不发送（rc=7）
    model_info = None
    if model_req:
        if not hasattr(bridge, "send_text_with_model"):
            print(f"[push] 当前 bridge 不支持模型切换（缺 send_text_with_model）→ 模型要求 {model_req!r} 无法执行，未发送")
            log_event(ws, st, a.tid, "model_switch_failed", "bridge 缺 send_text_with_model")
            return RC_MODEL_FAIL
        ok, detail, model_info = bridge.send_text_with_model(
            agent, msg, expected_chat=chat, allow_any_chat=allow_any,
            model_required=model_req, allow_paid=bool(getattr(a, "allow_paid_model", False)),
            ws=str(ws), tid=a.tid)
        if not ok and "ABORT_MODEL_SWITCH" in detail:
            print(f"[push] 模型切换失败（rc={RC_MODEL_FAIL}），未发送：{detail}")
            log_event(ws, st, a.tid, "model_switch_failed", detail)
            return RC_MODEL_FAIL
        if model_info and model_info.get("to"):
            _record_model(ws, a.tid, model_info)
            print(f"[push] 模型：{model_info.get('from')} → {model_info.get('to')}（{model_info.get('result')}；回读 {model_info.get('readback')}）")
        # 模型成功但发送失败：保持原返回码语义（2）并保留模型切换记录
    else:
        ok, detail = _bridge_send(agent, msg, chat, allow_any, bridge_mod=bridge)
    print(("[完成] " if ok else "[失败] ") + detail)
    if not ok and "ABORT_WRONG_CHAT" in detail:
        # 被切窗：不重发、不耗催办次数；返回 3 由调用方等待重试（--chat-strict 在 escort/run 下直接 rc=3 暂停）
        print("[push] 会话被切走（ABORT_WRONG_CHAT）：未发送、不重发；请确认当前顶栏会话后再试（wb_chat.py list / switch）")
        log_event(ws, st, a.tid, "push_wrong_chat", detail)
        return 3
    if not ok and "ABORT_NO_CHAT_GUARD" in detail:
        print("[push] 缺少会话关键词（ABORT_NO_CHAT_GUARD）：请加 --chat 或在 send 时用 --chat 写入 state")
        log_event(ws, st, a.tid, "push_no_chat_guard", detail)
        return 3
    log_event(ws, st, a.tid, "pushed" if ok else "push_failed", detail)
    if ok:
        # v6.1：push --live 成功自动记 assign（同任务已在 send 记过则不重复）
        _msgbox_assign(ws, a.tid, t.get("title", ""), chat, via="push")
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
    _msgbox_stop(ws, tid, reason, replaced_by=replaced_by, via="abort")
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
        # v6.0：新任务继承会话关键词与模型要求（显式 --chat / --model 优先）
        chat=(str(getattr(a, "chat", "") or "").strip() or str(old.get("chat") or "").strip()),
        model=(str(getattr(a, "model", "") or "").strip() or str(old.get("model_required") or "").strip()),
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

    # 6) 推送新派工单（v6.0：--chat / --allow-any-chat / --chat-strict 透传给 cmd_push）
    if a.live:
        return cmd_push(argparse.Namespace(
            ws=a.ws, tid=new_tid, live=True, force=getattr(a, "force", False),
            chat=getattr(a, "chat", ""), allow_any_chat=getattr(a, "allow_any_chat", False),
            chat_strict=getattr(a, "chat_strict", False), model="",
            allow_paid_model=getattr(a, "allow_paid_model", False)))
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


# v6.0（P1-3）：escort 单实例锁（per-task，logs/escort_<tid>.lock；pid+心跳；同 pid 可重入；死 pid 接管）
_ESCORT_LOCK_DEPTH: dict[str, int] = {}


def _pid_alive(pid: int) -> bool:
    """判断 pid 是否存活（Windows 不用 os.kill(pid,0)：它会 TerminateProcess）。"""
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
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                # 拒绝访问(5) 说明进程存在（只是权限不足）；其余按不存在处理
                return ctypes.get_last_error() == 5
            try:
                code = wt.DWORD()
                if k.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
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


def _escort_lock_write(lp: Path, tid: str) -> None:
    payload = json.dumps({"pid": os.getpid(), "tid": tid, "ts": iso(),
                          "heartbeat": round(time.time(), 3)}, ensure_ascii=False)
    tmp = lp.with_name(lp.name + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, lp)
    except OSError:
        try:
            lp.write_text(payload, encoding="utf-8")
        except OSError:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass


def _escort_lock_acquire(ws: Path, tid: str):
    """返回 (lock_path, err)。err 非空=拒绝（存活的异 pid 持有锁）；
    同 pid 重入放行（深度计数）；死 pid/损坏锁自动接管。"""
    lp = ws / "logs" / f"escort_{tid}.lock"
    try:
        lp.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return None, f"无法创建锁目录 {lp.parent}：{e}"
    key = str(lp)
    me = os.getpid()
    for _attempt in (1, 2):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, json.dumps({"pid": me, "tid": tid, "ts": iso(),
                                         "heartbeat": round(time.time(), 3)}, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            _ESCORT_LOCK_DEPTH[key] = _ESCORT_LOCK_DEPTH.get(key, 0) + 1
            return lp, ""
        except FileExistsError:
            pass
        except OSError as e:
            return None, f"创建护航锁失败 {lp}：{e}"
        info = None
        try:
            info = json.loads(lp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            info = None
        pid = 0
        if isinstance(info, dict):
            try:
                pid = int(info.get("pid") or 0)
            except Exception:  # noqa: BLE001
                pid = 0
        if pid == me:
            # 同 pid：视为已持有 → 可重入（避免 run 内部/同进程嵌套自锁）
            _ESCORT_LOCK_DEPTH[key] = _ESCORT_LOCK_DEPTH.get(key, 0) + 1
            _escort_lock_write(lp, tid)
            return lp, ""
        if pid > 0 and _pid_alive(pid):
            hb = info.get("ts", "?") if isinstance(info, dict) else "?"
            return None, (f"已有另一个护航进程在运行（pid={pid}，{tid}，心跳 {hb}；锁文件 {lp}）→ 拒绝重复护航；"
                          "请等待它退出，或确认该进程已死后再试（死 pid 会自动接管）")
        # 死 pid 或锁文件内容损坏 → 接管
        try:
            lp.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            return None, f"接管过期锁失败 {lp}：{e}"
    return None, f"获取护航锁失败（并发竞争，稍后重试）：{lp}"


def _escort_lock_release(lp) -> None:
    if lp is None:
        return
    key = str(lp)
    depth = _ESCORT_LOCK_DEPTH.get(key, 0)
    if depth > 1:
        _ESCORT_LOCK_DEPTH[key] = depth - 1
        return
    _ESCORT_LOCK_DEPTH.pop(key, None)
    try:
        if Path(lp).exists():
            info = json.loads(Path(lp).read_text(encoding="utf-8"))
            if int(info.get("pid") or 0) == os.getpid():
                Path(lp).unlink()
    except Exception:  # noqa: BLE001
        pass


def _escort_lock_heartbeat(ws: Path, tid: str) -> None:
    lp = ws / "logs" / f"escort_{tid}.lock"
    try:
        if not lp.exists():
            return
        info = json.loads(lp.read_text(encoding="utf-8"))
        if int(info.get("pid") or 0) == os.getpid():
            _escort_lock_write(lp, tid)
    except Exception:  # noqa: BLE001
        pass


def _escort_progress_summary(ws: Path, tid: str, rc: int, t0: float) -> None:
    """v6.0（P1-5）：escort 退出时打印摘要并追加到 ws/进度.md（只追加，不动其他文件）。"""
    try:
        st = load_state(ws)
        t = (st.get("tasks") or {}).get(tid)
        if not t:
            return
        reps = _task_reports(ws, tid)
        lr = reps[-1] if reps else {}
        outs = []
        for o in (t.get("outputs") or []):
            p = ws / o["path"]
            if p.exists():
                outs.append(f"{o['name']}（{p.stat().st_size} 字节）")
            else:
                outs.append(f"{o['name']}（缺）")
        st_txt = STATUS_TEXT.get(t.get("status"), t.get("status"))
        lr_txt = (f"pct={lr.get('pct', '-')}"
                  + (f" 阶段={_report_stage(lr)}" if _report_stage(lr) else "")
                  + (f" {str(lr.get('text', ''))[:60]}" if lr else ""))
        print(f"[escort] 摘要：{tid} rc={rc} 状态={st_txt} 用时={int(time.time() - t0)}s "
              f"最后报告={lr_txt} 产物={', '.join(outs) or '（无）'}", flush=True)
        pm = ws / "进度.md"
        with pm.open("a", encoding="utf-8") as f:
            f.write(f"\n## {iso()} 护航退出 {tid}（rc={rc}，用时 {int(time.time() - t0)} 秒）\n"
                    f"- 状态：{st_txt}\n"
                    f"- 最后报告：{lr_txt}\n"
                    f"- 产物：{', '.join(outs) or '（无）'}\n")
    except Exception as e:  # noqa: BLE001
        print(f"[escort] （退出摘要写入失败，忽略）：{e}")


def cmd_escort(a) -> int:
    """v6.0（P1-3）：先取 per-task 独占锁（logs/escort_<tid>.lock），再执行护航主体；退出时释放并写摘要。"""
    ws = ws_root(a.ws)
    lp, err = _escort_lock_acquire(ws, a.tid)
    if err:
        print(f"[escort] {err}")
        return 1
    rc = 2
    t0 = time.time()
    try:
        rc = _cmd_escort_body(a)
        return rc
    finally:
        _escort_progress_summary(ws, a.tid, rc, t0)
        _escort_lock_release(lp)


def _cmd_escort_body(a) -> int:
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
    # v6.0（P0-1）：护航全程透传会话关键词；缺省读 state 里的 chat，都没有则拒绝 rc=3（fail-closed）
    chat, allow_any, chat_err = _resolve_chat(a, st, a.tid)
    chat_strict = bool(getattr(a, "chat_strict", False))
    if chat_err:
        print(f"[escort] {chat_err}")
        return 3
    print(f"[escort] 会话关键词：{chat or '(空，--allow-any-chat 放行)'}  --chat-strict={chat_strict}", flush=True)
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
        if ag_st.get("editor") is False:
            # v6.0（P1-1）：首轮观测无 editor（首页/弹窗/加载中）立即 rc=2 并给恢复指引
            print("[escort] 首轮观测无输入框（editor 不存在，可能停在首页/弹窗/加载中）→ 立即退出 rc=2；"
                  "恢复：请运行 `python bridge.py newchat workbuddy` 新建任务会话（或关闭弹窗/稍候重试）后再护航", flush=True)
            return 2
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
    wrongchat_warned = False     # v6.0：被切窗（ABORT_WRONG_CHAT）只告警一次，不重发、不耗 nudges，等会话切回再试
    retry_msg = ""               # v6.0：被切窗时暂缓的通知正文（催办/续跑），会话恢复后补发
    retry_kind = ""              # "nudge" / "resume"
    inbox_last = None            # v6.1（--inbox）：上一次提示的消息箱摘要（只在变化时打印一行）
    while time.time() - t0 < a.timeout:
        _escort_lock_heartbeat(ws, a.tid)   # v6.0（P1-3）：每轮刷新锁心跳（pid+heartbeat）
        if bool(getattr(a, "inbox", False)):
            # v6.1：只增 [inbox] 提示行（只读，不自动消费/答复，不改既有输出与返回码）
            try:
                mb_e = msgbox.digest(ws, task=a.tid)
                key_mb = (mb_e.get("unread", 0), mb_e.get("pending_ask", 0),
                          mb_e.get("unacked", 0), mb_e.get("urgent", 0),
                          mb_e.get("pending_urgent", 0))
                if mb_e.get("box") and key_mb != inbox_last:
                    inbox_last = key_mb
                    print(f"[escort] [inbox] 待回 ask {mb_e['pending_ask']} ｜ 未回执 {mb_e['unacked']} ｜ "
                          f"URGENT 累计 {mb_e['urgent']}（待处理 {mb_e.get('pending_urgent', 0)}）"
                          "（只提示，不自动消费/答复）", flush=True)
            except Exception:  # noqa: BLE001
                pass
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
                rp = ws / "tasks" / (a.tid + f"_退回单_{t.get('attempts')}.md")
                msg = (f"【退回待返工】任务 {a.tid} 验收没通过（第 {t.get('attempts')} 次），退回单：{rp}\n"
                       f"任务卡：{ws / t.get('card', 'tasks/' + a.tid + '.md')}\n"
                       "请按退回单逐条改完，重新写 DONE 文件后回复。")
                ok, det = _bridge_send("workbuddy", msg, chat, allow_any, bridge_mod=bridge)
                if not ok and "ABORT_WRONG_CHAT" in det:
                    # v6.0：被切窗 → 不记 seen、不加 nudges、不重发；strict 下直接 rc=3 暂停
                    if chat_strict:
                        print(f"[escort] 会话被切走（ABORT_WRONG_CHAT）→ --chat-strict：暂停退出 rc=3：{det}", flush=True)
                        return 3
                    if not wrongchat_warned:
                        wrongchat_warned = True
                        print(f"[escort] ⚠ 会话被切走（ABORT_WRONG_CHAT）：退回通知未发、不耗催办次数，等待会话切回后重试：{det}", flush=True)
                    time.sleep(a.interval)
                    continue
                seen.add(rkey)
                nudges += 1
                print(f"[escort] 已发退回催办（第 {nudges}/{a.max_nudges} 次）：{'成功' if ok else '失败'} — {det}", flush=True)
                if not ok:
                    return 2
                time.sleep(a.interval)
                continue
        # v6.0（P0-1）：被切窗时暂缓的通知（催办/续跑）——会话恢复后补发；不重发原文、不耗 nudges
        if retry_msg:
            ok_r, det_r = _bridge_send("workbuddy", retry_msg, chat, allow_any, bridge_mod=bridge)
            if ok_r:
                nudges += 1
                print(f"[escort] 会话已恢复，补发{'续跑指令' if retry_kind == 'resume' else '催办'}成功（第 {nudges}/{a.max_nudges} 次）", flush=True)
                retry_msg = ""
                if retry_kind == "resume":
                    skip_next_nudge = True
                    stuck_key = None
                    stuck_warned = False
                retry_kind = ""
            elif "ABORT_WRONG_CHAT" in det_r:
                if chat_strict:
                    print(f"[escort] 会话被切走（ABORT_WRONG_CHAT）→ --chat-strict：暂停退出 rc=3：{det_r}", flush=True)
                    return 3
                if not wrongchat_warned:
                    wrongchat_warned = True
                    print(f"[escort] ⚠ 会话仍未切回（ABORT_WRONG_CHAT）：通知暂缓、不耗催办次数，继续等待重试：{det_r}", flush=True)
                time.sleep(a.interval)
                continue
            elif "ABORT_BUSY" in det_r or "ABORT_NO_EDITOR" in det_r:
                time.sleep(a.interval)   # 对方又忙/页面未就绪：不耗 nudges，等下一轮再补发
                continue
            else:
                print(f"[escort] 补发通知失败：{det_r}", flush=True)
                retry_msg = ""
                retry_kind = ""
                return 2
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
                        msg_r = _escort_resume(ws, t)
                        ok_m, det_m = _bridge_send("workbuddy", msg_r, chat, allow_any, bridge_mod=bridge)
                        if not ok_m and "ABORT_WRONG_CHAT" in det_m:
                            # v6.0：被切窗 → 不发、不耗 nudges；暂存待会话恢复后补发
                            if chat_strict:
                                print(f"[escort] 会话被切走（ABORT_WRONG_CHAT）→ --chat-strict：暂停退出 rc=3：{det_m}", flush=True)
                                return 3
                            if not wrongchat_warned:
                                wrongchat_warned = True
                                print(f"[escort] ⚠ 会话被切走（ABORT_WRONG_CHAT）：续跑指令未发、不耗催办次数，等待会话切回后重试：{det_m}", flush=True)
                            retry_msg = msg_r
                            retry_kind = "resume"
                            time.sleep(a.interval)
                            continue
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
                msg_n = _escort_nudge(ws, t)
                ok, det = _bridge_send("workbuddy", msg_n, chat, allow_any, bridge_mod=bridge)
                if not ok and "ABORT_WRONG_CHAT" in det:
                    # v6.0：被切窗 → 催办未发、不耗 nudges；暂存待会话恢复后补发（该回复卡片已记为 seen）
                    if chat_strict:
                        print(f"[escort] 会话被切走（ABORT_WRONG_CHAT）→ --chat-strict：暂停退出 rc=3：{det}", flush=True)
                        return 3
                    if not wrongchat_warned:
                        wrongchat_warned = True
                        print(f"[escort] ⚠ 会话被切走（ABORT_WRONG_CHAT）：催办未发、不耗催办次数，等待会话切回后重试：{det}", flush=True)
                    retry_msg = msg_n
                    retry_kind = "nudge"
                else:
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


# ----------------------------------------------------------------------------- board（v6.0 P1-5 实时合成看板）
BOARD_NEXT = {
    "dispatched": "push --live 推送派工单（或等对方接单）",
    "acked": "等待对方交卷；建议 dab.py escort 护航（自动催办/验收）",
    "done_pending_verify": "dab.py verify 验收（通过后 collect）",
    "passed": "dab.py collect 归档",
    "returned": "等对方按退回单返工并重写 DONE（可用 escort 催办）",
    "blocked": "人工介入：按阻塞说明补齐后让对方重写 DONE 再 verify",
    "collected": "已归档：可 compare 或进入下一任务",
    "aborted": "无需操作（已作废）",
}


def _parse_any_ts(v):
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except Exception:  # noqa: BLE001
            continue
    return None


def cmd_board(a) -> int:
    """v6.0（P1-5）：实时合成任务看板（不新增状态文件、不连 CDP）。
    任务 → 状态 → 最后报告 pct/stage/距今 → DONE/产物 → 建议下一步；报告停滞超阈值标 [红]。
    last_model 只读 state 缓存（老 state 兼容）。"""
    ws_arg = str(getattr(a, "ws_flag", "") or getattr(a, "ws", "") or "").strip()
    if not ws_arg:
        raise DabError("board 需要工作区：dab.py board <ws> 或 dab.py board --ws <ws>")
    ws = ws_root(ws_arg)
    stale_sec = float(getattr(a, "stale_sec", 180.0) or 0)
    as_json = bool(getattr(a, "json", False))
    st = load_state(ws)
    for t0_ in st["tasks"].values():
        _sync(ws, st, t0_)
    st = load_state(ws)
    last_model = _state_last_model(st)
    now_ts = time.time()
    rows = []
    for tid in sorted(st["tasks"]):
        t = st["tasks"][tid]
        status = str(t.get("status") or "")
        reps = _task_reports(ws, tid)
        lr = reps[-1] if reps else None
        age = None
        if lr is not None:
            ts = _parse_any_ts(lr.get("ts"))
            if ts is not None:
                age = max(0, int(now_ts - ts))
        stale = bool(stale_sec > 0 and status not in ("collected", "aborted")
                     and lr is not None and age is not None and age >= stale_sec)
        done_p = (ws / t["done_file"]) if t.get("done_file") else None
        done_exists = bool(done_p and done_p.exists())
        done_status = ""
        if done_exists:
            try:
                dj = json.loads(done_p.read_text(encoding="utf-8-sig"))
                done_status = str(dj.get("status") or "")
            except Exception:  # noqa: BLE001
                done_status = "无法解析"
        outs = t.get("outputs") or []
        out_total = len(outs)
        out_have = sum(1 for o in outs if (ws / o["path"]).exists())
        out_txt = f"{out_have}/{out_total} 有" if out_total else "无产出要求"
        nxt = BOARD_NEXT.get(status, "人工检查任务状态与文件")
        if stale:
            nxt = "⚠ 报告停滞：检查对方是否卡住（可 dab.py escort 观察 / 人工查看窗口）；" + nxt
        mark = "[红] ⚠ 报告停滞" if stale else ""
        rows.append({
            "task": tid, "title": t.get("title", ""), "to": t.get("to", ""),
            "status": status, "status_text": STATUS_TEXT.get(status, status),
            "last_report": ({"pct": lr.get("pct"), "stage": _report_stage(lr),
                             "text": str(lr.get("text", ""))[:80], "ts": lr.get("ts"),
                             "age_sec": age} if lr else None),
            "stale": stale, "stale_age_sec": (age if stale else None), "mark": mark,
            "done": done_exists, "done_status": done_status,
            "outputs": {"have": out_have, "total": out_total, "text": out_txt},
            "next": nxt, "last_model": last_model or "",
        })
    # v6.1：消息箱提示（只读：不创建目录、不消费、不推进游标）
    mb = msgbox.digest(ws)
    if as_json:
        print(json.dumps({"ws": str(ws), "generated_at": iso(), "stale_sec": stale_sec,
                          "last_model": last_model or "", "msgbox": mb, "tasks": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print(f"[board] 工作区：{ws}  时间：{iso()}  报告停滞阈值：{int(stale_sec)}s  "
          f"上次模型（state 缓存）：{last_model or '（未记录）'}")
    if mb.get("box"):
        print(f"[board] 消息箱：未读 {mb['unread']}（待回 ask {mb['pending_ask']} / 未回执 {mb['unacked']}）"
              f"｜ URGENT 累计 {mb['urgent']}（待处理 {mb.get('pending_urgent', 0)}）"
              "（只读提示：inbox 查看，--ack 回执）")
    if not rows:
        print("[board] 暂无任务")
        return 0
    for r in rows:
        lr = r["last_report"]
        if lr:
            rep = (f"pct={lr['pct'] if lr['pct'] is not None else '-'}"
                   f"/{lr['stage'] or '-'} 距今={lr['age_sec'] if lr['age_sec'] is not None else '?'}s")
            if lr.get("text"):
                rep += f" {lr['text']}"
        else:
            rep = "（无进度报告）"
        done_txt = ("有" if r["done"] else "无") + (f"({r['done_status']})" if r["done_status"] else "")
        print(f"- {r['task']} | {r['title'][:24]} | {r['status_text']} | 最后报告：{rep} | "
              f"DONE：{done_txt} | 产物：{r['outputs']['text']} | 标记：{r['mark'] or '-'} | 建议：{r['next']}")
    return 0


# ----------------------------------------------------------------------------- wait
def cmd_wait(a) -> int:
    ws = ws_root(a.ws)
    t0 = time.time()
    last_ask_n = 0   # v6.1：消息箱待回 ask 提示（只提示，不改 rc/不消费）
    while True:
        st = load_state(ws)
        t = get_task(st, a.tid)
        _sync(ws, st, t)
        try:
            mb_w = msgbox.digest(ws, task=a.tid)
            if mb_w.get("pending_ask", 0) > last_ask_n:
                last_ask_n = mb_w["pending_ask"]
                print(f"[wait] 提示：消息箱有 {last_ask_n} 条待回 ask（任务 {a.tid}）；"
                      f"处理：dab.py inbox {ws} --unread（或 answer）", flush=True)
        except Exception:  # noqa: BLE001
            pass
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
            if last_ask_n:
                print(f"[wait] 提示：仍有 {last_ask_n} 条待回 ask 未处理（dab.py inbox {ws} --unread）")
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


# ----------------------------------------------------------------------------- v6.1 双向消息箱（check/say/ask/inbox/answer/notify）
def _msgbox_assign(ws, tid: str, title: str = "", chat: str = "", via: str = "send") -> str:
    """v6.1：send 与 push --live 成功后向 to_workbuddy 自动记一条 assign（同任务已有则不重复）。"""
    try:
        for m in msgbox.all_msgs(ws, "to_workbuddy"):
            if m.get("type") == "assign" and m.get("task") == tid:
                msgbox.audit(ws, "assign_exists", task=tid, msg_id=m.get("id", ""), via=via)
                return ""
        text = f"派发任务 {tid}：{title}" + (f"（会话：{chat}）" if chat else "")
        res = msgbox.append(ws, msgbox.make_msg("doubao", tid, "assign", text, meta={"via": via, "chat": chat}))
        return str(res["msg"].get("id", ""))
    except Exception as e:  # noqa: BLE001
        msgbox.audit(ws, "assign_write_failed", task=tid, via=via, error=f"{type(e).__name__}: {e}")
        return ""


def _msgbox_stop(ws, tid: str, reason: str, replaced_by: str = "", via: str = "abort") -> str:
    """v6.1：作废/叫停时向 to_workbuddy 追加 stop 记录（失败不影响主流程）。"""
    try:
        meta = {"via": via}
        if replaced_by:
            meta["replaced_by"] = replaced_by
        text = f"叫停/作废 {tid}：{reason}" + (f"（改按 {replaced_by}）" if replaced_by else "")
        res = msgbox.append(ws, msgbox.make_msg("doubao", tid, "stop", text, urgency="urgent", meta=meta))
        return str(res["msg"].get("id", ""))
    except Exception as e:  # noqa: BLE001
        msgbox.audit(ws, "stop_write_failed", task=tid, error=f"{type(e).__name__}: {e}")
        return ""


def _resolve_chat_live(st: dict, tid: str, a) -> tuple[str, bool, str]:
    """v6.1：--live 统一会话解析：state 任务 chat → 显式 --chat；都空则 rc=3（仅 --allow-any-chat 放行并 WARNING）。"""
    tasks = (st or {}).get("tasks") or {}
    chat = ""
    if tid and tid in tasks:
        chat = str((tasks.get(tid) or {}).get("chat") or "").strip()
    if not chat:
        chat = str(getattr(a, "chat", "") or "").strip()
    allow_any = bool(getattr(a, "allow_any_chat", False))
    if not chat:
        if not allow_any:
            return "", False, ("缺少会话关键词 --chat（fail-closed 拒绝盲发）：任务/state chat 与 --chat 均为空；"
                               "仅显式 --allow-any-chat 才放行")
        print("[live] WARNING: 无会话关键词且显式 --allow-any-chat：跳过会话归属校验（仅限人工确认）", flush=True)
    return chat, allow_any, ""


def _live_send(ws, st: dict, tid: str, text: str, a) -> tuple[int, str]:
    """v6.1：统一 --live 投递（经 _bridge_send 原子闸）。rc：0 成功 / 3 缺 chat 或被切窗拒发 / 2 其他失败。"""
    chat, allow_any, err = _resolve_chat_live(st, tid, a)
    if err:
        print(f"[live] {err}")
        return 3, err
    try:
        bridge = _load_bridge()
    except Exception as e:  # noqa: BLE001
        det = f"载入后台通道 bridge.py 失败：{e}"
        print(f"[live] {det}")
        return 2, det
    try:
        ok, det = _bridge_send("workbuddy", text, chat, allow_any, bridge_mod=bridge)
    except Exception as e:  # noqa: BLE001
        ok, det = False, f"{type(e).__name__}: {e}"
    det = str(det or "")
    print(("[live] 已投递：" if ok else "[live·失败] ") + det, flush=True)
    if ok:
        return 0, det
    if "ABORT_WRONG_CHAT" in det or "ABORT_NO_CHAT_GUARD" in det:
        if bool(getattr(a, "chat_strict", False)):
            print("[live] --chat-strict：遇切窗/缺会话不重试，直接 rc=3 暂停")
        return 3, det
    return 2, det


def _msg_line(m: dict, status: str = "") -> str:
    parts = [f"[{m.get('type', '')}] {m.get('id', '')}", f"task={m.get('task', '')}",
             f"from={m.get('from', '')}", f"urgency={m.get('urgency', '')}", f"ts={m.get('ts', '')}"]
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


def cmd_check(a) -> int:
    """v6.1：WorkBuddy 查收 to_workbuddy 未读（默认只读；--ack 才写 receipt 并推进 workbuddy 游标）。
    旧工作区无消息箱 → 空结果 rc=0（不创建目录）。"""
    ws = ws_root(a.ws)
    task = str(getattr(a, "task", "") or "").strip()
    allow_other = bool(getattr(a, "allow_other_task", False))
    if allow_other:
        msgbox.audit(ws, "allow_other_task", cmd="check", task=task)
    msgbox.scan_late_answers(ws)
    items = msgbox.unread(ws, "to_workbuddy", task=task, allow_other_task=allow_other)
    acked = 0
    cur = None
    if getattr(a, "ack", False) and items and msgbox.box_exists(ws):
        for m in items:
            if msgbox.write_receipt(ws, "workbuddy", m):
                acked += 1
        cur = msgbox.advance_cursor(ws, "workbuddy")
    if getattr(a, "json", False):
        print(json.dumps({"ws": str(ws), "task": task, "box": msgbox.box_exists(ws),
                          "count": len(items), "messages": items, "acked": acked, "cursor": cur},
                         ensure_ascii=False))
        return 0
    if not msgbox.box_exists(ws):
        print("[check] 无消息箱（旧工作区）：无未读消息（0 条）")
        return 0
    if not items:
        print("[check] 无未读消息（0 条）")
    else:
        print(f"[check] 未读 {len(items)} 条" + (f"（task={task}）" if task else ""))
        for m in items:
            print(_msg_line(m, str(m.get("status", ""))))
    if getattr(a, "ack", False):
        print(f"[check] 已回执 {acked} 条；workbuddy 游标 offset={(cur or {}).get('offset', '（未推进）')}")
    return 0


def cmd_say(a) -> int:
    """v6.1：WorkBuddy 写一条消息到 to_doubao（risk/blocked/done/note/ping）。"""
    ws = ws_root(a.ws)
    tid = str(getattr(a, "task", "") or "").strip()
    mtype = str(getattr(a, "type", "") or "").strip().lower()
    text = str(getattr(a, "text", "") or "").strip()
    urg = str(getattr(a, "urgency", "") or "normal").strip().lower()
    if not tid:
        raise DabError("say 需要 --task <任务号>")
    if mtype not in ("risk", "blocked", "done", "note", "ping"):
        raise DabError("say --type 只能是 risk / blocked / done / note / ping（ask 用 ask 子命令）")
    if not text:
        raise DabError("say 需要非空 --text")
    if urg not in msgbox.URGENCY:
        raise DabError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    try:
        res = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, mtype, text, urgency=urg))
    except ValueError as e:
        print(f"[say] {e}")
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"[say] 写入消息箱失败：{e}")
        return 2
    msg = res["msg"]
    print(f"[say] 已写入 {msg.get('id')} → to_doubao（type={mtype} task={tid} urgency={msg.get('urgency')}）")
    if res.get("truncated"):
        print("[say] 提示：正文超过 2KB 已截断")
    return 0


def cmd_ask(a) -> int:
    """v6.1：WorkBuddy 向豆包提问并阻塞等答。
    stdout 只输出 JSON：{ask_id, answered, used_default, answer_text}。
    rc=0 已答或按默认继续；rc=3 超时阻塞（写 blocked DONE + 向 to_doubao 追加 timeout）；rc=1 参数/限额错。"""
    ws = ws_root(a.ws)
    tid = str(getattr(a, "task", "") or "").strip()
    if not tid:
        raise DabError("ask 需要 --task <任务号>")
    text = str(getattr(a, "text", "") or "").strip()
    if not text:
        raise DabError("ask 需要非空 --text")
    default_raw = str(getattr(a, "default", "") or "").strip()
    dl = default_raw.lower()
    on_to = str(getattr(a, "on_timeout", "") or "").strip().lower()
    if on_to and on_to not in ("continue", "blocked"):
        raise DabError("--on-timeout 只能是 continue / blocked")
    if not on_to:
        if dl == "blocked":
            on_to = "blocked"
        elif default_raw:
            on_to = "continue"
    if not on_to:
        raise DabError("ask 需要 --default <值|continue|blocked>（仅 --on-timeout blocked 时可省略）")
    if on_to == "continue" and not default_raw:
        raise DabError("--on-timeout continue 需要 --default <值|continue>（否则超时无默认可依）")
    raw_to = getattr(a, "timeout", None)
    timeout = 90.0 if raw_to is None else float(raw_to)
    if not math.isfinite(timeout):
        raise DabError("--timeout 必须是有限数字（nan/inf 不接受）")
    if timeout < 0:
        raise DabError("--timeout 不能为负数")
    if timeout > 600:
        raise DabError("--timeout 超过硬上限 600 秒（参数错 rc=1）")
    urg = str(getattr(a, "urgency", "") or "normal").strip().lower()
    if urg not in msgbox.URGENCY:
        raise DabError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    raw_opts = [x.strip() for x in str(getattr(a, "options", "") or "").split("|") if x.strip()]
    options = []
    _seen_opts = set()
    for x in raw_opts:
        if x not in _seen_opts:
            _seen_opts.add(x)
            options.append(x)
    if default_raw and options and default_raw not in options and dl not in ("continue", "blocked"):
        print(f"[ask] WARNING: --default {default_raw!r} 不在 --options 中（按自由输入继续）", file=sys.stderr)
    st = load_state(ws)
    t = get_task(st, tid)
    if t.get("status") in ("aborted", "collected"):
        raise DabError(f"任务 {tid} 状态为「{STATUS_TEXT.get(t['status'], t['status'])}」，不能 ask")
    used = msgbox.ask_count(ws, tid)
    if used >= msgbox.ASK_LIMIT_PER_TASK:
        msgbox.audit(ws, "ask_limit_exceeded", task=tid, count=used, limit=msgbox.ASK_LIMIT_PER_TASK)
        print(f"[ask] 任务 {tid} 已提问 {used} 次，达到每任务上限 {msgbox.ASK_LIMIT_PER_TASK} 次 → 改走 say/默认/人工确认")
        return 1
    deadline_iso = (now() + timedelta(seconds=timeout)).isoformat(timespec="seconds")
    ask = msgbox.make_msg("workbuddy", tid, "ask", text, urgency=urg, options=options,
                          default=default_raw, deadline=deadline_iso,
                          meta={"on_timeout": on_to, "timeout_sec": timeout})
    try:
        res = msgbox.append(ws, ask)
    except Exception as e:  # noqa: BLE001
        # 写失败：自动按 default continue 继续，不阻塞任务（审计注明）
        fb = "" if dl == "continue" else default_raw
        msgbox.audit(ws, "ask_write_failed", task=tid, error=f"{type(e).__name__}: {e}",
                     on_timeout=on_to, fallback="continue", fallback_answer=fb)
        print(f"[ask] WARNING: 写入消息箱失败（{e}）→ 自动按 default continue 继续", file=sys.stderr)
        print(json.dumps({"ask_id": "", "answered": False, "used_default": True,
                          "answer_text": fb, "fallback": True}, ensure_ascii=False))
        return 0
    ask_id = str(res["msg"].get("id", ""))
    end = time.monotonic() + timeout
    ans = None
    closed = None
    while True:
        closed = msgbox.find_close(ws, ask_id)
        if closed is not None:
            break
        ans = msgbox.find_answer(ws, ask_id)
        if ans is not None:
            break
        left = end - time.monotonic()
        if left <= 0:
            break
        time.sleep(min(0.2, max(0.02, left)))
    if closed is not None:
        msgbox.audit(ws, "ask_closed", msg_id=ask_id, task=tid)
        print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": True,
                          "answer_text": "", "closed": True}, ensure_ascii=False))
        return 0
    if ans is not None:
        out = {"ask_id": ask_id, "answered": True, "used_default": False,
               "answer_text": str(ans.get("text", ""))}
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if on_to == "continue":
        val = "" if dl == "continue" else default_raw
        msgbox.append_quiet(ws, msgbox.make_msg(
            "workbuddy", tid, "timeout",
            f"ask 超时（{timeout:g}s）→ 按默认继续：{val or 'continue'}",
            reply_to=ask_id, urgency="info",
            meta={"on_timeout": "continue", "used_default": True, "default": val}))
        msgbox.audit(ws, "timeout", msg_id=ask_id, task=tid, on_timeout="continue",
                     used_default=True, default=val)
        print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": True,
                          "answer_text": val}, ensure_ascii=False))
        return 0
    # on_to == "blocked"：追加 timeout + 写 blocked DONE（已有 done/passed 的 DONE 不覆盖）+ rc=3
    msgbox.append_quiet(ws, msgbox.make_msg(
        "workbuddy", tid, "timeout", f"ask 超时（{timeout:g}s）→ 阻塞待人工：{text[:120]}",
        reply_to=ask_id, urgency="urgent",
        meta={"on_timeout": "blocked", "used_default": False}))
    done_rel = t.get("done_file") or f"outbox/{t.get('to', 'workbuddy')}/{tid}_DONE.json"
    done_p = ws / done_rel
    wrote_done = False
    skip = False
    if done_p.exists():
        try:
            old = json.loads(done_p.read_text(encoding="utf-8-sig"))
            skip = str((old or {}).get("status", "")).strip().lower() in ("done", "ok", "passed", "completed")
        except Exception:  # noqa: BLE001
            skip = False
    if not skip:
        done_obj = {
            "task": tid, "agent": t.get("to", "workbuddy"), "status": "blocked", "rows": 0,
            "notes": f"ask 超时未答，按 blocked 阻塞：{ask_id} — {text[:200]}",
            "ask_id": ask_id, "ask_text": text[:500], "options": options,
            "created_at": iso(),
        }
        try:
            _atomic_write_text(done_p, json.dumps(done_obj, ensure_ascii=False, indent=2) + "\n")
            wrote_done = True
        except OSError as e:
            msgbox.audit(ws, "ask_blocked_done_failed", msg_id=ask_id, task=tid, error=str(e))
    msgbox.audit(ws, "timeout", msg_id=ask_id, task=tid, on_timeout="blocked",
                 done=done_rel if wrote_done else "", done_skipped=skip)
    print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": False,
                      "answer_text": ""}, ensure_ascii=False))
    return 3


def _inbox_watch(ws, a, task: str, allow_other: bool) -> int:
    raw_to = getattr(a, "timeout", None)
    timeout = 240.0 if raw_to is None else float(raw_to)
    raw_iv = getattr(a, "interval", None)
    interval = 2.0 if raw_iv is None else float(raw_iv)
    if not math.isfinite(timeout):
        raise DabError("inbox --watch --timeout 必须是有限数字")
    if not math.isfinite(interval):
        raise DabError("inbox --watch --interval 必须是有限数字")
    if timeout < 0:
        timeout = 0.0
    if interval <= 0:
        interval = 0.05
    if allow_other:
        msgbox.audit(ws, "allow_other_task", cmd="inbox-watch", task=task)
    end = time.monotonic() + timeout
    seen_bad_to: set[str] = set()      # 本进程内去重：同一坏 to/跨任务行每轮 watch 只记一次 audit
    seen_cross_task: set[str] = set()
    try:
        while True:
            msgs, cur, reset, reset_reason = msgbox.read_new_ex(ws, "doubao")
            kept = []
            for m in msgs:
                if m.get("from") != "workbuddy":
                    continue
                if m.get("to") != "doubao":
                    mid_bad = str(m.get("id") or "")
                    if mid_bad not in seen_bad_to:
                        seen_bad_to.add(mid_bad)
                        msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), reason="bad_to",
                                     got_to=m.get("to"), want_to="doubao", cmd="inbox-watch")
                    continue
                kept.append(m)
            msgs = kept
            if task and not allow_other:
                kept2 = []
                for m in msgs:
                    if m.get("task") != task:
                        mid_ct = str(m.get("id") or "")
                        if mid_ct not in seen_cross_task:
                            seen_cross_task.add(mid_ct)
                            msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), task=m.get("task"),
                                         want=task, cmd="inbox-watch")
                        continue
                    kept2.append(m)
                msgs = kept2
            if msgs:
                if getattr(a, "ack", False):
                    for m in msgs:
                        if m.get("type") not in ("receipt", "timeout"):
                            msgbox.write_receipt(ws, "doubao", m)
                    cur = msgbox.advance_cursor(ws, "doubao")
                if getattr(a, "json", False):
                    print(json.dumps({"ws": str(ws), "task": task, "mode": "watch",
                                      "count": len(msgs), "messages": msgs, "cursor": cur,
                                      "reset": reset, "reset_reason": reset_reason}, ensure_ascii=False))
                else:
                    print(f"[inbox] watch 新事件 {len(msgs)} 条（游标 offset={(cur or {}).get('offset', 0)}）")
                    for m in msgs:
                        print(_msg_line(m))
                return 0
            left = end - time.monotonic()
            if left <= 0:
                if getattr(a, "json", False):
                    print(json.dumps({"ws": str(ws), "task": task, "mode": "watch", "count": 0,
                                      "messages": [], "timeout": True}, ensure_ascii=False))
                else:
                    print(f"[inbox] watch 超时（{timeout:g}s）：无新事件")
                return 2
            time.sleep(min(interval, max(0.02, left)))
    except Exception as e:
        print(f"[inbox] watch 出错：{type(e).__name__}: {e}")
        return 1


def cmd_inbox(a) -> int:
    """v6.1.1：豆包侧收件箱（to_doubao）。默认只读不推进不写回执；--unread 折叠后未处理；
    --new 游标之后新事件（支持 --task 过滤，校验 to=doubao）；--ack 才写 receipt 并推进豆包游标；
    --watch 等新事件。"""
    ws = ws_root(a.ws)
    task = str(getattr(a, "task", "") or "").strip()
    allow_other = bool(getattr(a, "allow_other_task", False))
    if getattr(a, "watch", False):
        return _inbox_watch(ws, a, task, allow_other)
    if allow_other:
        msgbox.audit(ws, "allow_other_task", cmd="inbox", task=task)
    as_json = bool(getattr(a, "json", False))
    box = msgbox.box_exists(ws)
    summary = msgbox.digest(ws, task=task)
    cur = msgbox.read_cursor(ws, "doubao") if box else {"offset": 0, "last_id": "", "updated": ""}
    reset = False
    reset_reason = ""
    items: list[dict] = []
    mode = "all"
    if getattr(a, "new", False):
        mode = "new"
        if box:
            raw_new, cur, reset, reset_reason = msgbox.read_new_ex(ws, "doubao")
            for m in raw_new:
                if m.get("from") != "workbuddy":
                    continue
                if m.get("to") != "doubao":
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), reason="bad_to",
                                 got_to=m.get("to"), want_to="doubao", cmd="inbox-new")
                    continue
                if task and not allow_other and m.get("task") != task:
                    msgbox.audit(ws, "cross_task_reject", msg_id=m.get("id"), task=m.get("task"),
                                 want=task, cmd="inbox-new")
                    continue
                items.append(dict(m))
        if getattr(a, "unread", False):
            un = {m.get("id") for m in msgbox.unread(ws, "to_doubao", task=task,
                                                     allow_other_task=allow_other)}
            items = [m for m in items if m.get("id") in un]
    elif getattr(a, "unread", False) or getattr(a, "ack", False):
        mode = "unread"
        items = msgbox.unread(ws, "to_doubao", task=task, allow_other_task=allow_other)
    elif box:
        idx = msgbox.build_index(ws)
        for m in idx["to_doubao"]:
            if m.get("from") != "workbuddy" or m.get("type") == "receipt":
                continue
            if m.get("to") != "doubao":
                continue
            if task and m.get("task") != task:
                continue
            it = dict(m)
            it["status"] = msgbox.derive_status(m, idx["replies"])
            items.append(it)
    if box and items and mode == "new":
        idx = msgbox.build_index(ws)
        for it in items:
            if not it.get("status"):
                it["status"] = msgbox.derive_status(it, idx["replies"])
    acked = 0
    old_off = (cur or {}).get("offset", 0)
    cursor_warning = ""
    if getattr(a, "ack", False) and box:
        for m in items:
            if m.get("type") in ("receipt", "timeout"):
                continue
            if msgbox.write_receipt(ws, "doubao", m):
                acked += 1
        cur = msgbox.advance_cursor(ws, "doubao")
        blocked_by = str((cur or {}).get("blocked_by") or "")
        if blocked_by and (cur or {}).get("offset", 0) <= old_off:
            cursor_warning = (f"[inbox] WARNING: 游标未前进，被未处理消息 {blocked_by} 挡住"
                              "（先处理该消息，或确认是否需 --allow-other-task）")
    if as_json:
        print(json.dumps({"ws": str(ws), "task": task, "mode": mode, "box": box,
                          "count": len(items), "messages": items, "summary": summary,
                          "acked": acked, "cursor": cur, "reset": reset,
                          "reset_reason": reset_reason}, ensure_ascii=False))
        return 0
    if not box:
        print("[inbox] 无消息箱（旧工作区）：0 条")
        if getattr(a, "summary", False):
            print("[inbox] 摘要：未读 0 ｜ 待回 ask 0 ｜ 未回执 0 ｜ URGENT 累计 0（待处理 0）")
        return 0
    if reset_reason:
        print(f"[inbox] 游标已重置（{reset_reason}）：从 0 重放")
    if getattr(a, "summary", False):
        print(f"[inbox] 摘要：未读 {summary['unread']} ｜ 待回 ask {summary['pending_ask']} ｜ "
              f"未回执 {summary['unacked']} ｜ URGENT 累计 {summary['urgent']}"
              f"（待处理 {summary.get('pending_urgent', 0)}）")
    head = {"all": "消息", "new": "新事件", "unread": "未处理"}.get(mode, "消息")
    print(f"[inbox] {head} {len(items)} 条" + (f"（task={task}）" if task else "")
          + f" ｜ 游标 offset={(cur or {}).get('offset', 0)}")
    for m in items:
        print(_msg_line(m, str(m.get("status", ""))))
    if getattr(a, "ack", False):
        print(f"[inbox] 已回执 {acked} 条；豆包游标 offset={(cur or {}).get('offset', 0)}")
    if cursor_warning:
        print(cursor_warning)
    return 0


def cmd_answer(a) -> int:
    """v6.1：豆包答复 WorkBuddy 的 ask（默认只写文件；--live 可选投递，失败不回滚「文件已答」）。"""
    ws = ws_root(a.ws)
    mid = str(getattr(a, "msg_id", "") or "").strip()
    text = str(getattr(a, "text", "") or "").strip()
    if not mid:
        raise DabError("answer 需要 <msg_id>")
    if not text:
        raise DabError("answer 需要非空答复文本")
    task = str(getattr(a, "task", "") or "").strip()
    allow_other = bool(getattr(a, "allow_other_task", False))
    if not msgbox.box_exists(ws):
        print(f"[answer] 无消息箱（旧工作区或尚未收到消息），找不到 {mid}")
        return 1
    target = msgbox.find_by_id(ws, "to_doubao", mid)
    if target is None or target.get("from") != "workbuddy":
        print(f"[answer] 找不到 WorkBuddy 发来的消息 {mid}（to_doubao）")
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
    msg = msgbox.make_msg("doubao", target.get("task", ""), "answer", text, reply_to=mid,
                          meta={"ask_type": target.get("type", "")})
    try:
        res = msgbox.append(ws, msg)
    except Exception as e:  # noqa: BLE001
        print(f"[answer] 写入消息箱失败：{e}")
        return 2
    if res.get("duplicate"):
        oldmsg = res.get("msg") or {}
        print(f"[answer] 警告：{mid} 已答过（并发幂等命中 answer {oldmsg.get('id')}）→ 不重复追加（rc=1）")
        return 1
    amsg = res["msg"]
    try:
        msgbox.advance_cursor(ws, "doubao")
    except Exception:  # noqa: BLE001
        pass
    try:
        idx = msgbox.build_index(ws)
        if any(r.get("type") == "timeout" for r in idx["replies"].get(mid, [])):
            msgbox.audit_once(ws, "late_answer", str(amsg.get("id", "")), reply_to=mid,
                              task=target.get("task", ""), by="answer")
    except Exception:  # noqa: BLE001
        pass
    print(f"[answer] 已写入答复 {amsg.get('id')}（reply_to {mid}，task={target.get('task', '')}）")
    if not getattr(a, "live", False):
        return 0
    live_text = f"{msgbox.live_prefix(amsg)} {text}"
    try:
        st = load_state(ws)
    except DabError:
        st = {"tasks": {}}
    rc, _det = _live_send(ws, st, target.get("task", ""), live_text, a)
    if rc != 0:
        print("[answer] 答复已写入消息箱（文件已答，不回滚）；--live 未成功投递")
    return rc


def cmd_notify(a) -> int:
    """v6.1：豆包通知 WorkBuddy（stop/note/close；assign 仅由 send/push --live 成功自动记账）。"""
    ws = ws_root(a.ws)
    tid = str(getattr(a, "task", "") or "").strip()
    mtype = str(getattr(a, "type", "") or "").strip().lower()
    text = str(getattr(a, "text", "") or "").strip()
    if not tid:
        raise DabError("notify 需要 --task <任务号>")
    if mtype not in ("stop", "note", "close"):
        raise DabError("notify --type 只能是 stop / note / close（assign 只走 send/push 自动记账）")
    if not text:
        raise DabError("notify 需要非空 --text")
    urg = str(getattr(a, "urgency", "") or "normal").strip().lower()
    if urg not in msgbox.URGENCY:
        raise DabError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    reply_to = str(getattr(a, "reply_to", "") or "").strip()
    if mtype == "close" and not reply_to and msgbox.box_exists(ws):
        # 未指定 reply_to：自动挂到该任务最新一条仍未关闭的 ask
        for m in reversed(msgbox.all_msgs(ws, "to_doubao")):
            if m.get("type") == "ask" and m.get("task") == tid and m.get("from") == "workbuddy":
                mid0 = str(m.get("id", ""))
                if not any(msgbox.has_reply(ws, mid0, rt) for rt in ("answer", "close", "timeout")):
                    reply_to = mid0
                    break
    if mtype == "close":
        def _reject_notify(reason: str, detail: str) -> int:
            msgbox.audit(ws, "notify_reject", cmd="notify", reason=reason, msg_id=reply_to,
                         task=tid, want_type="close")
            print(f"[notify] close 被拒绝：{detail}（rc=1）")
            return 1
        if not reply_to:
            return _reject_notify("no_open_ask", f"任务 {tid} 找不到未关闭的 ask（可用 --reply-to 指定）")
        target = msgbox.find_by_id(ws, "to_doubao", reply_to)
        if target is None or target.get("from") != "workbuddy":
            return _reject_notify("reply_to_not_found", f"reply_to {reply_to} 不存在或不是 WorkBuddy 发来的消息")
        if target.get("type") != "ask":
            return _reject_notify("reply_to_not_ask", f"reply_to {reply_to} 类型为 {target.get('type')}，只能关闭 ask")
        if str(target.get("task", "")) != tid:
            return _reject_notify("cross_task", f"reply_to {reply_to} 属于任务 {target.get('task')}，与 --task {tid} 不符")
        if msgbox.has_reply(ws, reply_to, "close"):
            return _reject_notify("already_closed", f"ask {reply_to} 已经关闭过")
    msg = msgbox.make_msg("doubao", tid, mtype, text, reply_to=reply_to, urgency=urg)
    try:
        res = msgbox.append(ws, msg)
    except Exception as e:  # noqa: BLE001
        print(f"[notify] 写入消息箱失败：{e}")
        return 2
    nm = res["msg"]
    print(f"[notify] 已写入 {nm.get('id')} → to_workbuddy（type={mtype} task={tid}"
          + (f" reply_to={reply_to}" if reply_to else "") + f" urgency={nm.get('urgency')}）")
    if not getattr(a, "live", False):
        return 0
    live_text = f"{msgbox.live_prefix(nm)} {text}"
    try:
        st = load_state(ws)
    except DabError:
        st = {"tasks": {}}
    rc, _det = _live_send(ws, st, tid, live_text, a)
    if rc != 0:
        print("[notify] 消息已落盘（文件事实不变）；--live 未成功投递")
    return rc


# ----------------------------------------------------------------------------- verify
def _parse_expect_sha(spec: str) -> list[tuple[str, str]]:
    """--expect-sha256 解析：裸 sha256 作用于全部结果文件；也可写 `文件名或输出名=sha256`（逗号/分号分隔多项）。"""
    s = str(spec or "").strip().lower()
    if not s:
        return []
    if "=" not in s:
        return [("*", s)]
    out: list[tuple[str, str]] = []
    for part in re.split(r"[,;]", s):
        part = part.strip()
        if not part:
            continue
        nm, _, hx = part.partition("=")
        out.append((nm.strip().lower(), hx.strip()))
    return out


def _sha_rule_hit(rule_name: str, out_name: str, basename: str) -> bool:
    nm = rule_name.lower()
    on = out_name.lower()
    bn = basename.lower()
    return nm == "*" or nm in (on, bn) or on.endswith("__" + nm)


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
        if done.get("actual_model") not in (None, ""):
            ok_lines.append(f"DONE 上报 actual_model={str(done.get('actual_model')).strip()}（可选字段，仅记录）")

    rows_actual = None
    digest_rows: list[dict] = []
    alias_by_name: dict[str, str] = {}
    for o in t["outputs"]:
        p = ws / o["path"]
        kind = str(o.get("kind") or "csv").strip().lower()
        if not p.exists():
            problems.append(f"结果文件不存在：{p}")
            continue
        size = p.stat().st_size
        if size == 0:
            problems.append(f"结果文件是空文件：{p}")
            continue
        try:
            raw = p.read_bytes()
        except OSError as e:  # noqa: PERF203
            problems.append(f"结果文件读取失败：{p.name} — {type(e).__name__}: {e}")
            continue
        digest_rows.append({"name": o["name"], "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        alias_by_name[o["name"]] = p.name
        if kind == "csv":
            try:
                header, data = read_csv_rows(p)
            except (UnicodeDecodeError, csv.Error, OSError) as e:  # noqa: PERF203
                problems.append(f"结果文件编码/格式无法解析（需 UTF-8 CSV）：{p.name} — {type(e).__name__}: {e}")
                continue
            if header is None:
                problems.append(f"结果文件没有任何内容：{p.name}")
                continue
            local: list[str] = []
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
            if local:
                problems.extend(local)
        else:
            # v6.0（P1-2）：text / md —— UTF-8 解码 + 非空 + 字节下限 + 非空行下限 + 必含子串
            local = []
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError as e:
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
            exp_list = [str(x) for x in (o.get("expect") or []) if str(x) != ""]
            miss_x = [s for s in exp_list if s not in text]
            if miss_x:
                local.append(f"结果文件 {p.name} 缺少必需内容（--expect）：{miss_x}")
            if local:
                problems.extend(local)
            else:
                rows_actual = n_lines
                ok_lines.append(f"结果文件 {p.name}（{KIND_LABELS.get(kind, kind)}）：{len(raw)} 字节，{n_lines} 个非空行，UTF-8 可解码"
                                + (f"，大小达标（≥{min_b} 字节）" if min_b else "")
                                + (f"，必含文本 {len(exp_list)} 项已查" if exp_list else ""))

    # v6.0（P1-2）：--expect-sha256 复核（可选；复核/重放用）
    expect_sha_rules = _parse_expect_sha(str(getattr(a, "expect_sha256", "") or ""))
    if expect_sha_rules:
        if not digest_rows:
            problems.append("--expect-sha256 无法校验：没有可读取的结果文件")
        for d in digest_rows:
            wants = [hx for nm, hx in expect_sha_rules
                     if _sha_rule_hit(nm, d["name"], alias_by_name.get(d["name"], ""))]
            if not wants:
                problems.append(f"--expect-sha256 缺少针对 {d['name']} 的期望值（规则未匹配）")
            elif d["sha256"] not in wants:
                problems.append(f"结果文件 {d['name']} sha256 与 --expect-sha256 不一致：期望 {wants[0][:16]}…，实际 {d['sha256'][:16]}…")
            else:
                ok_lines.append(f"--expect-sha256 校验通过：{d['name']} {d['sha256'][:16]}…")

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
        if isinstance(done, dict) and str(done.get("actual_model") or "").strip():
            ft["actual_model"] = str(done.get("actual_model")).strip()   # v6.0（P1-9）：DONE 可选 actual_model
        # v6.0（P1-2）：记录通过验收时各产物的 {name,bytes,sha256}，collect 归档前据此比对（重验通过覆盖旧摘要）
        ft["verified_digests"] = [dict(d) for d in digest_rows]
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
    # v6.0（P1-2）：归档前摘要校验（不改任务状态；不一致拒绝，任务保持 passed，可重验）
    actual_digests: dict[str, dict] = {}
    try:
        for o in t["outputs"]:
            p = ws / o["path"]
            raw = p.read_bytes()
            actual_digests[o["name"]] = {"name": o["name"], "bytes": len(raw),
                                         "sha256": hashlib.sha256(raw).hexdigest(), "basename": p.name}
    except OSError as e:  # noqa: BLE001
        raise DabError(f"归档失败（读取结果文件出错）：{type(e).__name__}: {e}")
    expect_sha_rules = _parse_expect_sha(str(getattr(a, "expect_sha256", "") or ""))
    if expect_sha_rules:
        for o in t["outputs"]:
            act = actual_digests[o["name"]]["sha256"]
            wants = [hx for nm, hx in expect_sha_rules
                     if _sha_rule_hit(nm, o["name"], actual_digests[o["name"]]["basename"])]
            if not wants:
                raise DabError(f"归档前 --expect-sha256 校验无法进行：规则里没有匹配 {o['name']} 的期望值（未归档，任务保持 {t['status']}）")
            if act not in wants:
                raise DabError(f"归档前 --expect-sha256 校验失败：{o['name']} 期望 {wants[0][:16]}…，实际 {act[:16]}…"
                               f"（未归档，任务保持 {t['status']}；可核对 --expect-sha256 后重试）")
            print(f"[collect] --expect-sha256 校验通过：{o['name']} {act[:16]}…")
    vd = t.get("verified_digests")
    if isinstance(vd, list) and vd:
        for o in t["outputs"]:
            info = actual_digests[o["name"]]
            exp = ""
            for d in vd:
                if isinstance(d, dict) and _sha_rule_hit(str(d.get("name") or ""), o["name"], info["basename"]):
                    exp = str(d.get("sha256") or "").strip().lower()
                    break
            if not exp and len(vd) == len(t["outputs"]):
                d0 = vd[t["outputs"].index(o)]
                if isinstance(d0, dict):
                    exp = str(d0.get("sha256") or "").strip().lower()
            if not exp:
                print(f"[collect] WARN {o['name']} 在 verified_digests 中没有摘要记录 → 跳过该项比对，放行")
                continue
            if exp != info["sha256"]:
                raise DabError(f"归档摘要校验失败，无法归档：{o['name']} 的 sha256 与 verify 记录不一致"
                               f"（期望 {exp[:16]}…，实际 {info['sha256'][:16]}…）→ 拒绝归档；"
                               f"任务保持 passed、未重新归档，可重新 verify 后再 collect")
            print(f"[collect] 摘要校验通过：{o['name']} {exp[:16]}…（与 verify 记录一致）")
    else:
        print("[collect] WARN 任务无 verified_digests（旧任务/旧验收记录）→ 跳过归档前摘要比对，放行归档（建议重新 verify 以记录摘要）")
    # v4.4（M-4）：先解码/校验全部结果文件，再创建归档目录；编码识别不出就拒绝归档——
    # 不再 raw-fallback 把非 UTF-8 文件送进 shared（下游 compare 按 UTF-8 读会当场崩）
    # v4.5（M-5）：不管什么编码都先过一遍 csv.reader 解析校验（超长字段等 csv.Error 在此拦下），
    # 保证任何进入 shared/ 的文件都能被 compare 读
    prepared = []
    try:
        for o in t["outputs"]:
            src = ws / o["path"]
            dst_name = f"{t['to']}__{o['name']}"
            kind = str(o.get("kind") or "csv").strip().lower()
            # v4.3（M-2）：source_encoding 语义写清楚：utf-8 / utf-8-bom / gb18030 / utf-16；
            # 非 UTF-8 源在归档时统一转成 UTF-8（converted=True），下游 compare 只认 UTF-8 也能读（N-1）
            raw = src.read_bytes()
            converted = False
            if kind != "csv":
                # v6.0（P1-2）：text/md 不做 CSV 解析/转码，只认 UTF-8（可带 BOM，归档时去 BOM 成纯 UTF-8）
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError as e:  # noqa: PERF203
                    raise DabError(f"结果文件编码无法解析，无法归档：{src.name}（{type(e).__name__}: {e}）；"
                                   f"请让对方重新生成 UTF-8 结果文件，重新 verify 后再 collect")
                if not text.strip():
                    raise DabError(f"结果文件没有有效内容，无法归档：{src.name}")
                if raw.startswith(b"\xef\xbb\xbf"):
                    src_enc = "utf-8-bom"
                    payload = text.encode("utf-8")
                    converted = True
                else:
                    src_enc = "utf-8"
                    payload = None
                prepared.append((src, dst_name, src_enc, converted, payload))
                continue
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
             f"- 实际模型（DONE actual_model，可选）：{t.get('actual_model') or '（未上报）'}",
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
        # v6.0（P1-2）：入口先判产物类型，非 CSV 明确报错（不再等 csv.reader 抛 UnicodeDecodeError）
        for o in t["outputs"]:
            kd = str(o.get("kind") or "csv").strip().lower()
            if kd != "csv":
                raise DabError(f"compare 只支持 CSV 产物：{t['id']} 的结果文件 {o['name']} kind={kd!r}"
                               f"（{KIND_LABELS.get(kd, kd)}）不支持双评比对；文本/Markdown 请人工审阅")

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
                        rc_p = cmd_push(argparse.Namespace(
                            ws=a.ws, tid=tid, live=True, force=False, quiet=True,
                            chat=getattr(a, "chat", ""), allow_any_chat=getattr(a, "allow_any_chat", False),
                            chat_strict=getattr(a, "chat_strict", False), model="",
                            allow_paid_model=getattr(a, "allow_paid_model", False)))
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
                        if rc_p == 7:
                            reason = "模型切换/回读失败（rc=7），未发送"
                        elif rc_p == 8:
                            reason = f"无法确认对方忙闲超时（{idle_limit}s，CDP 异常）"
                        elif rc_p == 3:
                            reason = f"对方忙或会话不匹配超时（{idle_limit}s）"
                        else:
                            reason = f"push 失败（rc={rc_p}）"
                        overall = pause(tid, reason, 2 if rc_p != 7 else 7, i)
                        break
                # 3. escort（v6.0：--chat / --allow-any-chat / --chat-strict 透传）
                rc_e = cmd_escort(argparse.Namespace(
                    ws=a.ws, tid=tid, timeout=a.timeout, interval=a.interval, max_nudges=a.max_nudges,
                    stuck_sec=getattr(a, "stuck_sec", 300.0), auto_stop=getattr(a, "auto_stop", False),
                    report_stale_sec=getattr(a, "report_stale_sec", 180.0),
                    chat=getattr(a, "chat", ""), allow_any_chat=getattr(a, "allow_any_chat", False),
                    chat_strict=getattr(a, "chat_strict", False)))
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
                if rc_e == 3:
                    print(f"[run] {tid} 会话不匹配/通道拒绝（rc=3）→ 队列暂停")
                    overall = pause(tid, "会话不匹配或通道拒绝（--chat-strict / 会话闸拒绝）", 3, i)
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
    print(f"[doctor] 版本：{VERSION_LINE}")
    procs = []
    try:
        import psutil
        for p in psutil.process_iter(["name", "pid"]):
            nm = (p.info["name"] or "").lower()
            if nm.startswith("workbuddy"):
                procs.append((p.info["name"], p.info["pid"]))
    except Exception as e:  # noqa: BLE001
        print(f"  进程检查跳过：{e}")
    names = sorted({n for n, _ in procs})
    print(f"  进程：{names or '未发现 WorkBuddy 在运行'}")
    for ag in DEFAULT_AGENTS:
        ws_ = _find_windows(ag)
        if ws_:
            print(f"  {label(ag)} 窗口：" + "; ".join(f"[{w['title']}] {w['cls']}" for w in ws_[:3]))
        else:
            print(f"  {label(ag)} 窗口：未找到")
    # 通道体检直接用 bridge.check（不依赖 requests；requests 没装时也能如实报 9223 状态）
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import bridge  # type: ignore
        ch = bridge.check("workbuddy")
        print(f"  CDP 9223：{'可用 — ' + ch['detail'] if ch['ok'] else '不可用 — ' + ch['detail']}")
    except Exception as e:  # noqa: BLE001
        bridge = None  # type: ignore
        print(f"  CDP 9223：检查失败 {e}")
    # v6.0（P1-4）：探测 WorkBuddy 实际文件版本并与声明比对（探测失败 fail-soft，只打一行提示）
    try:
        if bridge is not None and hasattr(bridge, "detect_workbuddy_version"):
            actual, src = bridge.detect_workbuddy_version()
        else:
            actual, src = "", "bridge 模块缺 detect_workbuddy_version"
        if actual:
            if actual == WB_TESTED:
                verdict = "与声明一致"
            elif _ver_tuple(actual) >= _ver_tuple(WB_MIN):
                verdict = f"在兼容范围（>= {WB_MIN}），未实测该版本"
            else:
                verdict = f"⚠ 低于最低兼容版本 {WB_MIN}，请升级 WorkBuddy"
            print(f"  WorkBuddy 版本：探测到 {actual}（声明实测 {WB_TESTED}，最低 {WB_MIN}）→ {verdict}")
        else:
            print(f"  WorkBuddy 版本：探测失败（{src or '未知原因'}），跳过比对（fail-soft）")
    except Exception as e:  # noqa: BLE001
        print(f"  WorkBuddy 版本：探测异常（{type(e).__name__}: {e}），跳过比对（fail-soft）")
    if a.ws:
        st = load_state(a.ws)
        print(f"  工作区 {ws_root(a.ws)}：{len(st['tasks'])} 个任务")
    return 0


# ----------------------------------------------------------------------------- main
def _arg_float(s: str) -> float:
    """argparse 数值参数：非数字给中文 ArgumentTypeError（仍 rc=2）；nan/inf 交由命令层报 rc=1。"""
    try:
        return float(s)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"需要数字，收到 {s!r}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dab.py", description="协同调度器（豆包中枢 → WorkBuddy；已剔除 Loomy）")
    p.add_argument("--version", action="version", version=VERSION_LINE)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="初始化协作工作区")
    s.add_argument("ws")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("send", help="新建任务卡并写入对方信箱")
    s.add_argument("ws")
    s.add_argument("--to", required=True, help="执行方：只能是 workbuddy")
    s.add_argument("--title", required=True)
    s.add_argument("--brief", required=True, help="任务说明文件路径；'-' 表示从标准输入读")
    s.add_argument("--out", default="result.csv", help="结果文件名（默认 result.csv）")
    s.add_argument("--out-kind", dest="out_kind", default="csv", choices=("csv", "text", "md"),
                   help="产物类型：csv（默认）/ text / md（v6.0 P1-2 通用验收；text/md 不要求 --columns/--key）")
    s.add_argument("--columns", default="", help='结果 CSV 必须包含的列，逗号分隔，如 "密号,得分"（仅 csv 必填）')
    s.add_argument("--key", default="", help="主键列名（仅 csv 必填）")
    s.add_argument("--min-rows", type=int, default=1, dest="min_rows",
                   help="最少行数（csv=数据行；text/md=非空行，默认 1）")
    s.add_argument("--min-bytes", type=int, default=0, dest="min_bytes",
                   help="结果文件最少字节数（text/md 常用；0=不额外要求大小）")
    s.add_argument("--expect", action="append", default=None,
                   help="text/md 结果必须包含的子串（可多次；全部都要命中）")
    s.add_argument("--deadline-min", type=int, default=240, dest="deadline_min", help="截止时间（从现在起多少分钟）")
    s.add_argument("--priority", default="普通")
    s.add_argument("--note", default="")
    s.add_argument("--chat", default="", help="目标任务会话标题关键词（写入 state/任务卡，push/escort 缺省读取；fail-closed）")
    s.add_argument("--model", default="", help="模型要求：具体模型名或 auto（写入任务卡；默认空=完全不碰当前模型）")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("push", help="把派工单敲门语送进对方窗口（默认干跑，加 --live 才真发）")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--live", action="store_true")
    s.add_argument("--force", action="store_true", help="对方正在生成中也硬发（默认遇到忙会拒发，返回码 3）")
    s.add_argument("--chat", default="", help="目标会话标题关键词（默认读任务/state 里的 chat；都没有则拒绝 rc=3）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat",
                   help="显式放行不校验会话归属（打 WARNING，仅限人工确认）")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict",
                   help="被切窗（ABORT_WRONG_CHAT）时空闲重试，遇到直接 rc=3 暂停")
    s.add_argument("--model", default="", help="本次推送临时指定模型要求（覆盖任务卡；名称或 auto）")
    s.add_argument("--allow-paid-model", action="store_true", dest="allow_paid_model",
                   help="允许自动切到非免费（计费倍率）模型（默认拒绝）")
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
    s.add_argument("--chat", default="", help="目标会话标题关键词（默认继承旧任务 chat；都没有则拒绝 rc=3）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat", help="显式放行不校验会话归属")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict", help="被切窗时直接 rc=3 暂停")
    s.add_argument("--model", default="", help="新任务模型要求（默认继承旧任务；名称或 auto）")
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
    s.add_argument("--chat", default="", help="目标会话标题关键词（默认读任务/state 里的 chat；都没有则拒绝 rc=3）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat", help="显式放行不校验会话归属")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict",
                   help="被切窗（ABORT_WRONG_CHAT）不等待重试，直接 rc=3 暂停")
    s.add_argument("--inbox", action="store_true",
                   help="v6.1：附加打印消息箱 [inbox] 提示行（只读，不自动消费/答复，默认关闭）")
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
    s.add_argument("--idle-wait", type=int, default=300, dest="idle_wait", help="push 时对方正忙/被切窗：最多等多少秒（默认 300）")
    s.add_argument("--resume", action="store_true", help="断点续跑：读 logs/queue_state.json 的上次 pending 接着跑（默认跳过 blocked 任务）")
    s.add_argument("--log", default="", help="日志文件（追加）；省略=写 ws/logs/run_<日期>.log")
    s.add_argument("--chat", default="", help="目标会话标题关键词（透传给每次 push/escort；默认读任务/state 的 chat）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat", help="显式放行不校验会话归属")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict", help="被切窗时直接 rc=3 暂停")
    s.add_argument("--allow-paid-model", action="store_true", dest="allow_paid_model",
                   help="允许自动切到非免费（计费倍率）模型（默认拒绝）")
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

    s = sub.add_parser("board", help="实时合成看板：状态/最后报告(停滞标红)/DONE/产物/建议下一步（不连 CDP）")
    s.add_argument("ws", nargs="?", default="", help="工作区路径（也可用 --ws）")
    s.add_argument("--ws", dest="ws_flag", default="", help="工作区路径（与位置参数二选一）")
    s.add_argument("--json", action="store_true", help="输出 JSON（含 stale/last_report/outputs/next）")
    s.add_argument("--stale-sec", type=float, default=180.0, dest="stale_sec",
                   help="报告停滞阈值秒数（默认 180；0=不标红）")
    s.set_defaults(func=cmd_board)

    s = sub.add_parser("wait", help="轮询等对方交卷")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--timeout", type=int, default=1800)
    s.add_argument("--interval", type=int, default=5)
    s.add_argument("--auto", action="store_true", help="交卷后自动验收，通过则自动归档")
    s.set_defaults(func=cmd_wait)

    # ---- v6.1 双向消息箱命令面 ----
    s = sub.add_parser("check", help="WorkBuddy 查收 to_workbuddy 未读（只读；--ack 才回执并推进 workbuddy 游标）")
    s.add_argument("ws")
    s.add_argument("--task", default="", help="只看本任务（他任务消息不消费并记 audit）")
    s.add_argument("--json", action="store_true")
    s.add_argument("--ack", action="store_true", help="写 receipt 并推进 workbuddy 游标")
    s.add_argument("--allow-other-task", action="store_true", dest="allow_other_task",
                   help="显式放行其他 task 的消息（必记 audit）")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("say", help="WorkBuddy 写消息到 to_doubao（risk|blocked|done|note|ping）")
    s.add_argument("ws")
    s.add_argument("--task", required=True)
    s.add_argument("--type", required=True, choices=("risk", "blocked", "done", "note", "ping"))
    s.add_argument("--text", required=True)
    s.add_argument("--urgency", default="normal", choices=("info", "normal", "urgent"))
    s.set_defaults(func=cmd_say)

    s = sub.add_parser("ask", help="WorkBuddy 向豆包提问并阻塞等答（stdout 输出 JSON；rc=0 已答/默认继续，rc=3 超时阻塞）")
    s.add_argument("ws")
    s.add_argument("--task", required=True)
    s.add_argument("--text", required=True)
    s.add_argument("--default", default="", help="超时默认：<值>|continue|blocked（仅 --on-timeout blocked 时可省略）")
    s.add_argument("--options", default="", help="可选项，用 | 分隔，例如 \"A|B\"")
    s.add_argument("--timeout", type=_arg_float, default=90.0, help="等答秒数（默认 90，硬上限 600）")
    s.add_argument("--on-timeout", default="", dest="on_timeout", choices=("", "continue", "blocked"),
                   help="超时动作：continue（按 default 继续，rc=0）/ blocked（写 blocked DONE，rc=3）")
    s.add_argument("--urgency", default="normal", choices=("info", "normal", "urgent"))
    s.set_defaults(func=cmd_ask)

    s = sub.add_parser("inbox", help="豆包收件箱 to_doubao（默认只读；--ack 才回执并推进豆包游标；--watch 等新事件）")
    s.add_argument("ws")
    s.add_argument("--task", default="", help="只看本任务（他任务消息不消费并记 audit）")
    s.add_argument("--unread", action="store_true", help="折叠后未回执/未答的消息")
    s.add_argument("--new", action="store_true", dest="new", help="游标之后的新事件")
    s.add_argument("--summary", action="store_true", help="打印摘要（未读/待回 ask/未回执/URGENT）")
    s.add_argument("--json", action="store_true")
    s.add_argument("--ack", action="store_true", help="写 receipt 并推进豆包游标")
    s.add_argument("--allow-other-task", action="store_true", dest="allow_other_task",
                   help="显式放行其他 task 的消息（必记 audit）")
    s.add_argument("--watch", action="store_true", help="等待新事件（rc=0 有新事件 / rc=2 超时 / rc=1 错误）")
    s.add_argument("--timeout", type=_arg_float, default=240.0, help="--watch 最长等待秒数（默认 240）")
    s.add_argument("--interval", type=_arg_float, default=2.0, help="--watch 轮询间隔秒数（默认 2）")
    s.set_defaults(func=cmd_inbox)

    s = sub.add_parser("answer", help="豆包答复 WorkBuddy 的 ask（默认只写文件；--live 可选投递）")
    s.add_argument("ws")
    s.add_argument("msg_id", help="要答复的 ask 消息 id（to_doubao）")
    s.add_argument("text", help="答复文本")
    s.add_argument("--task", default="", help="声明当前任务号；与消息 task 不符则拒答（除非 --allow-other-task）")
    s.add_argument("--allow-other-task", action="store_true", dest="allow_other_task",
                   help="显式放行其他 task 的消息（必记 audit）")
    s.add_argument("--live", action="store_true", help="同时把答复投递到 WorkBuddy 会话（失败不回滚文件已答）")
    s.add_argument("--chat", default="", help="会话关键词（任务 state chat 优先；都没有则 rc=3）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat",
                   help="显式放行不校验会话归属（打 WARNING，仅限人工确认）")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict",
                   help="被切窗（ABORT_WRONG_CHAT）直接 rc=3")
    s.set_defaults(func=cmd_answer)

    s = sub.add_parser("notify", help="豆包通知 WorkBuddy（stop|note|close；assign 只走 send/push 自动记账）")
    s.add_argument("ws")
    s.add_argument("--task", required=True)
    s.add_argument("--type", required=True, choices=("stop", "note", "close"))
    s.add_argument("--text", required=True)
    s.add_argument("--reply-to", default="", dest="reply_to", help="close 可指定 reply_to 的 ask id（省略=自动挂最新未关闭 ask）")
    s.add_argument("--urgency", default="normal", choices=("info", "normal", "urgent"))
    s.add_argument("--live", action="store_true", help="同时投递到 WorkBuddy 会话（失败不回滚文件已写）")
    s.add_argument("--chat", default="", help="会话关键词（任务 state chat 优先；都没有则 rc=3）")
    s.add_argument("--allow-any-chat", action="store_true", dest="allow_any_chat",
                   help="显式放行不校验会话归属（打 WARNING，仅限人工确认）")
    s.add_argument("--chat-strict", action="store_true", dest="chat_strict",
                   help="被切窗（ABORT_WRONG_CHAT）直接 rc=3")
    s.set_defaults(func=cmd_notify)

    s = sub.add_parser("verify", help="验收闸门：查 DONE 与结果文件，不合格出退回单")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--expect-sha256", dest="expect_sha256", default="",
                   help="可选：复核/重放用，校验结果文件 sha256（裸 hex 或 文件名=hex，多个逗号分隔）")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("collect", help="把验收通过的结果归档到 shared/<task>/")
    s.add_argument("ws")
    s.add_argument("tid")
    s.add_argument("--expect-sha256", dest="expect_sha256", default="",
                   help="可选：归档前再校验结果文件 sha256（同 verify --expect-sha256 口径）")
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