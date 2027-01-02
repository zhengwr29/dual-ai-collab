#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sub.py —— wb-lead-collab 副手侧命令（豆包执行方用）。

豆包作为执行方在本机跑这些命令与主控（WorkBuddy）协同：
  check   查收主控消息（to_doubao：assign/answer/stop/note…；默认只读，--ack 写回执）
  report  写进度报告（等价于往 <ws>/报告箱/report.jsonl 追加一行 JSON）
  say     报风险/卡点/完成/知会（risk|blocked|done|note|ping → to_workbuddy）
  ask     向主控提问并阻塞等答（每任务最多 5 次；超时按 --default 继续）
  answer  答复主控的 ask（→ to_workbuddy）
  notify  通知主控 note/close（→ to_workbuddy；stop 只主控可写）
  done    写 DONE 完成标记（可选便利命令；按任务卡格式自写 JSON 也可以）

纯标准库；Python 3.9+。返回码：0 成功/已答/按默认继续；1 参数错/限额/重复；
2 等待超时（--on-timeout blocked 时为 3 且写 blocked DONE）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

import msgbox  # noqa: E402  角色反转版消息箱库（同目录）

try:
    from version import VERSION_LINE  # noqa: E402
except Exception:  # pragma: no cover
    VERSION_LINE = "wb-lead-collab (sub)"

SUB_AGENT = "doubao"      # 本脚本的身份（执行方）
LEAD_AGENT = "workbuddy"  # 主控
REPORT_STAGES = ("read", "parse", "write", "verify", "done")


class SubError(Exception):
    pass


def ws_root(ws: str) -> Path:
    return Path(ws).expanduser().resolve()


def report_file(ws) -> Path:
    return Path(ws) / "报告箱" / "report.jsonl"


def _need_state(ws) -> None:
    if not (ws_root(ws) / "state.json").exists():
        raise SubError(f"工作区未初始化：{ws}（主控应先 wlb.py init）")


