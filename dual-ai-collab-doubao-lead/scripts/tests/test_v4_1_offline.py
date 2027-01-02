#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.1 离线测试（响应 WorkBuddy 独立审计的 P0+P1 修复；bridge 页面交互全部打桩，不碰真实软件）：
  A. S-1：以 done_pending_verify 进入 escort 时，旧「已完成」卡片不再被误当新回复（不退退回后多发催办）；
         对方真回了新卡片且 DONE 没重写 → 仍会正常发【催办】（没有把催办功能改坏）
  B. S-2：结果 CSV 为 GBK / UTF-16 也能正常验收；解码彻底失败时 verify 走退回单，不崩进程
  C. G-1：已归档（collected）任务重跑 verify 不再降级
  D. G-6：send --to 拼错直接报错不入库；历史遗留的坏派发对象 push 时给出可读错误而不是 KeyError
  E. G-7：wait --auto 验收不过如实返回 rc=1（通过仍 0 并归档）
  F. G-5：push 干跑（不带 --live）通道不可用时不再 ensure_agent 杀进程重启；--live 才拉起
  G. G-4：run 里 escort 因任务被作废返回 0 → 不计“完成”、队列暂停 rc=6、后续任务不动
  H. J-2：verify 通过后清掉 returned_done_sig
跑法：python -X utf8 tests\\test_v4_1_offline.py
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(TESTS))
import bridge  # noqa: E402
import dab  # noqa: E402
import test_v4_offline as T  # noqa: E402  复用 run/check/new_task/write_* / wb_state/stash_bridge


def out_path(ws, tid):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    return ws / st["tasks"][tid]["outputs"][0]["path"]


def done_path(ws, tid):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    return ws / st["tasks"][tid]["done_file"]


