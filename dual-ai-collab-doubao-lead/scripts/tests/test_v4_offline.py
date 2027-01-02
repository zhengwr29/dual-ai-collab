#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4 离线测试（不碰真实智能体，bridge 页面交互全部打桩）：
  A. 退回后 DONE 指纹：verify 记录 returned_done_sig，_sync 不把旧 DONE 当新交卷
  B. escort 退回闭环：验收不过 → 发【退回待返工】→ 对方重写 DONE → 再验收 → 归档（不再死循环）
  C. blocked 升级：DONE status=blocked → 不催返工，rc=5，只验收一次
  D. 报告箱按工作区隔离：同任务号不同 ws 不串台；全局旧报告不串台；bridge.py report --ws 落本工作区
  E. escort 实时进度播报（[进度] pct=…）；已有的老报告只报条数
  F. 卡住检测告警；--auto-stop 停手 + 发【续跑】 → 对方续跑交卷 → 验收归档
  G. collect 生成 验收摘要.md（产物 sha256 + 进度报告轨迹）
  H. run 串行队列：2 个 WB 任务自动跑完（每任务 newchat→push→escort）、历史 Loomy 任务跳过、日志落盘
  I. run 遇 blocked 暂停：不跑后续任务
跑法：python -X utf8 tests\\test_v4_offline.py
"""
import argparse
import contextlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DAB = BASE / "dab.py"
BRIDGE = BASE / "bridge.py"
sys.path.insert(0, str(BASE))
import bridge  # noqa: E402
import dab  # noqa: E402

PASS, FAIL = 0, []


def run(*args):
    r = subprocess.run([sys.executable, str(DAB), *map(str, args)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def new_task(ws, tmp, title, agent="workbuddy"):
    bp = tmp / f"brief_{title}.md"
    bp.write_text("按任务卡写 3 行成绩 CSV（A001 92 / A002 85 / A003 78）并写 DONE", encoding="utf-8")
    rc, out = run("send", ws, "--to", agent, "--title", title, "--brief", bp,
                  "--columns", "密号,得分", "--key", "密号", "--min-rows", "3", "--out", "out.csv")
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    return sorted(st["tasks"])[-1], rc, out


def write_bad_outputs(ws, tid):
    """表头写错列（密号,分数），缺必需列「得分」+ DONE 说 ok → verify 必退回。"""
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t = st["tasks"][tid]
    (ws / t["outputs"][0]["path"]).write_text("密号,分数\nA001,92\nA002,85\nA003,78\n", encoding="utf-8")
    (ws / t["done_file"]).write_text(json.dumps(
        {"task": tid, "agent": "workbuddy", "status": "ok", "rows": 3, "notes": "第一版（表头写错）"}, ensure_ascii=False),
        encoding="utf-8")


def write_good_outputs(ws, tid, notes="已修正"):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t = st["tasks"][tid]
    (ws / t["outputs"][0]["path"]).write_text("密号,得分\nA001,92\nA002,85\nA003,78\n", encoding="utf-8")
    (ws / t["done_file"]).write_text(json.dumps(
        {"task": tid, "agent": "workbuddy", "status": "ok", "rows": 3, "notes": notes}, ensure_ascii=False),
        encoding="utf-8")


def write_blocked(ws, tid, notes="缺输入文件，做不了"):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t = st["tasks"][tid]
    (ws / t["outputs"][0]["path"]).write_text("密号,得分\nA001,92\nA002,85\nA003,78\n", encoding="utf-8")
    (ws / t["done_file"]).write_text(json.dumps(
        {"task": tid, "agent": "workbuddy", "status": "blocked", "rows": 3, "notes": notes}, ensure_ascii=False),
        encoding="utf-8")


def wb_state(last_id, title="已完成 4s", text="", busy=False):
    return {"len": 100, "busy": busy, "tail": "t", "frames": 1,
            "last": {"id": last_id, "status": "complete", "title": title, "text": text, "time": "17:40"}}


def stash_bridge():
    return {k: getattr(bridge, k) for k in ("check", "ensure_agent", "get_state", "send_text",
                                            "new_chat", "stop_agent", "wb_reply_ready")}


def restore_bridge(save):
    for k, v in save.items():
        setattr(bridge, k, v)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_v4_"))
    save = stash_bridge()
    try:
        # ------------------------------------------------------------ A. DONE 指纹 / _sync
        print("A. 退回后 DONE 指纹")
        wsA = tmp / "ws_a"
        run("init", wsA)
        tidA, rc, out = new_task(wsA, tmp, "指纹")
        write_bad_outputs(wsA, tidA)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_v = dab.cmd_verify(argparse.Namespace(chat="测试会话", ws=str(wsA), tid=tidA))
        stA = json.loads((wsA / "state.json").read_text(encoding="utf-8"))
        sig0 = stA["tasks"][tidA].get("returned_done_sig", "")
        check("verify 不过 → returned 且记下 DONE 指纹", rc_v == 1 and stA["tasks"][tidA]["status"] == "returned" and len(sig0) > 10, str(sig0))
        tA = stA["tasks"][tidA]
        dab._sync(wsA, stA, tA)
        check("旧 DONE 未变：_sync 不再升格（不回到 done_pending_verify）", tA["status"] == "returned")
        write_good_outputs(wsA, tidA, notes="重写后的新 DONE")
        stA = json.loads((wsA / "state.json").read_text(encoding="utf-8"))
        tA = stA["tasks"][tidA]
        check("DONE 变了：指纹不同", dab._done_sig(wsA, tA) != sig0)
        dab._sync(wsA, stA, tA)
        check("对方重写 DONE 后 _sync 才升格 done_pending_verify", tA["status"] == "done_pending_verify")

        # ------------------------------------------------------------ B. escort 退回闭环
        print("B. escort 退回→催办→重写→再验收→归档")
        wsB = tmp / "ws_b"
        run("init", wsB)
        tidB, rc, out = new_task(wsB, tmp, "退回闭环")
        write_bad_outputs(wsB, tidB)
        (wsB / "报告箱" / "report.jsonl").write_text(
            json.dumps({"agent": "workbuddy", "task": tidB, "pct": 0, "text": "开工"}, ensure_ascii=False) + "\n"
            + json.dumps({"agent": "workbuddy", "task": tidB, "pct": 100, "text": "完成（第一版）"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        sentB = []

        def fake_send_b(agent, text):
            sentB.append(text)
            if "【退回待返工】" in text:
                write_good_outputs(wsB, tidB, notes="按退回单改好表头")
            return True, "打桩已发送"

        bridge.get_state = lambda agent: wb_state("b1", text="旧回复")
        bridge.send_text = fake_send_b
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcB = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsB), tid=tidB, timeout=10, interval=0.02,
                                                    max_nudges=3, stuck_sec=0, auto_stop=False))
        o = buf.getvalue()
        stB = json.loads((wsB / "state.json").read_text(encoding="utf-8"))
        check("B 退回闭环最终归档 rc=0", rcB == 0 and stB["tasks"][tidB]["status"] == "collected", o[-800:])
        check("B 只发了 1 条【退回待返工】（带退回单路径）",
              len(sentB) == 1 and "【退回待返工】" in sentB[0] and "_退回单_1.md" in sentB[0], str(sentB))
        check("B 没有死循环：恰好验收 2 次（先退回、后通过），attempts=1",
              o.count("[验收]") == 2 and stB["tasks"][tidB]["attempts"] == 1,
              f"验收次数={o.count('[验收]')} attempts={stB['tasks'][tidB]['attempts']}")
        check("B 归档目录有 验收摘要.md 且含 sha256 与进度轨迹",
              (wsB / "shared" / tidB / "验收摘要.md").exists()
              and "sha256" in (wsB / "shared" / tidB / "验收摘要.md").read_text(encoding="utf-8")
              and "pct=100：完成（第一版）" in (wsB / "shared" / tidB / "验收摘要.md").read_text(encoding="utf-8"))

        # B2：真实节奏——发完退回催办后对方要干一会儿才重写 DONE（等待期间不能崩、不能重复催办）
        wsB2 = tmp / "ws_b2"
        run("init", wsB2)
        tidB2, _, _ = new_task(wsB2, tmp, "退回等待")
        write_bad_outputs(wsB2, tidB2)
        sentB2 = []
        poll2 = [0]

        def fake_send_b2(agent, text):
            sentB2.append(text)
            return True, "打桩已发送"

        def fake_get_b2(agent):
            poll2[0] += 1
            if poll2[0] >= 3:   # 对方干了一会儿才重写 DONE
                write_good_outputs(wsB2, tidB2, notes="慢慢改好了")
                return wb_state("b2-card", title="已完成 30s", text="改好了")
            return wb_state("b2-card", title="深度思考中", text="", busy=True)

        bridge.get_state = fake_get_b2
        bridge.send_text = fake_send_b2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcB2 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsB2), tid=tidB2, timeout=10, interval=0.02,
                                                     max_nudges=3, stuck_sec=0, auto_stop=False))
        o2 = buf.getvalue()
        stB2 = json.loads((wsB2 / "state.json").read_text(encoding="utf-8"))
        check("B2 等待对方返工期间没崩、只发 1 条退回催办、最终归档 rc=0",
              rcB2 == 0 and len(sentB2) == 1 and "【退回待返工】" in sentB2[0]
              and stB2["tasks"][tidB2]["status"] == "collected" and o2.count("[验收]") == 2, o2[-600:])

        # ------------------------------------------------------------ C. blocked 升级
        print("C. blocked → 不催返工，升级 rc=5")
        wsC = tmp / "ws_c"
        run("init", wsC)
        tidC, rc, out = new_task(wsC, tmp, "blocked升级")
        write_blocked(wsC, tidC)
        sentC = []
        bridge.get_state = lambda agent: wb_state("c1", text="旧回复")
        bridge.send_text = lambda agent, text: (sentC.append(text) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcC = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsC), tid=tidC, timeout=10, interval=0.02,
                                                    max_nudges=3, stuck_sec=0, auto_stop=False))
        o = buf.getvalue()
        stC = json.loads((wsC / "state.json").read_text(encoding="utf-8"))
        check("C blocked → rc=5", rcC == 5, f"rc={rcC}")
        check("C 没有发任何催办/退回消息", sentC == [], str(sentC))
        check("C 只验收一次（不空转）", o.count("[验收]") == 1, f"次数={o.count('[验收]')}")
        check("C 输出写明 blocked 与人工介入", "blocked" in o and "人工介入" in o, o[-400:])
        check("C 状态 blocked 且记下 blocked_notes，未归档、attempts 未增、不出退回单（v4.3 G-9）",
              stC["tasks"][tidC]["status"] == "blocked" and "缺输入文件" in stC["tasks"][tidC].get("blocked_notes", "")
              and not (wsC / "shared" / tidC).exists() and stC["tasks"][tidC].get("attempts", 0) == 0
              and not list((wsC / "tasks").glob(f"{tidC}_退回单_*.md"))
              and (wsC / "tasks" / f"{tidC}_阻塞说明.md").exists(),
              f"status={stC['tasks'][tidC]['status']} attempts={stC['tasks'][tidC].get('attempts')}")

        # ------------------------------------------------------------ D. 报告箱隔离
        print("D. 报告箱按工作区隔离")
        wsD1 = tmp / "ws_d1"
        wsD2 = tmp / "ws_d2"
        for w in (wsD1, wsD2):
            run("init", w)
        tidD1, _, _ = new_task(wsD1, tmp, "D1")
        tidD2, _, _ = new_task(wsD2, tmp, "D2")
        check("两个工作区任务号相同（都是 …-001）", tidD1 == tidD2, f"{tidD1} vs {tidD2}")
        (wsD1 / "报告箱" / "report.jsonl").write_text(
            json.dumps({"agent": "workbuddy", "task": tidD1, "pct": 0, "text": "A区开工"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        (wsD2 / "报告箱" / "report.jsonl").write_text(
            json.dumps({"agent": "workbuddy", "task": tidD2, "pct": 0, "text": "B区开工"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        # 全局旧报告箱里放一条同任务号的旧报告（不该被任何工作区算进来）
        old_global = dab.REPORT_FILE
        gtmp = tmp / "global_report.jsonl"
        gtmp.write_text(json.dumps({"agent": "workbuddy", "task": tidD1, "pct": 50, "text": "全局旧报告"}, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        dab.REPORT_FILE = gtmp
        r1 = dab._task_reports(wsD1, tidD1)
        r2 = dab._task_reports(wsD2, tidD2)
        dab.REPORT_FILE = old_global
        check("D 各读各的报告箱，不串台", [r["text"] for r in r1] == ["A区开工"] and [r["text"] for r in r2] == ["B区开工"], f"{r1} | {r2}")
        # bridge.py report --ws 写工作区报告箱并带 ws 字段
        r = subprocess.run([sys.executable, str(BRIDGE), "report", "workbuddy", "过半了", "--task", tidD1,
                            "--pct", "50", "--ws", str(wsD1)],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        r1b = dab._task_reports(wsD1, tidD1)
        check("D bridge.py report --ws 落到本工作区报告箱（带 ws 字段）",
              r.returncode == 0 and len(r1b) == 2 and r1b[-1]["text"] == "过半了" and r1b[-1].get("pct") == 50
              and Path(r1b[-1]["ws"]).resolve() == wsD1.resolve(), (r.stdout or "") + (r.stderr or "") + str(r1b))
        check("D 全局报告箱没有多出这条", "过半了" not in gtmp.read_text(encoding="utf-8"))
        check("D read_reports(ws=…) 可读工作区报告箱",
              any(x.get("text") == "过半了" for x in bridge.read_reports(10, ws=str(wsD1))))

        # ------------------------------------------------------------ E. 实时进度播报
        print("E. escort 实时进度播报")
        wsE = tmp / "ws_e"
        run("init", wsE)
        tidE, _, _ = new_task(wsE, tmp, "进度播报")
        (wsE / "报告箱" / "report.jsonl").write_text(
            json.dumps({"agent": "workbuddy", "task": tidE, "pct": 0, "text": "开工老报告"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        callsE = [0]

        def fake_get_e(agent):
            callsE[0] += 1
            if callsE[0] == 2:
                with (wsE / "报告箱" / "report.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"agent": "workbuddy", "task": tidE, "pct": 30, "text": "已读卡，写完一半"}, ensure_ascii=False) + "\n")
            if callsE[0] == 4:
                with (wsE / "报告箱" / "report.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"agent": "workbuddy", "task": tidE, "pct": 60, "text": "过半"}, ensure_ascii=False) + "\n")
            return wb_state("e1", text="旧回复")

        bridge.get_state = fake_get_e
        bridge.send_text = lambda agent, text: (True, "打桩已发送")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcE = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsE), tid=tidE, timeout=0.7, interval=0.1,
                                                    max_nudges=1, stuck_sec=0, auto_stop=False))
        o = buf.getvalue()
        check("E 新写的进度报告被实时打出来（pct=30 / pct=60）",
              "[进度] pct=30 :: 已读卡，写完一半" in o and "[进度] pct=60 :: 过半" in o, o)
        check("E 护航前已有的老报告只报条数、不重复打", "报告箱已有 1 条本任务进度报告" in o and "[进度] pct=0 :: 开工老报告" not in o, o)
        check("E 超时返回 rc=2", rcE == 2, str(rcE))

        # ------------------------------------------------------------ F. 卡住检测 + auto-stop
        print("F. 卡住检测 / --auto-stop")
        wsF = tmp / "ws_f"
        run("init", wsF)
        tidF, _, _ = new_task(wsF, tmp, "卡住检测")
        bridge.get_state = lambda agent: wb_state("f1", title="深度思考中", text="", busy=True)
        bridge.send_text = lambda agent, text: (True, "打桩已发送")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcF1 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsF), tid=tidF, timeout=0.8, interval=0.05,
                                                     max_nudges=1, stuck_sec=0.25, auto_stop=False))
        o1 = buf.getvalue()
        check("F1 busy 且卡片长时间不变 → 告警一次（默认不动手）",
              rcF1 == 2 and o1.count("疑似卡住") == 1 and "深度思考中" in o1, o1)

        # F2：--auto-stop：停手 → 发【续跑】→ 对方续跑写出产物 → 验收归档
        wsF2 = tmp / "ws_f2"
        run("init", wsF2)
        tidF2, _, _ = new_task(wsF2, tmp, "卡住续跑")
        phase = {"stopped": False}
        stop_calls = []
        sentF = []

        def fake_get_f2(agent):
            if phase["stopped"]:
                return wb_state("f2-stopped", title="已停止 3s", text="", busy=False)
            return wb_state("f2-busy", title="深度思考中", text="", busy=True)

        def fake_stop_f2(agent, wait=15):
            stop_calls.append(agent)
            phase["stopped"] = True
            return True, "打桩已停止"

        def fake_send_f2(agent, text):
            sentF.append(text)
            if "【续跑】" in text:
                write_good_outputs(wsF2, tidF2, notes="续跑后写出")
            return True, "打桩已存"

        bridge.get_state = fake_get_f2
        bridge.stop_agent = fake_stop_f2
        bridge.send_text = fake_send_f2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcF2 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsF2), tid=tidF2, timeout=10, interval=0.05,
                                                     max_nudges=2, stuck_sec=0.25, auto_stop=True))
        o2 = buf.getvalue()
        stF2 = json.loads((wsF2 / "state.json").read_text(encoding="utf-8"))
        check("F2 --auto-stop：停手 1 次 + 发【续跑】1 次", stop_calls == ["workbuddy"] and len(sentF) == 1 and "【续跑】" in sentF[0], str(sentF))
        check("F2 续跑写出产物后自动验收归档 rc=0", rcF2 == 0 and stF2["tasks"][tidF2]["status"] == "collected", o2[-600:])
        check("F2 输出里有卡住告警与停手结果", "疑似卡住" in o2 and "--auto-stop：已停手" in o2, o2)

        # ------------------------------------------------------------ G. 验收摘要
        print("G. 验收摘要.md")
        sp = wsB / "shared" / tidB / "验收摘要.md"
        sm = sp.read_text(encoding="utf-8") if sp.exists() else ""
        check("G 摘要含标题/执行方/归档时间/attempts", "验收摘要 " + tidB in sm and "WorkBuddy" in sm and "attempts=1" in sm, sm[:400])
        check("G 摘要含产出文件名与完整 sha256", f"{tidB}_out.csv" in sm and re.search(r"sha256 `[0-9a-f]{64}`", sm) is not None)

        # ------------------------------------------------------------ H. run 串行队列
        print("H. run 串行队列（2 个 WB 任务 + 1 个 Loomy 跳过）")
        wsH = tmp / "ws_h"
        run("init", wsH)
        tidH1, _, _ = new_task(wsH, tmp, "队列1")
        tidH2, _, _ = new_task(wsH, tmp, "队列2")
        # 兼容旧工作区：手工塞一条历史遗留的 loomy 任务（现已剔除 Loomy），run 应跳过它、不去碰
        st_init = json.loads((wsH / "state.json").read_text(encoding="utf-8"))
        tidHL = "T20261230-900"
        tpl = dict(st_init["tasks"][tidH2])
        tpl.update({"id": tidHL, "to": "loomy", "status": "dispatched", "title": "历史Loomy任务"})
        st_init["tasks"][tidHL] = tpl
        (wsH / "state.json").write_text(json.dumps(st_init, ensure_ascii=False, indent=2), encoding="utf-8")
        sentH = []
        newchatH = []
        q = {"cur": "init0", "pending": [], "n": 0}

        def fake_get_h(agent):
            # 模拟“发出去后要过一会儿才出回复卡片”：倒计时 2 次 get_state 后才换新卡片 id
            if q["pending"]:
                tid_p, cd = q["pending"][0]
                if cd > 1:
                    q["pending"][0] = (tid_p, cd - 1)
                else:
                    q["pending"].pop(0)
                    q["n"] += 1
                    q["cur"] = f"r{q['n']}-{tid_p}"
            return wb_state(q["cur"], text="回复")

        def fake_send_h(agent, text):
            sentH.append(text)
            m = re.search(r"【新任务 (T[\d-]+)】", text)
            if m:
                q["pending"].append((m.group(1), 2))
                return True, "打桩已发送"
            m = re.search(r"【催办】任务 (T[\d-]+)", text)
            if m:
                q["pending"].clear()
                write_good_outputs(wsH, m.group(1), notes="队列自动交卷")
                q["n"] += 1
                q["cur"] = f"done{q['n']}-" + m.group(1)
                return True, "打桩已发送"
            return True, "打桩已发送"

        bridge.check = lambda agent: {"ok": True, "detail": "打桩：可用"}
        bridge.ensure_agent = lambda agent: (True, "打桩")
        bridge.new_chat = lambda agent="workbuddy": (newchatH.append(agent) or (True, "打桩新会话"))
        bridge.get_state = fake_get_h
        bridge.send_text = fake_send_h
        logH = tmp / "run_h.log"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcH = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsH), tasks="", timeout=15, interval=0.02, max_nudges=2,
                                                 stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5, log=str(logH)))
        oH = buf.getvalue()
        stH = json.loads((wsH / "state.json").read_text(encoding="utf-8"))
        check("H 两个 WB 任务都跑到 collected，rc=0",
              rcH == 0 and stH["tasks"][tidH1]["status"] == "collected" and stH["tasks"][tidH2]["status"] == "collected", oH[-800:])
        check("H 每个 WB 任务前都新建了会话（2 次）", newchatH == ["workbuddy", "workbuddy"], str(newchatH))
        check("H 历史 Loomy 任务被跳过（未动）", stH["tasks"][tidHL]["status"] == "dispatched" and "跳过 " + tidHL in oH, oH[:600])
        check("H 日志落盘且含队列开始/结束行",
              logH.exists() and "队列开始" in logH.read_text(encoding="utf-8") and "完成 2/2" in logH.read_text(encoding="utf-8"))
        check("H 归档摘要在两个任务里都生成了",
              (wsH / "shared" / tidH1 / "验收摘要.md").exists() and (wsH / "shared" / tidH2 / "验收摘要.md").exists())

        # ------------------------------------------------------------ I. run 遇 blocked 暂停
        print("I. run 遇 blocked 暂停，不跑后续任务")
        wsI = tmp / "ws_i"
        run("init", wsI)
        tidI1, _, _ = new_task(wsI, tmp, "队列blocked")
        tidI2, _, _ = new_task(wsI, tmp, "队列后续")
        write_blocked(wsI, tidI1)
        sentI = []
        newchatI = []
        bridge.new_chat = lambda agent="workbuddy": (newchatI.append(agent) or (True, "打桩新会话"))
        bridge.get_state = lambda agent: wb_state("i0", text="空闲")
        bridge.send_text = lambda agent, text: (sentI.append(text) or (True, "打桩已发送"))
        logI = tmp / "run_i.log"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcI = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsI), tasks=f"{tidI1},{tidI2}", timeout=10, interval=0.02,
                                                 max_nudges=2, stuck_sec=0, auto_stop=False, newchat=True,
                                                 idle_wait=5, log=str(logI)))
        oI = buf.getvalue()
        stI = json.loads((wsI / "state.json").read_text(encoding="utf-8"))
        check("I 遇 blocked → rc=5 且队列暂停", rcI == 5 and "队列暂停" in oI, oI[-500:])
        # v4.4（P-2）：DONE 已在（blocked）→ run 不再 newchat/push，直接进验收；第二个任务仍不动
        check("I 第二个任务没被推送/新建会话（DONE 已在也不重推：newchat 0 次）",
              stI["tasks"][tidI2]["status"] == "dispatched" and len(newchatI) == 0 and sentI == []
              and not (wsI / "outbox" / "workbuddy" / f"{tidI2}_DONE.json").exists(),
              f"newchat={len(newchatI)} sent={len(sentI)}")
    finally:
        restore_bridge(save)
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nv4 离线测试：{PASS} 通过 / {len(FAIL)} 失败" + ("" if not FAIL else f" -> {FAIL}"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())