# ----------------------------------------------------------------------------- report
def cmd_report(a) -> int:
    ws = ws_root(a.ws)
    _need_state(ws)
    pct_raw = str(a.pct).strip()
    if not pct_raw.lstrip("-").isdigit():
        raise SubError(f"--pct 必须是整数，收到 {a.pct!r}")
    pct = int(pct_raw)
    warned = False
    if not (0 <= pct <= 100):
        pct = max(0, min(100, pct))
        warned = True
    if a.stage not in REPORT_STAGES:
        raise SubError(f"--stage 只认 {'|'.join(REPORT_STAGES)}，收到 {a.stage!r}")
    entry = {"rid": uuid.uuid4().hex[:12], "agent": SUB_AGENT, "task": a.task, "pct": pct, "stage": a.stage,
             "text": a.text, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    p = report_file(ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
    print(f"[report] 已写：pct={pct} stage={a.stage}" + ("（越界已夹取并 WARNING）" if warned else ""))
    print(f"  文件：{p}")
    return 0


# ----------------------------------------------------------------------------- say
def cmd_say(a) -> int:
    ws = ws_root(a.ws)
    _need_state(ws)
    if a.type not in msgbox.DB_TYPES:
        raise SubError(f"执行方（豆包）可写类型：{'/'.join(msgbox.DB_TYPES)}；收到 {a.type!r}")
    msg = msgbox.make_msg(SUB_AGENT, a.task, a.type, a.text, urgency=a.urgency)
    res = msgbox.append(ws, msg)
    if res.get("duplicate"):
        print(f"[say] {a.type} 10 分钟内相同消息已存在（{res['msg'].get('id')}）→ 幂等跳过，未重复写入")
        return 0
    print(f"[say] {a.type} 已写入 to_workbuddy（{res['msg'].get('id')}）")
    if res.get("truncated"):
        print("  （正文超 2KB 已按 UTF-8 字节截断）")
    return 0


# ----------------------------------------------------------------------------- check
def cmd_check(a) -> int:
    ws = ws_root(a.ws)
    _need_state(ws)
    items = msgbox.unread(ws, "to_doubao", task=a.task or "",
                          allow_other_task=bool(a.allow_other_task), audit_cross=True)
    if a.ack:
        for m in items:
            msgbox.write_receipt(ws, SUB_AGENT, m, text="执行方已读")
        cur = msgbox.advance_cursor(ws, SUB_AGENT)
        if cur.get("blocked_by"):
            print(f"[check] WARNING：游标被未处理消息挡住：{cur['blocked_by']}")
    if a.json:
        print(json.dumps({"ws": str(ws), "unread": items,
                          "digest": msgbox.digest(ws, a.task or "")}, ensure_ascii=False, indent=1))
        return 0
    if not items:
        print("[check] 没有未处理消息（主控→执行方方向）。")
        return 0
    print(f"[check] 未处理 {len(items)} 条：")
    for m in items:
        print(f"  {m.get('id')}  {m.get('type')}  task={m.get('task')}  {str(m.get('text', ''))[:80]}")
    if not a.ack:
        print("  （未写回执；--ack 才写 receipt 并推进游标）")
    return 0


# ----------------------------------------------------------------------------- ask
def _write_blocked_done(ws, tid: str, ask_text: str, ask_id: str) -> Path:
    ws = ws_root(ws)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8-sig"))
    t = st["tasks"][tid]
    done_p = ws / t["done_file"]
    # 已有 ok/blocked 的 DONE 不覆盖（按 dual-ai-collab 同款约定）
    if done_p.exists() and _done_status(done_p) in ("ok", "blocked"):
        return done_p
    payload = {"task": tid, "agent": SUB_AGENT, "status": "blocked", "rows": None,
               "notes": f"提问超时未获答复，已阻塞待人工：{ask_text}", "ask_id": ask_id, "ask_text": ask_text}
    done_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return done_p


def _done_status(p: Path) -> str:
    try:
        return str(json.loads(p.read_text(encoding="utf-8-sig")).get("status", "")).lower()
    except Exception:  # noqa: BLE001
        return ""


def cmd_ask(a) -> int:
    ws = ws_root(a.ws)
    _need_state(ws)
    if a.text.strip() == "":
        raise SubError("--text 不能为空")
    timeout = a.timeout
    if not math.isfinite(timeout) or timeout <= 0:
        raise SubError(f"--timeout 必须是正的有限数，收到 {a.timeout!r}")
    if timeout > 600:
        raise SubError("--timeout 硬上限 600 秒")
    n = msgbox.ask_count(ws, a.task, from_agent=SUB_AGENT)
    if n >= msgbox.ASK_LIMIT_PER_TASK:
        raise SubError(f"任务 {a.task} 提问已达上限（{msgbox.ASK_LIMIT_PER_TASK} 次，含已答与超时）")
    options = [x for x in (a.options or "").split("|") if x] or []
    seen = []
    for x in options:
        if x not in seen:
            seen.append(x)
    msg = msgbox.make_msg(SUB_AGENT, a.task, "ask", a.text, options=seen, default=a.default or "",
                          urgency="urgent" if a.urgency == "urgent" else "normal")
    res = msgbox.append(ws, msg)
    ask_id = str(res["msg"].get("id"))
    audit_m = msgbox.audit(ws, event="ask_sent", msg_id=ask_id, task=a.task)
    print(f"[ask] 已提问 {ask_id}（每任务第 {n + 1}/{msgbox.ASK_LIMIT_PER_TASK} 次），等待主控答复（timeout={timeout:g}s）…", file=sys.stderr)
    deadline = time.time() + timeout
    while time.time() < deadline:
        ans = msgbox.find_answer(ws, ask_id)
        if ans:
            # 推进豆包游标（自己的提问已处理）
            try:
                msgbox.write_receipt(ws, SUB_AGENT, ans, text="已收到答复")
            except Exception:  # noqa: BLE001
                pass
            print(json.dumps({"ask_id": ask_id, "answered": True, "used_default": False,
                              "answer_text": str(ans.get("text", ""))}, ensure_ascii=False))
            return 0
        if msgbox.find_close(ws, ask_id):
            print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": False,
                              "closed": True, "answer_text": ""}, ensure_ascii=False))
            return 0
        time.sleep(1.0)
    # 超时
    tm = msgbox.make_msg(SUB_AGENT, a.task, "timeout", f"ask {ask_id} 超时未答", reply_to=ask_id, urgency="urgent")
    msgbox.append_quiet(ws, tm)
    if a.on_timeout == "blocked":
        p = _write_blocked_done(ws, a.task, a.text, ask_id)
        print(f"[ask] 超时且 --on-timeout blocked：已写 blocked DONE {p}", file=sys.stderr)
        print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": False, "blocked": True}, ensure_ascii=False))
        return 3
    print(json.dumps({"ask_id": ask_id, "answered": False, "used_default": True,
                      "answer_text": a.default or ""}, ensure_ascii=False))
    return 0