def write_done(ws, tid, rows=3, status="ok", notes="ok"):
    done_path(ws, tid).write_text(json.dumps(
        {"task": tid, "agent": "workbuddy", "status": status, "rows": rows, "notes": notes}, ensure_ascii=False),
        encoding="utf-8")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_v41_"))
    save = T.stash_bridge()
    try:
        # ============================================================ A. S-1 旧卡片不当新回复
        print("A. S-1：done_pending_verify 进入 escort 时旧卡片不被当新回复")
        wsA1 = tmp / "ws_a1"
        T.run("init", wsA1)
        tidA1, _, _ = T.new_task(wsA1, tmp, "S1a")
        T.write_bad_outputs(wsA1, tidA1)
        st = json.loads((wsA1 / "state.json").read_text(encoding="utf-8"))
        t = st["tasks"][tidA1]
        dab._sync(wsA1, st, t)
        T.check("A1 前置：_sync 后已是 done_pending_verify", t["status"] == "done_pending_verify", t["status"])
        sentA1 = []
        bridge.get_state = lambda a: T.wb_state("old-card", title="已完成 8s", text="上一轮旧回复", busy=False)
        bridge.send_text = lambda a, txt: (sentA1.append(txt), (True, "打桩已发送"))[1]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcA1 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsA1), tid=tidA1, timeout=1.0, interval=0.05,
                                                     max_nudges=2, stuck_sec=0, auto_stop=False))
        outA1 = buf.getvalue()
        T.check("A1 只发了 1 条【退回待返工】，没有误发【催办】",
                len(sentA1) == 1 and "【退回待返工】" in sentA1[0] and "已发催办" not in outA1, outA1[-500:] + str(sentA1))
        T.check("A1 escort 等到超时 rc=2（没有被旧卡片立刻催尽）", rcA1 == 2, str(rcA1))
        stA1 = json.loads((wsA1 / "state.json").read_text(encoding="utf-8"))
        T.check("A1 只退了 1 次（attempts=1）", stA1["tasks"][tidA1]["attempts"] == 1, str(stA1["tasks"][tidA1]["attempts"]))

        # A2：对方真回了新卡片但没重写 DONE → 仍然要正常发【催办】
        wsA2 = tmp / "ws_a2"
        T.run("init", wsA2)
        tidA2, _, _ = T.new_task(wsA2, tmp, "S1b")
        T.write_bad_outputs(wsA2, tidA2)
        st = json.loads((wsA2 / "state.json").read_text(encoding="utf-8"))
        t = st["tasks"][tidA2]
        dab._sync(wsA2, st, t)
        sentA2 = []

        def send_a2(agent, txt):
            sentA2.append(txt)
            return True, "打桩已发送"

        def get_a2(agent):
            if sentA2:   # 收到退回单后回复了一张新卡片（但 DONE 还是旧的）
                return T.wb_state("new-after-return", title="已完成 5s", text="好的，我看下退回单")
            return T.wb_state("old-card", title="已完成 8s", text="上一轮旧回复", busy=False)

        bridge.get_state = get_a2
        bridge.send_text = send_a2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcA2 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsA2), tid=tidA2, timeout=1.0, interval=0.05,
                                                     max_nudges=2, stuck_sec=0, auto_stop=False))
        outA2 = buf.getvalue()
        T.check("A2 退回后对方真回新卡片（DONE 未重写）→ 仍正常发【催办】（1 条，不重复）",
                rcA2 == 2 and len(sentA2) == 2 and "【退回待返工】" in sentA2[0] and "催办" in sentA2[1], outA2[-500:] + str(len(sentA2)))

        # ============================================================ B. S-2 非 UTF-8 CSV
        print("B. S-2：非 UTF-8 结果 CSV 不崩")
        for enc, label_ in (("gbk", "GBK"), ("utf-16", "UTF-16(BOM)")):
            wsB = tmp / f"ws_b_{enc}"
            T.run("init", wsB)
            tidB, _, _ = T.new_task(wsB, tmp, f"编码{enc}")
            out_path(wsB, tidB).write_bytes("密号,得分\nA001,92\nA002,85\nA003,78\n".encode(enc))
            write_done(wsB, tidB, notes=f"{label_} 编码的结果文件")
            rcB, outB = T.run("verify", wsB, tidB)
            T.check(f"B {label_} 编码 CSV 能正常验收通过（rc=0）", rcB == 0 and "通过" in outB, outB[-300:])

        wsB2 = tmp / "ws_b_bad"
        T.run("init", wsB2)
        tidB2, _, _ = T.new_task(wsB2, tmp, "坏编码")
        out_path(wsB2, tidB2).write_bytes(b"\xff\xff\xff\xff\xff")   # 真坏字节文件（不靠打桩）
        write_done(wsB2, tidB2, notes="不可解码的文件")
        rcB2, outB2 = T.run("verify", wsB2, tidB2)
        stB2 = json.loads((wsB2 / "state.json").read_text(encoding="utf-8"))
        T.check("B 解码彻底失败（真坏字节文件）→ verify 不崩，走退回（rc=1，状态 returned，有退回单与可读提示）",
                rcB2 == 1 and stB2["tasks"][tidB2]["status"] == "returned"
                and "编码/格式无法解析" in outB2 and "Traceback" not in outB2
                and (wsB2 / "tasks" / f"{tidB2}_退回单_1.md").exists(), outB2[-400:])

        # ============================================================ C. G-1 verify 重入
        print("C. G-1：已归档任务重跑 verify 不降级")
        wsC = tmp / "ws_c"
        T.run("init", wsC)
        tidC, _, _ = T.new_task(wsC, tmp, "归档重验")
        T.write_good_outputs(wsC, tidC)
        T.run("verify", wsC, tidC)
        T.run("collect", wsC, tidC)
        rcC1, outC1 = T.run("verify", wsC, tidC)
        stC = json.loads((wsC / "state.json").read_text(encoding="utf-8"))
        T.check("C 归档后再 verify：rc=0、状态仍是已归档、打印无需重验",
                rcC1 == 0 and stC["tasks"][tidC]["status"] == "collected" and "无需重验" in outC1, outC1[-300:])
        out_path(wsC, tidC).unlink()   # 归档后清理了 outbox 原件
        rcC2, outC2 = T.run("verify", wsC, tidC)
        stC = json.loads((wsC / "state.json").read_text(encoding="utf-8"))
        T.check("C 归档后删了 outbox 原件再 verify：不倒退成 returned/attempts+1",
                rcC2 == 0 and stC["tasks"][tidC]["status"] == "collected" and stC["tasks"][tidC]["attempts"] == 0,
                str(stC["tasks"][tidC]["status"]) + " attempts=" + str(stC["tasks"][tidC]["attempts"]))

        # ============================================================ D. G-6 --to 校验
        print("D. G-6：--to 拼错校验")
        wsD = tmp / "ws_d"
        T.run("init", wsD)
        bp = tmp / "brief_d.md"
        bp.write_text("写 3 行成绩", encoding="utf-8")
        rcD, outD = T.run("send", wsD, "--to", "workbudy", "--title", "拼错", "--brief", bp,
                          "--columns", "密号,得分", "--key", "密号", "--min-rows", "3", "--out", "out.csv")
        stD = json.loads((wsD / "state.json").read_text(encoding="utf-8"))
        T.check("D send --to workbudy：报错 rc=1、提示只能是 workbuddy、state 没多任务",
                rcD == 1 and "只能是" in outD and len(stD["tasks"]) == 0, outD[-300:])
        # 历史遗留的坏任务（手工改 state）push 时给可读错误
        tidD, _, _ = T.new_task(wsD, tmp, "遗留坏任务")
        stD = json.loads((wsD / "state.json").read_text(encoding="utf-8"))
        stD["tasks"][tidD]["to"] = "workbudy"
        (wsD / "state.json").write_text(json.dumps(stD, ensure_ascii=False, indent=2), encoding="utf-8")
        rcD2, outD2 = T.run("push", wsD, tidD, "--live")
        T.check("D 遗留坏任务 push：可读报错 rc=1（不是 KeyError traceback）",
                rcD2 == 1 and "不认识" in outD2 and "Traceback" not in outD2, outD2[-300:])

        # ============================================================ E. G-7 wait --auto 返回码
        print("E. G-7：wait --auto 验收不过返回 rc=1")
        wsE = tmp / "ws_e"
        T.run("init", wsE)
        tidE, _, _ = T.new_task(wsE, tmp, "wait不过")
        T.write_bad_outputs(wsE, tidE)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcE = dab.cmd_wait(argparse.Namespace(chat="测试会话", ws=str(wsE), tid=tidE, timeout=3, interval=1, auto=True))
        T.check("E wait --auto 验收不过 → rc=1（不再固定 0）", rcE == 1, str(rcE))
        wsE2 = tmp / "ws_e2"
        T.run("init", wsE2)
        tidE2, _, _ = T.new_task(wsE2, tmp, "wait通过")
        T.write_good_outputs(wsE2, tidE2)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcE2 = dab.cmd_wait(argparse.Namespace(chat="测试会话", ws=str(wsE2), tid=tidE2, timeout=3, interval=1, auto=True))
        stE2 = json.loads((wsE2 / "state.json").read_text(encoding="utf-8"))
        T.check("E wait --auto 验收通过 → rc=0 且已归档", rcE2 == 0 and stE2["tasks"][tidE2]["status"] == "collected", str(rcE2))

        # ============================================================ F. G-5 push 干跑不拉起
        print("F. G-5：push 干跑不自动拉起（不杀进程）")
        wsF = tmp / "ws_f"
        T.run("init", wsF)
        tidF, _, _ = T.new_task(wsF, tmp, "干跑")
        callF = {"ensure": 0, "check": 0, "send": 0}
        chanF = {"ok": False}

        def check_f(a):
            callF["check"] += 1
            return {"ok": chanF["ok"], "detail": "打桩通道"}

        def ensure_f(a):
            callF["ensure"] += 1
            chanF["ok"] = True   # 拉起后通道变可用
            return True, "打桩拉起"

        bridge.check = check_f
        bridge.ensure_agent = ensure_f
        bridge.get_state = lambda a: T.wb_state("card-f", busy=False)
        bridge.send_text = lambda a, txt: (callF.__setitem__("send", callF["send"] + 1) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcF = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsF), tid=tidF, live=False, force=False))
        outF = buf.getvalue()
        T.check("F 干跑遇通道不可用：rc=2、没有调 ensure_agent、提示干跑不自动拉起",
                rcF == 2 and callF["ensure"] == 0 and callF["send"] == 0 and "干跑不自动拉起" in outF, outF[-300:])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcF2 = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsF), tid=tidF, live=True, force=False))
        T.check("F --live 通道不可用才拉起（ensure=1 并发出去 1 条）",
                rcF2 == 0 and callF["ensure"] == 1 and callF["send"] == 1, str(callF) + f" rc={rcF2}")

        # ============================================================ G. G-4 run 遇作废不计完成
        print("G. G-4：run 遇任务被作废 → 不计完成、暂停 rc=6")
        wsG = tmp / "ws_g"
        T.run("init", wsG)
        tidG1, _, _ = T.new_task(wsG, tmp, "队列1")
        tidG2, _, _ = T.new_task(wsG, tmp, "队列2")
        callsG = {"newchat": 0, "send": 0}
        bridge.check = lambda a: {"ok": True, "detail": "打桩通道就绪"}
        bridge.get_state = lambda a: T.wb_state("card-g", busy=False)
        bridge.new_chat = lambda a: (callsG.__setitem__("newchat", callsG["newchat"] + 1) or (True, "打桩新会话"))
        bridge.send_text = lambda a, txt: (callsG.__setitem__("send", callsG["send"] + 1) or (True, "打桩已发送"))
        real_escort = dab.cmd_escort

        def fake_escort(a):
            st_ = dab.load_state(a.ws)
            t_ = st_["tasks"][a.tid]
            dab._abort_task(dab.ws_root(a.ws), st_, t_, "测试：run 期间用户作废")
            print(f"[escort] {a.tid} 已作废，退出")
            return 0

        dab.cmd_escort = fake_escort
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcG = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsG), tasks="", timeout=5, interval=0.05, max_nudges=1,
                                                     stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                     log=str(tmp / "run_g.log")))
        finally:
            dab.cmd_escort = real_escort
        outG = buf.getvalue()
        stG = json.loads((wsG / "state.json").read_text(encoding="utf-8"))
        T.check("G escort 因作废返回 0 → run 不计完成（完成 0/2）、暂停 rc=6",
                rcG == 6 and "完成 0/2" in outG and "不计完成" in outG, outG[-500:])
        T.check("G 第二个任务没被推送/新建会话（只 newchat 1 次、发 1 条）",
                stG["tasks"][tidG2]["status"] == "dispatched" and callsG["newchat"] == 1 and callsG["send"] == 1,
                str(callsG) + " " + stG["tasks"][tidG2]["status"])

        # ============================================================ H. J-2 通过后清指纹
        print("H. J-2：verify 通过后清掉 returned_done_sig")
        wsH = tmp / "ws_h"
        T.run("init", wsH)
        tidH, _, _ = T.new_task(wsH, tmp, "清指纹")
        T.write_bad_outputs(wsH, tidH)
        T.run("verify", wsH, tidH)
        stH = json.loads((wsH / "state.json").read_text(encoding="utf-8"))
        had = bool(stH["tasks"][tidH].get("returned_done_sig"))
        T.write_good_outputs(wsH, tidH)
        T.run("verify", wsH, tidH)
        stH = json.loads((wsH / "state.json").read_text(encoding="utf-8"))
        T.check("H 退回时记了指纹，通过后已清掉",
                had and "returned_done_sig" not in stH["tasks"][tidH] and stH["tasks"][tidH]["status"] == "passed")

        # ============================================================ N. v4.2 N-1~N-4 复审问题
        print("N. v4.2：N-1~N-4 复审问题回归")
        # N-1：GBK / UTF-16 结果验收→归档→双评 compare 不崩
        wsN1 = tmp / "ws_n1"
        T.run("init", wsN1)
        tidN1a, _, _ = T.new_task(wsN1, tmp, "N1gbk")
        tidN1b, _, _ = T.new_task(wsN1, tmp, "N1u16")
        out_path(wsN1, tidN1a).write_bytes("密号,得分\nA001,92\nA002,85\nA003,78\n".encode("gbk"))
        write_done(wsN1, tidN1a, notes="GBK")
        out_path(wsN1, tidN1b).write_bytes("密号,得分\nA001,92\nA002,85\nA003,79\n".encode("utf-16"))
        write_done(wsN1, tidN1b, notes="UTF-16")
        rcN1a, outN1a = T.run("verify", wsN1, tidN1a)
        rcN1b, outN1b = T.run("verify", wsN1, tidN1b)
        rcN1c, outN1c = T.run("collect", wsN1, tidN1a)
        rcN1d, outN1d = T.run("collect", wsN1, tidN1b)
        arch1a = list((wsN1 / "shared" / tidN1a).glob("workbuddy__*.csv"))
        arch1b = list((wsN1 / "shared" / tidN1b).glob("workbuddy__*.csv"))
        man1a = json.loads((wsN1 / "shared" / tidN1a / "manifest_workbuddy.json").read_text(encoding="utf-8"))
        man1b = json.loads((wsN1 / "shared" / tidN1b / "manifest_workbuddy.json").read_text(encoding="utf-8"))
        enc_ok = False
        try:
            t1a = arch1a[0].read_bytes().decode("utf-8")
            t1b = arch1b[0].read_bytes().decode("utf-8")
            enc_ok = "A001,92" in t1a and "A003,78" in t1a and "A003,79" in t1b
        except Exception as e:  # noqa: BLE001
            enc_ok = False
        f1a, f1b = man1a["files"][0], man1b["files"][0]
        T.check("N-1 非 UTF-8 结果 verify+collect 成功，归档统一为 UTF-8；manifest 写明源编码与是否转码（M-2）",
                rcN1a == 0 and rcN1b == 0 and rcN1c == 0 and rcN1d == 0 and enc_ok
                and f1a.get("source_encoding") == "gb18030" and f1a.get("converted") is True
                and f1b.get("source_encoding") == "utf-16" and f1b.get("converted") is True,
                outN1a[-200:] + outN1d[-200:] + str(man1a) + str(man1b))
        rcN1e, outN1e = T.run("compare", wsN1, tidN1a, tidN1b, "--key", "密号", "--value", "得分", "--threshold", 2)
        T.check("N-1 双评 compare 读非 UTF-8 归档不崩（两卷差 1 < 阈值 2 → 精确 rc=0，无 Traceback）",
                rcN1e == 0 and "Traceback" not in outN1e and "UnicodeDecodeError" not in outN1e, outN1e[-400:] + f" rc={rcN1e}")

        # N-2：已归档任务 wait --auto 不再进 verify/collect；再 collect 幂等；outbox 删了也不崩
        wsN2 = tmp / "ws_n2"
        T.run("init", wsN2)
        tidN2, _, _ = T.new_task(wsN2, tmp, "N2已归档")
        T.write_good_outputs(wsN2, tidN2)
        T.run("verify", wsN2, tidN2)
        T.run("collect", wsN2, tidN2)
        arch2 = list((wsN2 / "shared" / tidN2).glob("workbuddy__*.csv"))[0]
        sha2 = hashlib.sha256(arch2.read_bytes()).hexdigest()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN2a = dab.cmd_wait(argparse.Namespace(chat="测试会话", ws=str(wsN2), tid=tidN2, timeout=2, interval=0.1, auto=True))
        outN2a = buf.getvalue()
        T.check("N-2 已归档任务 wait --auto 直接 rc=0（打印已归档，不重跑 verify/collect）",
                rcN2a == 0 and "已归档" in outN2a and hashlib.sha256(arch2.read_bytes()).hexdigest() == sha2, outN2a[-300:])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN2b = dab.cmd_collect(argparse.Namespace(chat="测试会话", ws=str(wsN2), tid=tidN2))
        outN2b = buf.getvalue()
        T.check("N-2 再次 collect 幂等：rc=0、提示无需重复归档、归档字节不变",
                rcN2b == 0 and "无需重复归档" in outN2b and hashlib.sha256(arch2.read_bytes()).hexdigest() == sha2, outN2b[-300:])
        out_path(wsN2, tidN2).unlink()
        done_path(wsN2, tidN2).unlink()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN2c = dab.cmd_wait(argparse.Namespace(chat="测试会话", ws=str(wsN2), tid=tidN2, timeout=2, interval=0.1, auto=True))
        outN2c = buf.getvalue()
        T.check("N-2 outbox/DONE 都删了再 wait --auto：仍 rc=0 不抛 FileNotFoundError，归档不变",
                rcN2c == 0 and "Traceback" not in outN2c and "FileNotFoundError" not in outN2c
                and hashlib.sha256(arch2.read_bytes()).hexdigest() == sha2, outN2c[-300:])

        # N-3：done_pending_verify 进入 escort 且 get_state 抛错 → 仍走纯文件验收归档
        wsN3 = tmp / "ws_n3"
        T.run("init", wsN3)
        tidN3, _, _ = T.new_task(wsN3, tmp, "N3纯文件")
        T.write_good_outputs(wsN3, tidN3)
        st = json.loads((wsN3 / "state.json").read_text(encoding="utf-8"))
        t3 = st["tasks"][tidN3]
        dab._sync(wsN3, st, t3)
        T.check("N-3 前置：_sync 后是 done_pending_verify", t3["status"] == "done_pending_verify", t3["status"])

        def boom_state(agent):
            raise TimeoutError("CDP 求值超时（打桩）")

        bridge.get_state = boom_state
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN3 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsN3), tid=tidN3, timeout=1.0, interval=0.05,
                                                     max_nudges=1, stuck_sec=0, auto_stop=False))
        outN3 = buf.getvalue()
        stN3 = json.loads((wsN3 / "state.json").read_text(encoding="utf-8"))
        T.check("N-3 get_state 抛错 + DONE 已就绪 → escort 纯文件验收归档 rc=0（状态 collected）",
                rcN3 == 0 and stN3["tasks"][tidN3]["status"] == "collected" and "纯文件验收" in outN3, outN3[-400:])

        # N-3b：非 done_pending_verify 状态 get_state 抛错仍返回 2（不误归档）
        wsN3b = tmp / "ws_n3b"
        T.run("init", wsN3b)
        tidN3b, _, _ = T.new_task(wsN3b, tmp, "N3未完成")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN3b = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsN3b), tid=tidN3b, timeout=1.0, interval=0.05,
                                                      max_nudges=1, stuck_sec=0, auto_stop=False))
        T.check("N-3 任务才派发（没有可验收的 DONE）get_state 抛错 → escort rc=2 不归档",
                rcN3b == 2, str(rcN3b))

        # N-4：入口 busy 时流式卡片 id 不作基线，完成后必须判为新回复并发【催办】
        wsN4 = tmp / "ws_n4"
        T.run("init", wsN4)
        tidN4, _, _ = T.new_task(wsN4, tmp, "N4忙碌入口")
        calls4 = {"n": 0}
        sent4 = []

        def get_n4(agent):
            calls4["n"] += 1
            if calls4["n"] == 1:
                return {"len": 100, "busy": True, "tail": "", "frames": 1,
                        "last": {"id": "card-x", "status": "complete", "title": "深度思考中", "text": "", "time": ""}}
            return {"len": 120, "busy": False, "tail": "", "frames": 1,
                    "last": {"id": "card-x", "status": "complete", "title": "已完成 5s", "text": "做完了", "time": "18:00"}}

        def send_n4(agent, txt):
            sent4.append(txt)
            return True, "打桩已发送"

        bridge.get_state = get_n4
        bridge.send_text = send_n4
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN4 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsN4), tid=tidN4, timeout=1.2, interval=0.05,
                                                     max_nudges=1, stuck_sec=0, auto_stop=False))
        outN4 = buf.getvalue()
        T.check("N-4 入口 busy 同卡片 id，完成后判为新回复并发 1 条【催办】、随后等到超时 rc=2",
                len(sent4) == 1 and "催办" in sent4[0] and "id=无" in outN4 and rcN4 == 2,
                outN4[-500:] + str(sent4) + f" rc={rcN4}")

        # N-5：干跑（live=False）通道就绪时仍不发送、rc=0
        wsN5 = tmp / "ws_n5"
        T.run("init", wsN5)
        tidN5, _, _ = T.new_task(wsN5, tmp, "干跑通道可用")
        callN5 = {"send": 0, "ensure": 0}
        bridge.check = lambda a: {"ok": True, "detail": "打桩通道就绪"}
        bridge.ensure_agent = lambda a: (callN5.__setitem__("ensure", callN5["ensure"] + 1) or (True, "不应调"))
        bridge.get_state = lambda a: T.wb_state("card-n5", busy=False)
        bridge.send_text = lambda a, txt: (callN5.__setitem__("send", callN5["send"] + 1) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcN5 = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsN5), tid=tidN5, live=False, force=False))
        outN5 = buf.getvalue()
        T.check("N-5 干跑通道就绪：rc=0、[干跑] 未真的发送（send=0、ensure=0）",
                rcN5 == 0 and callN5["send"] == 0 and callN5["ensure"] == 0 and "[干跑]" in outN5, outN5[-300:] + str(rcN5))

        # N-6：run 中 escort 返回 0 但任务状态仍不是 collected/passed → 也不计完成
        wsN6 = tmp / "ws_n6"
        T.run("init", wsN6)
        tidN6, _, _ = T.new_task(wsN6, tmp, "run泛化1")
        tidN6b, _, _ = T.new_task(wsN6, tmp, "run泛化2")
        bridge.check = lambda a: {"ok": True, "detail": "打桩通道就绪"}
        bridge.get_state = lambda a: T.wb_state("card-n6", busy=False)
        cnt6 = {"newchat": 0, "send": 0}
        bridge.new_chat = lambda a: (cnt6.__setitem__("newchat", cnt6["newchat"] + 1) or (True, "打桩新会话"))
        bridge.send_text = lambda a, txt: (cnt6.__setitem__("send", cnt6["send"] + 1) or (True, "打桩已发送"))
        real_escort2 = dab.cmd_escort
        dab.cmd_escort = lambda a: 0   # 不改任何状态，冒充“escort 返回 0 但未归档”
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcN6 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsN6), tasks="", timeout=5, interval=0.05, max_nudges=1,
                                                      stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                      log=str(tmp / "run_n6.log")))
        finally:
            dab.cmd_escort = real_escort2
        outN6 = buf.getvalue()
        stN6 = json.loads((wsN6 / "state.json").read_text(encoding="utf-8"))
        T.check("N-6 run 中 escort 返回 0 但状态仍 dispatched → 不计完成、暂停 rc=6、未新建会话也未再发送（T-1 计数断言）",
                rcN6 == 6 and "完成 0/2" in outN6 and "不计完成" in outN6
                and cnt6["newchat"] == 1 and cnt6["send"] == 1
                and stN6["tasks"][tidN6b]["status"] == "dispatched",
                outN6[-400:] + f" cnt={cnt6}")

        # ============================================================ V. v4.3：G0（M-1/M-2）+ G-8 + G-9/J-3
        print("V. v4.3：G0（M-1/M-2）+ G-8 状态安全 + G-9 blocked + J-3 队列续跑")

        # ---- M-1：passed 后 outbox 缺失 → wait --auto 可读报错 rc=2（不 traceback）
        wsV1 = tmp / "ws_v1"
        T.run("init", wsV1)
        tidV1, _, _ = T.new_task(wsV1, tmp, "M1缺文件")
        T.write_good_outputs(wsV1, tidV1)
        T.run("verify", wsV1, tidV1)
        out_path(wsV1, tidV1).unlink()
        rcV1, outV1 = T.run("wait", wsV1, tidV1, "--timeout", "1", "--interval", "1", "--auto")
        stV1 = json.loads((wsV1 / "state.json").read_text(encoding="utf-8"))
        T.check("M-1 passed 后 outbox 缺失：wait --auto rc=2、可读报错、无 Traceback、状态仍 passed",
                rcV1 == 2 and "自动归档失败" in outV1 and "结果文件不存在" in outV1 and "Traceback" not in outV1
                and stV1["tasks"][tidV1]["status"] == "passed", outV1[-400:] + f" rc={rcV1}")
        rcV1b, outV1b = T.run("collect", wsV1, tidV1)
        T.check("M-1 直接 collect 同场景：rc=1 可读报错（[错误] 结果文件不存在，无 Traceback）",
                rcV1b == 1 and "结果文件不存在，无法归档" in outV1b and "Traceback" not in outV1b, outV1b[-300:])

        # ---- M-2：manifest source_encoding 语义（utf-8 / utf-8-bom / gb18030 / utf-16 / raw-fallback）
        wsV2 = tmp / "ws_v2"
        T.run("init", wsV2)
        cases = [("utf8", "密号,得分\nA001,92\nA002,85\nA003,78\n", "utf-8", False, "utf-8"),
                 ("utf8bom", "密号,得分\nA001,92\nA002,85\nA003,78\n", "utf-8-bom", False, None),
                 ("gbk", "密号,得分\nA001,92\nA002,85\nA003,78\n", "gb18030", True, "gb18030")]
        gotV2 = {}
        for title, text_, expect_enc, expect_conv, codec in cases:
            tid_, _, _ = T.new_task(wsV2, tmp, "M2" + title)
            b = (b"\xef\xbb\xbf" + text_.encode("utf-8")) if title == "utf8bom" else text_.encode(codec or "utf-8")
            out_path(wsV2, tid_).write_bytes(b)
            write_done(wsV2, tid_)
            rcv, _ = T.run("verify", wsV2, tid_)
            rcc, out_c = T.run("collect", wsV2, tid_)
            mf = json.loads((wsV2 / "shared" / tid_ / "manifest_workbuddy.json").read_text(encoding="utf-8"))["files"][0]
            gotV2[title] = (rcv, rcc, mf.get("source_encoding"), mf.get("converted"), out_c)
        okv2 = all(gotV2[t][0] == 0 and gotV2[t][1] == 0 and gotV2[t][2] == e and gotV2[t][3] is cv
                   for t, _, e, cv, _ in cases)
        T.check("M-2 manifest 源编码语义：utf-8 / utf-8-bom 原样复制（converted=False）；gbk → gb18030 且 converted=True",
                okv2, str({k: v[:4] for k, v in gotV2.items()}))
        T.check("M-2 collect 输出写明“源编码 … 归档时已转码为 UTF-8”", "已转码为 UTF-8" in gotV2["gbk"][4], gotV2["gbk"][4][-300:])
        tidV3, _, _ = T.new_task(wsV2, tmp, "M2u16")
        out_path(wsV2, tidV3).write_bytes("密号,得分\nA001,92\nA002,85\nA003,78\n".encode("utf-16"))
        write_done(wsV2, tidV3)
        T.run("verify", wsV2, tidV3)
        T.run("collect", wsV2, tidV3)
        mfV3 = json.loads((wsV2 / "shared" / tidV3 / "manifest_workbuddy.json").read_text(encoding="utf-8"))["files"][0]
        smV3 = (wsV2 / "shared" / tidV3 / "验收摘要.md").read_text(encoding="utf-8")
        T.check("M-2 UTF-16 → source_encoding=utf-16、converted=True，验收摘要标注已转码",
                mfV3.get("source_encoding") == "utf-16" and mfV3.get("converted") is True and "已转码为 UTF-8" in smV3,
                str(mfV3) + smV3[:300])
        tidV4, _, _ = T.new_task(wsV2, tmp, "M2raw")
        T.write_good_outputs(wsV2, tidV4)
        T.run("verify", wsV2, tidV4)
        out_path(wsV2, tidV4).write_bytes(b"\xff\xff\xff\xff\xff")
        rcV4, outV4 = T.run("collect", wsV2, tidV4)
        # v4.4（M-4）：坏字节不再 raw-fallback 归档（那样下游 compare 会崩）→ 拒绝归档、可读报错、不留归档目录
        stV4 = json.loads((wsV2 / "state.json").read_text(encoding="utf-8"))
        T.check("M-4 坏字节源 → collect 拒绝归档（rc=1 可读报错、无 Traceback、状态仍 passed、不建归档目录）",
                rcV4 == 1 and "无法归档" in outV4 and "Traceback" not in outV4
                and stV4["tasks"][tidV4]["status"] == "passed"
                and not (wsV2 / "shared" / tidV4).exists(), outV4[-300:])

        # ---- G-8：state 原子写 / 损坏可读报错 / 禁旧 state 回写
        wsV5 = tmp / "ws_v5"
        T.run("init", wsV5)
        T.new_task(wsV5, tmp, "G8原子写")
        leftover = [p.name for p in wsV5.glob("state.json.tmp.*")]
        bak_ok = False
        try:
            json.loads((wsV5 / "state.json.bak").read_text(encoding="utf-8"))
            bak_ok = True
        except Exception:  # noqa: BLE001
            bak_ok = False
        (wsV5 / "state.json.tmp.99999").write_text('{"tasks": {', encoding="utf-8")   # 模拟写到一半崩溃残留
        rcV5x, outV5x = T.run("status", wsV5)
        (wsV5 / "state.json.tmp.99999").unlink()
        T.check("G-8 save_state 原子写：无残留 .tmp、留有可解析的 state.json.bak；半截 .tmp 残留不影响读取",
                leftover == [] and bak_ok and rcV5x == 0 and "G8原子写" in outV5x, str(leftover) + outV5x[-200:])

        wsV6 = tmp / "ws_v6"
        T.run("init", wsV6)
        tidV6a, _, _ = T.new_task(wsV6, tmp, "G8坏状态1")
        T.new_task(wsV6, tmp, "G8坏状态2")
        (wsV6 / "state.json").write_text('{"tasks": {"T1": ', encoding="utf-8")
        rcV6, outV6 = T.run("status", wsV6)
        T.check("G-8 state.json 损坏 → rc=1、可读报错、无 Traceback、提示用 state.json.bak 恢复",
                rcV6 == 1 and "state.json 损坏或不可读" in outV6 and "state.json.bak" in outV6 and "Traceback" not in outV6,
                outV6[-300:])
        import shutil as _sh
        _sh.copyfile(wsV6 / "state.json.bak", wsV6 / "state.json")
        rcV6b, outV6b = T.run("status", wsV6)
        T.check("G-8 按提示用 state.json.bak 覆盖回去即可恢复（看板可用、能读到备份里的任务）",
                rcV6b == 0 and tidV6a in outV6b and "Traceback" not in outV6b, outV6b[-300:])

        wsV7 = tmp / "ws_v7"
        T.run("init", wsV7)
        tidV7, _, _ = T.new_task(wsV7, tmp, "G8推送中被作废")
        flag7 = {"ok": False}

        def check_v7(a):
            return {"ok": flag7["ok"], "detail": "打桩通道"}

        def ensure_v7(a):
            # 模拟“自动拉起通道耗时几十秒”期间用户 abort
            dab.cmd_abort(argparse.Namespace(chat="测试会话", ws=str(wsV7), tid=tidV7, reason="拉通道期间用户作废"))
            flag7["ok"] = True
            return True, "打桩拉起（期间被作废）"

        send7 = []
        bridge.check = check_v7
        bridge.ensure_agent = ensure_v7
        bridge.get_state = lambda a: T.wb_state("card-v7", busy=False)
        bridge.send_text = lambda a, txt: (send7.append(txt) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcV7 = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsV7), tid=tidV7, live=True, force=False))
        outV7 = buf.getvalue()
        stV7b = json.loads((wsV7 / "state.json").read_text(encoding="utf-8"))
        hist7 = [h["event"] for h in stV7b["tasks"][tidV7]["history"]]
        T.check("G-8 push 长操作期间被 abort：旧 state 不回写（仍 aborted）、且不再发出旧派工单（rc=2、send=0）",
                rcV7 == 2 and stV7b["tasks"][tidV7]["status"] == "aborted" and "aborted" in hist7 and send7 == []
                and "被作废" in outV7,
                f"rc={rcV7} status={stV7b['tasks'][tidV7]['status']} hist={hist7} send={len(send7)} out={outV7[-200:]}")

        wsV7b = tmp / "ws_v7b"
        T.run("init", wsV7b)
        tidV7b, _, _ = T.new_task(wsV7b, tmp, "G8旧快照")
        stale_v7 = dab.load_state(wsV7b)                 # 旧快照（dispatched）
        st_v7b = dab.load_state(wsV7b)
        dab._abort_task(wsV7b, st_v7b, st_v7b["tasks"][tidV7b], "另一进程作废")
        dab.log_event(str(wsV7b), stale_v7, tidV7b, "pushed", "用旧快照记事件")
        stV7c = json.loads((wsV7b / "state.json").read_text(encoding="utf-8"))
        ev7 = [h["event"] for h in stV7c["tasks"][tidV7b]["history"]]
        T.check("G-8 log_event 即使传旧 state 快照也只追加事件，不把 aborted 覆盖回 dispatched",
                stV7c["tasks"][tidV7b]["status"] == "aborted" and "aborted" in ev7 and "pushed" in ev7, str(ev7))

        # ---- G-9：blocked 独立状态
        wsV8 = tmp / "ws_v8"
        T.run("init", wsV8)
        tidV8, _, _ = T.new_task(wsV8, tmp, "G9阻塞")
        T.write_blocked(wsV8, tidV8, notes="原图目录读不到")
        rcV8, outV8 = T.run("verify", wsV8, tidV8)
        tV8 = json.loads((wsV8 / "state.json").read_text(encoding="utf-8"))["tasks"][tidV8]
        T.check("G-9 verify 遇 blocked：rc=5、状态 blocked、attempts 未增、无退回单、生成阻塞说明.md、记 blocked_done_sig",
                rcV8 == 5 and tV8["status"] == "blocked" and int(tV8.get("attempts", 0)) == 0
                and not list((wsV8 / "tasks").glob(f"{tidV8}_退回单_*.md"))
                and (wsV8 / "tasks" / f"{tidV8}_阻塞说明.md").exists() and len(tV8.get("blocked_done_sig", "")) > 10
                and "原图目录读不到" in tV8.get("blocked_notes", ""), outV8[-400:])
        rcV8w, outV8w = T.run("wait", wsV8, tidV8, "--timeout", "3", "--interval", "1")
        T.check("G-9 wait 遇 blocked：立即 rc=5（不空等到超时）", rcV8w == 5 and "已阻塞待人工" in outV8w, outV8w[-200:])
        rcV8s, outV8s = T.run("status", wsV8)
        T.check("G-9 status 显示「已阻塞待人工」+ 阻塞说明", "已阻塞待人工" in outV8s and "原图目录读不到" in outV8s, outV8s[-300:])
        stV8b = json.loads((wsV8 / "state.json").read_text(encoding="utf-8"))
        tV8b = stV8b["tasks"][tidV8]
        dab._sync(wsV8, stV8b, tV8b)
        T.check("G-9 DONE 未重写时 _sync 不把 blocked 放回待验收", tV8b["status"] == "blocked", tV8b["status"])
        sentV8 = []
        bridge.get_state = lambda a: T.wb_state("card-v8", busy=False)
        bridge.send_text = lambda a, txt: (sentV8.append(txt) or (True, "打桩"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcV8e = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(wsV8), tid=tidV8, timeout=1.0, interval=0.05,
                                                      max_nudges=2, stuck_sec=0, auto_stop=False))
        T.check("G-9 escort 遇 blocked 入口：rc=5 且不发送任何消息", rcV8e == 5 and sentV8 == [], str(rcV8e) + str(sentV8))
        T.write_good_outputs(wsV8, tidV8, notes="补齐后重写")
        stV8c = json.loads((wsV8 / "state.json").read_text(encoding="utf-8"))
        tV8c = stV8c["tasks"][tidV8]
        dab._sync(wsV8, stV8c, tV8c)
        rcV8v, outV8v = T.run("verify", wsV8, tidV8)
        tV8d = json.loads((wsV8 / "state.json").read_text(encoding="utf-8"))["tasks"][tidV8]
        T.check("G-9 对方重写 DONE（指纹变）→ _sync 回待验收 → verify 通过，清掉 blocked 字段",
                tV8c["status"] == "done_pending_verify" and rcV8v == 0 and tV8d["status"] == "passed"
                and "blocked_done_sig" not in tV8d and "blocked_notes" not in tV8d, outV8v[-300:] + str(tV8c["status"]))

        # ---- J-3：run 默认跳过 blocked + queue_state.json + --resume + 忙等降噪
        def fake_escort_ok(a):
            T.write_good_outputs(Path(a.ws), a.tid)
            v = dab.cmd_verify(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            if v == 0:
                dab.cmd_collect(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            return v

        real_escort3 = dab.cmd_escort
        wsV9 = tmp / "ws_v9"
        T.run("init", wsV9)
        tidV9a, _, _ = T.new_task(wsV9, tmp, "队列阻塞")
        T.write_blocked(wsV9, tidV9a, notes="缺输入")
        T.run("verify", wsV9, tidV9a)          # → blocked
        tidV9b, _, _ = T.new_task(wsV9, tmp, "队列正常")
        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.get_state = lambda a: T.wb_state("card-v9", busy=False)
        bridge.new_chat = lambda a: (True, "打桩新会话")
        bridge.send_text = lambda a, txt: (True, "打桩已发送")
        dab.cmd_escort = fake_escort_ok
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcV9 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsV9), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                      stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                      log=str(tmp / "run_v9.log")))
        finally:
            dab.cmd_escort = real_escort3
        outV9 = buf.getvalue()
        stV9 = json.loads((wsV9 / "state.json").read_text(encoding="utf-8"))
        qsV9 = json.loads((wsV9 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("J-3 run 默认队列跳过 blocked 任务、继续跑完后面的；rc=0",
                rcV9 == 0 and ("跳过 " + tidV9a) in outV9 and stV9["tasks"][tidV9b]["status"] == "collected"
                and stV9["tasks"][tidV9a]["status"] == "blocked", outV9[-600:])
        T.check("J-3 queue_state.json 记录 planned/done/skipped_blocked/pending/rc",
                qsV9.get("planned") == [tidV9b] and qsV9.get("skipped_blocked") == [tidV9a]
                and qsV9.get("done") == [tidV9b] and qsV9.get("pending") == [] and qsV9.get("rc") == 0, str(qsV9))

        wsV10 = tmp / "ws_v10"
        T.run("init", wsV10)
        tid10a, _, _ = T.new_task(wsV10, tmp, "续跑A")
        tid10b, _, _ = T.new_task(wsV10, tmp, "续跑B")
        flag10 = {"go": False}

        def fake_escort_v10(a):
            if not flag10["go"]:
                return 4
            return fake_escort_ok(a)

        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.get_state = lambda a: T.wb_state("card-v10", busy=False)
        bridge.new_chat = lambda a: (True, "打桩新会话")
        bridge.send_text = lambda a, txt: (True, "打桩已发送")
        dab.cmd_escort = fake_escort_v10
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcV10a = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsV10), tasks=f"{tid10a},{tid10b}", timeout=5, interval=0.02,
                                                        max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                        log=str(tmp / "run_v10.log")))
            qs10a = json.loads((wsV10 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
            flag10["go"] = True
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rcV10b = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsV10), tasks="", resume=True, timeout=5, interval=0.02,
                                                        max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                        log=str(tmp / "run_v10.log")))
        finally:
            dab.cmd_escort = real_escort3
        outV10 = buf.getvalue()
        qs10b = json.loads((wsV10 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        stV10 = json.loads((wsV10 / "state.json").read_text(encoding="utf-8"))
        T.check("J-3 队列遇 rc=4 暂停时写 queue_state（paused_at/pending 含未完成任务，rc=4）",
                rcV10a == 4 and qs10a.get("paused_at") == tid10a and qs10a.get("pending") == [tid10a, tid10b]
                and qs10a.get("rc") == 4, str(qs10a))
        T.check("J-3 --resume 从上次 pending 续跑：两个任务都完成、rc=0、pending 清空",
                rcV10b == 0 and "断点续跑" in outV10 and qs10b.get("done") == [tid10a, tid10b]
                and qs10b.get("pending") == [] and qs10b.get("rc") == 0
                and stV10["tasks"][tid10a]["status"] == "collected" and stV10["tasks"][tid10b]["status"] == "collected",
                outV10[-500:] + str(qs10b))

        wsV11 = tmp / "ws_v11"
        T.run("init", wsV11)
        T.new_task(wsV11, tmp, "忙等降噪")
        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.get_state = lambda a: T.wb_state("card-v11", busy=True)
        bridge.new_chat = lambda a: (True, "打桩新会话")
        bridge.send_text = lambda a, txt: (True, "不应发送")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcV11 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsV11), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                   stuck_sec=0, auto_stop=False, newchat=True, idle_wait=1,
                                                   log=str(tmp / "run_v11.log")))
        outV11 = buf.getvalue()
        T.check("J-3 对方一直忙：每轮只打一行简短等待提示（不刷整段敲门语），超时后暂停 rc=2",
                rcV11 == 2 and "敲门语" not in outV11 and "等待重试" in outV11 and "队列暂停" in outV11, outV11[-500:])

        # ============================================================ W. v4.4：M-3 / M-4 / M-1r / J-4 / P-2 / P-3
        # ---- M-3：verify 通过分支落盘前发现已归档（并发），不再降级回 passed
        wsW1 = tmp / "ws_w1"
        T.run("init", wsW1)
        tidW1, _, _ = T.new_task(wsW1, tmp, "M3并发归档")
        T.write_good_outputs(wsW1, tidW1)
        real_reports = dab._task_reports

        def reports_m3(ws_, tid_):
            # 模拟验收计算期间另一进程已完成 verify+collect
            st_ = dab.load_state(str(ws_))
            st_["tasks"][tid_]["status"] = "collected"
            st_["tasks"][tid_]["history"].append({"ts": "x", "event": "collected", "note": "并发进程归档"})
            dab.save_state(str(ws_), st_)
            return []

        buf = io.StringIO()
        try:
            dab._task_reports = reports_m3
            with contextlib.redirect_stdout(buf):
                rcW1 = dab.cmd_verify(argparse.Namespace(chat="测试会话", ws=str(wsW1), tid=tidW1))
        finally:
            dab._task_reports = real_reports
        outW1 = buf.getvalue()
        tW1 = json.loads((wsW1 / "state.json").read_text(encoding="utf-8"))["tasks"][tidW1]
        evW1 = [h["event"] for h in tW1["history"]]
        T.check("M-3 verify 通过分支期间别处已归档 → 保持 collected、rc=0、不追加 passed",
                rcW1 == 0 and tW1["status"] == "collected" and "passed" not in evW1 and "已归档" in outW1,
                f"rc={rcW1} status={tW1['status']} hist={evW1} out={outW1[-200:]}")

        # ---- M-1r：collect 写 manifest/摘要失败 → 可读 DabError，不 traceback
        wsW2 = tmp / "ws_w2"
        T.run("init", wsW2)
        tidW2, _, _ = T.new_task(wsW2, tmp, "M1r摘要写失败")
        T.write_good_outputs(wsW2, tidW2)
        T.run("verify", wsW2, tidW2)
        (wsW2 / "shared" / tidW2 / "manifest_workbuddy.json").mkdir(parents=True, exist_ok=True)   # 占成目录逼写失败
        rcW2, outW2 = T.run("collect", wsW2, tidW2)
        stW2 = json.loads((wsW2 / "state.json").read_text(encoding="utf-8"))
        T.check("M-1r manifest 写入失败 → collect rc=1 可读报错（归档失败）、无 Traceback、状态仍 passed",
                rcW2 == 1 and "归档失败" in outW2 and "Traceback" not in outW2
                and stW2["tasks"][tidW2]["status"] == "passed", outW2[-300:])

        # ---- M-1r：wait --auto 新交卷路径 verify→collect 抛错 → rc=2 可读报错
        wsW3 = tmp / "ws_w3"
        T.run("init", wsW3)
        tidW3, _, _ = T.new_task(wsW3, tmp, "M1r等待归档失败")
        T.write_good_outputs(wsW3, tidW3)
        real_collect = dab.cmd_collect

        def collect_boom(a_):
            raise dab.DabError("模拟归档失败")

        buf = io.StringIO()
        try:
            dab.cmd_collect = collect_boom
            with contextlib.redirect_stdout(buf):
                rcW3 = dab.cmd_wait(argparse.Namespace(chat="测试会话", ws=str(wsW3), tid=tidW3, timeout=1, interval=0.1, auto=True))
        finally:
            dab.cmd_collect = real_collect
        outW3 = buf.getvalue()
        T.check("M-1r wait --auto 新交卷路径归档抛 DabError → rc=2 可读报错、无 Traceback",
                rcW3 == 2 and "自动验收/归档失败" in outW3 and "Traceback" not in outW3, f"rc={rcW3} {outW3[-200:]}")

        # ---- J-4 / Gate4：查对方忙闲失败默认拒发（rc=3），--force 才硬发
        wsW4 = tmp / "ws_w4"
        T.run("init", wsW4)
        tidW4, _, _ = T.new_task(wsW4, tmp, "J4忙闲查询失败")
        sendW4 = []
        bridge.check = lambda a: {"ok": True, "detail": "打桩"}

        def get_boom(a):
            raise RuntimeError("CDP 求值超时")

        bridge.get_state = get_boom
        bridge.send_text = lambda a, txt: (sendW4.append(txt) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcW4 = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsW4), tid=tidW4, live=True, force=False))
        outW4 = buf.getvalue()
        T.check("J-4 查对方忙闲失败 → 默认拒发 rc=8、send=0、提示无法确认忙闲/已拒发",
                rcW4 == 8 and sendW4 == [] and "无法确认对方忙闲" in outW4 and "已拒发" in outW4,
                f"rc={rcW4} send={len(sendW4)} {outW4[-200:]}")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcW4f = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(wsW4), tid=tidW4, live=True, force=True))
        T.check("J-4 --force 仍可硬发（不查忙闲，rc=0、send=1）", rcW4f == 0 and len(sendW4) == 1, f"rc={rcW4f} send={len(sendW4)}")

        # ---- P-2：blocked 任务重写合格 DONE 后直接 run（不先跑 status）→ 待验收并归档、不重推
        wsW5 = tmp / "ws_w5"
        T.run("init", wsW5)
        tidW5, _, _ = T.new_task(wsW5, tmp, "P2阻塞修好")
        T.write_blocked(wsW5, tidW5, notes="缺输入")
        T.run("verify", wsW5, tidW5)   # → blocked
        stW5 = json.loads((wsW5 / "state.json").read_text(encoding="utf-8"))
        beforeW5 = stW5["tasks"][tidW5]["status"]
        T.write_good_outputs(wsW5, tidW5, notes="补齐重写 DONE")   # 对方重写 DONE（指纹变）
        cntW5 = {"nc": 0, "send": 0}

        def nc_w5(a):
            cntW5["nc"] += 1
            return True, "打桩新会话"

        def send_w5(a, txt):
            cntW5["send"] += 1
            return True, "打桩已发送"

        def escort_w5_only(a):
            v = dab.cmd_verify(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            if v == 0:
                dab.cmd_collect(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            return v

        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.get_state = lambda a: T.wb_state("card-w5", busy=False)
        bridge.new_chat = nc_w5
        bridge.send_text = send_w5
        dab.cmd_escort = escort_w5_only
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcW5 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsW5), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                      stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                      log=str(tmp / "run_w5.log")))
        finally:
            dab.cmd_escort = real_escort3
        outW5 = buf.getvalue()
        stW5b = json.loads((wsW5 / "state.json").read_text(encoding="utf-8"))
        qsW5 = json.loads((wsW5 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("P-2 blocked 任务重写合格 DONE 后直接 run（不先跑 status）：自动识别待验收并归档，rc=0、不重推",
                beforeW5 == "blocked" and rcW5 == 0 and stW5b["tasks"][tidW5]["status"] == "collected"
                and qsW5.get("done") == [tidW5] and cntW5["nc"] == 0 and cntW5["send"] == 0,
                f"rc={rcW5} status={stW5b['tasks'][tidW5]['status']} cnt={cntW5} {outW5[-400:]}")

        # ---- P-3：全 blocked / 空队列早退也写 queue_state；--resume 如实返回 5
        wsW6 = tmp / "ws_w6"
        T.run("init", wsW6)
        tidW6, _, _ = T.new_task(wsW6, tmp, "P3全阻塞")
        T.write_blocked(wsW6, tidW6, notes="缺输入")
        T.run("verify", wsW6, tidW6)   # → blocked
        (wsW6 / "logs").mkdir(parents=True, exist_ok=True)
        (wsW6 / "logs" / "queue_state.json").write_text(json.dumps(
            {"run_id": "OLD-RUN", "planned": [], "skipped_blocked": [], "done": [], "pending": [], "rc": 0,
             "paused_at": "", "pause_reason": ""}, ensure_ascii=False), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcW6 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsW6), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                  stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                  log=str(tmp / "run_w6.log")))
        outW6 = buf.getvalue()
        qsW6 = json.loads((wsW6 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("P-3 只剩 blocked 早退也写 queue_state（planned=[]、skipped_blocked、rc=5、pause_reason 非空）",
                rcW6 == 5 and qsW6.get("run_id") != "OLD-RUN" and qsW6.get("rc") == 5
                and qsW6.get("skipped_blocked") == [tidW6] and qsW6.get("planned") == []
                and bool(qsW6.get("pause_reason")), f"rc={rcW6} qs={qsW6} out={outW6[-200:]}")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcW6r = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsW6), tasks="", resume=True, timeout=5, interval=0.02,
                                                   max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_w6.log")))
        outW6r = buf.getvalue()
        T.check("P-3 --resume 遇 blocked-only 队列 → 返回 5 并提示人工处理（不再误报 0）",
                rcW6r == 5 and "已阻塞待人工" in outW6r and "请人工处理" in outW6r, f"rc={rcW6r} {outW6r[-200:]}")

        # ============================================================ X. v4.5：Top1+Top2（P-1/P-4/M-5/M-6/P-2r/J-4r）
        # ---- P-1 多进程压力：进程 A 反复 verify+collect，进程 B 反复 abort/status/_sync
        wsX1 = tmp / "ws_x1"
        T.run("init", wsX1)
        tidX1, _, _ = T.new_task(wsX1, tmp, "P1并发压测")
        T.write_good_outputs(wsX1, tidX1)
        base_s = str(BASE).replace("\\", "/")
        codeA = (
            "import sys, io, contextlib\n"
            f"sys.path.insert(0, r'{base_s}')\n"
            "import dab\n"
            "for _ in range(30):\n"
            "    try:\n"
            "        with contextlib.redirect_stdout(io.StringIO()):\n"
            f"            rc = dab.cmd_verify(dab.argparse.Namespace(chat='测试会话', ws=r'{str(wsX1)}', tid='{tidX1}'))\n"
            "            if rc == 0:\n"
            f"                dab.cmd_collect(dab.argparse.Namespace(chat='测试会话', ws=r'{str(wsX1)}', tid='{tidX1}'))\n"
            "    except dab.DabError:\n"
            "        pass\n"
        )
        codeB = (
            "import sys, io, contextlib\n"
            f"sys.path.insert(0, r'{base_s}')\n"
            "import dab\n"
            "for _ in range(30):\n"
            "    try:\n"
            "        with contextlib.redirect_stdout(io.StringIO()):\n"
            f"            dab.cmd_abort(dab.argparse.Namespace(chat='测试会话', ws=r'{str(wsX1)}', tid='{tidX1}', reason='并发压测'))\n"
            "    except dab.DabError:\n"
            "        pass\n"
            "    try:\n"
            "        _st = dab.load_state(r'" + str(wsX1) + "')\n"
            "        with contextlib.redirect_stdout(io.StringIO()):\n"
            "            dab._sync(dab.Path(r'" + str(wsX1) + "'), _st, _st['tasks']['" + tidX1 + "'])\n"
            "    except Exception:\n"
            "        pass\n"
        )
        pA = subprocess.Popen([sys.executable, "-X", "utf8", "-c", codeA], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pB = subprocess.Popen([sys.executable, "-X", "utf8", "-c", codeB], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        pA.wait(timeout=90)
        pB.wait(timeout=90)
        stX1 = json.loads((wsX1 / "state.json").read_text(encoding="utf-8"))
        tX1 = stX1["tasks"][tidX1]
        evX1 = [h["event"] for h in tX1["history"]]
        collected_i = evX1.index("collected") if "collected" in evX1 else -1
        bad_after = ("passed" in evX1[collected_i + 1:]) if collected_i >= 0 else False
        T.check("P-1 多进程压力（verify+collect vs abort/_sync）：state 可解析、终态 ∈ {collected, aborted}、collected 之后不再出现 passed",
                tX1["status"] in ("collected", "aborted") and not bad_after
                and (pA.returncode == 0 and pB.returncode == 0),
                f"rcA={pA.returncode} rcB={pB.returncode} status={tX1['status']} hist={evX1}")

        # ---- P-1 锁超时：另一进程持锁时 0.2s 内拿不到 → 可读 DabError
        wsX1b = tmp / "ws_x1b"
        T.run("init", wsX1b)
        codeHold = (
            "import sys, time\n"
            f"sys.path.insert(0, r'{base_s}')\n"
            "import dab\n"
            f"with dab._state_lock(dab.Path(r'{str(wsX1b)}'), timeout=5):\n"
            "    print('LOCKED', flush=True)\n"
            "    time.sleep(4)\n"
        )
        pH = subprocess.Popen([sys.executable, "-X", "utf8", "-c", codeHold], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pH.stdout.readline()
        errX1 = ""
        try:
            with dab._state_lock(wsX1b, timeout=0.3):
                got_lock = True
        except dab.DabError as e:
            got_lock = False
            errX1 = str(e)
        pH.wait(timeout=20)
        T.check("P-1 状态锁被占时超时 → 可读 DabError（含“获取工作区状态锁超时”），不挂死",
                (not got_lock) and "获取工作区状态锁超时" in errX1, f"got={got_lock} err={errX1}")

        # ---- P-4 run.lock：活 pid 占锁拒并发 rc=1；过期锁自动回收
        wsX2 = tmp / "ws_x2"
        T.run("init", wsX2)
        (wsX2 / "logs").mkdir(parents=True, exist_ok=True)
        (wsX2 / "logs" / "run.lock").write_text(json.dumps({"pid": os.getpid(), "started_at": dab.iso()}), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcX2a = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX2), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                   stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_x2.log")))
        outX2a = buf.getvalue()
        lock_still = (wsX2 / "logs" / "run.lock").exists()
        T.check("P-4 活跃 pid 占着 run.lock → 第二个 run 拒绝并发（rc=1、提示已有另一个 run、不动别人的锁）",
                rcX2a == 1 and "已有另一个 run 在跑" in outX2a and lock_still, f"rc={rcX2a} out={outX2a[-200:]}")
        (wsX2 / "logs" / "run.lock").write_text(json.dumps({"pid": 999999999, "started_at": dab.iso()}), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcX2b = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX2), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                   stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_x2.log")))
        outX2b = buf.getvalue()
        T.check("P-4 过期 run.lock（pid 不存在）自动回收、正常跑完并释放锁",
                rcX2b == 0 and "发现过期 run.lock" in outX2b and not (wsX2 / "logs" / "run.lock").exists(),
                f"rc={rcX2b} out={outX2b[-300:]}")

        # ---- P-4 Ctrl-C：第 2 个任务护航时 KeyboardInterrupt → rc=130 + qs 记 pending；--resume 续跑且不重开会话
        wsX3 = tmp / "ws_x3"
        T.run("init", wsX3)
        tidX3a, _, _ = T.new_task(wsX3, tmp, "中断续跑甲")
        tidX3b, _, _ = T.new_task(wsX3, tmp, "中断续跑乙")
        T.write_good_outputs(wsX3, tidX3a)
        T.write_good_outputs(wsX3, tidX3b)
        cntX3 = {"esc": 0, "nc": 0, "send": 0}

        def nc_x3(a):
            cntX3["nc"] += 1
            return True, "打桩新会话"

        def send_x3(a, txt):
            cntX3["send"] += 1
            return True, "打桩已发送"

        def escort_x3(a):
            cntX3["esc"] += 1
            if cntX3["esc"] == 2:
                raise KeyboardInterrupt
            v = dab.cmd_verify(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            if v == 0:
                dab.cmd_collect(argparse.Namespace(chat="测试会话", ws=a.ws, tid=a.tid))
            return v

        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.new_chat = nc_x3
        bridge.send_text = send_x3
        dab.cmd_escort = escort_x3
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rcX3 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX3), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                     stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                     log=str(tmp / "run_x3.log")))
        finally:
            dab.cmd_escort = real_escort3
        outX3 = buf.getvalue()
        qsX3 = json.loads((wsX3 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        stX3 = json.loads((wsX3 / "state.json").read_text(encoding="utf-8"))
        T.check("P-4 Ctrl-C 中断 → rc=130、qs 记 rc=130/paused_at=第2任务/pending=[第2任务]/done=[第1任务]、锁已释放",
                rcX3 == 130 and qsX3.get("rc") == 130 and qsX3.get("paused_at") == tidX3b
                and qsX3.get("pending") == [tidX3b] and qsX3.get("done") == [tidX3a]
                and "用户中断" in str(qsX3.get("pause_reason")) and not (wsX3 / "logs" / "run.lock").exists(),
                f"rc={rcX3} qs={qsX3} out={outX3[-300:]}")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcX3r = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX3), tasks="", resume=True, timeout=5, interval=0.02,
                                                   max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_x3.log")))
        outX3r = buf.getvalue()
        stX3b = json.loads((wsX3 / "state.json").read_text(encoding="utf-8"))
        T.check("P-4 --resume 续跑剩余任务完成（rc=0、两任务均已归档、全程不重开会话/不重推）",
                rcX3r == 0 and qsX3.get("pending") is not None
                and stX3b["tasks"][tidX3b]["status"] == "collected"
                and stX3b["tasks"][tidX3a]["status"] == "collected"
                and cntX3["nc"] == 0 and cntX3["send"] == 0, f"rc={rcX3r} cnt={cntX3} out={outX3r[-300:]}")

        # ---- P-2r returned 且 DONE 未重写 → 默认队列不重推、不重开会话；只剩它时 rc=2
        wsX4 = tmp / "ws_x4"
        T.run("init", wsX4)
        tidX4, _, _ = T.new_task(wsX4, tmp, "P2r已退回")
        # 写成有问题的产出+DONE → verify 失败 → returned（带 returned_done_sig）
        T.write_bad_outputs(wsX4, tidX4)
        rcX4v, _ = T.run("verify", wsX4, tidX4)
        stX4 = json.loads((wsX4 / "state.json").read_text(encoding="utf-8"))
        beforeX4 = stX4["tasks"][tidX4]["status"]
        cntX4 = {"nc": 0, "send": 0}

        def nc_x4(a):
            cntX4["nc"] += 1
            return True, "打桩新会话"

        def send_x4(a, txt):
            cntX4["send"] += 1
            return True, "打桩已发送"

        bridge.new_chat = nc_x4
        bridge.send_text = send_x4
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcX4 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX4), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                  stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                  log=str(tmp / "run_x4.log")))
        outX4 = buf.getvalue()
        qsX4 = json.loads((wsX4 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("P-2r 已退回且 DONE 未重写 → run 跳过：不 newchat、不重推、skipped_returned 记录、rc=2 待返工",
                beforeX4 == "returned" and rcX4 == 2 and cntX4["nc"] == 0 and cntX4["send"] == 0
                and qsX4.get("skipped_returned") == [tidX4] and "已退回待返工" in outX4,
                f"before={beforeX4} rc={rcX4} cnt={cntX4} qs={qsX4} out={outX4[-300:]}")
        # P-2r2：--resume 遇 skipped_returned → 重新检查；DONE 未重写仍 rc=2 等返工（不发消息）；重写 DONE 后 rc=0 归档
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcY1a = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX4), tasks="", resume=True, timeout=5, interval=0.02,
                                                   max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_x4.log")))
        outY1a = buf.getvalue()
        T.check("P-2r2 --resume 重查已退回任务（DONE 未重写）→ 仍 rc=2 等返工、不 newchat/不 push",
                rcY1a == 2 and cntX4["nc"] == 0 and cntX4["send"] == 0
                and "重新检查已退回任务" in outY1a and "已退回待返工" in outY1a, f"rc={rcY1a} out={outY1a[-300:]}")
        T.write_good_outputs(wsX4, tidX4, notes="返工后重写 DONE")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcY1b = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX4), tasks="", resume=True, timeout=5, interval=0.02,
                                                   max_nudges=1, stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_x4.log")))
        outY1b = buf.getvalue()
        stY1 = json.loads((wsX4 / "state.json").read_text(encoding="utf-8"))
        T.check("P-2r2 对方重写 DONE 后 --resume → 直接验收归档 rc=0、不 newchat/不 push",
                rcY1b == 0 and stY1["tasks"][tidX4]["status"] == "collected"
                and cntX4["nc"] == 0 and cntX4["send"] == 0, f"rc={rcY1b} cnt={cntX4} out={outY1b[-300:]}")

        # ---- J-4r：rrun 里查忙闲失败 rc=8 → 日志/暂停原因与“对方忙”区分、不发送
        wsX5 = tmp / "ws_x5"
        T.run("init", wsX5)
        tidX5, _, _ = T.new_task(wsX5, tmp, "J4r忙闲异常")
        sendX5 = []
        bridge.check = lambda a: {"ok": True, "detail": "打桩"}
        bridge.new_chat = lambda a: (True, "打桩新会话")
        bridge.send_text = lambda a, txt: (sendX5.append(txt) or (True, "打桩"))

        def get_boom_x5(a):
            raise RuntimeError("CDP 求值超时")

        bridge.get_state = get_boom_x5
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcX5 = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsX5), tasks="", timeout=5, interval=0.05, max_nudges=1,
                                                  stuck_sec=0, auto_stop=False, newchat=True, idle_wait=1,
                                                  log=str(tmp / "run_x5.log")))
        outX5 = buf.getvalue()
        qsX5 = json.loads((wsX5 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("J-4r run 遇查忙闲失败（rc=8）：等待提示写“无法确认对方忙闲”、暂停原因不写成“对方忙超时”、send=0",
                rcX5 == 2 and sendX5 == [] and "无法确认对方忙闲（CDP 异常）" in outX5
                and "无法确认对方忙闲超时" in str(qsX5.get("pause_reason"))
                and "对方忙超时" not in str(qsX5.get("pause_reason")), f"rc={rcX5} qs={qsX5} out={outX5[-400:]}")

        # ---- M-5：超长字段（csv.Error）在 collect 阶段也被拦下（GBK / UTF-8 都拒归档，无 Traceback、无归档目录）
        for tag, enc in (("gbk", "gb18030"), ("utf8", "utf-8")):
            wsX6 = tmp / f"ws_x6_{tag}"
            T.run("init", wsX6)
            tidX6, _, _ = T.new_task(wsX6, tmp, f"M5超长字段{tag}")
            T.write_good_outputs(wsX6, tidX6)
            T.run("verify", wsX6, tidX6)
            out_path(wsX6, tidX6).write_bytes(("密号,得分\n" + "x" * 200000 + ",1\n").encode(enc))
            rcX6, outX6 = T.run("collect", wsX6, tidX6)
            stX6 = json.loads((wsX6 / "state.json").read_text(encoding="utf-8"))
            T.check(f"M-5 超长字段（{tag}）→ collect rc=1 可读报错“无法归档”、无 Traceback、状态仍 passed、不建归档目录",
                    rcX6 == 1 and "无法归档" in outX6 and "Traceback" not in outX6
                    and stX6["tasks"][tidX6]["status"] == "passed"
                    and not (wsX6 / "shared" / tidX6).exists(), outX6[-300:])

        # ---- M-6：写入阶段失败 → 暂存目录被清理、不留 shared/<tid> 半成品、状态仍 passed
        wsX7 = tmp / "ws_x7"
        T.run("init", wsX7)
        tidX7, _, _ = T.new_task(wsX7, tmp, "M6写入失败清理")
        T.write_good_outputs(wsX7, tidX7)
        T.run("verify", wsX7, tidX7)
        real_copy2 = dab.shutil.copy2

        def copy_boom(src, dst, *a, **k):
            raise OSError(28, "模拟磁盘写满")

        errX7 = ""
        try:
            dab.shutil.copy2 = copy_boom
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    dab.cmd_collect(argparse.Namespace(chat="测试会话", ws=str(wsX7), tid=tidX7))
            except dab.DabError as e:
                errX7 = str(e)
        finally:
            dab.shutil.copy2 = real_copy2
        stX7 = json.loads((wsX7 / "state.json").read_text(encoding="utf-8"))
        staging_left = list((wsX7 / "shared").glob(f".{tidX7}.staging.*")) if (wsX7 / "shared").exists() else []
        T.check("M-6 归档写入阶段 OSError → 可读 DabError“归档失败”、暂存目录清空、无 shared/<tid>、状态仍 passed",
                "归档失败" in errX7 and staging_left == [] and not (wsX7 / "shared" / tidX7).exists()
                and stX7["tasks"][tidX7]["status"] == "passed", f"err={errX7} staging={staging_left}")

        # ---- Y. v4.5r：WB v4.5 复核残留 P-2r2 / M-7 / P-4r
        # ---- M-7：两进程并发 send 各 15 次 → 30 个不同 tid、无人失败、每张任务卡标题与 state 一致（不互相覆盖）
        wsY2 = tmp / "ws_y2"
        T.run("init", wsY2)
        brief_y2 = tmp / "brief_y2.md"
        brief_y2.write_text("并发任务说明：输出 密号,得分 两列。", encoding="utf-8")
        codeSend = (
            "import sys\n"
            f"sys.path.insert(0, r'{base_s}')\n"
            "import dab, argparse\n"
            "tag = sys.argv[1]\n"
            "for i in range(15):\n"
            f"    a = argparse.Namespace(chat='测试会话', ws=r'{str(wsY2)}', to='workbuddy', title=f'并发{{tag}}-{{i:02d}}', brief=r'{str(brief_y2)}', out="
            "f'res_{tag}_{i}.csv', columns='密号,得分', key='密号', min_rows=1, deadline_min=240, priority='普通', note='', live=False)\n"
            "    dab.cmd_send(a)\n"
        )
        ps1 = subprocess.Popen([sys.executable, "-X", "utf8", "-c", codeSend, "A"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        ps2 = subprocess.Popen([sys.executable, "-X", "utf8", "-c", codeSend, "B"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        o1, e1 = ps1.communicate(timeout=120)
        o2, e2 = ps2.communicate(timeout=120)
        stY2 = json.loads((wsY2 / "state.json").read_text(encoding="utf-8"))
        mism = []
        for xid, xt in stY2["tasks"].items():
            card_p = wsY2 / xt["inbox"]
            if not card_p.exists() or xt["title"] not in card_p.read_text(encoding="utf-8"):
                mism.append(xid)
        T.check("M-7 两进程并发 send 各 15 次：30 个任务、rc 全 0、tid 不重复、每份派工单标题与 state 一致（不互相覆盖）",
                ps1.returncode == 0 and ps2.returncode == 0 and len(stY2["tasks"]) == 30 and not mism,
                f"rc={ps1.returncode}/{ps2.returncode} tasks={len(stY2['tasks'])} mism={mism[:5]} err={e1[-200:]!r}/{e2[-200:]!r}")

        # ---- P-4r：空内容 run.lock 不立刻当过期抢（等 0.6s 重读后回收）；非 Ctrl-C 异常写 qs 异常态并释放锁
        wsY3 = tmp / "ws_y3"
        T.run("init", wsY3)
        (wsY3 / "logs").mkdir(parents=True, exist_ok=True)
        (wsY3 / "logs" / "run.lock").write_text("", encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rcY3a = dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsY3), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                   stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_y3.log")))
        outY3a = buf.getvalue()
        T.check("P-4r 空内容 run.lock（上次被强杀残留）→ 重读等待后回收并正常跑完 rc=0、锁释放",
                rcY3a == 0 and "内容为空或损坏" in outY3a and not (wsY3 / "logs" / "run.lock").exists(),
                f"rc={rcY3a} out={outY3a[-300:]}")
        real_run_body = dab._run_body

        def body_boom(a):
            raise RuntimeError("模拟未处理崩溃")

        raised_y3 = ""
        buf = io.StringIO()
        try:
            dab._run_body = body_boom
            try:
                with contextlib.redirect_stdout(buf):
                    dab.cmd_run(argparse.Namespace(chat="测试会话", ws=str(wsY3), tasks="", timeout=5, interval=0.02, max_nudges=1,
                                                   stuck_sec=0, auto_stop=False, newchat=True, idle_wait=5,
                                                   log=str(tmp / "run_y3.log")))
            except RuntimeError as e:
                raised_y3 = str(e)
        finally:
            dab._run_body = real_run_body
        qsY3 = json.loads((wsY3 / "logs" / "queue_state.json").read_text(encoding="utf-8"))
        T.check("P-4r 非 Ctrl-C 未处理异常 → 原样抛出、qs 记 rc=1/pause_reason=未处理异常、run.lock 已释放",
                raised_y3 == "模拟未处理崩溃" and qsY3.get("rc") == 1
                and "未处理异常" in str(qsY3.get("pause_reason")) and not (wsY3 / "logs" / "run.lock").exists(),
                f"raised={raised_y3!r} qs={qsY3}")
    finally:
        T.restore_bridge(save)
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nv4.1 离线测试：{T.PASS} 通过 / {len(T.FAIL)} 失败 -> {T.FAIL}")
    return 1 if T.FAIL else 0


if __name__ == "__main__":
    sys.exit(main())