#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.1.x 离线测试：双向消息箱（方案 v2 §7 验收 8 条 + 衔接/版本/文档 + v6.1.1 会签修复回归）。

  A. 消息箱基础：自动建目录/字段 schema/id 唯一/2KB 截断/同 id 幂等/写失败 rc=2/ask 写失败降级
  B. 衔接自动记账：send→assign、push --live→assign（去重/补记）、abort→stop
  C. check / check --ack / 游标推进 / receipt 折叠 / inbox 默认只读 / --ack / --new
  D. say / notify / --live 统一（state 任务 chat 优先、缺 chat rc=3、错 chat 原子闸 fail-closed、
     --allow-any-chat WARNING、answer --live 失败不回滚文件已答、统一前缀）
  E. ask 闭环：ask→answer、重复 answer rc=1、多条 answer 只认第一条、迟到 answer、
     小 timeout 不挂起（默认值/continue/blocked）、blocked DONE、第 6 次拒绝、参数校验
  F. 错 task 拒收（inbox/check/answer）+ --allow-other-task 必记 audit
  G. 旧工作区无消息箱：读类返回空 rc=0 且不建目录；写类自动建目录；读/写失败码
  H. 游标损坏重置 / offset 越界 / 非行边界 / 轮转后 .1+活动文件回复匹配 / 游标只对活动文件
  I. 衔接：board 消息箱提示行（只读）、wait 待回 ask 提示（不改 rc）、escort --inbox 开关
  J. 版本 6.1.1 / 文档（SKILL ≤8KB 含新命令词）/ run_all_tests.ps1 登记新套件 / v6.0.1 预检语义
  K. v6.1.1 会签修复回归（D1–D8 / S1–S5，38 项）