# ----------------------------------------------------------------------------- answer / notify（答复主控提问、通知主控）
def cmd_answer(a) -> int:
    """执行方答复主控发来的 ask（to_doubao 中的 ask → 写 answer 到 to_workbuddy）。"""
    ws = ws_root(a.ws)
    _need_state(ws)
    mid = str(getattr(a, "msg_id", "") or "").strip()
    text = str(getattr(a, "text", "") or "").strip()
    if not mid or not text:
        raise SubError("answer 需要 <msg_id> 和非空答复文本")
    if not msgbox.box_exists(ws):
        print(f"[answer] 无消息箱，找不到 {mid}")
        return 1
    target = msgbox.find_by_id(ws, "to_doubao", mid)
    if target is None or target.get("from") != LEAD_AGENT:
        print(f"[answer] 找不到主控发来的消息 {mid}（to_doubao）")
        return 1
    if target.get("type") != "ask":
        print(f"[answer] 目标 {mid} 类型为 {target.get('type')}，仅可答复 ask → 拒绝（rc=1）")
        return 1
    if msgbox.find_close(ws, mid) is not None:
        print(f"[answer] 消息 {mid} 已关闭（close），不能再答复 → 拒绝（rc=1）")
        return 1
    old = msgbox.find_answer(ws, mid)
    if old is not None:
        print(f"[answer] 警告：{mid} 已答过（answer {old.get('id')}）→ 不重复追加（rc=1）")
        return 1
    res = msgbox.append(ws, msgbox.make_msg(SUB_AGENT, str(target.get("task", "")), "answer", text,
                                            reply_to=mid, urgency=str(getattr(a, "urgency", "normal"))))
    if res.get("duplicate"):
        print(f"[answer] 警告：{mid} 已答过（并发幂等命中）→ 不重复追加（rc=1）")
        return 1
    amsg = res["msg"]
    msgbox.audit(ws, "answer", cmd="sub-answer", reply_to=mid, msg_id=amsg.get("id", ""),
                 task=target.get("task", ""))
    try:
        msgbox.advance_cursor(ws, SUB_AGENT)
    except Exception:  # noqa: BLE001
        pass
    print(f"[answer] 已写入答复 {amsg.get('id')}（reply_to {mid}，task={target.get('task', '')}）→ to_workbuddy")
    return 0


def cmd_notify(a) -> int:
    """执行方通知主控（stop/note/close → to_workbuddy）。"""
    ws = ws_root(a.ws)
    _need_state(ws)
    tid = str(getattr(a, "task", "") or "").strip()
    mtype = str(getattr(a, "type", "") or "").strip().lower()
    text = str(getattr(a, "text", "") or "").strip()
    urg = str(getattr(a, "urgency", "normal") or "normal").strip().lower()
    if not tid or not text:
        raise SubError("notify 需要 --task 和非空 --text")
    if mtype not in ("note", "close"):
        raise SubError("notify --type 只能是 note / close（stop 是主控叫停指令；要表达停下请用 note 或 blocked）")
    if urg not in msgbox.URGENCY:
        raise SubError(f"--urgency 只能是 {' / '.join(msgbox.URGENCY)}")
    reply_to = str(getattr(a, "reply_to", "") or "").strip()
    if mtype == "close":
        if not reply_to:
            cand = [m for m in msgbox.all_msgs(ws, "to_doubao")
                    if m.get("from") == LEAD_AGENT and m.get("type") == "ask"
                    and m.get("task") == tid
                    and not any(msgbox.has_reply(ws, str(m.get("id")), rt)
                                for rt in ("answer", "close", "timeout"))]
            if not cand:
                raise SubError(f"任务 {tid} 没有未关闭的 ask 可关（可用 --reply-to 指定）")
            reply_to = str(cand[-1].get("id", ""))
        t0 = msgbox.find_by_id(ws, "to_doubao", reply_to)
        if not t0 or t0.get("from") != LEAD_AGENT or t0.get("type") != "ask":
            raise SubError(f"close 目标 {reply_to} 不存在或不是主控发出的 ask")
        if str(t0.get("task", "")) != tid:
            raise SubError(f"close 目标属于任务 {t0.get('task')}，与 --task {tid} 不一致")
        if msgbox.has_reply(ws, reply_to, "close"):
            raise SubError(f"ask {reply_to} 已关闭")
    res = msgbox.append(ws, msgbox.make_msg(SUB_AGENT, tid, mtype, text, reply_to=reply_to, urgency=urg),
                        force=bool(getattr(a, "force", False)))
    if res.get("duplicate"):
        print(f"[notify] 10 分钟内相同通知已存在（{res['msg'].get('id')}）→ 幂等跳过（确需重发加 --force）")
        return 0
    msgbox.audit(ws, "notify", cmd="sub-notify", type=mtype, reply_to=reply_to, task=tid)
    print(f"[notify] {mtype} 已写入 to_workbuddy（{res['msg'].get('id')}）"
          + (f" reply_to={reply_to}" if reply_to else ""))
    return 0


