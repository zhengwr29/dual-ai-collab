#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dab.py — 双智能体协同调度器（Doubao Agent Bridge）

职责：任务卡、派工单、状态机、验收闸门、双评比对、归档，以及自动护航（escort）和串行任务队列（run）。
自动化边界：只使用标准库；对 WorkBuddy 的自动发送复用同目录 bridge.py（CDP 后台驱动，默认干跑）。
已剔除 Loomy：本工具只对接 WorkBuddy，--to / agent 参数仅接受 workbuddy。

数据目录约定（工作区 \u003cws\u003e）：
  state.json          状态与任务索引（唯一事实源）
  tasks/              任务卡、退回单、作废通知、阻塞说明
  inbox/\u003cagent\u003e/   给执行方的派工单（敲门语）
  outbox/\u003cagent\u003e/   执行方写结果与 DONE 文件的地方
  shared/\u003ctid\u003e/     验收通过后归档（含 manifest.json 与 验收摘要.md）
  audit.jsonl         追加式事件流水
  报告箱/report.jsonl 本工作区专属进度报告箱（v4 起按工作区隔离）
  logs/               run 日志与 queue_state.json / run.lock
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

STATUS_TEXT = {
    "created": "已建卡",
    "dispatched": "已派单",
    "pushed": "已敲门",
    "acked": "已接单",
    "done_pending_verify": "已交卷待验收",
    "passed": "验收通过待归档",
    "collected": "已归档",
    "returned": "已退回待返工",
    "blocked": "已阻塞待人工",
    "aborted": "已作废",
}

AGENTS = ("workbuddy",)
AGENT_NAMES = {"workbuddy": "WorkBuddy"}

# 顶层目录（init 创建）
DIRS = ("tasks", "inbox", "outbox", "shared", "报告箱", "logs")

DEFAULT_DONE_TIMEOUT = 1800
DEFAULT_INTERVAL = 2.0


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str = "") -> None:
    print(msg, flush=True)


class DabError(Exception):
    """可读的业务错误：命令行入口捕获后打印原因并返回退出码 1，不打 traceback。"""


def ws_root(ws: str) -> Path:
    return Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(ws)))))


def state_path(ws: str) -> Path:
    return ws_root(ws) / "state.json"


def load_state(ws: str) -> dict:
    p = state_path(ws)
    if not p.exists():
        raise DabError(f"未找到工作区状态文件：{p}（先用 dab.py init 建工作区）")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        bak = p.with_suffix(".json.bak")
        raise DabError(
            f"state.json 损坏或不可读：{p}（{exc}）。"
            + (f"可从备份恢复：Copy-Item '{bak}' '{p}'" if bak.exists() else "无可用 .bak 备份，请人工检查")
        ) from exc
    data.setdefault("tasks", {})
    data.setdefault("history", [])
    data.setdefault("seq", 0)
    return data


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except OSError:
            pass
        raise


def save_state(ws: str, state: dict) -> None:
    p = state_path(ws)
    if p.exists():
        try:
            bak_tmp = p.parent / f".{p.name}.bak.tmp.{os.getpid()}"
            shutil.copyfile(p, bak_tmp)
            os.replace(bak_tmp, p.with_name(p.name + ".bak"))
        except OSError:
            pass
    state["updated_at"] = now_str()
    _atomic_write_text(p, json.dumps(state, ensure_ascii=False, indent=2))


@contextmanager
def _state_lock(ws: str, timeout: float = 10.0):
    """跨进程状态锁（state.json.lock），Windows msvcrt / POSIX fcntl。"""
    lock_path = ws_root(ws) / "state.json.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+b")
    deadline = time.time() + timeout
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.time() > deadline:
                        raise DabError(f"获取状态锁超时（{timeout:.0f} 秒）：{lock_path} 正被其他进程占用，请稍后重试")
                    time.sleep(0.05)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.time() > deadline:
                        raise DabError(f"获取状态锁超时（{timeout:.0f} 秒）：{lock_path} 正被其他进程占用，请稍后重试")
                    time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def update_state(ws: str, fn):
    """在锁内重读 state.json → 调 fn(state)（可返回任意结果）→ 若状态有改动由调用者或本函数写回。

    为兼容历史调用：fn 内显式改 state 后由本函数统一 save_state；若 fn 返回 False 则不写。
    """
    with _state_lock(ws):
        st = load_state(ws)
        res = fn(st)
        if res is not False:
            save_state(ws, st)
        return res