跑法：python -X utf8 tests\\test_v6_1_offline.py
"""
import argparse
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
SKILL_DIR = BASE.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(TESTS))
import bridge  # noqa: E402
import dab  # noqa: E402
import msgbox  # noqa: E402
import version  # noqa: E402
import test_v4_offline as T  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def cap(fn, *args, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = fn(*args, **kw)
    return rc, buf.getvalue()


def popen_dab(*args):
    return subprocess.Popen([sys.executable, "-X", "utf8", str(BASE / "dab.py")] + [str(x) for x in args],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace")


def jsonl(p):
    p = Path(p)
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if ln:
            try:
                out.append(json.loads(ln))
            except Exception:  # noqa: BLE001
                pass
    return out


def audits(ws):
    return jsonl(Path(ws) / "logs" / "msg_audit.jsonl")


def send_task(ws, tmp, title, chat="会话A", min_rows=1):
    brief = tmp / f"brief_{title}.md"
    brief.write_text("按任务卡写结果并写 DONE", encoding="utf-8")
    args = ["send", ws, "--to", "workbuddy", "--title", title, "--brief", brief,
            "--out", "out.csv", "--columns", "密号,得分", "--key", "密号",
            "--min-rows", min_rows, "--deadline-min", "120"]
    if chat:
        args += ["--chat", chat]
    rc, out = T.run(*args)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    tid = sorted(st["tasks"])[-1]
    return tid, st["tasks"][tid], rc, out


def wait_ask(ws, tid, timeout=8.0):
    """轮询 inbox --unread --json 直到出现该任务的 ask，返回 ask dict 或 None。"""
    end = time.time() + timeout
    while time.time() < end:
        rc, out = T.run("inbox", ws, "--unread", "--json")
        try:
            j = json.loads(out)
        except Exception:  # noqa: BLE001
            j = {}
        for m in j.get("messages") or []:
            if m.get("type") == "ask" and m.get("task") == tid:
                return m
        time.sleep(0.15)
    return None


# =========================================================================== A
def test_a_basics(tmp: Path):
    print("A. 消息箱基础（建目录/字段/id/2KB/幂等/失败码）")
    ws = tmp / "ws_a"
    T.run("init", ws)
    tid, t, rc, _ = send_task(ws, tmp, "基础")
    b = ws / "消息箱"
    check("A1 send 后自动建消息箱目录与两文件+游标目录",
          rc == 0 and (b / "to_workbuddy.jsonl").exists() and (b / "to_doubao.jsonl").exists()
          and (b / "cursors").is_dir(), str(sorted(p.name for p in b.iterdir())))

    m = msgbox.make_msg("doubao", tid, "note", "字段齐全测试")
    need = {"schema", "id", "ts", "from", "to", "task", "type", "reply_to", "text", "urgency",
            "options", "default", "deadline", "meta"}
    check("A2 消息字段齐全 schema=1 且单行 ≤2KB",
          need.issubset(set(m)) and m["schema"] == 1 and m["from"] == "doubao" and m["to"] == "workbuddy"
          and len(json.dumps(m, ensure_ascii=False).encode("utf-8")) <= msgbox.MAX_LINE_BYTES)
    check("A3 id 格式 <WB|DB>-<tid>-<hex> 且不重复",
          m["id"].startswith("DB-" + tid + "-") and msgbox.new_id("workbuddy", tid).startswith("WB-" + tid + "-")
          and len({msgbox.new_id("workbuddy", tid) for _ in range(50)}) == 50, m["id"])
    try:
        msgbox.make_msg("workbuddy", tid, "assign", "x")
        bad_type_ok = False
    except ValueError:
        bad_type_ok = True
    try:
        msgbox.make_msg("doubao", tid, "ask", "x")
        bad_type2_ok = False
    except ValueError:
        bad_type2_ok = True
    check("A4 类型归属校验（WB 不能写 assign；豆包不能写 ask）", bad_type_ok and bad_type2_ok)

    # 2KB 截断
    rc, out = T.run("say", ws, "--task", tid, "--type", "note", "--text", "长" * 3000)
    lines = (b / "to_doubao.jsonl").read_text(encoding="utf-8").splitlines()
    big = [json.loads(x) for x in lines if "长" in x][0]
    max_b = max(len(x.encode("utf-8")) for x in lines)
    check("A5 超 2KB 正文自动截断（单行 ≤2048 字节，audit truncated，正文以…结尾）",
          rc == 0 and max_b <= msgbox.MAX_LINE_BYTES and big["text"].endswith("…")
          and any(a.get("event") == "truncated" and a.get("msg_id") == big["id"] for a in audits(ws)),
          f"max={max_b} out={out[-120:]}")

    # 同 id 幂等
    m1 = msgbox.make_msg("workbuddy", tid, "note", "幂等", msg_id="WB-IDEMPOTENT-0001")
    r1 = msgbox.append(ws, m1)
    r2 = msgbox.append(ws, m1)
    n_id = sum(1 for x in jsonl(b / "to_doubao.jsonl") if x.get("id") == "WB-IDEMPOTENT-0001")
    check("A6 同 id 幂等：第二次不落盘、文件只 1 行、audit duplicate",
          r1["written"] and not r1["duplicate"] and not r2["written"] and r2["duplicate"]
          and n_id == 1 and any(a.get("event") == "duplicate" and a.get("msg_id") == "WB-IDEMPOTENT-0001"
                                 for a in audits(ws)), f"r2={r2} n={n_id}")

    # 写失败 rc=2：消息箱路径被同名文件占用
    ws_bad = tmp / "ws_bad"
    T.run("init", ws_bad)
    tid_bad, _, _, _ = send_task(ws_bad, tmp, "写失败")
    shutil.rmtree(ws_bad / "消息箱")
    (ws_bad / "消息箱").write_text("占位文件", encoding="utf-8")
    rc1, out1 = T.run("say", ws_bad, "--task", tid_bad, "--type", "note", "--text", "写不进")
    rc2, out2 = T.run("notify", ws_bad, "--task", tid_bad, "--type", "note", "--text", "写不进")
    check("A7 写类命令失败 rc=2（可读报错，无 Traceback）",
          rc1 == 2 and rc2 == 2 and "Traceback" not in (out1 + out2), f"{rc1} {rc2} {out1[-100:]}")

    # ask 写失败：自动按 default continue 继续（rc=0，audit ask_write_failed）
    rc3, out3 = T.run("ask", ws_bad, "--task", tid_bad, "--text", "能问吗", "--default", "甲方案", "--timeout", "1")
    try:
        jb = json.loads([ln for ln in out3.splitlines() if ln.strip().startswith("{")][-1])
    except Exception:  # noqa: BLE001
        jb = {}
    check("A8 ask 写失败自动按 default continue（rc=0，stdout JSON used_default=true，stderr WARNING，audit ask_write_failed）",
          rc3 == 0 and jb.get("answered") is False and jb.get("used_default") is True
          and jb.get("answer_text") == "甲方案" and "WARNING" in out3
          and any(a.get("event") == "ask_write_failed" for a in audits(ws_bad)), f"rc={rc3} out={out3[:300]}")


# =========================================================================== B
def test_b_hooks(tmp: Path):
    print("B. 衔接自动记账（send/push --live→assign，abort→stop）")
    ws = tmp / "ws_b"
    T.run("init", ws)
    tid, t, rc, _ = send_task(ws, tmp, "记账")
    wb = msgbox.all_msgs(ws, "to_workbuddy")
    asg = [m for m in wb if m.get("type") == "assign" and m.get("task") == tid]
    check("B1 send 成功自动向 to_workbuddy 追加 assign（from=doubao，meta.via=send）",
          rc == 0 and len(asg) == 1 and asg[0]["from"] == "doubao" and asg[0]["to"] == "workbuddy"
          and asg[0]["meta"].get("via") == "send" and tid in asg[0]["text"], str(asg))

    # push --live 成功：打桩 bridge.check/get_state + _bridge_send
    orig = (bridge.check, bridge.get_state, dab._bridge_send)
    sent = []

    def fake_bs(agent, text, expected_chat="", allow_any_chat=False, bridge_mod=None):
        sent.append((agent, text, expected_chat, allow_any_chat))
        return True, "已发送（打桩）"

    try:
        bridge.check = lambda ag: {"ok": True, "detail": "stub", "stage": "ready"}
        bridge.get_state = lambda ag: {"busy": False}
        dab._bridge_send = fake_bs
        ns = argparse.Namespace(ws=str(ws), tid=tid, live=True, force=False, chat="", allow_any_chat=False,
                                chat_strict=False, model="", allow_paid_model=False, quiet=True)
        rc_p, _ = cap(dab.cmd_push, ns)
        n_asg = sum(1 for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "assign" and m.get("task") == tid)
        dup_aud = any(a.get("event") == "assign_exists" and a.get("task") == tid and a.get("via") == "push"
                      for a in audits(ws))
        check("B2 push --live 成功：已有 assign 不重复追加（记 audit assign_exists），真实发送 1 次",
              rc_p == 0 and len(sent) == 1 and n_asg == 1 and dup_aud, f"rc={rc_p} sent={len(sent)} n={n_asg}")

        # 旧任务（消息箱被清掉）push --live 成功 → 自动补记 assign（meta.via=push）
        ws2 = tmp / "ws_b2"
        T.run("init", ws2)
        tid2, _, _, _ = send_task(ws2, tmp, "补记")
        shutil.rmtree(ws2 / "消息箱")
        ns2 = argparse.Namespace(ws=str(ws2), tid=tid2, live=True, force=False, chat="", allow_any_chat=False,
                                 chat_strict=False, model="", allow_paid_model=False, quiet=True)
        rc_p2, _ = cap(dab.cmd_push, ns2)
        wb2 = [m for m in msgbox.all_msgs(ws2, "to_workbuddy") if m.get("type") == "assign" and m.get("task") == tid2]
        check("B3 push --live 成功对无消息箱旧工作区自动建箱并补记 assign（via=push）",
              rc_p2 == 0 and len(wb2) == 1 and wb2[0]["meta"].get("via") == "push", f"rc={rc_p2} {wb2}")
    finally:
        bridge.check, bridge.get_state, dab._bridge_send = orig

    # abort → stop
    rc_a, out_a = T.run("abort", ws, tid, "--reason", "测试作废")
    stops = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "stop" and m.get("task") == tid]
    check("B4 abort 作废自动追加 stop 到 to_workbuddy（含原因，urgency=urgent）",
          rc_a == 0 and len(stops) == 1 and "测试作废" in stops[0]["text"] and stops[0]["urgency"] == "urgent",
          str(stops))
    # 已作废再 abort → 不重复追加 stop
    rc_a2, _ = T.run("abort", ws, tid, "--reason", "再来一次")
    stops2 = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "stop" and m.get("task") == tid]
    check("B5 重复 abort 不重复追加 stop", rc_a2 == 0 and len(stops2) == 1, str(len(stops2)))


# =========================================================================== C
def test_c_check_inbox(tmp: Path):
    print("C. check / inbox / 游标 / 回执折叠")
    ws = tmp / "ws_c"
    T.run("init", ws)
    tid, t, rc, _ = send_task(ws, tmp, "查收")

    rc, out = T.run("check", ws, "--json")
    j = json.loads(out)
    check("C1 check 默认只读：未读 1 条 assign，不写 receipt、不建游标文件",
          rc == 0 and j["count"] == 1 and j["messages"][0]["type"] == "assign"
          and not (ws / "消息箱" / "cursors" / "workbuddy.json").exists()
          and not [m for m in msgbox.all_msgs(ws, "to_doubao") if m.get("type") == "receipt"], out[:200])

    rc, out = T.run("check", ws, "--ack", "--json")
    j = json.loads(out)
    rcpts = [m for m in msgbox.all_msgs(ws, "to_doubao") if m.get("type") == "receipt"]
    cur = json.loads((ws / "消息箱" / "cursors" / "workbuddy.json").read_text(encoding="utf-8"))
    asg_id = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "assign"][0]["id"]
    check("C2 check --ack 写 receipt（reply_to=assign）并推进 workbuddy 游标",
          rc == 0 and j["acked"] == 1 and len(rcpts) == 1 and rcpts[0]["reply_to"] == asg_id
          and rcpts[0]["from"] == "workbuddy" and rcpts[0]["to"] == "doubao"
          and cur["offset"] > 0 and cur["last_id"] == asg_id, f"{cur} {rcpts}")
    rc, out = T.run("check", ws, "--json")
    check("C3 check --ack 后折叠为已读（再次 check 0 条）", rc == 0 and json.loads(out)["count"] == 0, out[:200])

    # say → inbox 默认只读不推进
    rc_s, _ = T.run("say", ws, "--task", tid, "--type", "risk", "--text", "有风险", "--urgency", "urgent")
    rc, out = T.run("inbox", ws, "--unread", "--json")
    j = json.loads(out)
    m_receipts_wb = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "receipt"]
    check("C4 say→to_doubao；inbox --unread 只读：不写 receipt、不推进豆包游标",
          rc_s == 0 and j["count"] == 1 and j["messages"][0]["type"] == "risk"
          and not (ws / "消息箱" / "cursors" / "doubao.json").exists()
          and len(m_receipts_wb) == 0, out[:300])
    rc, out = T.run("inbox", ws, "--summary")
    check("C5 inbox --summary 摘要行（未读/待回 ask/未回执/URGENT 累计/待处理）",
          rc == 0 and "待回 ask" in out and "URGENT 累计 1（待处理 1）" in out and "未回执 1" in out, out)
    rc, out = T.run("inbox", ws, "--ack")
    m_receipts = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "receipt" and m.get("from") == "doubao"]
    cur_d = json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))
    risk_id = j["messages"][0]["id"]
    check("C6 inbox --ack 写 receipt（from=doubao，reply_to=risk）并推进豆包游标",
          rc == 0 and len(m_receipts) == 1 and m_receipts[0]["reply_to"] == risk_id
          and m_receipts[0]["to"] == "workbuddy" and cur_d["offset"] > 0, f"{cur_d} {m_receipts}")
    rc, out = T.run("inbox", ws, "--unread", "--json")
    check("C7 inbox --ack 后折叠为已处理（未读 0）", rc == 0 and json.loads(out)["count"] == 0, out[:200])

    # --new：游标之后新事件
    rc, out = T.run("say", ws, "--task", tid, "--type", "ping", "--text", "探活")
    rc, out = T.run("inbox", ws, "--new", "--json")
    jn = json.loads(out)
    check("C8 inbox --new 只列游标之后的新事件（1 条 ping）",
          rc == 0 and jn["count"] == 1 and jn["messages"][0]["type"] == "ping", out[:300])

    # 先把 ping 回执掉（推进游标）→ watch 从「无新事件」开始
    rc_ack8, _ = T.run("inbox", ws, "--ack")
    # --watch：新事件到达返回 0；超时返回 2
    rcw, outw = T.run("inbox", ws, "--watch", "--timeout", "0.3", "--interval", "0.1")
    check("C9 inbox --watch 无新事件超时 rc=2", rc_ack8 == 0 and rcw == 2 and "超时" in outw, f"rc={rcw} {outw}")
    p = popen_dab("inbox", ws, "--watch", "--timeout", "15", "--interval", "0.1", "--json")
    time.sleep(0.8)
    T.run("say", ws, "--task", tid, "--type", "note", "--text", "watch 新事件")
    o, e = p.communicate(timeout=20)
    try:
        jw = json.loads(o)
    except Exception:  # noqa: BLE001
        jw = {}
    check("C10 inbox --watch 有新事件 rc=0 并输出该事件（JSON）",
          p.returncode == 0 and jw.get("count") == 1 and jw["messages"][0]["text"] == "watch 新事件",
          f"rc={p.returncode} out={o[:200]} err={e[:100]}")

    # check --json 结构
    rc, out = T.run("check", ws, "--json")
    jc = json.loads(out)
    check("C11 check --json 含 ws/task/box/count/messages", rc == 0 and {"ws", "task", "box", "count", "messages"}.issubset(jc))
    rc, out = T.run("check", ws)
    check("C12 check 文本输出无未读可读（rc=0）", rc == 0 and "无未读消息" in out, out)


# =========================================================================== D
LIVE_CHAT = "会话A"


def test_d_say_notify_live(tmp: Path):
    print("D. say / notify / --live 统一语义")
    ws = tmp / "ws_d"
    T.run("init", ws)
    tid, t, _, _ = send_task(ws, tmp, "通知", chat="会话A")

    rc, out = T.run("say", ws, "--task", tid, "--type", "blocked", "--text", "缺数据")
    ub = jsonl(ws / "消息箱" / "URGENT")
    check("D1 say blocked：写 to_doubao 并追加 URGENT 行（仅追加不覆盖）",
          rc == 0 and any(m.get("type") == "blocked" and m.get("text") == "缺数据" for m in msgbox.all_msgs(ws, "to_doubao"))
          and any(u.get("type") == "blocked" and u.get("task") == tid for u in ub), str(ub))
    rc, out = T.run("say", ws, "--task", tid, "--type", "bad", "--text", "x")
    check("D2 say --type 非法 → rc=2（argparse choices）或 1", rc in (1, 2), f"rc={rc}")

    rc, out = T.run("notify", ws, "--task", tid, "--type", "note", "--text", "进度提示")
    notes = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "note" and m.get("text") == "进度提示"]
    check("D3 notify note 写 to_workbuddy（from=doubao）", rc == 0 and len(notes) == 1 and notes[0]["from"] == "doubao", out)

    # notify close 自动挂最新未关闭 ask
    ask = msgbox.make_msg("workbuddy", tid, "ask", "要问的", default="continue")
    msgbox.append(ws, ask)
    rc, out = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "问题作废")
    clos = [m for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "close"]
    check("D4 notify close 自动 reply_to 该任务最新未关闭 ask",
          rc == 0 and len(clos) == 1 and clos[0]["reply_to"] == ask["id"], str(clos))
    rc, out = T.run("inbox", ws, "--unread", "--json")
    check("D5 close 后该 ask 折叠为 closed（不再列未读）",
          all(m.get("id") != ask["id"] for m in json.loads(out)["messages"]), out[:200])

    # ---- --live 打桩 ----
    orig_bs = dab._bridge_send
    calls = []

    def fake_bs(agent, text, expected_chat="", allow_any_chat=False, bridge_mod=None):
        calls.append({"agent": agent, "text": text, "expected_chat": expected_chat, "allow_any": allow_any_chat})
        if allow_any_chat or expected_chat == LIVE_CHAT:
            return True, "已发送（打桩）"
        return False, "ABORT_WRONG_CHAT: 当前会话不匹配（打桩）"

    try:
        dab._bridge_send = fake_bs
        # 1) state 任务 chat 优先于 --chat
        rc, out = cap(dab.cmd_notify, argparse.Namespace(
            ws=str(ws), task=tid, type="note", text="实时通知", reply_to="", urgency="normal",
            live=True, chat="别的会话", allow_any_chat=False, chat_strict=False))
        check("D6 notify --live：state 任务 chat 优先于 --chat，前缀 [M-<id>][task <tid>][from doubao]",
              rc == 0 and len(calls) == 1 and calls[-1]["expected_chat"] == LIVE_CHAT
              and calls[-1]["text"].endswith(" 实时通知")
              and calls[-1]["text"].startswith(f"[M-{msgbox.all_msgs(ws, 'to_workbuddy')[-1]['id']}][task {tid}][from doubao]"),
              f"rc={rc} {calls} {out[-200:]}")

        # 2) 无 chat 的任务：错 chat → 原子闸拦下 ABORT_WRONG_CHAT → rc=3 且 fail-closed
        ws2 = tmp / "ws_d2"
        T.run("init", ws2)
        tid2, _, _, _ = send_task(ws2, tmp, "无会话", chat="")
        before = len(calls)
        rc, out = cap(dab.cmd_notify, argparse.Namespace(
            ws=str(ws2), task=tid2, type="stop", text="叫停", reply_to="", urgency="normal",
            live=True, chat="不存在的会话", allow_any_chat=False, chat_strict=False))
        live_fail_note = "未成功投递" in out
        check("D7 错 chat：expected_chat 传入 _bridge_send，ABORT_WRONG_CHAT → rc=3（fail-closed）且文件已落盘",
              rc == 3 and len(calls) == before + 1 and calls[-1]["expected_chat"] == "不存在的会话"
              and calls[-1]["allow_any"] is False and live_fail_note
              and any(m.get("type") == "stop" for m in msgbox.all_msgs(ws2, "to_workbuddy")),
              f"rc={rc} out={out[-300:]}")

        # 3) 缺 chat 且未 allow-any → rc=3 且不调用发送
        before = len(calls)
        rc, out = cap(dab.cmd_notify, argparse.Namespace(
            ws=str(ws2), task=tid2, type="note", text="没会话", reply_to="", urgency="normal",
            live=True, chat="", allow_any_chat=False, chat_strict=False))
        check("D8 缺 chat（任务 chat 与 --chat 均空）→ rc=3 且不调用桥发送",
              rc == 3 and len(calls) == before and "缺少会话关键词" in out, f"rc={rc} out={out[-200:]}")

        # 4) --allow-any-chat 放行并打 WARNING
        before = len(calls)
        rc, out = cap(dab.cmd_notify, argparse.Namespace(
            ws=str(ws2), task=tid2, type="note", text="放行", reply_to="", urgency="normal",
            live=True, chat="", allow_any_chat=True, chat_strict=False))
        check("D9 --allow-any-chat 放行并打 WARNING（allow_any=True 透传给桥）",
              rc == 0 and len(calls) == before + 1 and calls[-1]["allow_any"] is True
              and "WARNING" in out, f"rc={rc} {calls[-1:]} {out[-200:]}")

        # 5) answer --live：正常投递（前缀用 answer 的 id）
        ask2 = msgbox.make_msg("workbuddy", tid2, "ask", "选哪个", default="continue")
        msgbox.append(ws2, ask2)
        rc, out = cap(dab.cmd_answer, argparse.Namespace(
            ws=str(ws2), msg_id=ask2["id"], text="选甲", task="", allow_other_task=False,
            live=True, chat="会话A", allow_any_chat=False, chat_strict=False))
        ans = msgbox.find_answer(ws2, ask2["id"])
        check("D10 answer --live 投递成功：文件已答 + live 前缀含 answer id",
              rc == 0 and ans is not None and ans["text"] == "选甲" and len(calls) == before + 2
              and calls[-1]["text"] == f"[M-{ans['id']}][task {tid2}][from doubao] 选甲", f"rc={rc} {calls[-1:]}")

        # 6) answer --live 错 chat：rc=3 但「文件已答」保留（不回滚）
        ask3 = msgbox.make_msg("workbuddy", tid2, "ask", "再问", default="continue")
        msgbox.append(ws2, ask3)
        rc, out = cap(dab.cmd_answer, argparse.Namespace(
            ws=str(ws2), msg_id=ask3["id"], text="迟到也要答", task="", allow_other_task=False,
            live=True, chat="错会话", allow_any_chat=False, chat_strict=False))
        ans3 = msgbox.find_answer(ws2, ask3["id"])
        check("D11 answer --live 失败：rc=3 但答复已落盘（文件已答不回滚）",
              rc == 3 and ans3 is not None and ans3["text"] == "迟到也要答" and "文件已答" in out,
              f"rc={rc} out={out[-300:]}")
    finally:
        dab._bridge_send = orig_bs


# =========================================================================== E
def test_e_ask(tmp: Path):
    print("E. ask 闭环 / 超时默认 / blocked / 限额 / 参数校验")
    ws = tmp / "ws_e"
    T.run("init", ws)
    tid, t, _, _ = send_task(ws, tmp, "提问")

    # 1) ask→answer 闭环
    p = popen_dab("ask", ws, "--task", tid, "--text", "选 A 还是 B？", "--default", "A",
                  "--options", "A|B", "--timeout", "15")
    a = wait_ask(ws, tid)
    check("E1 ask 写入 to_doubao（type=ask，带 options/default/deadline）并进 URGENT",
          a is not None and a.get("options") == ["A", "B"] and a.get("default") == "A"
          and a.get("deadline") and any(u.get("type") == "ask" for u in jsonl(ws / "消息箱" / "URGENT")), str(a))
    rc_ans, out_ans = T.run("answer", ws, a["id"], "选 B", "--task", tid)
    o, e = p.communicate(timeout=20)
    try:
        ja = json.loads(o)
    except Exception:  # noqa: BLE001
        ja = {}
    check("E2 ask→answer 闭环：rc=0，stdout 仅 JSON {ask_id, answered=true, used_default=false, answer_text=选 B}",
          rc_ans == 0 and p.returncode == 0 and ja == {"ask_id": a["id"], "answered": True,
                                                       "used_default": False, "answer_text": "选 B"},
          f"rc={p.returncode} out={o!r} err={e[:200]}")
    check("E3 answer 追加 answer 行（reply_to=ask）并推进豆包游标；inbox 折叠后不再未读",
          msgbox.find_answer(ws, a["id"])["text"] == "选 B"
          and json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))["offset"] > 0
          and all(m.get("id") != a["id"] for m in json.loads(T.run("inbox", ws, "--unread", "--json")[1])["messages"]))

    # 2) 重复 answer rc=1
    rc_dup, out_dup = T.run("answer", ws, a["id"], "选 C")
    check("E4 重复 answer：rc=1 且警告已答过、不追加第二条 answer",
          rc_dup == 1 and "已答过" in out_dup
          and sum(1 for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "answer" and m.get("reply_to") == a["id"]) == 1,
          out_dup)

    # 3) 多条 answer 只认第一条（直接追加两条不同 id 的 answer）
    p2 = popen_dab("ask", ws, "--task", tid, "--text", "多答只认第一", "--default", "continue", "--timeout", "15")
    a2 = wait_ask(ws, tid)
    # 等到 a2 出现（此时前一条已答的 ask 不在未读里，wait_ask 返回的即新 ask）
    msgbox.append(ws, msgbox.make_msg("doubao", tid, "answer", "第一条", reply_to=a2["id"]))
    msgbox.append(ws, msgbox.make_msg("doubao", tid, "answer", "第二条", reply_to=a2["id"]))
    o2, _ = p2.communicate(timeout=20)
    try:
        j2 = json.loads(o2)
    except Exception:  # noqa: BLE001
        j2 = {}
    check("E5 多条 answer 只认文件顺序第一条",
          p2.returncode == 0 and j2.get("answered") is True and j2.get("answer_text") == "第一条", o2[:200])

    # 4) 乱序/迟到：timeout continue 后 answer 到达 → late_answer 审计（只记一次）
    rc_to, out_to = T.run("ask", ws, "--task", tid, "--text", "超时按值继续", "--default", "甲方案", "--timeout", "0.3")
    jt = json.loads(out_to)
    check("E6 小 timeout 不挂起：rc=0、answered=false、used_default=true、answer_text=默认值",
          rc_to == 0 and jt["answered"] is False and jt["used_default"] is True
          and jt["answer_text"] == "甲方案" and jt["ask_id"], out_to)
    rc_late, out_late = T.run("answer", ws, jt["ask_id"], "迟到的答复")
    n_late1 = sum(1 for x in audits(ws) if x.get("event") == "late_answer" and x.get("reply_to") == jt["ask_id"])
    T.run("check", ws, "--json")
    T.run("answer", ws, jt["ask_id"], "再答一次")
    n_late2 = sum(1 for x in audits(ws) if x.get("event") == "late_answer" and x.get("reply_to") == jt["ask_id"])
    check("E7 迟到 answer：仍可写入；audit late_answer 记一次（check 扫描/重复答不重复记）",
          rc_late == 0 and n_late1 == 1 and n_late2 == 1, f"rc={rc_late} n1={n_late1} n2={n_late2} {out_late}")

    # 5) timeout continue（default=continue → answer_text 空）且耗时短
    t0 = time.time()
    rc_c, out_c = T.run("ask", ws, "--task", tid, "--text", "只继续", "--default", "continue", "--timeout", "0.2")
    el = time.time() - t0
    jc = json.loads(out_c)
    check("E8 --default continue 超时：rc=0、used_default=true、answer_text=\"\"、不挂起（<5s）",
          rc_c == 0 and jc["used_default"] is True and jc["answer_text"] == "" and el < 5.0, f"rc={rc_c} el={el:.1f}")
    to_rows = [m for m in msgbox.all_msgs(ws, "to_doubao") if m.get("type") == "timeout" and m.get("reply_to") == jc["ask_id"]]
    check("E9 超时向 to_doubao 追加 timeout 行（reply_to=ask_id）",
          len(to_rows) == 1 and to_rows[0]["from"] == "workbuddy", str(to_rows))

    # 6) timeout blocked：rc=3 + blocked DONE
    ws_bk = tmp / "ws_ebk"
    T.run("init", ws_bk)
    tidb, tb, _, _ = send_task(ws_bk, tmp, "阻塞")
    rc_b, out_b = T.run("ask", ws_bk, "--task", tidb, "--text", "需要人工决定", "--timeout", "0.2",
                        "--on-timeout", "blocked")
    jb = json.loads(out_b)
    done_p = ws_bk / tb["done_file"]
    dj = json.loads(done_p.read_text(encoding="utf-8")) if done_p.exists() else {}
    check("E10 超时 blocked：rc=3、JSON answered=false/used_default=false、写 blocked DONE（含 ask_id）",
          rc_b == 3 and jb["answered"] is False and jb["used_default"] is False and jb["answer_text"] == ""
          and dj.get("status") == "blocked" and dj.get("ask_id") == jb["ask_id"] and "ask 超时" in dj.get("notes", ""),
          f"rc={rc_b} out={out_b[:200]} done={dj}")
    check("E11 blocked DONE 可被 verify 识别为阻塞（rc=5，任务状态 blocked）",
          T.run("verify", ws_bk, tidb)[0] == 5
          and json.loads((ws_bk / "state.json").read_text(encoding="utf-8"))["tasks"][tidb]["status"] == "blocked")
    check("E12 blocked 超时也追加 timeout 行（urgency=urgent，进 URGENT）",
          any(m.get("type") == "timeout" and m.get("reply_to") == jb["ask_id"] and m.get("urgency") == "urgent"
              for m in msgbox.all_msgs(ws_bk, "to_doubao")))

    # 7) 限额：每任务 5 次（含已答与超时），第 6 次 rc=1 + audit
    ws_l = tmp / "ws_el"
    T.run("init", ws_l)
    tidl, _, _, _ = send_task(ws_l, tmp, "限额")
    tidl2, _, _, _ = send_task(ws_l, tmp, "限额乙")
    oks = []
    for k in range(5):
        rc_k, out_k = T.run("ask", ws_l, "--task", tidl, "--text", f"第{k+1}问", "--default", "continue",
                            "--timeout", "0.15")
        oks.append(rc_k)
    rc6, out6 = T.run("ask", ws_l, "--task", tidl, "--text", "第6问", "--default", "continue", "--timeout", "0.15")
    rc_o, out_o = T.run("ask", ws_l, "--task", tidl2, "--text", "别的任务", "--default", "continue", "--timeout", "0.15")
    check("E13 第 6 次 ask 被拒 rc=1 + audit ask_limit_exceeded；别的任务不受影响",
          all(x == 0 for x in oks) and rc6 == 1 and "上限" in out6
          and any(a.get("event") == "ask_limit_exceeded" and a.get("task") == tidl for a in audits(ws_l))
          and rc_o == 0, f"oks={oks} rc6={rc6} rco={rc_o} {out6}")

    # 8) 参数与状态校验
    rc_t, out_t = T.run("ask", ws, "--task", tid, "--text", "太长了", "--default", "continue", "--timeout", "601")
    rc_nd, out_nd = T.run("ask", ws, "--task", tid, "--text", "没默认", "--timeout", "1")
    rc_oc, out_oc = T.run("ask", ws, "--task", tid, "--text", "continue 无默认", "--on-timeout", "continue", "--timeout", "1")
    ws_ab = tmp / "ws_eab"
    T.run("init", ws_ab)
    tida, _, _, _ = send_task(ws_ab, tmp, "作废")
    T.run("abort", ws_ab, tida, "--reason", "x")
    rc_ab, out_ab = T.run("ask", ws_ab, "--task", tida, "--text", "还能问吗", "--default", "continue", "--timeout", "0.2")
    check("E14 参数校验：--timeout>600 / 缺 --default 且非 blocked / on-timeout continue 无默认 均 rc=1；作废任务不能 ask rc=1",
          rc_t == 1 and rc_nd == 1 and rc_oc == 1 and rc_ab == 1
          and all("Traceback" not in x for x in (out_t, out_nd, out_oc, out_ab)),
          f"{rc_t} {rc_nd} {rc_oc} {rc_ab}")

    # 9) on_timeout blocked 时 --default 可省略
    ws_nb = tmp / "ws_enb"
    T.run("init", ws_nb)
    tidn, _, _, _ = send_task(ws_nb, tmp, "省略默认")
    rc_nb, out_nb = T.run("ask", ws_nb, "--task", tidn, "--text", "直接阻塞", "--on-timeout", "blocked", "--timeout", "0.15")
    check("E15 --on-timeout blocked 时 --default 可省略（rc=3 走阻塞）", rc_nb == 3 and json.loads(out_nb)["used_default"] is False, out_nb[:200])


# =========================================================================== F
def test_f_cross_task(tmp: Path):
    print("F. 错 task 拒收 + --allow-other-task 必记 audit")
    ws = tmp / "ws_f"
    T.run("init", ws)
    t1, _, _, _ = send_task(ws, tmp, "甲")
    t2, _, _, _ = send_task(ws, tmp, "乙")
    ask1 = msgbox.make_msg("workbuddy", t1, "ask", "甲的问题", default="continue")
    msgbox.append(ws, ask1)
    check("F0 前置：两个任务各一条 assign，甲另有 ask",
          sum(1 for m in msgbox.all_msgs(ws, "to_workbuddy") if m.get("type") == "assign") == 2)

    rc, out = T.run("inbox", ws, "--task", t2, "--unread", "--json")
    j = json.loads(out)
    check("F1 inbox --task 乙：不包含甲的消息，且记 audit cross_task_reject",
          rc == 0 and all(m.get("task") == t2 for m in j["messages"])
          and any(a.get("event") == "cross_task_reject" and a.get("msg_id") == ask1["id"] for a in audits(ws)),
          out[:300])
    rc, out = T.run("inbox", ws, "--task", t2, "--unread", "--allow-other-task", "--json")
    j2 = json.loads(out)
    check("F2 inbox --task 乙 --allow-other-task：包含甲的消息并记 audit allow_other_task",
          rc == 0 and any(m.get("id") == ask1["id"] for m in j2["messages"])
          and any(a.get("event") == "allow_other_task" and a.get("cmd") == "inbox" for a in audits(ws)), out[:300])

    rc, out = T.run("check", ws, "--task", t2, "--json")
    jc = json.loads(out)
    check("F3 check --task 乙：不包含甲的 assign 并记 audit cross_task_reject(cmd=check)",
          rc == 0 and all(m.get("task") == t2 for m in jc["messages"]) and jc["count"] == 1
          and any(a.get("event") == "cross_task_reject" and a.get("cmd") == "check" and a.get("want") == t2
                  for a in audits(ws)), out[:300])

    rc, out = T.run("answer", ws, ask1["id"], "答复", "--task", t2)
    check("F4 answer --task 不符：rc=1 拒答 + audit cross_task_reject(cmd=answer)，未写 answer",
          rc == 1 and msgbox.find_answer(ws, ask1["id"]) is None
          and any(a.get("event") == "cross_task_reject" and a.get("cmd") == "answer" for a in audits(ws)), out)
    rc, out = T.run("answer", ws, ask1["id"], "答复", "--task", t2, "--allow-other-task")
    check("F5 answer --task 不符 + --allow-other-task：放行 rc=0 并记 audit allow_other_task(cmd=answer)",
          rc == 0 and msgbox.find_answer(ws, ask1["id"]) is not None
          and any(a.get("event") == "allow_other_task" and a.get("cmd") == "answer" for a in audits(ws)), out)


# =========================================================================== G
def test_g_legacy_ws(tmp: Path):
    print("G. 旧工作区无消息箱：读空 rc=0 不建目录；写自动建目录")
    ws = tmp / "ws_g"
    T.run("init", ws)
    check("G0 前置：init 后无消息箱目录", not (ws / "消息箱").exists())

    r1 = T.run("check", ws)
    r2 = T.run("check", ws, "--ack")
    r3 = T.run("check", ws, "--json")
    r4 = T.run("inbox", ws)
    r5 = T.run("inbox", ws, "--unread", "--summary", "--json")
    r6 = T.run("inbox", ws, "--new", "--json")
    r7 = T.run("inbox", ws, "--watch", "--timeout", "0.2", "--interval", "0.1")
    j3 = json.loads(r3[1])
    j5 = json.loads(r5[1])
    check("G1 无消息箱旧工作区读类命令：rc=0 空结果（check/inbox/--ack/--json/--new/--watch 超时 rc=2）",
          r1[0] == 0 and r2[0] == 0 and r3[0] == 0 and j3["count"] == 0 and j3["box"] is False
          and r4[0] == 0 and "无消息箱" in r4[1] and r5[0] == 0 and j5["count"] == 0
          and r6[0] == 0 and json.loads(r6[1])["count"] == 0 and r7[0] == 2, f"{r1[0]} {r5[1][:150]}")
    check("G2 读类命令不创建消息箱目录", not (ws / "消息箱").exists())

    # 不存在的工作区路径也只读不报错
    rc_nx, out_nx = T.run("check", tmp / "no_such_ws")
    rc_nx2, out_nx2 = T.run("inbox", tmp / "no_such_ws", "--summary")
    check("G3 工作区目录不存在：check/inbox 仍返回空 rc=0 且不创建目录",
          rc_nx == 0 and rc_nx2 == 0 and not (tmp / "no_such_ws").exists(), f"{rc_nx} {rc_nx2}")

    # 写类自动建目录
    rc_w, out_w = T.run("say", ws, "--task", "T-LEGACY-001", "--type", "note", "--text", "首次写入")
    b = ws / "消息箱"
    check("G4 写类命令自动建 消息箱/ + 两个 jsonl + cursors/",
          rc_w == 0 and (b / "to_workbuddy.jsonl").exists() and (b / "to_doubao.jsonl").exists()
          and (b / "cursors").is_dir() and jsonl(b / "to_doubao.jsonl")[0]["text"] == "首次写入", out_w)

    # 读空后写再读
    tid, _, _, _ = send_task(ws, tmp, "旧区新增")
    rc, out = T.run("check", ws, "--json")
    check("G5 旧工作区新增消息后 check 正常读到（assign）",
          rc == 0 and any(m.get("type") == "assign" and m.get("task") == tid for m in json.loads(out)["messages"]))


# =========================================================================== H
def test_h_cursor_rotate(tmp: Path):
    print("H. 游标损坏/越界/轮转恢复")
    ws = tmp / "ws_h"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "游标")
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "第一条"))
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "第二条"))
    cur_p = ws / "消息箱" / "cursors" / "doubao.json"

    # 1) 游标损坏 → 从 0 重放 + audit cursor_reset(corrupt)
    cur_p.write_text("{坏掉的游标", encoding="utf-8")
    rc, out = T.run("inbox", ws, "--new", "--json")
    jn = json.loads(out)
    check("H1 游标损坏：从 0 重放全部消息（按 id 去重，无重复）+ audit cursor_reset(corrupt)",
          rc == 0 and jn["count"] == 2 and len({m["id"] for m in jn["messages"]}) == 2
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "corrupt" and a.get("agent") == "doubao"
                  for a in audits(ws)), f"rc={rc} {jn.get('count')} {out[:200]}")

    # 2) offset 超过活动文件长度 → 归零 + audit offset_overflow
    cur_p.write_text(json.dumps({"offset": 999999, "last_id": "x", "updated": ""}), encoding="utf-8")
    rc, out = T.run("inbox", ws, "--new", "--json")
    jn2 = json.loads(out)
    check("H2 offset 超活动文件长度：归零重放 + audit cursor_reset(offset_overflow)",
          rc == 0 and jn2["count"] == 2
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "offset_overflow" for a in audits(ws)),
          out[:200])

    # 3) offset 不在行边界 → 归零 + audit cursor_reset(offset_not_boundary)
    cur_p.write_text(json.dumps({"offset": 3, "last_id": "", "updated": ""}), encoding="utf-8")
    rc, out = T.run("inbox", ws, "--new", "--json")
    jn3 = json.loads(out)
    check("H3 offset 不在换行边界：归零重放 + audit cursor_reset(offset_not_boundary)",
          rc == 0 and jn3["count"] == 2
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "offset_not_boundary" for a in audits(ws)),
          out[:200])
    # 游标写入原子：无残留 tmp 文件
    T.run("check", ws, "--ack")
    T.run("inbox", ws, "--ack")
    leftover = [p.name for p in (ws / "消息箱" / "cursors").iterdir() if ".tmp" in p.name]
    check("H4 游标写入原子（cursors/ 无 .tmp 残留，仅 doubao.json/workbuddy.json）",
          not leftover and sorted(p.name for p in (ws / "消息箱" / "cursors").iterdir()) == ["doubao.json", "workbuddy.json"],
          str(leftover))

    # 4) 轮转常量与强制轮转：.1 + 活动文件合并读取去重
    check("H5 轮转阈值常量：5000 行 / 30 天", msgbox.ROTATE_LINES == 5000 and msgbox.ROTATE_DAYS == 30)
    p_db = msgbox.file_path(ws, "to_doubao")
    msgbox.maybe_rotate(p_db, force=True)
    check("H6 轮转：活动文件改名为 .1", msgbox.rotate_path(p_db).exists() and not p_db.exists())
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "轮转后的新消息"))
    all_db = msgbox.all_msgs(ws, "to_doubao")
    exp_db = jsonl(msgbox.rotate_path(p_db)) + jsonl(p_db)
    check("H7 轮转后 all_msgs 先 .1 再活动文件（顺序=旧行在前新行在后、无重复）",
          len(all_db) == len(exp_db) and [m["id"] for m in all_db] == [m["id"] for m in exp_db]
          and all_db[0]["text"] == "第一条" and all_db[-1]["text"] == "轮转后的新消息"
          and len({m["id"] for m in all_db}) == len(all_db), f"n={len(all_db)} exp={len(exp_db)}")

    # 5) 轮转后 ask 的答复仍能匹配到 .1 里的 ask
    ask = msgbox.make_msg("workbuddy", tid, "ask", "轮转前发出的 ask", default="continue")
    msgbox.append(ws, ask)
    msgbox.maybe_rotate(p_db, force=True)     # ask 落到 .1
    p_wb = msgbox.file_path(ws, "to_workbuddy")
    msgbox.maybe_rotate(p_wb, force=True)     # 让 answer 写在全新活动文件里
    ans = msgbox.make_msg("doubao", tid, "answer", "轮转后答复", reply_to=ask["id"])
    msgbox.append(ws, ans)
    check("H8 轮转后答复匹配：.1 里的 ask 与活动文件里的 answer 跨文件折叠（find_answer/状态=answered）",
          msgbox.find_answer(ws, ask["id"]) is not None
          and msgbox.find_answer(ws, ask["id"])["text"] == "轮转后答复"
          and msgbox.derive_status(ask, msgbox.build_index(ws)["replies"]) == "answered")

    # 6) 轮转后 receipt 折叠仍生效 + 游标只对活动文件
    target = msgbox.make_msg("workbuddy", tid, "risk", "带回执的消息", urgency="urgent")
    msgbox.append(ws, target)
    msgbox.write_receipt(ws, "doubao", target)
    msgbox.maybe_rotate(p_db, force=True)     # risk + receipt 都在 .1
    msgbox.maybe_rotate(p_wb, force=True)
    un = msgbox.unread(ws, "to_doubao", task=tid)
    check("H9 轮转后折叠：.1 里已有 receipt 的消息不再算未读",
          all(m.get("id") != target["id"] for m in un), str([m.get("id") for m in un]))

    # 游标只对活动文件：旧游标（大于活动文件新长度）→ 重置并从 0 读活动文件
    msgbox.write_cursor(ws, "doubao", 5000, "old")
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "轮转后的活动文件新行"))
    msgs, cur, reset = msgbox.read_new(ws, "doubao")
    check("H10 轮转后旧游标不适用于活动文件：offset 越界归零，只返回活动文件消息",
          len(msgs) == 1 and msgs[0]["text"] == "轮转后的活动文件新行"
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "offset_overflow" for a in audits(ws)),
          f"n={len(msgs)} cur={cur}")
    # 轮转写入方也会记 audit rotate（造出 >1000 字节、>N 行的活动文件，再把阈值压到 1 行触发 append 内轮转）
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "长" * 300))
    msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "长" * 300))
    size_before = p_db.stat().st_size
    old_rotate = msgbox.ROTATE_LINES
    try:
        msgbox.ROTATE_LINES = 1
        msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "触发真实轮转"))
    finally:
        msgbox.ROTATE_LINES = old_rotate
    check("H11 轮转审计 rotate 记录（append 时超阈值自动触发，活动文件改名 .1 后写入新活动文件）",
          size_before > 1000 and any(a.get("event") == "rotate" and a.get("file") == "to_doubao.jsonl" for a in audits(ws))
          and msgbox.rotate_path(p_db).exists() and "触发真实轮转" in p_db.read_text(encoding="utf-8"),
          f"size={size_before}")


# =========================================================================== I
def test_i_hooks_board_wait_escort(tmp: Path):
    print("I. 衔接：board 提示行 / wait 提示 / escort --inbox 开关")
    ws = tmp / "ws_i"
    T.run("init", ws)
    tid, t, _, _ = send_task(ws, tmp, "看板提示")
    ask = msgbox.make_msg("workbuddy", tid, "ask", "看板待回答", default="continue")
    msgbox.append(ws, ask)

    before_root = set(p.name for p in ws.iterdir())
    rc, out = T.run("board", ws)
    rc2, out2 = T.run("board", ws, "--json")
    jb = json.loads(out2)
    after_root = set(p.name for p in ws.iterdir())
    check("I1 board 文本增消息箱提示行（未读/待回 ask/URGENT），不破坏原有行",
          rc == 0 and "消息箱：未读" in out and "待回 ask 1" in out and "URGENT" in out
          and "建议：" in out, out[-400:])
    check("I2 board --json 含 msgbox 字段（只读摘要）且不新增工作区根文件",
          rc2 == 0 and isinstance(jb.get("msgbox"), dict) and jb["msgbox"].get("box") is True
          and jb["msgbox"].get("pending_ask") == 1 and after_root - before_root == set(),
          f"msgbox={jb.get('msgbox')} new={after_root - before_root}")

    # board 在无消息箱旧工作区不打印提示行
    ws_i0 = tmp / "ws_i0"
    T.run("init", ws_i0)
    send_task(ws_i0, tmp, "旧看板", chat="")
    shutil.rmtree(ws_i0 / "消息箱")
    rc0, out0 = T.run("board", ws_i0)
    check("I3 无消息箱旧工作区 board 不打印消息箱提示行（既有输出不变）",
          rc0 == 0 and "消息箱：" not in out0 and "建议：" in out0, out0[-300:])

    # wait：超时前打印待回 ask 提示（不改 rc）
    rc_w, out_w = T.run("wait", ws, tid, "--timeout", "0", "--interval", "0")
    check("I4 wait 打印待回 ask 提示（不改 rc=2 超时语义，不消费）",
          rc_w == 2 and "待回 ask" in out_w and "等待超时" in out_w
          and all(m.get("status") != "answered" for m in msgbox.all_msgs(ws, "to_doubao") if m.get("id") == ask["id"]),
          f"rc={rc_w} {out_w}")

    # escort --inbox 开关默认关、可解析
    p = dab.build_parser()
    a_on = p.parse_args(["escort", str(ws), tid, "--inbox", "--timeout", "1"])
    a_off = p.parse_args(["escort", str(ws), tid, "--timeout", "1"])
    check("I5 escort 新增 --inbox 开关（默认 False，显式开启 True，func=cmd_escort）",
          a_on.inbox is True and a_off.inbox is False and a_on.func is dab.cmd_escort)
    # 其余老参数保持
    a_old = p.parse_args(["escort", str(ws), tid, "--max-nudges", "2", "--auto-stop", "--chat", "会话A"])
    check("I6 escort 既有参数不变（--max-nudges/--auto-stop/--chat 仍可用）",
          a_old.max_nudges == 2 and a_old.auto_stop is True and a_old.chat == "会话A")


# =========================================================================== J
def test_j_version_docs_ps1(tmp: Path):
    print("J. 版本 6.1.1 / 文档 / run_all_tests.ps1 / v6.0.1 预检语义")
    check("J1 version.py：__version__=6.1.1，VERSION_LINE 含 v6.1.1",
          version.__version__ == "6.1.1" and "v6.1.1" in version.VERSION_LINE, version.VERSION_LINE)
    outs = {}
    for nm in ("dab.py", "bridge.py", "wb_chat.py"):
        r = subprocess.run([sys.executable, str(BASE / nm), "--version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        outs[nm] = (r.returncode, (r.stdout or "") + (r.stderr or ""))
    check("J2 dab/bridge/wb_chat --version 输出一致（v6.1.1）",
          all(rc == 0 and "v6.1.1" in o for rc, o in outs.values()), str(outs))

    r = subprocess.run([sys.executable, str(BASE / "dab.py"), "--help"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    helptxt = (r.stdout or "") + (r.stderr or "")
    check("J3 dab.py --help 列出 check/say/ask/inbox/answer/notify 六个新子命令",
          all(k in helptxt for k in ("check", "say", "ask", "inbox", "answer", "notify")), helptxt[:400])

    skill_raw = (SKILL_DIR / "SKILL.md").read_bytes()
    skill = skill_raw.decode("utf-8")
    check("J4 SKILL.md ≤8KB 且含新命令词/消息箱/v6.1/6.0/5.14.3 与既有必含词",
          len(skill_raw) <= 8192 and all(k in skill for k in (
              "check", "say", "ask", "answer", "inbox", "notify", "消息箱", "v6.1", "6.0", "5.14.3",
              "read|parse|write|verify|done", "0–100", "--chat", "--chat-strict", "| 7 |", "status --repair"))
          and "v4.10" not in skill and "5.14.2" not in skill, f"{len(skill_raw)} bytes")
    manual = (SKILL_DIR / "references" / "操作手册.md").read_text(encoding="utf-8")
    readme = (BASE / "README.md").read_text(encoding="utf-8")
    for nm, txt in (("操作手册", manual), ("scripts/README", readme)):
        miss = [k for k in ("6.1.1", "消息箱", "check", "say", "ask", "answer", "inbox", "notify",
                            "URGENT", "msg_audit") if k not in txt]
        check(f"J5 {nm} 写入 v6.1 消息箱命令与协议关键词，无旧版本残留",
              not miss and "v4.10" not in txt and "5.14.2" not in txt, f"missing={miss}")
    ps1 = (BASE / "run_all_tests.ps1").read_text(encoding="utf-8")
    try:
        suites_block = ps1.split("$suites = if", 1)[1].split('Write-Host "== [2/2]', 1)[0]
    except Exception:  # noqa: BLE001
        suites_block = ""
    offline_block = suites_block.split("} else {", 1)[1] if "} else {" in suites_block else suites_block
    check("J6 run_all_tests.ps1 登记 test_v6_1_offline.py（离线清单 18 套件）并编译 msgbox.py",
          "test_v6_1_offline.py" in offline_block and "msgbox.py" in ps1
          and offline_block.count(".py") == 18, f"count={offline_block.count('.py')}")
    check("J7 v6.0.1 预检语义：ABORT_BTN_DISABLED 不在 WB_SEND_PRE_JS（预检不因 disabled 拒绝），仍在 WB_SEND_ATOMIC_JS",
          "ABORT_BTN_DISABLED" not in getattr(bridge, "WB_SEND_PRE_JS", "")
          and "ABORT_BTN_DISABLED" in getattr(bridge, "WB_SEND_ATOMIC_JS", ""))
    check("J8 msgbox 仅依赖标准库（模块可独立导入）",
          msgbox.SCHEMA == 1 and msgbox.ASK_LIMIT_PER_TASK == 5 and msgbox.LIVE_PREFIX == "[M-{mid}][task {task}][from {frm}]")


# =========================================================================== K
def test_k_v611_fixes(tmp: Path):
    print("K. v6.1.1 会签修复回归（D1–D8 / S1–S5）")

    # K1 长字段不产坏 JSON / id、reply_to fail-fast / task 截断
    ws = tmp / "ws_k1"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "长字段", chat="")
    m = msgbox.make_msg("workbuddy", tid, "ask", "正文" * 1500,
                        options=["选项" * 100, "乙" * 500] * 10,
                        default="默认" * 150, meta={"big": "x" * 4000})
    res = msgbox.append(ws, m)
    p_db = msgbox.file_path(ws, "to_doubao")
    line = [ln for ln in p_db.read_text(encoding="utf-8").splitlines() if ln.strip()][-1]
    try:
        obj = json.loads(line)
        ok_json = isinstance(obj, dict)
    except Exception:  # noqa: BLE001
        obj, ok_json = {}, False
    check("K1 超长非文本字段：单行 ≤2048B、仍是合法 JSON、meta/options 清空、default≤100、text 以…结尾",
          ok_json and len(line.encode("utf-8")) <= 2048 and res.get("truncated") is True
          and obj.get("options") == [] and obj.get("meta") == {}
          and len(obj.get("default", "")) <= 100 and str(obj.get("text", "")).endswith("…")
          and any(a.get("event") == "truncated" and a.get("msg_id") == obj.get("id") for a in audits(ws)),
          f"ok_json={ok_json} bytes={len(line.encode('utf-8'))} trunc={res.get('truncated')} "
          f"opts={len(obj.get('options') or [])} meta={len(obj.get('meta') or {})}")
    before_n = len(p_db.read_text(encoding="utf-8").splitlines())
    bad = msgbox.make_msg("workbuddy", tid, "note", "id 太长")
    bad["id"] = "X" * 257
    err_id = ""
    try:
        msgbox.append(ws, bad)
    except ValueError as e:
        err_id = str(e)
    bad2 = msgbox.make_msg("doubao", tid, "answer", "回复", reply_to="Y" * 257)
    err_rt = ""
    try:
        msgbox.append(ws, bad2)
    except ValueError as e:
        err_rt = str(e)
    after_n = len(p_db.read_text(encoding="utf-8").splitlines())
    check("K2 id/reply_to 超 256 字节：fail-fast ValueError（中文说明）且不落盘",
          "256" in err_id and "256" in err_rt and before_n == after_n, f"{err_id} | {err_rt} {before_n}->{after_n}")
    long_task = "T" * 200
    res_t = msgbox.append(ws, msgbox.make_msg("workbuddy", long_task, "note", "任务号超长"))
    tm = res_t["msg"]
    check("K3 task 超 120 字符：截断到 120 并标 truncated，落盘合法",
          len(tm.get("task", "")) == 120 and tm.get("task", "").endswith("…") and res_t.get("truncated") is True
          and any(a.get("event") == "truncated" and a.get("msg_id") == tm.get("id") for a in audits(ws)),
          f"len={len(tm.get('task', ''))}")
    rc_l, out_l = T.run("say", ws, "--task", tid, "--type", "note", "--text", "长" * 3000)
    line_l = [ln for ln in p_db.read_text(encoding="utf-8").splitlines() if ln.strip()][-1]
    try:
        obj_l = json.loads(line_l)
        ok_l = isinstance(obj_l, dict)
    except Exception:  # noqa: BLE001
        obj_l, ok_l = {}, False
    check("K4 CLI 超长正文（3000 汉字）：落盘仍是合法 JSON、单行 ≤2048B、以…结尾",
          rc_l == 0 and ok_l and len(line_l.encode("utf-8")) <= 2048 and obj_l.get("text", "").endswith("…"),
          f"rc={rc_l} bytes={len(line_l.encode('utf-8'))} json={ok_l} out={out_l[:120]}")

    # K5 D1：超时 ask 视为已消费（continue / blocked），游标可越过；blocked_by WARNING
    ws = tmp / "ws_k2"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "超时ask", chat="")
    rc_a, _ = T.run("ask", ws, "--task", tid, "--text", "超时继续题", "--default", "continue", "--timeout", "0.2")
    rc_u, out_u = T.run("inbox", ws, "--unread", "--json")
    rc_ack, out_ack = T.run("inbox", ws, "--ack", "--json")
    ja = json.loads(out_ack)
    cur_off = (ja.get("cursor") or {}).get("offset", 0)
    check("K5 超时 ask（continue）：inbox --unread 不再列它，--ack 后豆包游标越过（不再卡死）",
          rc_a == 0 and rc_u == 0 and json.loads(out_u).get("count") == 0 and rc_ack == 0 and cur_off > 0
          and any(a.get("event") == "timeout" and a.get("msg_id") for a in audits(ws)),
          f"rc_a={rc_a} unread={out_u[:160]} off={cur_off}")
    tid_b, _, _, _ = send_task(ws, tmp, "阻塞ask", chat="")
    rc_b, out_b = T.run("ask", ws, "--task", tid_b, "--text", "超时阻塞题", "--on-timeout", "blocked", "--timeout", "0.2")
    rc_u2, out_u2 = T.run("inbox", ws, "--unread", "--json")
    check("K6 超时 ask（blocked）：ask rc=3 且 inbox --unread 不再列它",
          rc_b == 3 and rc_u2 == 0 and json.loads(out_u2).get("count") == 0, f"rc_b={rc_b} unread={out_u2[:200]}")

    ws = tmp / "ws_k2b"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "挡游标", chat="")
    m_other = msgbox.make_msg("workbuddy", "T-OTHER-999", "note", "别的任务挡着")
    m_own = msgbox.make_msg("workbuddy", tid, "note", "本任务消息")
    msgbox.append(ws, m_other)
    msgbox.append(ws, m_own)
    rc_s, out_s = T.run("inbox", ws, "--task", tid, "--ack")
    cur_d = json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))
    check("K7 inbox --ack 游标未前进且被别任务消息挡住：仍 rc=0 但打 WARNING（含 blocked_by）",
          rc_s == 0 and "WARNING" in out_s and "游标未前进" in out_s and m_other["id"] in out_s and cur_d.get("offset") == 0,
          out_s[-500:])
    T.run("inbox", ws, "--ack")
    cur_d2 = json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))
    check("K8 再跑全量 inbox --ack 后游标正常前进", cur_d2.get("offset", 0) > 0, str(cur_d2))

    # K9 D3：last_id 校验 / write_cursor 防呆 / reset_reason 回传
    ws = tmp / "ws_k3"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "last_id", chat="")
    mm1 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "甲"))["msg"]
    mm2 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "乙"))["msg"]
    p_db = msgbox.file_path(ws, "to_doubao")
    raw = p_db.read_bytes()
    off1 = raw.find(b"\n") + 1
    cur_p = ws / "消息箱" / "cursors" / "doubao.json"
    cur_p.write_text(json.dumps({"offset": off1, "last_id": "WRONG-ID", "updated": ""}), encoding="utf-8")
    ms, cur, reset, reason = msgbox.read_new_ex(ws, "doubao")
    check("K9 游标 last_id 不一致：归零重放（从 0 读全量）、reset_reason=last_id_mismatch + audit",
          reset is True and reason == "last_id_mismatch" and len(ms) == 2 and cur.get("offset") == 0
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "last_id_mismatch" for a in audits(ws)),
          f"reset={reset} reason={reason} n={len(ms)}")
    cur_p.write_text(json.dumps({"offset": off1, "last_id": "", "updated": ""}), encoding="utf-8")
    ms2, cur2, reset2, reason2 = msgbox.read_new_ex(ws, "doubao")
    check("K10 游标 offset>0 但 last_id 为空：last_id_missing 归零重放",
          reset2 is True and reason2 == "last_id_missing" and len(ms2) == 2, f"{reset2} {reason2} n={len(ms2)}")
    wd = msgbox.write_cursor(ws, "doubao", off1, "")
    check("K11 write_cursor(offset>0, last_id='') 强制归零并记 audit",
          wd.get("offset") == 0 and wd.get("last_id") == ""
          and any(a.get("event") == "cursor_reset" and a.get("reason") == "last_id_missing" and a.get("agent") == "doubao"
                  for a in audits(ws)), str(wd))
    msgbox.write_cursor(ws, "doubao", off1, mm1["id"])
    ms3, cur3, reset3, reason3 = msgbox.read_new_ex(ws, "doubao")
    check("K12 游标 offset+last_id 匹配：只返回其后新消息（乙），不重置",
          reset3 is False and reason3 == "" and len(ms3) == 1 and ms3[0].get("id") == mm2["id"], f"{reset3} {reason3} {len(ms3)}")
    cur_p.write_text(json.dumps({"offset": off1, "last_id": "WRONG-ID", "updated": ""}), encoding="utf-8")
    rc_j, out_j = T.run("inbox", ws, "--new", "--json")
    jj = json.loads(out_j)
    check("K13 inbox --new --json 回传 reset/reset_reason（last_id_mismatch）",
          rc_j == 0 and jj.get("reset") is True and jj.get("reset_reason") == "last_id_mismatch" and jj.get("count") == 2,
          f"rc={rc_j} reset={jj.get('reset')} reason={jj.get('reset_reason')} count={jj.get('count')}")
    cur_p.write_text(json.dumps({"offset": off1, "last_id": "WRONG-ID", "updated": ""}), encoding="utf-8")
    rc_t, out_t = T.run("inbox", ws, "--new")
    check("K14 inbox --new 文本输出 reset_reason", rc_t == 0 and "游标已重置（last_id_mismatch）" in out_t, out_t[:240])

    # K15 D4：answer 只能答 ask；close 后拒答；先答后关合法；状态 fold close 优先
    ws = tmp / "ws_k4"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "答复语义", chat="")
    note = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "不是问句"))["msg"]
    rc_na, out_na = T.run("answer", ws, note["id"], "乱答")
    check("K15 answer 非 ask 目标：rc=1 拒答 + audit answer_reject(reason=not_ask)，不追加 answer",
          rc_na == 1 and "仅可答复 ask" in out_na
          and any(a.get("event") == "answer_reject" and a.get("reason") == "not_ask" and a.get("msg_id") == note["id"] for a in audits(ws))
          and not any(x.get("type") == "answer" and x.get("reply_to") == note["id"] for x in msgbox.all_msgs(ws, "to_workbuddy")),
          f"rc={rc_na} {out_na[:160]}")
    a2 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "ask", "先答后关", default="continue"))["msg"]
    rc_an, out_an = T.run("answer", ws, a2["id"], "先给答复")
    rc_cl, out_cl = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "答完再关", "--reply-to", a2["id"])
    idx4 = msgbox.build_index(ws)
    check("K16 先答后关合法；同时有 answer 与 close 时状态折叠为 closed（close 优先）",
          rc_an == 0 and rc_cl == 0 and msgbox.derive_status(a2, idx4["replies"]) == "closed", f"{rc_an} {rc_cl} {out_cl[:160]}")
    rc_ac, out_ac = T.run("answer", ws, a2["id"], "关了再答")
    check("K17 已 close 的 ask 再 answer：rc=1 拒答 + audit answer_after_close",
          rc_ac == 1 and "已关闭" in out_ac
          and any(a.get("event") == "answer_after_close" and a.get("msg_id") == a2["id"] for a in audits(ws)),
          f"rc={rc_ac} {out_ac[:160]}")

    ws = tmp / "ws_k4c"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "等关闭", chat="")
    p = popen_dab("ask", ws, "--task", tid, "--text", "等关闭的提问", "--default", "continue", "--timeout", "10")
    ask_c = wait_ask(ws, tid, timeout=5)
    t0c = time.time()
    rc_close_c, out_close_c = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "豆包关闭", "--reply-to", (ask_c or {}).get("id", ""))
    o, e = p.communicate(timeout=15)
    elapsed = time.time() - t0c
    try:
        jc = json.loads(o)
    except Exception:  # noqa: BLE001
        jc = {}
    check("K18 ask 等待中遇 close：优先按关闭结束（rc=0，JSON closed=true，不等满超时）",
          bool(ask_c) and rc_close_c == 0 and p.returncode == 0 and jc.get("closed") is True and elapsed < 6.0,
          f"rc={p.returncode} json={jc} elapsed={elapsed:.2f}s err={e[:120]}")

    # K19 D5：receipt/answer 业务唯一性（锁内）+ 并发去重
    ws = tmp / "ws_k5"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "唯一性", chat="")
    n5 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "待回执"))["msg"]
    r1 = msgbox.append(ws, msgbox.make_msg("doubao", tid, "receipt", "已读1", reply_to=n5["id"], urgency="info"))
    r2 = msgbox.append(ws, msgbox.make_msg("doubao", tid, "receipt", "已读2", reply_to=n5["id"], urgency="info"))
    check("K19 同 reply_to 第二条 receipt：append 判重（duplicate=True，不落盘，返回已有消息）+ audit unique_reply",
          r1.get("duplicate") is False and r2.get("duplicate") is True and r2["msg"]["id"] == r1["msg"]["id"]
          and len([x for x in msgbox.all_msgs(ws, "to_workbuddy") if x.get("type") == "receipt" and x.get("reply_to") == n5["id"]]) == 1
          and any(a.get("event") == "unique_reply" and a.get("type") == "receipt" for a in audits(ws)),
          f"{r1.get('duplicate')} {r2.get('duplicate')}")
    wr = msgbox.write_receipt(ws, "doubao", n5)
    check("K20 write_receipt 已有 receipt 时返回 None（不新增）", wr is None, str(wr))

    n6 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "并发回执"))["msg"]
    pa = popen_dab("inbox", ws, "--ack")
    pb = popen_dab("inbox", ws, "--ack")
    oa, ea = pa.communicate(timeout=20)
    ob, eb = pb.communicate(timeout=20)
    cnt_rcpt = len([x for x in msgbox.all_msgs(ws, "to_workbuddy")
                    if x.get("type") == "receipt" and x.get("reply_to") == n6["id"] and x.get("from") == "doubao"])
    check("K21 两个 inbox --ack 并发：不产生重复 receipt（同一 reply_to 仅 1 条），两者均不崩",
          pa.returncode == 0 and pb.returncode == 0 and cnt_rcpt == 1
          and "Traceback" not in (oa + ea + ob + eb), f"rc={pa.returncode},{pb.returncode} cnt={cnt_rcpt}")

    a5 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "ask", "并发作答", default="continue"))["msg"]
    p1 = popen_dab("answer", ws, a5["id"], "并发答案一")
    p2 = popen_dab("answer", ws, a5["id"], "并发答案二")
    o1, e1 = p1.communicate(timeout=20)
    o2, e2 = p2.communicate(timeout=20)
    ans_cnt = len([x for x in msgbox.all_msgs(ws, "to_workbuddy") if x.get("type") == "answer" and x.get("reply_to") == a5["id"]])
    check("K22 两个 answer 并发：仅 1 条 answer 落盘，另一个 rc=1（不重复追加）",
          sorted([p1.returncode, p2.returncode]) == [0, 1] and ans_cnt == 1 and "Traceback" not in (o1 + e1 + o2 + e2),
          f"rc={p1.returncode},{p2.returncode} cnt={ans_cnt} {o1[:100]} | {o2[:100]}")

    # K23 D6：inbox --new --task 过滤不改游标 + cross audit + --ack 提示
    ws = tmp / "ws_k6"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "甲任务", chat="")
    tid_b, _, _, _ = send_task(ws, tmp, "乙任务", chat="")
    ma = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "甲的消息"))["msg"]
    mb = msgbox.append(ws, msgbox.make_msg("workbuddy", tid_b, "note", "乙的消息"))["msg"]
    rc_nf, out_nf = T.run("inbox", ws, "--new", "--task", tid_b, "--json")
    jnf = json.loads(out_nf)
    check("K23 inbox --new --task 只展示本任务消息；他任务记 cross_task_reject(cmd=inbox-new)；不推进游标（不建游标文件）",
          rc_nf == 0 and jnf.get("count") == 1 and jnf["messages"][0]["id"] == mb["id"]
          and any(a.get("event") == "cross_task_reject" and a.get("cmd") == "inbox-new" and a.get("msg_id") == ma["id"] for a in audits(ws))
          and not (ws / "消息箱" / "cursors" / "doubao.json").exists(), f"rc={rc_nf} {jnf.get('count')}")
    rc_nfa, out_nfa = T.run("inbox", ws, "--new", "--task", tid_b, "--allow-other-task", "--json")
    jnfa = json.loads(out_nfa)
    check("K24 inbox --new --task --allow-other-task 放行他任务消息并记 audit",
          rc_nfa == 0 and jnfa.get("count") == 2
          and any(a.get("event") == "allow_other_task" and a.get("cmd") == "inbox" for a in audits(ws)),
          f"count={jnfa.get('count')}")
    rc_na, out_na = T.run("inbox", ws, "--new", "--ack", "--task", tid_b)
    cd_a = json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))
    rcpt = [x for x in msgbox.all_msgs(ws, "to_workbuddy") if x.get("type") == "receipt" and x.get("reply_to") == mb["id"]]
    check("K25 inbox --new --ack --task：回执本任务消息，但游标被更早的他任务未处理消息挡住 → WARNING，rc=0",
          rc_na == 0 and len(rcpt) == 1 and cd_a.get("offset") == 0 and "WARNING" in out_na and ma["id"] in out_na,
          f"rc={rc_na} off={cd_a.get('offset')} rcpt={len(rcpt)} out={out_na[-300:]}")
    T.run("inbox", ws, "--ack")
    cd_b = json.loads((ws / "消息箱" / "cursors" / "doubao.json").read_text(encoding="utf-8"))
    check("K26 全量 inbox --ack 处理后游标前进", cd_b.get("offset", 0) > 0, str(cd_b))

    # K27 D7：timeout/interval 非法数字（nan/inf → rc=1 无 Traceback；abc → rc=2 中文）
    ws = tmp / "ws_k7"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "参数校验", chat="")

    def _run_raw(*args):
        r = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "dab.py")] + [str(x) for x in args],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        return r.returncode, (r.stdout or ""), (r.stderr or "")

    rc_nan, o_nan, e_nan = _run_raw("ask", ws, "--task", tid, "--text", "参数", "--default", "continue", "--timeout", "nan")
    rc_inf, o_inf, e_inf = _run_raw("inbox", ws, "--watch", "--timeout", "inf", "--interval", "0.1")
    rc_ivn, o_ivn, e_ivn = _run_raw("inbox", ws, "--watch", "--timeout", "0.2", "--interval", "inf")
    check("K27 nan/inf：ask --timeout / inbox --watch --timeout / --interval 均 rc=1、中文报错、无 Traceback",
          rc_nan == 1 and rc_inf == 1 and rc_ivn == 1
          and all("Traceback" not in (x + y) for x, y in ((o_nan, e_nan), (o_inf, e_inf), (o_ivn, e_ivn)))
          and "有限数字" in (o_nan + e_nan) and "有限数字" in (o_inf + e_inf) and "有限数字" in (o_ivn + e_ivn),
          f"{rc_nan} {rc_inf} {rc_ivn} | {o_nan[:80]} | {o_inf[:80]} | {o_ivn[:80]}")
    rc_abc, o_abc, e_abc = _run_raw("ask", ws, "--task", tid, "--text", "参数", "--default", "continue", "--timeout", "abc")
    rc_iabc, o_iabc, e_iabc = _run_raw("inbox", ws, "--watch", "--timeout", "abc")
    rc_vabc, o_vabc, e_vabc = _run_raw("inbox", ws, "--watch", "--interval", "abc")
    check("K28 非数字参数：argparse rc=2、中文提示「需要数字」、无 Traceback",
          rc_abc == 2 and rc_iabc == 2 and rc_vabc == 2
          and all("需要数字" in (o + e) and "Traceback" not in (o + e) for o, e in ((o_abc, e_abc), (o_iabc, e_iabc), (o_vabc, e_vabc))),
          f"{rc_abc},{rc_iabc},{rc_vabc} | {e_abc[:100]} | {e_iabc[:100]} | {e_vabc[:100]}")
    rc_neg, o_neg, e_neg = _run_raw("inbox", ws, "--watch", "--timeout", "-1", "--interval", "0.1", "--json")
    jneg = json.loads(o_neg) if o_neg.strip().startswith("{") else {}
    check("K29 inbox --watch timeout=-1 夹取 0 → 立刻 rc=2 超时（无 Traceback）",
          rc_neg == 2 and jneg.get("timeout") is True and "Traceback" not in (o_neg + e_neg), f"rc={rc_neg} {o_neg[:120]} {e_neg[:120]}")

    # K30 D8：坏 to 行 / 坏 JSON 行不穿透，且记 audit
    ws = tmp / "ws_k8"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "坏行", chat="")
    p_db = msgbox.file_path(ws, "to_doubao")
    bad_to = msgbox.make_msg("workbuddy", tid, "note", "错收件人")
    bad_to["to"] = "workbuddy"
    with open(p_db, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(bad_to, ensure_ascii=False) + "\n")
    rc_bn, out_bn = T.run("inbox", ws, "--new", "--json")
    rc_bu, out_bu = T.run("inbox", ws, "--unread", "--json")
    rc_bw, out_bw = T.run("inbox", ws, "--watch", "--timeout", "0.4", "--interval", "0.1", "--json")
    check("K30 坏 to 行：--new / --unread / --watch 都不展示，各记 cross_task_reject(reason=bad_to)，--watch 仍超时 rc=2",
          rc_bn == 0 and json.loads(out_bn).get("count") == 0
          and rc_bu == 0 and json.loads(out_bu).get("count") == 0 and rc_bw == 2
          and any(a.get("event") == "cross_task_reject" and a.get("reason") == "bad_to" and a.get("cmd") == "inbox-new" for a in audits(ws))
          and any(a.get("event") == "cross_task_reject" and a.get("reason") == "bad_to" and a.get("cmd") == "inbox" for a in audits(ws))
          and any(a.get("event") == "cross_task_reject" and a.get("reason") == "bad_to" and a.get("cmd") == "inbox-watch" for a in audits(ws)),
          f"rc={rc_bn},{rc_bu},{rc_bw} n={json.loads(out_bn).get('count')},{json.loads(out_bu).get('count')}")
    with open(p_db, "a", encoding="utf-8", newline="\n") as f:
        f.write("{这不是合法JSON\n")
    pos_bad = p_db.read_bytes().find("{这不是".encode("utf-8"))
    rc_bl, out_bl = T.run("inbox", ws, "--new", "--json")
    T.run("inbox", ws, "--new", "--json")
    bl_audits = [a for a in audits(ws) if a.get("event") == "bad_line" and a.get("offset") == pos_bad]
    check("K31 坏 JSON 行：--new 不崩、不静默（audit bad_line，同位置只记一次）",
          rc_bl == 0 and json.loads(out_bl).get("count") == 0 and len(bl_audits) == 1
          and "to_doubao.jsonl" in str(bl_audits[0].get("msg_id", "")), f"rc={rc_bl} audits={bl_audits}")

    # K32 S1：URGENT 历史累计 vs 待处理
    ws = tmp / "ws_k9"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "URGENT累计", chat="")
    rc_blk, _ = T.run("say", ws, "--task", tid, "--type", "blocked", "--text", "紧急阻塞")
    rc_s1, out_s1 = T.run("inbox", ws, "--summary", "--json")
    js1 = json.loads(out_s1)
    T.run("inbox", ws, "--ack", "--json")
    rc_s2, out_s2 = T.run("inbox", ws, "--summary", "--json")
    js2 = json.loads(out_s2)
    rc_b, out_b = T.run("board", ws)
    rc_bj, out_bj = T.run("board", ws, "--json")
    jbj = json.loads(out_bj).get("msgbox", {})
    check("K32 URGENT 保留历史累计，新增 pending_urgent：回执后 urgent=1 不变、pending_urgent 1→0；board 文案/JSON 同步",
          rc_blk == 0 and rc_s1 == 0 and rc_s2 == 0 and js1["summary"]["urgent"] == 1 and js1["summary"]["pending_urgent"] == 1
          and js2["summary"]["urgent"] == 1 and js2["summary"]["pending_urgent"] == 0
          and "URGENT 累计 1（待处理 0）" in out_b and rc_b == 0
          and rc_bj == 0 and jbj.get("urgent") == 1 and jbj.get("pending_urgent") == 0,
          f"summary1={js1.get('summary')} summary2={js2.get('summary')} board={out_b[-260:]}")
    jnb = msgbox.digest(tmp / "no_box_ws")
    check("K33 无消息箱 digest 也含 pending_urgent=0", jnb.get("box") is False and jnb.get("pending_urgent") == 0, str(jnb))

    # K34 S2：notify close 轻量校验
    ws = tmp / "ws_k10"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "关闭校验", chat="")
    tid2, _, _, _ = send_task(ws, tmp, "关闭校验二", chat="")
    rc1, out1 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "无问句可关")
    last_rej = [a for a in audits(ws) if a.get("event") == "notify_reject"]
    check("K34 notify close 无打开 ask：rc=1 + audit notify_reject(no_open_ask)",
          rc1 == 1 and "被拒绝" in out1 and last_rej and last_rej[-1].get("reason") == "no_open_ask", f"{rc1} {out1[:140]} {last_rej[-1:]}")
    a1 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "ask", "待关闭一", default="continue"))["msg"]
    rc2, out2 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "关闭一", "--reply-to", a1["id"])
    rc3, out3 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "重复关闭", "--reply-to", a1["id"])
    n_close = len([x for x in msgbox.all_msgs(ws, "to_workbuddy") if x.get("type") == "close" and x.get("reply_to") == a1["id"]])
    check("K35 notify close 已存在 ask：首次 rc=0；重复 close rc=1(already_closed) 且不写第二条",
          rc2 == 0 and rc3 == 1 and n_close == 1
          and any(a.get("event") == "notify_reject" and a.get("reason") == "already_closed" for a in audits(ws)),
          f"{rc2} {rc3} n={n_close}")
    rc4, out4 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "不存在", "--reply-to", "NO-SUCH-ID")
    n1 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "note", "不是 ask"))["msg"]
    rc5, out5 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "关 note", "--reply-to", n1["id"])
    a_other = msgbox.append(ws, msgbox.make_msg("workbuddy", tid2, "ask", "他任务的问句", default="continue"))["msg"]
    rc6, out6 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "跨任务", "--reply-to", a_other["id"])
    rejs = [a.get("reason") for a in audits(ws) if a.get("event") == "notify_reject"]
    check("K36 notify close 拒绝三类：reply_to 不存在 / 不是 ask / 跨任务（均 rc=1 + audit）",
          rc4 == 1 and rc5 == 1 and rc6 == 1
          and "reply_to_not_found" in rejs and "reply_to_not_ask" in rejs and "cross_task" in rejs,
          f"{rc4},{rc5},{rc6} reasons={rejs}")
    a3 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "ask", "自动选最新一", default="continue"))["msg"]
    a4 = msgbox.append(ws, msgbox.make_msg("workbuddy", tid, "ask", "自动选最新二", default="continue"))["msg"]
    rc7, out7 = T.run("notify", ws, "--task", tid, "--type", "close", "--text", "自动关最新")
    closes = [x for x in msgbox.all_msgs(ws, "to_workbuddy") if x.get("type") == "close" and x.get("task") == tid]
    check("K37 close 省略 --reply-to：自动挂该任务最新未关闭 ask，不误关更早的打开 ask",
          rc7 == 0 and closes and closes[-1].get("reply_to") == a4["id"]
          and not any(x.get("type") == "close" and x.get("reply_to") == a3["id"] for x in msgbox.all_msgs(ws, "to_workbuddy")),
          f"rc={rc7} last={closes[-1].get('reply_to') if closes else None} want={a4['id']}")

    # K38 S5：options 保序去重；default 不在 options 仅 WARNING 不拒绝
    ws = tmp / "ws_k11"
    T.run("init", ws)
    tid, _, _, _ = send_task(ws, tmp, "选项校验", chat="")
    rc_o, o_o, e_o = _run_raw("ask", ws, "--task", tid, "--text", "选哪项", "--options", "A|B|A|B",
                              "--default", "C", "--timeout", "0.2")
    asks = [x for x in msgbox.all_msgs(ws, "to_doubao") if x.get("type") == "ask"]
    try:
        jo = json.loads(o_o)
    except Exception:  # noqa: BLE001
        jo = {}
    check("K38 ask options 保序去重（A|B|A|B→[A,B]）；default 不在 options 仅 stderr WARNING，仍 rc=0 按默认继续",
          rc_o == 0 and jo.get("used_default") is True and jo.get("answer_text") == "C"
          and asks and asks[-1].get("options") == ["A", "B"] and asks[-1].get("default") == "C"
          and "WARNING" in e_o and "不在 --options" in e_o, f"rc={rc_o} jo={jo} opts={asks[-1].get('options') if asks else None} err={e_o[:200]}")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_v61_"))
    try:
        test_a_basics(tmp)
        test_b_hooks(tmp)
        test_c_check_inbox(tmp)
        test_d_say_notify_live(tmp)
        test_e_ask(tmp)
        test_f_cross_task(tmp)
        test_g_legacy_ws(tmp)
        test_h_cursor_rotate(tmp)
        test_i_hooks_board_wait_escort(tmp)
        test_j_version_docs_ps1(tmp)
        test_k_v611_fixes(tmp)
    finally:
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
    print()
    print(f"通过 {PASS} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for x in FAIL:
            print("  -", x)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