# ----------------------------------------------------------------------------- done（便利命令）
def cmd_done(a) -> int:
    ws = ws_root(a.ws)
    _need_state(ws)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8-sig"))
    if a.task not in st.get("tasks", {}):
        raise SubError(f"找不到任务 {a.task}")
    t = st["tasks"][a.task]
    done_p = ws_root(ws) / t["done_file"]
    payload = {"task": a.task, "agent": SUB_AGENT, "status": "ok" if not a.blocked else "blocked",
               "rows": a.rows, "notes": a.notes or ""}
    done_p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(f"[done] 已写完成标记：{done_p}")
    print(f"  （status={'blocked' if a.blocked else 'ok'} rows={a.rows}）主控 wait/escort 会自动验收")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sub.py", description="wb-lead-collab 副手侧（豆包执行方）命令")
    ap.add_argument("--version", action="version", version=VERSION_LINE)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("report", help="写进度报告（pct 0-100 整数）")
    p.add_argument("ws")
    p.add_argument("task")
    p.add_argument("--pct", required=True)
    p.add_argument("--stage", required=True, choices=list(REPORT_STAGES))
    p.add_argument("--text", default="")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("say", help="报风险/卡点/知会（risk|blocked|done|note|ping）")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--type", required=True, choices=["risk", "blocked", "done", "note", "ping"])
    p.add_argument("--text", required=True)
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.set_defaults(fn=cmd_say)

    p = sub.add_parser("check", help="查收主控消息（默认只读）")
    p.add_argument("ws")
    p.add_argument("--task", default="")
    p.add_argument("--json", action="store_true")
    p.add_argument("--ack", action="store_true")
    p.add_argument("--allow-other-task", action="store_true")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("ask", help="向主控提问并阻塞等答")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--options", default="", help="选项，竖线分隔：A|B")
    p.add_argument("--default", default="", help="超时默认值（实质必填，除非 --on-timeout blocked）")
    p.add_argument("--timeout", type=float, default=90)
    p.add_argument("--on-timeout", choices=["continue", "blocked"], default="continue")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("answer", help="答复主控的 ask（写 answer 到 to_workbuddy）")
    p.add_argument("ws")
    p.add_argument("msg_id")
    p.add_argument("text")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.set_defaults(fn=cmd_answer)

    p = sub.add_parser("notify", help="通知主控（stop/note/close → to_workbuddy）")
    p.add_argument("ws")
    p.add_argument("--task", required=True)
    p.add_argument("--type", required=True, choices=["stop", "note", "close"])
    p.add_argument("--text", required=True)
    p.add_argument("--reply-to", default="", dest="reply_to")
    p.add_argument("--urgency", default="normal", choices=["info", "normal", "urgent"])
    p.add_argument("--force", action="store_true", help="绕过 10 分钟内容指纹去重")
    p.set_defaults(fn=cmd_notify)

    p = sub.add_parser("done", help="写 DONE 完成标记（便利命令）")
    p.add_argument("ws")
    p.add_argument("task")
    p.add_argument("--rows", type=int, default=None, help="csv 数据行数 / text 非空行数")
    p.add_argument("--notes", default="")
    p.add_argument("--blocked", action="store_true", help="标记为 blocked（做不了）")
    p.set_defaults(fn=cmd_done)

    a = ap.parse_args(argv)
    try:
        return int(a.fn(a))
    except SubError as e:
        print(f"[sub] 错误：{e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[sub] 用户中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