def log_event(ws: str, kind: str, detail: str, tid: str = "") -> None:
    root = ws_root(ws)
    rec = {"ts": now_str(), "kind": kind, "tid": tid, "detail": detail}
    with open(root / "audit.jsonl", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with _state_lock(ws):
        st = load_state(ws)
        st["history"].append(rec)
        save_state(ws, st)


def report_box(ws: str) -> Path:
    return ws_root(ws) / "报告箱" / "report.jsonl"


def _read_report_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    out = []
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def _task_reports(ws: str, tid: str, agent: str = "workbuddy") -> list[dict]:
    out = []
    for r in _read_report_lines(report_box(ws)):
        if r.get("task") != tid:
            continue
        if r.get("agent") and r.get("agent") != agent:
            continue
        out.append(r)
    return out


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _decode_csv_bytes(raw: bytes) -> tuple[list[list[str]], str]:
    """返回 (csv 行, 源编码标签)：utf-8 / utf-8-bom / utf-16 / gb18030；解不出抛 UnicodeDecodeError。"""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16")
        label = "utf-16"
    else:
        try:
            text = raw.decode("utf-8-sig")
            label = "utf-8-bom" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
            label = "gb18030"
    rows = list(csv.reader(io.StringIO(text)))
    return rows, label


def _write_utf8_csv(rows: list[list[str]], dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(dest, "w", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _file_sig(p: Path) -> str:
    if not p.exists():
        return "missing"
    st = p.stat()
    return f"{st.st_size}:{st.st_mtime_ns}:{_sha256_file(p)[:16]}"


def _read_csv_rows(path: Path) -> tuple[list[str], list[dict]]:
    rows, _ = _decode_csv_bytes(path.read_bytes())
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        raise DabError("CSV 为空")
    header = [c.strip() for c in rows[0]]
    dicts = []
    for r in rows[1:]:
        d = {header[i]: (r[i].strip() if i < len(r) else "") for i in range(len(header))}
        dicts.append(d)
    return header, dicts


def _agent_outbox(ws: str, agent: str) -> Path:
    return ws_root(ws) / "outbox" / agent


def _task_files(t: dict, ws: str) -> tuple[Path, Path]:
    outbox = _agent_outbox(ws, t.get("to", "workbuddy"))
    csv_p = outbox / t["out"]
    done_p = outbox / f"{t['tid']}_DONE.json"
    return csv_p, done_p


def _sync_one(ws: str, tid: str, t: dict) -> None:
    if t.get("status") in ("collected", "aborted"):
        return
    csv_p, done_p = _task_files(t, ws)
    if not done_p.exists():
        if t.get("status") in ("done_pending_verify", "passed"):
            t["status"] = "returned" if t.get("attempts", 0) > 0 else "pushed"
            t.pop("done_sig", None)
        return
    sig = _file_sig(done_p)
    st = t.get("status")
    if st == "blocked":
        if sig != t.get("blocked_done_sig"):
            t["status"] = "done_pending_verify"
            t["done_sig"] = sig
            log(f"[sync] {tid} blocked 后 DONE 已重写 → 待验收")
        return
    if st == "returned":
        if sig != t.get("returned_done_sig"):
            t["status"] = "done_pending_verify"
            t["done_sig"] = sig
        return
    t["status"] = "done_pending_verify"
    t["done_sig"] = sig


def _sync(ws: str) -> dict:
    st = load_state(ws)
    changed = False
    with _state_lock(ws):
        st = load_state(ws)
        before = json.dumps(st["tasks"], ensure_ascii=False, sort_keys=True)
        for tid, t in st["tasks"].items():
            _sync_one(ws, tid, t)
        after = json.dumps(st["tasks"], ensure_ascii=False, sort_keys=True)
        if before != after:
            save_state(ws, st)
            changed = True
    return st


def next_tid(state: dict) -> str:
    today = datetime.now().strftime("%Y%m%d")
    seq = int(state.get("seq", 0))
    prefix = f"T{today}-"
    for k in state.get("tasks", {}):
        m = re.match(r"^T(\d{8})-(\d+)$", k)
        if m and m.group(1) == today:
            seq = max(seq, int(m.group(2)))
    seq += 1
    return f"{prefix}{seq:03d}"


def _brief_text(brief: str) -> str:
    p = Path(brief)
    if p.exists() and p.is_file():
        return p.read_text(encoding="utf-8-sig")
    return brief


def _render_task_card(t: dict, ws: str) -> str:
    csv_p, done_p = _task_files(t, ws)
    rbox = report_box(ws)
    cols = "、".join(t["columns"])
    lines = [
        f"# 任务卡 {t['tid']}：{t['title']}",
        "",
        f"- 任务号：`{t['tid']}`",
        f"- 执行方：WorkBuddy",
        f"- 截止时间：{t.get('deadline') or '未设置'}",
        f"- 派发时间：{t.get('created_at', '')}",
    ]
    if t.get("replaces"):
        lines.append(f"- 【任务变更】本任务替代原任务 `{t['replaces']}`（原任务已作废）。")
    if t.get("reason"):
        lines.append(f"- 变更原因：{t['reason']}")
    lines += [
        "",
        "## 一、任务说明",
        "",
        t["brief"].rstrip(),
        "",
        "## 二、交付要求（必须严格遵守）",
        "",
        f"1. 结果 CSV 写到：`{csv_p}`",
        f"2. 表头必须依次为：`{','.join(t['columns'])}`（共 {len(t['columns'])} 列）",
        f"3. 主键列：`{t['key']}`，不得重复、不得有空值；数据行数不少于 **{t['min_rows']}** 行（不含表头）",
        "4. 全部完成后写 DONE 文件（UTF-8 JSON）：",
        f"   `{done_p}`",
        "",
        "   DONE 内容模板：",
        "   ```json",
        "   {",
        f'     "task": "{t["tid"]}",',
        '     "status": "ok",',
        f'     "files": ["{csv_p.name}"],',
        '     "rows": ' + str(t["min_rows"]) + ",",
        '     "notes": "简要说明口径与完成情况"',
        "   }",
        "   ```",
        "   - 正常完成 `status` 写 `\"ok\"`；遇到缺数据/无法完成等硬阻塞时，`status` 写 `\"blocked\"`，并在 `notes` 写清原因与需要谁补什么。",
        "",
        "## 三、注意事项",
        "",
        "- 只使用本任务提供的输入，不要读取其他任务目录里的答案或历史归档。",
        "- CSV 建议 UTF-8 编码；写完后自行检查表头、行数与主键唯一性。",
        "- 不要改动 `state.json`，不要自己改任务状态。",
        "",
        "## 四、进度报告（开工必须先报一条；豆包靠它确认你真的开工了）",
        "",
        f"- 本工作区专属报告箱：`{rbox}`（只写这一个文件，不要写工具包下的旧全局报告箱）",
        "- **开工第一件事**：读任务卡后立刻上报 `pct=0`，并在进入每个阶段（read / parse / write / verify）时各报一次：",
        f"  1. 首选（命令行）：`python \"{HERE / 'bridge.py'}\" report workbuddy \"开工：简述当前做法\" --task {t['tid']} --pct 0 --stage read --ws \"{ws_root(ws)}\"`",
        "  2. 或直接往上面的 `report.jsonl` 末尾追加一行 UTF-8 JSON（注意每行一个 JSON、不要带数组括号）：",
        "     ```json",
        f'     {{"agent": "workbuddy", "task": "{t["tid"]}", "pct": 0, "stage": "read", "text": "开工：已读任务卡", "ws": "{str(ws_root(ws))}"}}',
        "     ```",
        "- 完成后可再报一条 `pct=100`、`stage=verify`（可选）。",
        "- HTTP 上报仅作可选：只有当豆包用 `python bridge.py serve --ws \u003c本工作区\u003e`（或 `--root`）启动并接管本工作区时才可用（`POST http://127.0.0.1:18765/report`）。若返回 **403**，不要重试 HTTP，改用上面的命令行或直接追加文件。",
        "- 报告只是进度提示，**验收只看结果 CSV + DONE 文件**。",
        "",
    ]
    return "\n".join(lines)


def _render_knock(t: dict, ws: str, change: bool = False) -> str:
    csv_p, done_p = _task_files(t, ws)
    head = "【任务变更·立即停手】" if change else "【新任务派单】"
    lines = [
        f"{head} {t['tid']}「{t['title']}」",
        f"1. 请先完整阅读任务卡：`{Path(ws_root(ws)) / 'tasks' / (t['tid'] + '.md')}`",
        "2. 严格按任务卡的表头、主键、行数要求产出，完成后写结果 CSV 与 DONE：",
        f"   - CSV：`{csv_p}`",
        f"   - DONE：`{done_p}`",
        "3. 开工第一件事先报进度（pct=0，stage=read）：",
        f"   python \"{HERE / 'bridge.py'}\" report workbuddy \"开工\" --task {t['tid']} --pct 0 --stage read --ws \"{ws_root(ws)}\"",
        f"   或直接追加到 `{report_box(ws)}`（详见任务卡第四节；其他阶段也可报 read/parse/write/verify）。",
        "4. 若遇到硬阻塞做不下去：不要空等，把 DONE 的 status 写成 blocked 并在 notes 写清原因。",
    ]
    if change:
        lines.append(f"5. 注意：旧任务 `{t['replaces']}` 已作废，不要再为它写文件或 DONE。")
    return "\n".join(lines) + "\n"


def _knock_path(ws: str, agent: str, tid: str) -> Path:
    return ws_root(ws) / "inbox" / agent / f"{tid}.md"


def _return_order_path(ws: str, tid: str, n: int) -> Path:
    return ws_root(ws) / "tasks" / f"{tid}_退回单_{n}.md"


def _load_bridge():
    import bridge
    return bridge


def _ensure_agent_ready(agent: str, allow_launch: bool = True) -> None:
    bridge = _load_bridge()
    bridge.ensure_agent(agent, allow_launch=allow_launch)


def _agent_busy(agent: str) -> tuple[bool, str]:
    bridge = _load_bridge()
    st = bridge.get_state(agent)
    return bool(st.get("busy")), str(st.get("title", ""))


# ---------------------------------------------------------------- 子命令


def cmd_init(args) -> int:
    root = ws_root(args.ws)
    root.mkdir(parents=True, exist_ok=True)
    for d in DIRS:
        (root / d).mkdir(parents=True, exist_ok=True)
        if d in ("inbox", "outbox"):
            for a in AGENTS:
                (root / d / a).mkdir(parents=True, exist_ok=True)
    p = state_path(root)
    if p.exists() and not args.force:
        log(f"[init] 工作区已存在：{root}（--force 可重置状态）")
        return 0
    st = {"version": 5, "created_at": now_str(), "updated_at": now_str(), "seq": 0, "tasks": {}, "history": []}
    save_state(root, st)
    log_event(root, "init", f"初始化工作区 {root}")
    log(f"[init] 已建工作区：{root}")
    return 0


def _send_locked(ws: str, args, brief_text: str, prefer_tid: str | None = None, replaces: str | None = None, reason: str = "") -> str:
    with _state_lock(ws):
        st = load_state(ws)
        tid = prefer_tid or next_tid(st)
        if tid in st["tasks"]:
            tid = next_tid(st)
        cols = [c.strip() for c in args.columns.split(",") if c.strip()]
        deadline = (datetime.now() + timedelta(minutes=args.deadline_min)).strftime("%Y-%m-%d %H:%M:%S") if args.deadline_min else None
        t = {
            "tid": tid,
            "title": args.title,
            "to": args.to,
            "status": "dispatched",
            "created_at": now_str(),
            "deadline": deadline,
            "brief": brief_text,
            "columns": cols,
            "key": args.key,
            "min_rows": args.min_rows,
            "out": args.out or f"{tid}_out.csv",
            "attempts": 0,
            "replaces": replaces,
            "reason": reason,
        }
        card_p = ws_root(ws) / "tasks" / f"{tid}.md"
        card_p.write_text(_render_task_card(t, ws), encoding="utf-8", newline="\n")
        kp = _knock_path(ws, args.to, tid)
        kp.parent.mkdir(parents=True, exist_ok=True)
        kp.write_text(_render_knock(t, ws, change=bool(replaces)), encoding="utf-8", newline="\n")
        st["tasks"][tid] = t
        m = re.match(r"^T(\d{8})-(\d+)$", tid)
        if m:
            st["seq"] = max(int(st.get("seq", 0)), int(m.group(2)))
        save_state(ws, st)
        return tid


def cmd_send(args) -> int:
    if args.to not in AGENTS:
        raise DabError(f"--to 只能是 workbuddy（Loomy 支持已剔除），收到：{args.to}")
    ws_root(args.ws).mkdir(parents=True, exist_ok=True)
    brief_text = _brief_text(args.brief)
    tid = _send_locked(args.ws, args, brief_text)
    log(f"[send] 已建任务卡 {tid} → {AGENT_NAMES[args.to]}：{ws_root(args.ws) / 'tasks' / (tid + '.md')}")
    log(f"[send] 派工单（敲门语）：{_knock_path(args.ws, args.to, tid)}")
    log_event(args.ws, "send", f"派单 {tid} 给 {args.to}：{args.title}", tid)
    return 0


def cmd_push(args) -> int:
    st = _sync(args.ws)
    t = st["tasks"].get(args.tid)
    if not t:
        raise DabError(f"任务不存在：{args.tid}")
    agent = t.get("to")
    if agent not in AGENTS:
        log(f"[push] 任务 {args.tid} 的执行方 {agent!r} 已不支持（仅支持 workbuddy），拒绝推送")
        return 1
    if t["status"] == "aborted":
        log(f"[push] {args.tid} 已作废，不再推送")
        return 2
    if not args.live:
        bridge = _load_bridge()
        try:
            bridge.ensure_agent(agent, allow_launch=False)
            ok = True
        except Exception as exc:
            ok = False
            log(f"[push] 干跑：{agent} 通道当前不可用（{exc}）；干跑不自动拉起，加 --live 才会拉起并发送")
        if ok:
            log(f"[push] 干跑：{agent} 通道在线。加 --live 真发敲门语。")
            return 0
        return 2

    bridge = _load_bridge()
    try:
        bridge.ensure_agent(agent, allow_launch=True)
    except Exception as exc:
        log(f"[push] 拉起/连接 {agent} 失败：{exc}")
        return 2

    # ensure 期间任务可能被作废/修改，重读 state
    st2 = load_state(args.ws)
    t2 = st2["tasks"].get(args.tid, t)
    if t2.get("status") == "aborted":
        log(f"[push] {args.tid} 在等待通道期间已被作废 → 不发送旧派工单")
        return 2

    if not args.force:
        try:
            busy, btitle = _agent_busy(agent)
        except Exception as exc:
            if args.quiet:
                return 8
            log(f"[push] 无法确认对方忙闲（查询异常：{exc}），已拒发；确要硬发请加 --force")
            return 8
        if busy:
            if args.quiet:
                return 3
            log(f"[push] 对方正在生成中（busy=True，{btitle}），这条派工单没有发出：先 stop 或等它跑完；确要硬塞加 --force")
            return 3

    kp = _knock_path(args.ws, agent, args.tid)
    text = kp.read_text(encoding="utf-8")
    try:
        bridge.send_text(agent, text)
    except Exception as exc:
        log(f"[push] 发送失败：{exc}")
        return 2

    def _after(st):
        tt = st["tasks"].get(args.tid)
        if tt and tt.get("status") != "aborted":
            if tt.get("status") in ("dispatched", "created"):
                tt["status"] = "pushed"
            tt["pushed_at"] = now_str()

    try:
        update_state(args.ws, _after)
    except DabError as exc:
        log(f"[push] 已发出，但更新状态失败：{exc}")
    if not args.quiet:
        log(f"[push] 已向 {AGENT_NAMES.get(agent, agent)} 发送 {args.tid} 敲门语（{len(text)} 字）")
        log("----- 敲门语 -----")
        log(text.rstrip())
        log("------------------")
    log_event(args.ws, "push", f"推送 {args.tid} 到 {agent}", args.tid)
    return 0


def cmd_ack(args) -> int:
    def _ack(st):
        t = st["tasks"].get(args.tid)
        if not t:
            raise DabError(f"任务不存在：{args.tid}")
        if t.get("status") in ("collected", "aborted"):
            log(f"[ack] {args.tid} 当前为 {STATUS_TEXT.get(t['status'])}，不改状态")
            return False
        t["status"] = "acked"
        t["acked_at"] = now_str()

    update_state(args.ws, _ack)
    log(f"[ack] {args.tid} 标记为已接单")
    log_event(args.ws, "ack", f"手动标记 {args.tid} 已接单", args.tid)
    return 0


def cmd_abort(args) -> int:
    def _abort(st):
        t = st["tasks"].get(args.tid)
        if not t:
            raise DabError(f"任务不存在：{args.tid}")
        if t["status"] == "collected":
            raise DabError(f"{args.tid} 已归档，不作废（如需更正请新建任务）")
        t["status"] = "aborted"
        t["aborted_at"] = now_str()
        t["abort_reason"] = args.reason or "人工作废"

    update_state(args.ws, _abort)
    p = ws_root(args.ws) / "tasks" / f"{args.tid}_作废通知.md"
    p.write_text(f"# {args.tid} 作废通知\n\n- 时间：{now_str()}\n- 原因：{args.reason or '人工作废'}\n\n原任务作废，请勿再交付或修改原任务文件；以替代任务为准。\n", encoding="utf-8", newline="\n")
    log(f"[abort] 已作废 {args.tid}，通知写入 {p}")
    log_event(args.ws, "abort", f"作废 {args.tid}：{args.reason}", args.tid)
    return 0


def cmd_revise(args) -> int:
    st0 = _sync(args.ws)
    old = st0["tasks"].get(args.tid)
    if not old:
        raise DabError(f"原任务不存在：{args.tid}")
    brief_text = _brief_text(args.brief)

    class _A:
        pass

    a = _A()
    a.columns = args.columns or ",".join(old["columns"])
    a.key = args.key or old["key"]
    a.min_rows = args.min_rows if args.min_rows is not None else old["min_rows"]
    a.out = old["out"]
    a.deadline_min = args.deadline_min if args.deadline_min is not None else max(1, int((( _parse_dt(old.get("deadline")) or (datetime.now() + timedelta(hours=4))) - datetime.now()).total_seconds() // 60))
    a.to = "workbuddy"
    a.title = args.title or (old["title"] + "（改）")

    prefer = next_tid(st0)
    res = {}
    new_tid = _send_locked(args.ws, a, brief_text, prefer_tid=prefer, replaces=args.tid, reason=args.reason or "任务目标变更")
    res["tid"] = new_tid

    def _fix(st):
        ot = st["tasks"].get(args.tid)
        if ot:
            ot["status"] = "aborted"
            ot["aborted_at"] = now_str()
            ot["abort_reason"] = args.reason or "任务目标变更"
            ot["replaced_by"] = res["tid"]
        nt = st["tasks"].get(res["tid"])
        if nt:
            nt["replaces"] = args.tid

    update_state(args.ws, _fix)
    # 若首选号被并发占用导致文件改名不一致，统一把任务卡内容对齐实际号
    if new_tid != prefer:
        try:
            old_tmp = ws_root(args.ws) / "tasks" / f"{prefer}.md"
            if old_tmp.exists():
                old_tmp.unlink()
        except OSError:
            pass
        # 用最终 new_tid 重写一遍任务卡与派工单，保证文件名、卡内 tid、DONE 名一致
        st_now = load_state(args.ws)
        nt = st_now["tasks"][new_tid]
        (ws_root(args.ws) / "tasks" / f"{new_tid}.md").write_text(_render_task_card(nt, args.ws), encoding="utf-8", newline="\n")
        _knock_path(args.ws, "workbuddy", new_tid).write_text(_render_knock(nt, args.ws, change=True), encoding="utf-8", newline="\n")

    # 写变更说明（若首选号文件被并发抢占改名，清理首选号残留）
    cnote = ws_root(args.ws) / "tasks" / f"{new_tid}_变更说明.md"
    cnote.write_text(f"# 变更说明 {args.tid} → {new_tid}\n\n- 时间：{now_str()}\n- 原因：{args.reason or '任务目标变更'}\n\n原任务 `{args.tid}` 已作废，新任务 `{new_tid}` 生效。\n", encoding="utf-8", newline="\n")
    if new_tid != prefer:
        stale = ws_root(args.ws) / "tasks" / f"{prefer}_变更说明.md"
        try:
            if stale.exists():
                stale.unlink()
        except OSError:
            pass

    log(f"[revise] 已作废 {args.tid} → 新任务 {new_tid}")
    log_event(args.ws, "revise", f"{args.tid} 改派为 {new_tid}：{args.reason}", new_tid)

    bridge = _load_bridge()
    if args.stop or args.live:
        try:
            bridge.stop_agent("workbuddy")
            log("[revise] 已向对方发送停止指令")
        except Exception as exc:
            log(f"[revise] 停止对方生成时提示：{exc}")
    if args.live:
        pa = argparse.Namespace(ws=args.ws, tid=new_tid, live=True, force=True, quiet=False)
        return cmd_push(pa)
    return 0


def cmd_status(args) -> int:
    st = _sync(args.ws)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    log(f"工作区：{ws_root(args.ws)}（任务 {len(st['tasks'])} 个，更新时间 {st.get('updated_at', '')}）")
    for tid in sorted(st["tasks"]):
        t = st["tasks"][tid]
        stxt = STATUS_TEXT.get(t["status"], t["status"])
        extra = ""
        if t["status"] == "blocked":
            extra = f"（{str(t.get('blocked_notes', ''))[:40]}）"
        elif t["status"] == "aborted" and t.get("replaced_by"):
            extra = f"（由 {t['replaced_by']} 替代）"
        log(f"  {tid}  [{stxt}]{extra}  退回次数={t.get('attempts', 0)}  截止={t.get('deadline') or '-'}  {t['title']} → {t.get('to')}")
    return 0


def _problems_for(t: dict, csv_p: Path) -> tuple[list[str], int, list[dict]]:
    problems = []
    rows_count = 0
    preview = []
    if not csv_p.exists():
        problems.append(f"结果文件不存在：{csv_p}")
        return problems, rows_count, preview
    try:
        header, rows = _read_csv_rows(csv_p)
    except (UnicodeDecodeError, csv.Error, DabError, OSError) as exc:
        problems.append(f"结果 CSV 无法解析（编码/格式问题）：{exc}")
        return problems, rows_count, preview
    rows_count = len(rows)
    missing = [c for c in t["columns"] if c not in header]
    if missing:
        problems.append(f"表头缺少必需列：{missing}（实际表头：{header}，应为 {t['columns']}）")
    if rows_count < int(t["min_rows"]):
        problems.append(f"数据行数 {rows_count} 少于要求的最少行数 {t['min_rows']}")
    key = t["key"]
    if key in header and rows:
        vals = [r.get(key, "") for r in rows]
        empty = sum(1 for v in vals if v == "")
        if empty:
            problems.append(f"主键列「{key}」有 {empty} 行为空")
        seen = {}
        for v in vals:
            if v:
                seen[v] = seen.get(v, 0) + 1
        dups = [k for k, n in seen.items() if n > 1]
        if dups:
            problems.append(f"主键列「{key}」有重复值（前 5 个：{dups[:5]}）")
    preview = rows[:3]
    return problems, rows_count, preview


def cmd_verify(args) -> int:
    st = _sync(args.ws)
    t = st["tasks"].get(args.tid)
    if not t:
        raise DabError(f"任务不存在：{args.tid}")
    if t["status"] == "collected":
        log(f"[verify] {args.tid} 已归档（collected），无需重验")
        return 0
    if t["status"] == "aborted":
        rep = t.get("replaced_by")
        log(f"[verify] {args.tid} 已作废，不再验收" + (f"；请验收替代任务 {rep}" if rep else ""))
        return 1

    csv_p, done_p = _task_files(t, args.ws)
    if not done_p.exists():
        log(f"[verify] 未见 DONE 文件：{done_p}")
        return 2
    try:
        done = json.loads(done_p.read_text(encoding="utf-8-sig"))
        if not isinstance(done, dict):
            raise ValueError("DONE 不是 JSON 对象")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        done = {"status": "ok"}
        done_bad = f"DONE 文件不是合法 JSON：{exc}"
    else:
        done_bad = ""

    dstatus = str(done.get("status", "ok")).strip().lower()
    notes = str(done.get("notes", ""))

    # blocked 独立分支：不增 attempts、不写退回单
    if dstatus == "blocked":
        sig = _file_sig(done_p)

        def _set_blocked(st2):
            tt = st2["tasks"][args.tid]
            if tt.get("status") == "aborted":
                return False
            tt["status"] = "blocked"
            tt["blocked_notes"] = notes
            tt["blocked_done_sig"] = sig

        update_state(args.ws, _set_blocked)
        bpath = ws_root(args.ws) / "tasks" / f"{args.tid}_阻塞说明.md"
        bpath.write_text(
            f"# {args.tid} 阻塞说明（status=blocked）\n\n- 时间：{now_str()}\n- 对方说明：{notes or '（DONE notes 未填写）'}\n\n"
            "处理建议：人工确认缺什么输入或权限；补齐后让对方重写结果与 DONE（或重置 status=ok），再跑 verify / run。\n",
            encoding="utf-8", newline="\n",
        )
        log(f"[verify] {args.tid} 对方报告无法完成（blocked）：{notes or '（无说明）'} → 状态置「已阻塞待人工」，不催返工，返回 5")
        log_event(args.ws, "blocked", f"{args.tid} blocked: {notes[:80]}", args.tid)
        return 5

    problems, rows_count, _preview = _problems_for(t, csv_p)
    if done_bad:
        problems.append(done_bad)

    reps = _task_reports(args.ws, args.tid, t.get("to", "workbuddy"))
    if reps:
        last = reps[-1]
        stage = f"，阶段={last.get('stage')}" if last.get("stage") else ""
        log(f"  [通过] 进度报告：收到 {len(reps)} 条（最后 pct={last.get('pct')}{stage}：{str(last.get('text', ''))[:60]}）")
    else:
        log("  [提示] 未收到本任务的进度报告（不影响验收判定，仅供参考）")

    if problems:
        n = int(t.get("attempts", 0)) + 1
        sig = _file_sig(done_p)
        rpath = _return_order_path(args.ws, args.tid, n)
        lines = [
            f"# 退回单 {args.tid}（第 {n} 次）",
            "",
            f"- 时间：{now_str()}",
            f"- 任务：{t['title']}",
            "",
            "## 未通过原因",
            "",
        ]
        lines += [f"{i + 1}. {p}" for i, p in enumerate(problems)]
        lines += [
            "",
            "## 返工要求",
            "",
            f"1. 按原任务卡修正后覆盖写出结果文件：`{csv_p}`",
            f"2. **必须重写 DONE 文件**（否则调度器不会重新验收）：`{done_p}`",
            "3. 若确实无法完成，把 DONE 的 `status` 改为 `blocked` 并写清原因（不要反复交不合格结果）。",
            "",
        ]
        rpath.write_text("\n".join(lines), encoding="utf-8", newline="\n")

        def _set_ret(st2):
            tt = st2["tasks"][args.tid]
            if tt.get("status") in ("aborted", "collected"):
                return False
            tt["status"] = "returned"
            tt["attempts"] = n
            tt["returned_done_sig"] = sig
            tt["last_problems"] = problems

        update_state(args.ws, _set_ret)
        log(f"[verify] 未通过 {args.tid}（第 {n} 次），退回单：{rpath}")
        for p in problems:
            log(f"  - {p}")
        log_event(args.ws, "returned", f"验收未通过（第 {n} 次）：{'；'.join(problems)[:120]}", args.tid)
        return 1

    def _set_pass(st2):
        tt = st2["tasks"][args.tid]
        if tt.get("status") in ("aborted", "collected"):
            return False
        tt["status"] = "passed"
        tt.pop("returned_done_sig", None)
        tt["passed_at"] = now_str()

    update_state(args.ws, _set_pass)
    log(f"  [通过] 结果文件 {csv_p.name}：{rows_count} 行数据，表头齐全，主键「{t['key']}」唯一性已查")
    log_event(args.ws, "passed", f"验收通过 {args.tid}（{rows_count} 行）", args.tid)
    return 0


def cmd_collect(args) -> int:
    st = load_state(args.ws)
    t0 = st["tasks"].get(args.tid)
    if not t0:
        raise DabError(f"任务不存在：{args.tid}")
    dest = ws_root(args.ws) / "shared" / args.tid
    if t0.get("status") == "collected" and dest.exists():
        log(f"[collect] {args.tid} 已归档，幂等返回（{dest}）")
        return 0
    if t0.get("status") != "passed":
        raise DabError(f"任务 {args.tid} 当前状态为「{STATUS_TEXT.get(t0.get('status'), t0.get('status'))}」，需先验收通过（passed）才能归档")
    if dest.exists():
        raise DabError(f"归档失败：归档目录已存在 {dest}，但状态仍为 passed；请人工核查后手动清理或重试")

    csv_p, done_p = _task_files(t0, args.ws)
    out_files = [csv_p]
    try:
        done_data = json.loads(done_p.read_text(encoding="utf-8-sig"))
        if isinstance(done_data, dict) and isinstance(done_data.get("files"), list):
            extra = []
            for fn in done_data["files"]:
                p = _agent_outbox(args.ws, t0["to"]) / Path(str(fn)).name
                if p not in out_files and p.exists():
                    extra.append(p)
            out_files += extra
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        pass

    # 先把所有结果文件读入内存并校验编码与 CSV 格式（M-4/M-5），通过后才创建任何目标目录
    prepared: list[tuple[Path, bytes | None, list[list[str]] | None, str, bool]] = []
    for p in out_files:
        if not p.exists():
            raise DabError(f"归档失败：结果文件不存在 {p}（outbox 可能被清理或移动），未归档，状态保持 passed")
        try:
            raw = p.read_bytes()
        except OSError as exc:
            raise DabError(f"归档失败：读取结果文件失败 {p}：{exc}") from exc
        try:
            rows, enc = _decode_csv_bytes(raw)
        except (UnicodeDecodeError, LookupError) as exc:
            raise DabError(f"结果文件编码无法识别，无法归档：{p.name}（{exc}）。请转为 UTF-8 后重新交卷") from exc
        try:
            list(csv.reader(io.StringIO(raw.decode("utf-16" if enc == "utf-16" else "utf-8-sig" if enc in ("utf-8", "utf-8-bom") else "gb18030"), errors="strict")))
        except (csv.Error, UnicodeDecodeError) as exc:
            raise DabError(f"结果文件编码/格式无法解析，无法归档：{p.name}（{exc}）") from exc
        converted = enc != "utf-8"
        prepared.append((p, raw, rows, enc, converted))

    staging = ws_root(args.ws) / "shared" / f".{args.tid}.staging.{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    manifest_files = []
    try:
        staging.mkdir(parents=True, exist_ok=False)
        for src, raw, rows, enc, converted in prepared:
            dst = staging / src.name
            if converted:
                _write_utf8_csv(rows, dst)
            else:
                dst.write_bytes(raw)
            manifest_files.append({
                "file": src.name,
                "bytes": dst.stat().st_size,
                "sha256": _sha256_file(dst),
                "source_encoding": enc,
                "converted": converted,
            })
            log(f"[collect] 已归档 {src.name}（{dst.stat().st_size} 字节，sha256 {_sha256_file(dst)[:16]}…" + (f"，源编码 {enc} 已转码为 UTF-8" if converted else "") + "）")

        manifest = {
            "tid": args.tid,
            "title": t0["title"],
            "agent": t0["to"],
            "collected_at": now_str(),
            "columns": t0["columns"],
            "key": t0["key"],
            "min_rows": t0["min_rows"],
            "attempts": t0.get("attempts", 0),
            "files": manifest_files,
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        # 写验收摘要
        reps = _task_reports(args.ws, args.tid, t0["to"])
        st_full = load_state(args.ws)
        hist = [h for h in st_full.get("history", []) if h.get("tid") == args.tid][-12:]
        s_lines = [
            f"# 验收摘要 {args.tid}：{t0['title']}",
            "",
            f"- 执行方：{AGENT_NAMES.get(t0['to'], t0['to'])}",
            f"- 截止时间：{t0.get('deadline') or '-'}",
            f"- 归档时间：{now_str()}",
            f"- 返工次数：{t0.get('attempts', 0)}",
            "",
            "## 产出文件",
            "",
            "| 文件 | 大小 | sha256（前16位） | 源编码 | 转码 |",
            "|---|---|---|---|---|",
        ]
        for mf in manifest_files:
            s_lines.append(f"| {mf['file']} | {mf['bytes']} | {mf['sha256'][:16]} | {mf['source_encoding']} | {'已转码为 UTF-8' if mf['converted'] else '原样（UTF-8）'} |")
        s_lines += ["", "## 进度报告轨迹", ""]
        if reps:
            for r in reps:
                stage = f" 阶段={r.get('stage')}" if r.get("stage") else ""
                s_lines.append(f"- {r.get('ts', '')} pct={r.get('pct')}{stage}：{r.get('text', '')}")
        else:
            s_lines.append("- （无进度报告）")
        s_lines += ["", "## 事件轨迹（最近 12 条）", ""]
        for h in hist:
            s_lines.append(f"- {h.get('ts')} {h.get('kind')}：{h.get('detail')}")
        s_lines.append("")
        (staging / "验收摘要.md").write_text("\n".join(s_lines), encoding="utf-8", newline="\n")

        # 锁内校验状态仍是 passed 才原子改名
        renamed = False
        with _state_lock(args.ws):
            st_now = load_state(args.ws)
            t_now = st_now["tasks"].get(args.tid, {})
            if t_now.get("status") == "aborted":
                raise DabError(f"归档中止：任务 {args.tid} 在归档过程中被作废")
            if t_now.get("status") == "collected" and dest.exists():
                shutil.rmtree(staging, ignore_errors=True)
                log(f"[collect] {args.tid} 已被并发归档，返回成功")
                return 0
            if t_now.get("status") != "passed":
                raise DabError(f"归档中止：任务 {args.tid} 状态已变为 {t_now.get('status')}")
            os.replace(staging, dest)
            renamed = True
            t_now["status"] = "collected"
            t_now["collected_at"] = now_str()
            save_state(ws_root(args.ws), st_now)
        log_event(args.ws, "collected", f"归档完成 {args.tid}（{len(manifest_files)} 个文件）", args.tid)
        log(f"[collect] 完成：{dest}（含 manifest.json、验收摘要.md）")
        return 0
    except DabError:
        if not renamed:
            shutil.rmtree(staging, ignore_errors=True)
        raise
    except OSError as exc:
        if not renamed:
            shutil.rmtree(staging, ignore_errors=True)
        raise DabError(f"归档失败（写入文件出错）：{exc}") from exc


def cmd_wait(args) -> int:
    deadline = time.time() + args.timeout
    cutoff_dt = None
    st0 = load_state(args.ws)
    t0 = st0["tasks"].get(args.tid)
    if not t0:
        raise DabError(f"任务不存在：{args.tid}")
    if t0.get("deadline"):
        cutoff_dt = _parse_dt(t0["deadline"])

    while True:
        st = _sync(args.ws)
        t = st["tasks"].get(args.tid)
        if t["status"] == "aborted":
            log(f"[wait] {args.tid} 已作废，不再等待")
            return 1
        if t["status"] == "collected":
            log(f"[wait] {args.tid} 已归档，完成")
            return 0
        if t["status"] == "blocked":
            log(f"[wait] {args.tid} 对方报 blocked（已阻塞待人工），退出等待")
            return 5
        if t["status"] in ("passed", "done_pending_verify"):
            if args.auto:
                if t["status"] == "done_pending_verify":
                    try:
                        rc = cmd_verify(argparse.Namespace(ws=args.ws, tid=args.tid))
                    except (DabError, OSError) as exc:
                        log(f"[wait] 自动验收/归档失败：{exc}")
                        return 2
                    if rc == 5:
                        return 5
                    if rc != 0:
                        return rc
                st1 = load_state(args.ws)
                if st1["tasks"][args.tid]["status"] == "passed":
                    try:
                        return cmd_collect(argparse.Namespace(ws=args.ws, tid=args.tid))
                    except (DabError, OSError) as exc:
                        log(f"[wait] 自动归档失败：{exc}")
                        return 2
            else:
                log(f"[wait] {args.tid} 已交卷待验收（DONE 已出现）")
                return 0
        now = datetime.now()
        if cutoff_dt and now > cutoff_dt:
            log(f"[wait] {args.tid} 超过截止时间 {t.get('deadline')} 仍未交卷")
            return 3
        if time.time() >= deadline:
            log(f"[wait] 等待超时（{args.timeout} 秒）：{args.tid} 当前状态 {STATUS_TEXT.get(t['status'])}")
            return 2
        time.sleep(min(args.interval, max(0.1, deadline - time.time())))


def _wb_last_id(st: dict) -> str:
    last = st.get("last") or {}
    return str(last.get("id") or "")


def _wb_reply_ready(st: dict) -> bool:
    bridge = _load_bridge()
    fn = getattr(bridge, "wb_reply_ready", None)
    if callable(fn):
        return bool(fn(st))
    return (not st.get("busy")) and bool(_wb_last_id(st))


def _send_knock_text(ws: str, agent: str, text: str) -> bool:
    bridge = _load_bridge()
    try:
        bridge.send_text(agent, text)
        return True
    except Exception as exc:
        log(f"[escort] 发送消息失败：{exc}")
        return False


def _nudge_text(ws: str, t: dict, kind: str, extra: str = "") -> str:
    csv_p, done_p = _task_files(t, ws)
    tid = t["tid"]
    card_p = ws_root(ws) / "tasks" / f"{tid}.md"
    if kind == "return":
        lines = [
            f"【退回待返工】{tid}",
            f"刚才交的版本验收没通过，请打开退回单逐条修改：",
            f"- 退回单：`{extra}`",
            f"- 任务卡：`{card_p}`",
            f"1. 改好后覆盖结果 CSV：`{csv_p}`",
            f"2. **务必重写 DONE 文件**（不改 DONE 不会触发重新验收）：`{done_p}`",
            "3. 若确实做不下去，把 DONE 的 status 写成 blocked 并在 notes 写清原因。",
        ]
        return "\n".join(lines)
    if kind == "resume":
        return (
            f"【续跑】任务 {tid}「{t['title']}」疑似卡住被中断，请接着未完成的部分继续。\n"
            f"- 任务卡：`{card_p}`\n"
            f"- 结果 CSV：`{csv_p}`（已完成部分不要推倒重来）\n"
            f"- DONE：`{done_p}`\n"
            "每完成一个阶段报一次进度（--pct --stage）。"
        )
    lines = [
        f"【催办】{tid} 还没看到完成产物（DONE 文件未出现或未完成）。",
        f"- 任务卡：`{card_p}`",
        f"- 请写出结果文件：`{csv_p}`",
        f"- 并写 DONE 文件：`{done_p}`（status=ok，files 填结果文件名）",
        "如果已完成只是漏写 DONE，请立刻补写；如果卡住做不下去，把 DONE 的 status 写成 blocked，notes 写清缺什么。",
    ]
    return "\n".join(lines)


def _escort_verify_and_collect(ws: str, tid: str) -> int:
    log(f"[escort] 看到 DONE 文件 → 开始验收 {tid}")
    rc = cmd_verify(argparse.Namespace(ws=ws, tid=tid))
    if rc == 0:
        st = load_state(ws)
        if st["tasks"][tid]["status"] == "passed":
            try:
                crc = cmd_collect(argparse.Namespace(ws=ws, tid=tid))
            except (DabError, OSError) as exc:
                log(f"[escort] 归档失败（可读错误）：{exc}")
                return 1
            if crc == 0:
                log(f"[escort] {tid} 验收通过并已归档")
                return 0
            return crc or 1
        return rc
    return rc


def _wb_sig(st: dict) -> tuple:
    last = st.get("last") or {}
    return (
        str(last.get("id") or ""),
        str(last.get("status") or ""),
        str(last.get("title") or ""),
        len(str(last.get("text") or "")),
        int(st.get("len") or 0),
        bool(st.get("busy")),
    )


def cmd_escort(args) -> int:
    bridge = _load_bridge()
    ws = args.ws
    tid = args.tid
    st0 = _sync(ws)
    t0 = st0["tasks"].get(tid)
    if not t0:
        raise DabError(f"任务不存在：{tid}")
    if t0.get("to") != "workbuddy":
        log(f"[escort] {tid} 执行方 {t0.get('to')} 已不支持（escort 只支持 WorkBuddy）")
        return 2
    if t0["status"] == "collected":
        log(f"[escort] {tid} 已归档，无需护航")
        return 0
    if t0["status"] == "aborted":
        log(f"[escort] {tid} 已作废，护航退出")
        return 0

    log(f"[escort] 护航 {tid} → WorkBuddy：每 {args.interval:.1f} 秒看一次，最长 {args.timeout} 秒，最多催办 {args.max_nudges} 次")

    # 入口读一次状态：设置 base_id 基线（N-4：busy 时留空）
    base_id = ""
    try:
        ag_st = bridge.get_state("workbuddy")
        if not ag_st.get("busy") and _wb_reply_ready(ag_st):
            base_id = _wb_last_id(ag_st)
    except Exception as exc:
        if t0.get("status") == "done_pending_verify":
            log(f"[escort] 读不到 WorkBuddy 状态（{exc}），但 DONE 已就绪 → 先走纯文件验收")
            return _escort_verify_and_collect(ws, tid) if t0.get("status") == "done_pending_verify" else 0
        log(f"[escort] 读不到 WorkBuddy 状态（{exc}），无法护航，返回 2")
        return 2

    log(f"[escort] 起始回复卡片 id={base_id or '无'}")

    start_ts = time.time()
    nudges = 0
    last_nudge_at = 0.0
    last_fp = None
    last_change_ts = time.time()
    stuck_warned = False
    prev_busy = False
    rep_since = time.time()
    rep_stale_warned = False
    page_changed_flag = False
    last_page_key = None
    t80_warned = False
    cutoff_warned = False

    rep_path = report_box(ws)
    try:
        known_rep_lines = len(rep_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()) if rep_path.exists() else 0
    except OSError:
        known_rep_lines = 0

    cutoff_dt = _parse_dt(t0.get("deadline"))

    while True:
        elapsed = time.time() - start_ts
        if elapsed > args.timeout:
            log(f"[escort] 超时（{args.timeout} 秒）仍未完成 {tid}，当前催办 {nudges} 次")
            return 2
        if not t80_warned and elapsed >= args.timeout * 0.8:
            t80_warned = True
            log(f"[escort] ⏰ 提醒：护航时间已用 80%（{int(elapsed)}s / {int(args.timeout)}s），{tid} 仍未归档")
        if cutoff_dt and not cutoff_warned and datetime.now() > cutoff_dt:
            cutoff_warned = True
            log(f"[escort] ⏰ 提醒：已到任务截止时间 {t0.get('deadline')}，{tid} 仍未归档")

        st = _sync(ws)
        t = st["tasks"][tid]

        # 新进度报告播报
        try:
            all_lines = rep_path.read_text(encoding="utf-8-sig", errors="replace").splitlines() if rep_path.exists() else []
        except OSError:
            all_lines = []
        if len(all_lines) < known_rep_lines:
            log(f"[escort] 提示：报告箱被重写（行数 {known_rep_lines}→{len(all_lines)}）")
            known_rep_lines = 0
            rep_since = time.time()
        if len(all_lines) > known_rep_lines:
            for ln in all_lines[known_rep_lines:]:
                try:
                    r = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if r.get("task") == tid:
                    stage = f" 阶段={r.get('stage')}" if r.get("stage") else ""
                    log(f"[escort] [进度] pct={r.get('pct')}{stage} :: {r.get('text', '')}")
            known_rep_lines = len(all_lines)
            rep_since = time.time()
            rep_stale_warned = False

        # 阻塞直接升级
        if t["status"] == "blocked":
            log(f"[escort] {tid} 已阻塞待人工（blocked）：{str(t.get('blocked_notes', ''))[:120]} → 不催返工，升级人工处理（rc=5）")
            return 5
        if t["status"] == "aborted":
            log(f"[escort] {tid} 已作废，护航退出")
            return 0
        if t["status"] == "collected":
            log(f"[escort] {tid} 已归档，护航结束")
            return 0

        # DONE 已交卷（且非 blocked）
        if t["status"] in ("done_pending_verify", "passed"):
            vrc = _escort_verify_and_collect(ws, tid)
            if vrc == 0:
                return 0
            if vrc == 5:
                return 5
            # 验收不过：走退回催办分支（下方与退回复核统一处理）
            st = load_state(ws)
            t = st["tasks"][tid]

        # 退回状态处理：指纹未变时，若刚发完退回，本轮不发重复催办；若对方回复了新卡片且 DONE 没变，催一次
        if t["status"] == "returned":
            try:
                ag_st = bridge.get_state("workbuddy")
            except Exception:
                ag_st = None
            if ag_st is not None and not ag_st.get("busy") and _wb_reply_ready(ag_st):
                cid = _wb_last_id(ag_st)
                if cid and cid != base_id:
                    base_id = cid
                    if nudges < args.max_nudges and (time.time() - last_nudge_at) >= 20:
                        nudges += 1
                        last_nudge_at = time.time()
                        n = int(t.get("attempts", 1))
                        rpath = str(_return_order_path(ws, tid, n))
                        log(f"[escort] WorkBuddy 回复了新卡片但 DONE 未变 → 提醒按退回单返工（第 {nudges}/{args.max_nudges} 次）")
                        _send_knock_text(ws, "workbuddy", _nudge_text(ws, t, "return", rpath))
            time.sleep(args.interval)
            continue

        # 普通进行中：查 WorkBuddy 卡片状态
        try:
            ag_st = bridge.get_state("workbuddy")
        except Exception as exc:
            log(f"[escort] 查询 WorkBuddy 状态失败（继续等下一轮）：{exc}")
            time.sleep(args.interval)
            continue

        busy = bool(ag_st.get("busy"))
        if busy and not prev_busy:
            # 空闲→忙跳变：重置报告停滞计时
            rep_since = time.time()
            rep_stale_warned = False
            page_changed_flag = False
            last_page_key = ag_st.get("len")
        prev_busy = busy

        # 卡住检测（页面/卡片 + 报告指纹）
        reps_now = _task_reports(ws, tid, "workbuddy")
        last_r = reps_now[-1] if reps_now else {}
        fp = _wb_sig(ag_st) + (len(reps_now), str(last_r.get("ts", "")), str(last_r.get("pct", "")), str(last_r.get("stage", "")))
        if fp != last_fp:
            last_fp = fp
            last_change_ts = time.time()
            stuck_warned = False
            if busy and last_page_key != ag_st.get("len"):
                page_changed_flag = True
                last_page_key = ag_st.get("len")
        elif busy and args.stuck_sec and (time.time() - last_change_ts) > args.stuck_sec and not stuck_warned:
            stuck_warned = True
            log(f"[escort] ⚠ 疑似卡住：busy 且页面/报告超过 {int(time.time() - last_change_ts)} 秒无变化（阈值 {args.stuck_sec}s）")
            if args.auto_stop and nudges < args.max_nudges:
                try:
                    bridge.stop_agent("workbuddy")
                except Exception as exc:
                    log(f"[escort] auto-stop 停止失败：{exc}")
                nudges += 1
                last_nudge_at = time.time()
                log(f"[escort] 已执行 auto-stop 并发送【续跑】（第 {nudges}/{args.max_nudges} 次）")
                _send_knock_text(ws, "workbuddy", _nudge_text(ws, t, "resume"))
                last_change_ts = time.time()

        # 报告停滞预警（只提示，绝不 auto-stop）
        if busy and args.report_stale_sec and not rep_stale_warned and (time.time() - rep_since) > args.report_stale_sec:
            rep_stale_warned = True
            log(f"[escort] ⚠ 报告停滞：本轮 busy 已 {int(time.time() - rep_since)} 秒无新报告（本轮 busy 期间页面{'曾有变化' if page_changed_flag else '无变化'}）")

        # 新回复结束但未交卷 → 催办
        if not busy and _wb_reply_ready(ag_st):
            cid = _wb_last_id(ag_st)
            if cid and cid != base_id:
                st2 = _sync(ws)
                t2 = st2["tasks"][tid]
                if t2["status"] in ("done_pending_verify", "passed"):
                    vrc = _escort_verify_and_collect(ws, tid)
                    if vrc == 0:
                        return 0
                    if vrc == 5:
                        return 5
                    t2 = load_state(ws)["tasks"][tid]
                if t2["status"] == "blocked":
                    log(f"[escort] {tid} DONE 报 blocked → 升级人工（rc=5）")
                    return 5
                base_id = cid
                if nudges >= args.max_nudges:
                    log(f"[escort] 已催办 {nudges} 次仍未见合格产物（DONE 状态={t2['status']}），停止自动催办（rc=4）")
                    return 4
                nudges += 1
                last_nudge_at = time.time()
                kind = "return" if t2["status"] == "returned" else "nudge"
                extra = str(_return_order_path(ws, tid, int(t2.get("attempts", 1)))) if kind == "return" else ""
                text = _nudge_text(ws, t2, kind, extra)
                ok = _send_knock_text(ws, "workbuddy", text)
                log(f"[escort] WorkBuddy 新回复结束但未交卷（标题：{str((ag_st.get('last') or {}).get('title', ''))[:30]}）→ 已发{'退回提醒' if kind == 'return' else '催办'}（第 {nudges}/{args.max_nudges} 次）：{'成功' if ok else '失败'}")

        time.sleep(args.interval)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_run_lock(ws: str) -> tuple[Path, str]:
    ldir = ws_root(ws) / "logs"
    ldir.mkdir(parents=True, exist_ok=True)
    lp = ldir / "run.lock"
    payload = json.dumps({"pid": os.getpid(), "started_at": now_str()}, ensure_ascii=False)
    for _ in range(30):
        try:
            fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            return lp, payload
        except FileExistsError:
            # 锁已存在：可能刚创建还在写，先重读几次
            raw = ""
            for _r in range(12):
                try:
                    raw = lp.read_text(encoding="utf-8").strip()
                except OSError:
                    raw = ""
                if raw:
                    try:
                        json.loads(raw)
                        break
                    except json.JSONDecodeError:
                        pass
                time.sleep(0.05)
            try:
                info = json.loads(raw) if raw else {}
                pid = int(info.get("pid", 0))
            except (json.JSONDecodeError, ValueError, TypeError):
                pid = 0
            if pid and pid != os.getpid() and _pid_alive(pid):
                raise DabError(f"已有另一个 run 在跑（pid={pid}，锁文件 {lp}）；如需重跑请先确认对方已结束或停止它")
            try:
                lp.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise DabError(f"无法回收过期 run.lock：{exc}") from exc
    raise DabError(f"获取 run.lock 超时：{lp}")


def _release_run_lock(lp: Path, payload: str) -> None:
    try:
        cur = lp.read_text(encoding="utf-8").strip()
    except OSError:
        return
    if cur == payload:
        try:
            lp.unlink()
        except OSError:
            pass


def _write_qs(ws: str, qs: dict) -> None:
    p = ws_root(ws) / "logs" / "queue_state.json"
    _atomic_write_text(p, json.dumps(qs, ensure_ascii=False, indent=2))


def cmd_run(args) -> int:
    """串行任务队列入口（外壳：抢 run.lock、处理 Ctrl-C 与未处理异常落 queue_state）。

    pause_reason="用户中断（Ctrl-C）" 后返回 130（--resume 可续跑；DONE 已写的任务不再 newchat/push）。"""
    try:
        lp, payload = _acquire_run_lock(args.ws)
    except DabError as exc:
        log(f"[run] {exc}")
        return 1
    try:
        return _run_body(args)
    except KeyboardInterrupt:
        log("\n[run] 收到 Ctrl-C 中断，正在收尾（queue_state.json 已记录 pending，可用 --resume 续跑）")
        try:
            qp = ws_root(args.ws) / "logs" / "queue_state.json"
            qs = json.loads(qp.read_text(encoding="utf-8")) if qp.exists() else {}
            qs["rc"] = 130
            qs["pause_reason"] = "用户中断（Ctrl-C）"
            qs.setdefault("paused_at", None)
            _write_qs(args.ws, qs)
        except Exception:
            pass
        return 130
    except Exception as exc:
        log(f"[run] 未处理异常：{exc}")
        try:
            qp = ws_root(args.ws) / "logs" / "queue_state.json"
            qs = json.loads(qp.read_text(encoding="utf-8")) if qp.exists() else {}
            qs["rc"] = 1
            qs["pause_reason"] = f"未处理异常：{exc}"
            _write_qs(args.ws, qs)
        except Exception:
            pass
        raise
    finally:
        _release_run_lock(lp, payload)


def _run_body(args) -> int:
    ws = args.ws
    ldir = ws_root(ws) / "logs"
    ldir.mkdir(parents=True, exist_ok=True)
    log_file = Path(args.log) if args.log else ldir / f"run_{datetime.now().strftime('%Y%m%d')}.log"

    # tee 到日志文件
    orig_log = globals()["log"]
    fh = open(log_file, "a", encoding="utf-8", newline="\n")

    def _tee(msg: str = ""):
        orig_log(msg)
        try:
            fh.write(str(msg) + "\n")
            fh.flush()
        except OSError:
            pass

    globals()["log"] = _tee

    cur_tid = None
    qs = {
        "run_id": datetime.now().strftime("%Y%m%d-%H%M%S"),
        "started_at": now_str(),
        "updated_at": now_str(),
        "planned": [],
        "done": [],
        "skipped_blocked": [],
        "skipped_returned": [],
        "pending": [],
        "paused_at": None,
        "pause_reason": "",
        "rc": None,
    }

    def _save_qs(rc, reason: str = "", paused_at: str | None = None):
        nonlocal cur_tid
        done_ids = [t for t in qs["planned"] if load_state(ws)["tasks"].get(t, {}).get("status") == "collected"]
        qs["done"] = done_ids
        qs["pending"] = [t for t in qs["planned"] if t not in done_ids and t not in qs["skipped_blocked"]]
        qs["paused_at"] = paused_at
        qs["pause_reason"] = reason
        qs["rc"] = rc
        qs["updated_at"] = now_str()
        try:
            _write_qs(ws, qs)
        except OSError as exc:
            orig_log(f"[run] 写 queue_state.json 失败：{exc}")

    try:
        orig_log(f"===== [run] 开始 {now_str()} 工作区={ws_root(ws)} =====")
        # 先同步一遍所有任务状态（P-2）
        _sync(ws)
        st = load_state(ws)

        if args.resume:
            qp = ldir / "queue_state.json"
            prev = json.loads(qp.read_text(encoding="utf-8")) if qp.exists() else {}
            prev_rc = prev.get("rc")
            skipped_ret = list(prev.get("skipped_returned", []))
            pending_prev = [t for t in prev.get("pending", []) if t in st["tasks"] and st["tasks"][t]["status"] != "collected"]
            missing = [t for t in prev.get("pending", []) if t not in st["tasks"]]
            if missing:
                orig_log(f"[run] --resume 忽略了 state 中不存在的任务：{', '.join(missing)}")
            if not pending_prev and prev.get("skipped_blocked") and prev_rc == 5:
                cur = st["tasks"][prev["skipped_blocked"][0]]
                orig_log(f"[run] --resume 发现仍有已阻塞任务 {prev['skipped_blocked']}（如 {prev['skipped_blocked'][0]}：{cur.get('blocked_notes', '')}），需人工处理，返回 5")
                qs["skipped_blocked"] = list(prev.get("skipped_blocked", []))
                _save_qs(5, "仍有已阻塞任务待人工处理")
                return 5
            if not pending_prev and not skipped_ret:
                orig_log("[run] 没有待续跑任务")
                _save_qs(0, "没有待续跑任务")
                return 0
            candidates = list(dict.fromkeys(pending_prev + (skipped_ret if prev_rc in (0, 2) or not pending_prev else [])))
            if not pending_prev and skipped_ret:
                orig_log(f"[run] --resume 重新检查已退回任务：{', '.join(skipped_ret)}")
        elif args.tasks:
            candidates = [x.strip() for x in args.tasks.split(",") if x.strip()]
        else:
            candidates = sorted(st["tasks"].keys())

        # 过滤非 workbuddy 或已归档/作废的任务
        ordered = []
        for t in candidates:
            tt = st["tasks"].get(t)
            if not tt:
                orig_log(f"[run] 跳过不存在的任务 {t}")
                continue
            if tt.get("to") != "workbuddy":
                orig_log(f"[run] 跳过非 WorkBuddy 任务 {t}（执行方 {tt.get('to')} 已剔除）")
                continue
            if tt["status"] == "collected":
                orig_log(f"[run] 跳过已归档任务 {t}")
                continue
            if tt["status"] == "aborted":
                orig_log(f"[run] 跳过已作废任务 {t}")
                continue
            ordered.append(t)

        # 分类：blocked、returned、done_pending_verify、普通待跑
        planned = []
        skipped_blocked = []
        skipped_returned = []
        for t in ordered:
            st_t = _sync(ws)["tasks"][t]
            st_v = st_t["status"]
            if st_v == "blocked":
                if args.tasks:
                    planned.append(t)
                else:
                    skipped_blocked.append(t)
                    orig_log(f"[run] 默认队列跳过已阻塞任务 {t}（blocked）；如需重试请用 --tasks {t} 点名")
            elif st_v == "returned":
                if args.tasks:
                    planned.append(t)
                else:
                    skipped_returned.append(t)
                    orig_log(f"[run] 默认队列跳过「已退回待返工且 DONE 未重写」任务 {t}（不重开会话、不重推）")
            elif st_v in ("done_pending_verify", "passed"):
                planned.append(t)
            else:
                planned.append(t)

        qs["planned"] = planned
        qs["skipped_blocked"] = skipped_blocked
        qs["skipped_returned"] = skipped_returned

        if not planned:
            if skipped_blocked:
                _save_qs(5, "队列中只有已阻塞待人工任务，需人工处理")
                orig_log(f"===== [run] 结束：没有可自动执行的任务（跳过 blocked：{', '.join(skipped_blocked)}），退出码 5 =====")
                return 5
            if skipped_returned:
                _save_qs(2, "队列中只剩已退回待返工任务（DONE 未重写），等对方返工后 --resume")
                orig_log(f"===== [run] 结束：只剩已退回待返工任务（{', '.join(skipped_returned)}），退出码 2 =====")
                return 2
            _save_qs(0, "队列为空或全部已归档")
            orig_log("===== [run] 结束：队列为空或全部已归档，退出码 0 =====")
            return 0

        bridge = _load_bridge()
        total = len(planned)
        for idx, tid in enumerate(planned, 1):
            cur_tid = tid
            st_t = _sync(ws)["tasks"][tid]
            st_v = st_t["status"]
            if st_v == "collected":
                orig_log(f"[run] ({idx}/{total}) {tid} 已归档 → 直接算完成")
                continue

            need_push = st_v not in ("done_pending_verify", "passed", "returned")
            if st_v == "returned":
                orig_log(f"[run] ({idx}/{total}) {tid} 已退回待返工 → 不 newchat、不重推，直接 escort 等它返工")
            elif st_v in ("done_pending_verify", "passed"):
                orig_log(f"[run] ({idx}/{total}) {tid} 已交卷待验收 → 不重推，直接 escort 验收归档")

            if need_push:
                if not args.no_newchat:
                    try:
                        bridge.newchat("workbuddy")
                    except Exception as exc:
                        orig_log(f"[run] newchat 提示：{exc}（继续尝试推送）")
                # push，遇忙等
                push_deadline = time.time() + args.idle_wait
                while True:
                    pa = argparse.Namespace(ws=ws, tid=tid, live=True, force=False, quiet=True)
                    prc = cmd_push(pa)
                    if prc == 0:
                        break
                    if prc in (3, 8) and time.time() < push_deadline:
                        reason_wait = "对方忙" if prc == 3 else "无法确认对方忙闲（CDP 异常）"
                        orig_log(f"[run] {reason_wait}，10 秒后重试推送 {tid}…")
                        time.sleep(10)
                        continue
                    pause_reason = ("对方忙超时" if prc == 3 else ("无法确认对方忙闲超时（CDP 异常）" if prc == 8 else f"push 返回 {prc}"))
                    _save_qs(2, pause_reason, paused_at=tid)
                    orig_log(f"===== [run] 队列暂停于 {tid}（{pause_reason}），退出码 2；处理后可 --resume 续跑 =====")
                    return 2

            erc = cmd_escort(argparse.Namespace(
                ws=ws, tid=tid, timeout=args.timeout, interval=args.interval,
                max_nudges=args.max_nudges, stuck_sec=args.stuck_sec, auto_stop=args.auto_stop,
                report_stale_sec=args.report_stale_sec,
            ))
            st_after = load_state(ws)["tasks"][tid]
            if erc == 0 and st_after["status"] in ("collected", "passed"):
                if st_after["status"] == "passed":
                    try:
                        cmd_collect(argparse.Namespace(ws=ws, tid=tid))
                    except DabError as exc:
                        orig_log(f"[run] 补归档失败：{exc}")
                st_after = load_state(ws)["tasks"][tid]
            if erc == 0 and st_after["status"] == "collected":
                orig_log(f"[run] {tid} 完成（{idx}/{total}）")
                continue
            if erc == 0 and st_after["status"] not in ("collected", "passed"):
                erc = 6
                reason = f"escort 返回 0 但任务状态为 {st_after['status']}（被作废或未归档）"
            else:
                reason = {5: "对方报 blocked（已阻塞待人工）", 4: "催办次数用完仍无合格产物", 2: "任务超时", 6: "任务未正常归档"}.get(erc, f"escort 返回 {erc}")
            _save_qs(erc, reason, paused_at=tid)
            orig_log(f"===== [run] 结束：完成 {len(qs['done'])}/{total}；队列暂停于 {tid}（{reason}）；退出码 {erc} =====")
            return erc

        _save_qs(0, "全部完成")
        orig_log(f"===== [run] 结束：完成 {len(qs['done'])}/{total}（{', '.join(qs['done'])}）；未完成：无；退出码 0 =====")
        return 0
    finally:
        globals()["log"] = orig_log
        fh.close()


def read_map(path: Path, key_col: str, val_col: str) -> dict[str, str]:
    header, rows = _read_csv_rows(path)
    if key_col not in header or val_col not in header:
        raise DabError(f"{path.name} 缺少比对所需列 {key_col}/{val_col}（实际表头 {header}）")
    return {r[key_col]: r.get(val_col, "") for r in rows}


def cmd_compare(args) -> int:
    base = ws_root(args.ws) / "shared"
    dir_a = base / args.tidA
    dir_b = base / args.tidB
    if not dir_a.exists() or not dir_b.exists():
        raise DabError(f"比对要求两个任务都已归档（shared/\u003ctid\u003e 存在）：{args.tidA} exists={dir_a.exists()}，{args.tidB} exists={dir_b.exists()}")

    def _find_csv(d: Path) -> Path:
        m = d / "manifest.json"
        if m.exists():
            mf = json.loads(m.read_text(encoding="utf-8"))
            for f in mf.get("files", []):
                fn = f.get("file", "") if isinstance(f, dict) else str(f)
                if fn.lower().endswith(".csv"):
                    return d / fn
        for p in sorted(d.glob("*.csv")):
            return p
        raise DabError(f"归档目录里没找到 CSV：{d}")

    pa, pb = _find_csv(dir_a), _find_csv(dir_b)
    try:
        ma = read_map(pa, args.key, args.value)
        mb = read_map(pb, args.key, args.value)
    except (UnicodeDecodeError, csv.Error) as exc:
        raise DabError(f"比对读取 CSV 失败（编码/格式）：{exc}") from exc

    keys = sorted(set(ma) | set(mb))
    out_dir = base / f"对比_{args.tidA}_{args.tidB}"
    out_dir.mkdir(parents=True, exist_ok=True)

    all_rows = []
    diff_rows = []
    big_rows = []
    both_n = 0
    diff_n = 0
    for k in keys:
        va = ma.get(k, "")
        vb = mb.get(k, "")
        missing_a = k not in ma
        missing_b = k not in mb
        dtxt = ""
        try:
            diff = abs(float(va) - float(vb)) if (va != "" and vb != "") else None
            dtxt = f"{diff:g}" if diff is not None else ""
        except ValueError:
            diff = None
            dtxt = "非数值"
        over = diff is not None and diff >= args.threshold
        row = {"key": k, "A": va, "B": vb, "diff": dtxt, "A缺失": "是" if missing_a else "", "B缺失": "是" if missing_b else "", "达阈值": "是" if over else ""}
        all_rows.append(row)
        if missing_a or missing_b or va != vb:
            diff_rows.append(row)
        if over or missing_a or missing_b:
            big_rows.append(row)
        if not missing_a and not missing_b:
            both_n += 1
            if va != vb:
                diff_n += 1

    cols = ["key", "A", "B", "diff", "A缺失", "B缺失", "达阈值"]
    for name, rows in ("分歧清单.csv", diff_rows), (f"差值超阈值清单_≥{args.threshold:g}.csv", big_rows), ("全部比对.csv", all_rows):
        with open(out_dir / name, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)

    same_n = both_n - diff_n
    rate = (same_n / both_n * 100) if both_n else 0.0
    lines = [
        f"# 双评比对报告：{args.tidA} vs {args.tidB}",
        "",
        f"- 生成时间：{now_str()}",
        f"- 比对键：`{args.key}`；分值列：`{args.value}`；达阈值标准：差值 ≥ {args.threshold:g} 或一方缺失",
        "",
        "## 总览",
        "",
        f"- A 共 {len(ma)} 条，B 共 {len(mb)} 条；两边都有 {both_n} 条",
        f"- 完全同分 {same_n} 条，存在差异 {diff_n} 条（同分率 {rate:.2f}%）",
        f"- 仅一方有的主键：A 独有 {sum(1 for k in keys if k not in mb)} 条，B 独有 {sum(1 for k in keys if k not in ma)} 条",
        f"- **达阈值（差值 ≥ {args.threshold:g} 或一方缺失）共 {len(big_rows)} 条**，需老师终裁",
        "",
        "## 达阈值清单",
        "",
        f"| {args.key} | A（{args.tidA}） | B（{args.tidB}） | 差值 | 备注 |",
        "|---|---|---|---|---|",
    ]
    for r in big_rows[:200]:
        note = "；".join(x for x in ("A缺失" if r["A缺失"] else "", "B缺失" if r["B缺失"] else "") if x)
        lines.append(f"| {r['key']} | {r['A']} | {r['B']} | {r['diff']} | {note or '超阈值'} |")
    if len(big_rows) > 200:
        lines.append(f"\n（仅展示前 200 条，全部见 CSV 清单）")
    (out_dir / "比对报告.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    log(f"[compare] A={len(ma)} 条，B={len(mb)} 条；同分率 {rate:.2f}%（{same_n}/{both_n}）；达阈值 {len(big_rows)} 条")
    log(f"[compare] 报告：{out_dir / '比对报告.md'}")
    log(f"[compare] 分歧清单：{out_dir / '分歧清单.csv'}")
    log_event(args.ws, "compare", f"比对 {args.tidA} vs {args.tidB}：同分率 {rate:.2f}%，达阈值 {len(big_rows)} 条")
    return 4 if big_rows else 0


def cmd_doctor(args) -> int:
    log("===== dab.py doctor 环境自检 =====")
    log(f"Python: {sys.version.split()[0]} ({sys.executable})")
    bridge = _load_bridge()
    log(f"bridge.py: {bridge.__file__}")
    res = bridge.check("workbuddy")
    log(f"WorkBuddy 通道（bridge.check）: ready={res.get('ready')} stage={res.get('stage')} msg={res.get('msg') or res.get('detail') or ''}")
    if res.get("ready"):
        return 0
    log("提示：WorkBuddy 通道未就绪。若是 WorkBuddy 5.14.2+，请确认通过本工具拉起（会自动注入 NODE_ENV=development 与 WORKBUDDY_REMOTE_DEBUGGING_PORT=9223）。")
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dab.py", description="双智能体协同调度器（仅支持 WorkBuddy，已剔除 Loomy）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("init", help="建工作区")
    sp.add_argument("ws")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("send", help="发任务卡 + 派工单")
    sp.add_argument("ws")
    sp.add_argument("--to", required=True, choices=["workbuddy"])
    sp.add_argument("--title", required=True)
    sp.add_argument("--brief", required=True, help="任务说明文本或 markdown 文件路径")
    sp.add_argument("--columns", required=True, help="逗号分隔表头，如 密号,得分")
    sp.add_argument("--key", required=True, help="主键列名")
    sp.add_argument("--min-rows", type=int, default=1)
    sp.add_argument("--out", default="", help="结果 CSV 文件名（默认 \u003ctid\u003e_out.csv）")
    sp.add_argument("--deadline-min", type=int, default=240)
    sp.set_defaults(fn=cmd_send)

    sp = sub.add_parser("push", help="敲门：把派工单发给 WorkBuddy")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.add_argument("--live", action="store_true")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--quiet", action="store_true")
    sp.set_defaults(fn=cmd_push)

    sp = sub.add_parser("ack", help="标记已接单")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.set_defaults(fn=cmd_ack)

    sp = sub.add_parser("abort", help="作废任务")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.add_argument("--reason", default="")
    sp.set_defaults(fn=cmd_abort)

    sp = sub.add_parser("revise", help="中途改目标：作废旧任务+建新卡+可选停手/推送")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.add_argument("--brief", required=True)
    sp.add_argument("--title", default="")
    sp.add_argument("--reason", default="")
    sp.add_argument("--columns", default="")
    sp.add_argument("--key", default="")
    sp.add_argument("--min-rows", type=int, default=None)
    sp.add_argument("--deadline-min", type=int, default=None)
    sp.add_argument("--stop", action="store_true")
    sp.add_argument("--live", action="store_true")
    sp.set_defaults(fn=cmd_revise)

    sp = sub.add_parser("status", help="任务看板")
    sp.add_argument("ws")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("wait", help="等 DONE 文件")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.add_argument("--timeout", type=int, default=1800)
    sp.add_argument("--interval", type=float, default=10.0)
    sp.add_argument("--auto", action="store_true")
    sp.set_defaults(fn=cmd_wait)

    sp = sub.add_parser("escort", help="自动护航（仅 WorkBuddy）：盯回复→自动验收/催办/升级 blocked")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.add_argument("--timeout", type=int, default=DEFAULT_DONE_TIMEOUT)
    sp.add_argument("--interval", type=float, default=2.0)
    sp.add_argument("--max-nudges", type=int, default=2)
    sp.add_argument("--stuck-sec", type=int, default=300)
    sp.add_argument("--auto-stop", action="store_true")
    sp.add_argument("--report-stale-sec", type=int, default=180)
    sp.set_defaults(fn=cmd_escort)

    sp = sub.add_parser("verify", help="验收闸门")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.set_defaults(fn=cmd_verify)

    sp = sub.add_parser("collect", help="归档（原子暂存+编码统一）")
    sp.add_argument("ws")
    sp.add_argument("tid")
    sp.set_defaults(fn=cmd_collect)

    sp = sub.add_parser("run", help="串行任务队列：逐个 newchat → push → escort（仅 WorkBuddy）")
    sp.add_argument("ws")
    sp.add_argument("--tasks", default="")
    sp.add_argument("--timeout", type=int, default=1800)
    sp.add_argument("--interval", type=float, default=2.0)
    sp.add_argument("--max-nudges", type=int, default=2)
    sp.add_argument("--stuck-sec", type=int, default=300)
    sp.add_argument("--auto-stop", action="store_true")
    sp.add_argument("--report-stale-sec", type=int, default=180)
    sp.add_argument("--no-newchat", action="store_true")
    sp.add_argument("--idle-wait", type=int, default=300)
    sp.add_argument("--resume", action="store_true")
    sp.add_argument("--log", default="")
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("compare", help="双评比对（两份已归档结果）")
    sp.add_argument("ws")
    sp.add_argument("tidA")
    sp.add_argument("tidB")
    sp.add_argument("--key", required=True)
    sp.add_argument("--value", required=True)
    sp.add_argument("--threshold", type=float, default=2.0)
    sp.set_defaults(fn=cmd_compare)

    sp = sub.add_parser("doctor", help="环境自检（走 bridge.check 真实探测）")
    sp.set_defaults(fn=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except DabError as exc:
        log(f"[错误] {exc}")
        return 1
    except KeyboardInterrupt:
        log("\n[中断] 用户中断（Ctrl-C）")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())