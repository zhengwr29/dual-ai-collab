#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v3 离线测试（不碰真实智能体，页面交互全部打桩）：
  A. bridge：WorkBuddy 结构化回复判定 wb_reply_ready / _obs_sig / _brief_last / format_event / 页面脚本静态检查
  B. dab：任务卡与派工单的“开工先报 pct=0”条款、进度报告按任务过滤
  C. dab push：对方忙闲检查（busy 拒发 rc=3 / --force 硬发 / 干跑不发）
  D. dab escort：正常联动（新回复无 DONE → 自动催办 → 文件出现 → 自动验收归档）、催办次数用尽（rc=4）、
     非 WorkBuddy 拒绝（rc=1）、作废任务直接退出（rc=0）
跑法：python -X utf8 tests\\test_v3_offline.py
"""
import argparse
import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DAB = BASE / "dab.py"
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


def wb_state(last_id, title="已完成 4s", text="", status="complete", busy=False, frames=1, tail="page tail"):
    return {"len": 200, "busy": busy, "tail": tail, "frames": frames,
            "last": {"id": last_id, "status": status, "title": title, "text": text, "time": "17:30"}}


def new_task(ws, tmp, title="v3测试", agent="workbuddy", brief="按任务卡写 CSV"):
    bp = tmp / f"brief_{title}.md"
    bp.write_text(brief, encoding="utf-8")
    rc, out = run("send", ws, "--to", agent, "--title", title, "--brief", bp,
                  "--columns", "密号,得分", "--key", "密号", "--min-rows", "3", "--out", "out.csv")
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    tid = sorted(st["tasks"])[-1]
    return tid, rc, out


def write_good_outputs(ws, tid):
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t = st["tasks"][tid]
    p = ws / t["outputs"][0]["path"]
    p.write_text("密号,得分\nA001,92\nA002,85\nA003,78\n", encoding="utf-8")
    (ws / t["done_file"]).write_text(json.dumps(
        {"task": tid, "agent": "workbuddy", "status": "ok", "rows": 3, "notes": "打桩写入"}, ensure_ascii=False),
        encoding="utf-8")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_v3_"))
    orig_bridge = {k: getattr(bridge, k) for k in ("check", "ensure_agent", "get_state", "send_text")}
    orig_report = dab.REPORT_FILE
    try:
        # ------------------------------------------------------------------ A. bridge 纯函数
        print("A. bridge 结构化回复判定")
        check("忙时（busy=True）不算回复结束", bridge.wb_reply_ready(wb_state("i1", title="已完成 4s", busy=True)) is False)
        check("流式期间 status=complete 但标题“深度思考中”→ 不算结束",
              bridge.wb_reply_ready(wb_state("i2", title="深度思考中", status="complete")) is False)
        check("标题「已完成 4s」→ 已结束", bridge.wb_reply_ready(wb_state("i3", title="已完成 4s")) is True)
        check("status=cancelled（已取消）→ 已结束",
              bridge.wb_reply_ready(wb_state("i4", title="已取消 8s", status="cancelled")) is True)
        check("没有 last（空对话）→ 不算结束", bridge.wb_reply_ready({"busy": False, "last": None}) is False)
        s1 = {"busy": False, "tail": "aaa", "last": {"id": "x", "status": "complete", "title": "已完成 3s", "text": "abc"}}
        s2 = {"busy": False, "tail": "bbb——侧栏历史变了", "last": {"id": "x", "status": "complete", "title": "已完成 3s", "text": "abc"}}
        check("_obs_sig：WorkBuddy 忽略页面尾巴变化（侧栏噪声不产生事件）", bridge._obs_sig("workbuddy", s1) == bridge._obs_sig("workbuddy", s2))
        s3 = {"busy": False, "tail": "aaa", "last": {"id": "x", "status": "complete", "title": "已完成 3s", "text": "abcde"}}
        check("_obs_sig：WorkBuddy 正文变长 → 签名变化", bridge._obs_sig("workbuddy", s1) != bridge._obs_sig("workbuddy", s3))
        s5 = {"busy": False, "tail": "aaa", "last": {"id": "y", "status": "complete", "title": "已完成 3s", "text": "abc"}}
        check("_obs_sig：WorkBuddy 换 id 签名必变", bridge._obs_sig("workbuddy", s1) != bridge._obs_sig("workbuddy", s5))
        check("已剔除 Loomy：bridge 只保留 workbuddy 通道（9223），无 loomy 端口/进程名",
              bridge.AGENTS == ("workbuddy",) and bridge.PORTS == {"workbuddy": 9223}
              and "loomy" not in bridge.KILL_PREFIX and "loomy" not in bridge.EXES)
        check("_wb_last_id 取 last.id / 空状态返回空串",
              bridge._wb_last_id(s1) == "x" and bridge._wb_last_id({"busy": False, "last": None}) == "")
        brief = bridge._brief_last({"id": "i", "status": "complete", "title": "已完成 5s", "text": "字" * 3000, "time": "17:00"})
        check("_brief_last 正文截到 1200 字且字段齐全",
              len(brief["text"]) == 1200 and brief["id"] == "i" and brief["title"] == "已完成 5s")
        ev = {"ts": 1700000000, "kind": "reply_done", "agent": "workbuddy",
              "reply": {"id": "01a2b6cb-843", "status": "complete", "title": "已完成 5s", "text": "结构化解析成功2"}}
        line = bridge.format_event(ev)
        check("format_event：reply_done 用结构化标题与正文（不是页面尾巴）",
              "回复结束（已完成 5s" in line and "结构化解析成功2" in line and "01a2b6c" in line, line)
        check("WB_OBSERVE 过滤 cr-synthetic 合成占位卡片", "cr-synthetic" in bridge.WB_OBSERVE and ".cr-agent" in bridge.WB_OBSERVE)
        check("WB_OBSERVE 两种标题选择器都已覆盖",
              "cr-collapse__title" in bridge.WB_OBSERVE and "cr-agent__completion-status" in bridge.WB_OBSERVE)
        check("NEW_CHAT_JS 点的是“新建任务”按钮", "新建任务" in bridge.NEW_CHAT_JS)
        check("stop_agent 有第二次补点逻辑（for attempt in (1, 2)）",
              "for attempt in (1, 2)" in Path(bridge.__file__).read_text(encoding="utf-8"))

        # ------------------------------------------------------------------ B. 模板 / 报告过滤
        print("B. 任务卡/派工单条款 & 进度报告过滤")
        check("任务卡第四节要求开工先报 pct=0",
              "开工第一件事" in dab.CARD_TMPL and "pct 写 0" in dab.CARD_TMPL and "{bridge_abs}" in dab.CARD_TMPL)
        check("派工单第 4 条写“开工先报一条”", "开工先报一条" in dab.KNOCK_TMPL and "{report_abs}" in dab.KNOCK_TMPL)
        # v4：_task_reports 改为读「本工作区专用报告箱」<ws>/报告箱/report.jsonl（签名 _task_reports(ws, tid)）
        ws_rep = tmp / "ws_rep"
        (ws_rep / "报告箱").mkdir(parents=True, exist_ok=True)
        rep_file = ws_rep / "报告箱" / "report.jsonl"
        rep_file.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in [
            {"agent": "workbuddy", "task": "T20261227-901", "pct": 0, "text": "开工"},
            {"agent": "workbuddy", "task": "T-other", "pct": 50, "text": "别的任务"},
            {"agent": "workbuddy", "task": "T20261227-901", "pct": 100, "text": "完成"},
        ]) + "\n", encoding="utf-8")
        reps = dab._task_reports(ws_rep, "T20261227-901")
        check("_task_reports 只取本工作区本任务的行且保序", [r["pct"] for r in reps] == [0, 100], str(reps))
        check("_task_reports 无匹配返回空", dab._task_reports(ws_rep, "T-nothing") == [])
        check("v4 任务卡/派工单带工作区专用报告箱与 --ws",
              "--ws" in dab.CARD_TMPL and "--ws" in dab.KNOCK_TMPL and "{ws_abs}" in dab.CARD_TMPL)

        # ------------------------------------------------------------------ C. push 忙闲检查
        print("C. push 忙闲检查")
        ws = tmp / "ws_push"
        run("init", ws)
        tid, rc, out = new_task(ws, tmp, "忙闲测试")
        check("建任务成功", rc == 0 and tid.startswith("T"), out)
        sent = []
        bridge.check = lambda agent: {"ok": True, "detail": "打桩：可用"}
        bridge.ensure_agent = lambda agent: (True, "打桩")
        bridge.send_text = lambda agent, text: (sent.append((agent, text)) or (True, "打桩已发送"))
        bridge.get_state = lambda agent: wb_state("x", title="深度思考中", text="", busy=True)

        rc, out = run("init", ws)  # 已存在，忽略
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_busy = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(ws), tid=tid, live=True, force=False))
        o = buf.getvalue()
        check("busy 时 push --live 拒发 rc=3 且没调用发送", rc_busy == 3 and sent == [] and "没有发出" in o, o)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_dry = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(ws), tid=tid, live=False, force=False))
        check("干跑（无 --live）rc=0 不发送", rc_dry == 0 and sent == [], buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_force = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(ws), tid=tid, live=True, force=True))
        check("--force 时 busy 也硬发 rc=0 且发出 1 条", rc_force == 0 and len(sent) == 1 and tid in sent[0][1], buf.getvalue())
        bridge.get_state = lambda agent: wb_state("x", title="已完成 3s", text="空闲", busy=False)
        sent.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_free = dab.cmd_push(argparse.Namespace(chat="测试会话", ws=str(ws), tid=tid, live=True, force=False))
        check("对方空闲时 push --live 正常发出 rc=0", rc_free == 0 and len(sent) == 1, buf.getvalue())

        # ------------------------------------------------------------------ D. escort
        print("D. escort 自动护航")
        # D1 正常联动：新回复无 DONE → 自动催办 → 对方补写 → 自动验收+归档
        ws1 = tmp / "ws_escort1"
        run("init", ws1)
        tid1, rc, out = new_task(ws1, tmp, "护航正常")
        (ws1 / "报告箱").mkdir(parents=True, exist_ok=True)
        (ws1 / "报告箱" / "report.jsonl").write_text(
            json.dumps({"agent": "workbuddy", "task": tid1, "pct": 0, "text": "开工"}, ensure_ascii=False)
            + "\n" + json.dumps({"agent": "workbuddy", "task": tid1, "pct": 100, "text": "完成"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        seq = [wb_state("a1", title="已完成 5s", text="上一轮旧回复"), wb_state("b2", title="已完成 8s", text="好的")]
        idx = [0]

        def fake_get(agent):
            s = seq[min(idx[0], len(seq) - 1)]
            idx[0] += 1
            return s

        sent1 = []

        def fake_send(agent, text):
            sent1.append(text)
            if "【催办】" in text:
                write_good_outputs(ws1, tid1)
            return True, "打桩已发送"

        bridge.get_state = fake_get
        bridge.send_text = fake_send
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc1 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(ws1), tid=tid1, timeout=20, interval=0.05, max_nudges=2))
        o = buf.getvalue()
        check("D1 escort 返回 0", rc1 == 0, o)
        check("D1 识别到新回复「好的」并发出 1 条催办",
              len(sent1) == 1 and "【催办】" in sent1[0] and "好的" in o and "已发催办（第 1/2 次）" in o, o)
        ws1_real = str(dab.ws_root(str(ws1)))
        check("D1 催办消息带结果文件与完成标记的绝对路径",
              f"{tid1}_out.csv" in sent1[0] and f"{tid1}_DONE.json" in sent1[0] and ws1_real in sent1[0], sent1[0])
        st1 = json.loads((ws1 / "state.json").read_text(encoding="utf-8"))
        check("D1 任务最终状态 collected", st1["tasks"][tid1]["status"] == "collected", st1["tasks"][tid1]["status"])
        check("D1 归档目录有文件", (ws1 / "shared" / tid1).exists() and any((ws1 / "shared" / tid1).iterdir()))
        check("D1 验收输出里统计到了本任务的进度报告（2 条，最后 pct=100）",
              "进度报告：收到 2 条（最后 pct=100" in o, o)

        # D2 催办次数用尽 → rc=4
        ws2 = tmp / "ws_escort2"
        run("init", ws2)
        tid2, rc, out = new_task(ws2, tmp, "护航催尽")
        seq2 = [wb_state("a1", title="已完成 5s", text="旧"), wb_state("b2", title="已完成 6s", text="回复1"),
                wb_state("c3", title="已完成 7s", text="回复2"), wb_state("d4", title="已完成 8s", text="回复3")]
        idx2 = [0]

        def fake_get2(agent):
            s = seq2[min(idx2[0], len(seq2) - 1)]
            idx2[0] += 1
            return s

        sent2 = []
        bridge.get_state = fake_get2
        bridge.send_text = lambda agent, text: (sent2.append(text) or (True, "打桩已发送"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc2 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(ws2), tid=tid2, timeout=30, interval=0.01, max_nudges=2))
        o = buf.getvalue()
        check("D2 催办 2 次后仍无 DONE → rc=4 且只发了 2 条催办",
              rc2 == 4 and len(sent2) == 2 and all("【催办】" in s for s in sent2) and "催办次数已用完" in o, o + f" rc={rc2} n={len(sent2)}")

        # D3 已剔除 Loomy → send --to loomy 直接拒绝 rc=1
        ws3 = tmp / "ws_escort3"
        run("init", ws3)
        bp3 = tmp / "brief_loomy拒绝.md"
        bp3.write_text("x", encoding="utf-8")
        rc3, out3 = run("send", ws3, "--to", "loomy", "--title", "Loomy已剔除", "--brief", bp3)
        st3 = json.loads((ws3 / "state.json").read_text(encoding="utf-8"))
        check("D3 send --to loomy 明确拒绝 rc=1 且不建任务",
              rc3 == 1 and "只能是 workbuddy" in out3 and not st3["tasks"], out3)

        # D4 作废任务 → rc=0 直接退出
        ws4 = tmp / "ws_escort4"
        run("init", ws4)
        tid4, rc, out = new_task(ws4, tmp, "护航作废")
        rc_a, out_a = run("abort", ws4, tid4, "--reason", "测试作废")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc4 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(ws4), tid=tid4, timeout=5, interval=0.01, max_nudges=1))
        check("D4 作废任务 escort 直接返回 0", rc_a == 0 and rc4 == 0 and "已作废" in buf.getvalue(), out_a + buf.getvalue())

        # D5 已是 collected → rc=0
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc5 = dab.cmd_escort(argparse.Namespace(chat="测试会话", ws=str(ws1), tid=tid1, timeout=5, interval=0.01, max_nudges=1))
        check("D5 已归档任务再 escort 直接返回 0", rc5 == 0 and "已是" in buf.getvalue(), buf.getvalue())
    finally:
        for k, v in orig_bridge.items():
            setattr(bridge, k, v)
        dab.REPORT_FILE = orig_report
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nv3 离线测试：{PASS} 通过 / {len(FAIL)} 失败" + ("" if not FAIL else f" -> {FAIL}"))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())