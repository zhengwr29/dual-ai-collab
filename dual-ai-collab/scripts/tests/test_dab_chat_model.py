#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.0 离线测试：dab.py 会话关键词（P0-1）、模型要求/切换落 state（P1-9）、P0-2 不隐式拉起。
全部打桩 bridge，不碰真实软件。覆盖：
  A. cmd_send --chat / --model 写入 state 与任务卡；老 state 补 last_model=None
  B. _resolve_chat 优先级（--chat > 任务 chat > state chat）与 fail-closed（rc=3）/ --allow-any-chat WARNING
  C. cmd_push --live：缺 chat 拒绝 rc=3；state chat 缺省；ABORT_WRONG_CHAT 不重发 rc=3；通道不可用不拉起 rc=2
  D. cmd_push 模型要求：切换失败 rc=7 不发送；切换成功 from→to 写 state 与日志；_state_last_model 老字段兼容
  E. cmd_escort：被切窗 ABORT_WRONG_CHAT 不耗 nudges、告警一次、会话恢复后补发；--chat-strict 立即 rc=3；缺 chat rc=3
  F. _bridge_send 兼容 2 参打桩与带 expected_chat 的新实现
跑法：python -X utf8 tests\\test_dab_chat_model.py
"""
import argparse
import contextlib
import inspect
import io
import json
import sys
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
sys.path.insert(0, str(TESTS))
import bridge  # noqa: E402
import dab  # noqa: E402
import test_v4_offline as T  # noqa: E402

PASS, FAIL = 0, []
BR_KEYS = ("check", "ensure_agent", "get_state", "send_text", "send_text_with_model")


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


def stash():
    return {k: getattr(bridge, k) for k in BR_KEYS if hasattr(bridge, k)}


def restore(save):
    for k, v in save.items():
        setattr(bridge, k, v)


def make_ws(tmp, name, chat="会话A", model=""):
    ws = tmp / name
    with contextlib.redirect_stdout(io.StringIO()):
        dab.cmd_init(argparse.Namespace(ws=str(ws)))
    brief = tmp / f"{name}_brief.md"
    brief.write_text("按任务卡写 1 行成绩 CSV 并写 DONE", encoding="utf-8")
    a = argparse.Namespace(ws=str(ws), to="workbuddy", title="测试任务", brief=str(brief),
                           columns="密号,得分", key="密号", out="out.csv", min_rows=1,
                           deadline_min=60, priority="普通", note="", chat=chat, model=model)
    with contextlib.redirect_stdout(io.StringIO()):
        rc = dab.cmd_send(a)
    assert rc == 0
    st = dab.load_state(ws)
    tid = sorted(st["tasks"])[-1]
    return ws, tid


def push_args(ws, tid, **kw):
    base = dict(ws=str(ws), tid=tid, live=True, force=False, quiet=False, chat="",
                allow_any_chat=False, chat_strict=False, model="", allow_paid_model=False)
    base.update(kw)
    return argparse.Namespace(**base)


def escort_args(ws, tid, **kw):
    base = dict(ws=str(ws), tid=tid, timeout=0.7, interval=0.12, max_nudges=2,
                stuck_sec=0, auto_stop=False, chat="", allow_any_chat=False, chat_strict=False,
                report_stale_sec=0)
    base.update(kw)
    return argparse.Namespace(**base)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_chat_"))
    save = stash()
    try:
        print("A. cmd_send --chat / --model")
        wsA, tidA = make_ws(tmp, "ws_a", chat="会话A", model="auto")
        stA = dab.load_state(wsA)
        tA = stA["tasks"][tidA]
        cardA = (wsA / tA["card"]).read_text(encoding="utf-8")
        check("A1 send --chat 写入任务 chat 与 state 顶层 chat",
              tA.get("chat") == "会话A" and stA.get("chat") == "会话A", str(tA.get("chat")))
        check("A2 send --model auto 写入 model_required，任务卡「模型要求」含 auto 说明",
              tA.get("model_required") == "auto" and "| 模型要求 |" in cardA and "auto" in cardA)
        check("A3 老 state 兼容：顶层 last_model 默认 None", "last_model" in stA and stA["last_model"] is None)
        # 第二次 send 不带 chat/model：state 默认 chat 保留、last_model 仍存在
        brief2 = tmp / "b2.md"
        brief2.write_text("再写一行", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            dab.cmd_send(argparse.Namespace(ws=str(wsA), to="workbuddy", title="T2", brief=str(brief2),
                                            columns="密号,得分", key="密号", out="o2.csv", min_rows=1,
                                            deadline_min=60, priority="普通", note="", chat="", model=""))
        stA2 = dab.load_state(wsA)
        check("A4 后续 send 不带 --chat 不清空 state 默认 chat",
              stA2.get("chat") == "会话A" and "last_model" in stA2, str(stA2.get("chat")))
        # 超长 --model 拒绝
        raised = ""
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                dab.cmd_send(argparse.Namespace(ws=str(wsA), to="workbuddy", title="T3", brief=str(brief2),
                                                columns="密号,得分", key="密号", out="o3.csv", min_rows=1,
                                                deadline_min=60, priority="普通", note="", chat="", model="x" * 81))
        except dab.DabError as e:
            raised = str(e)
        check("A5 --model 超过 80 字 → DabError（不入库）", "过长" in raised, raised)
        check("A6 任务卡模板含报告 stage 校验说明与 done 枚举",
              "done" in dab.CARD_TMPL and "pct" in dab.CARD_TMPL and "stage" in dab.CARD_TMPL)

        print("B. _resolve_chat 优先级与 fail-closed")
        stB = {"chat": "状态会话", "tasks": {"T1": {"chat": "任务会话"}}}
        ch, al, err = dab._resolve_chat(argparse.Namespace(chat="显式会话", allow_any_chat=False), stB, "T1")
        check("B1 --chat 优先于任务/状态", ch == "显式会话" and al is False and err == "")
        ch, al, err = dab._resolve_chat(argparse.Namespace(chat="", allow_any_chat=False), stB, "T1")
        check("B2 未给 --chat → 回退任务 chat", ch == "任务会话" and err == "")
        ch, al, err = dab._resolve_chat(argparse.Namespace(chat="", allow_any_chat=False),
                                        {"chat": "状态会话", "tasks": {"T1": {"chat": ""}}}, "T1")
        check("B3 任务 chat 为空 → 回退 state chat", ch == "状态会话" and err == "")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ch, al, err = dab._resolve_chat(argparse.Namespace(chat="", allow_any_chat=False),
                                            {"chat": "", "tasks": {"T1": {"chat": ""}}}, "T1")
        check("B4 全都没有且未显式 --allow-any-chat → 返回 err（fail-closed，提示补 --chat）",
              ch == "" and al is False and "缺少会话关键词" in err and "--chat" in err, err)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ch, al, err = dab._resolve_chat(argparse.Namespace(chat="", allow_any_chat=True),
                                            {"tasks": {"T1": {}}}, "T1")
        check("B5 显式 --allow-any-chat → 放行且打印 WARNING",
              ch == "" and al is True and err == "" and "WARNING" in buf.getvalue(), buf.getvalue())

        print("C. cmd_push --live 会话闸与 P0-2 不隐式拉起")
        wsC, tidC = make_ws(tmp, "ws_c", chat="")
        calls = []

        def chk_ok(agent):
            return {"ok": True, "detail": "页面就绪"}

        def get_idle(agent):
            return {"busy": False}

        bridge.check = chk_ok
        bridge.get_state = get_idle
        bridge.send_text = lambda agent, text, expected_chat=None, allow_any_chat=False: (
            calls.append(("send", agent, expected_chat, allow_any_chat)) or (True, "WorkBuddy 已发送"))

        # C1 缺 chat → rc=3
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsC, tidC, chat="", allow_any_chat=False))
        out = buf.getvalue()
        check("C1 push --live 缺 --chat（state 也没有）→ rc=3 且不发送",
              rc == 3 and "缺少会话关键词" in out and not calls, f"rc={rc} out={out} calls={calls}")

        # C2 --allow-any-chat 显式放行：WARNING + send expected_chat="" allow_any=True
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsC, tidC, chat="", allow_any_chat=True))
        out = buf.getvalue()
        check("C2 push --allow-any-chat 显式放行：WARNING + 调 send_text(allow_any=True)",
              rc == 0 and "WARNING" in out and len(calls) == 1 and calls[0][2] == "" and calls[0][3] is True,
              f"rc={rc} out={out} calls={calls}")

        # C3 state 里预置默认 chat（任务 chat 为空）→ push 缺省读取
        calls.clear()
        st = dab.load_state(wsC)
        st["chat"] = "状态会话"
        dab.save_state(wsC, st)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsC, tidC, chat=""))
        out = buf.getvalue()
        check("C3 push 缺省读 state chat（任务 chat 为空）→ send_text(expected_chat='状态会话')",
              rc == 0 and calls and calls[0][2] == "状态会话" and calls[0][3] is False,
              f"rc={rc} calls={calls} out={out}")

        # C4 ABORT_WRONG_CHAT → rc=3、不重发（只 1 次）、事件记录
        calls.clear()
        bridge.send_text = lambda agent, text, expected_chat=None, allow_any_chat=False: (
            calls.append(("send", expected_chat)) or (False, "ABORT_WRONG_CHAT: 当前顶栏 '别的会话' 不含 '状态会话'"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsC, tidC, chat="会话A"))
        out = buf.getvalue()
        stC = dab.load_state(wsC)
        hist = [h["event"] for h in stC["tasks"][tidC]["history"]]
        check("C4 被切窗 ABORT_WRONG_CHAT → rc=3、只发 1 次不重发、日志 push_wrong_chat、提示未发送不重发",
              rc == 3 and len(calls) == 1 and "push_wrong_chat" in hist
              and "未发送、不重发" in out and "会话A" in str(calls[0]), f"rc={rc} calls={calls} out={out}")

        # C5 通道不可用：--live 不再隐式杀进程拉起（ensure_agent 默认 relaunch=False）→ rc=2
        wsC2, tidC2 = make_ws(tmp, "ws_c2", chat="会话A")
        ens = []
        bridge.check = lambda agent: {"ok": False, "stage": "port", "detail": "端口 9223 未开"}
        bridge.ensure_agent = lambda agent, relaunch=False: (ens.append(relaunch) or (False, "端口 9223 未开（默认不自动拉起）"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsC2, tidC2, chat="会话A"))
        out = buf.getvalue()
        check("C5 push --live 通道不可用：调用 ensure_agent 未传 relaunch=True、rc=2、提示 status --repair/guard",
              rc == 2 and ens == [False] and "默认不自动杀进程拉起" in out and "status --repair" in out,
              f"rc={rc} ens={ens} out={out}")

        print("D. cmd_push 模型要求（P1-9）")
        bridge.check = chk_ok
        bridge.get_state = get_idle
        wsD, tidD = make_ws(tmp, "ws_d", chat="会话A", model="模型B")
        stD = dab.load_state(wsD)
        stD["tasks"][tidD]["model_required"] = "模型B"
        dab.save_state(wsD, stD)
        sent_plain = []
        bridge.send_text = lambda agent, text, expected_chat=None, allow_any_chat=False: (
            sent_plain.append(1) or (True, "不应该走到这里"))
        model_calls = []

        def stwm_fail(agent, text, expected_chat=None, allow_any_chat=False, model_required="",
                      allow_paid=False, ws="", tid=""):
            model_calls.append((model_required, allow_paid, ws, tid))
            return False, "ABORT_MODEL_SWITCH(rc=7): 目标 模型B 属非免费档；默认拒绝", {"rc": 7, "error": "非免费档"}

        bridge.send_text_with_model = stwm_fail
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsD, tidD, chat="会话A"))
        out = buf.getvalue()
        histD = [h["event"] for h in dab.load_state(wsD)["tasks"][tidD]["history"]]
        check("D1 push 模型切换失败 → rc=7、未走普通发送、日志 model_switch_failed、提示未发送",
              rc == 7 and not sent_plain and model_calls and model_calls[0][0] == "模型B"
              and "model_switch_failed" in histD and "未发送" in out, f"rc={rc} out={out} hist={histD}")

        def stwm_ok(agent, text, expected_chat=None, allow_any_chat=False, model_required="",
                    allow_paid=False, ws="", tid=""):
            model_calls.append((model_required, allow_paid, expected_chat, allow_any_chat))
            return True, "WorkBuddy 已发送（输入框已清空）", {
                "from": "模型A", "to": "模型B", "mode": "set", "result": "switched",
                "readback": "模型B", "paid": True}

        bridge.send_text_with_model = stwm_ok
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_push(push_args(wsD, tidD, chat="会话A", allow_paid_model=True))
        out = buf.getvalue()
        stD2 = dab.load_state(wsD)
        tD2 = stD2["tasks"][tidD]
        lm = stD2.get("last_model") or {}
        check("D2 push 模型切换成功：rc=0、打印 from→to、state 顶层 last_model 与任务 model_switched 写入",
              rc == 0 and "模型A → 模型B" in out
              and lm.get("name") == "模型B" and lm.get("from") == "模型A" and lm.get("task") == tidD
              and (tD2.get("model_switched") or {}).get("to") == "模型B" and model_calls[-1][1] is True,
              f"rc={rc} lm={lm} out={out}")
        check("D3 _state_last_model 兼容老 state：缺字段→''；字符串→本身；dict→name/to",
              dab._state_last_model({}) == "" and dab._state_last_model({"last_model": "旧模型"}) == "旧模型"
              and dab._state_last_model({"last_model": {"name": "N"}}) == "N"
              and dab._state_last_model({"last_model": {"to": "T"}}) == "T")

        print("E. cmd_escort 被切窗不耗 nudges / --chat-strict / 缺 chat")
        wsE, tidE = make_ws(tmp, "ws_e", chat="会话A")
        sent_e = []
        reply_mode = {"n": 0}

        def get_state_e(agent):
            # 第 1 次是入口基线（旧卡片）；之后一直返回新卡片 id（触发催办）
            reply_mode["n"] += 1
            if reply_mode["n"] == 1:
                return T.wb_state("base-id", title="已完成 3s", text="基线旧回复", busy=False)
            return T.wb_state("new-id", title="已完成 5s", text="新回复（没写 DONE）", busy=False)

        def send_e(agent, text, expected_chat=None, allow_any_chat=False):
            sent_e.append((text, expected_chat))
            if len(sent_e) == 1:
                return False, "ABORT_WRONG_CHAT: 当前顶栏 '别的会话' 不含 '会话A'"
            return True, "WorkBuddy 已发送（输入框已清空）"

        bridge.get_state = get_state_e
        bridge.send_text = send_e
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_escort(escort_args(wsE, tidE, chat="会话A", max_nudges=2))
        out = buf.getvalue()
        check("E1 escort 新回复催办遇 ABORT_WRONG_CHAT：告警一次、暂缓不耗 nudges；会话恢复后只补发 1 次",
              "不耗催办次数" in out and out.count("不耗催办次数") == 1
              and "会话已恢复，补发催办成功（第 1/2 次）" in out and len(sent_e) == 2
              and all(c[1] == "会话A" for c in sent_e),
              f"rc={rc} sent={len(sent_e)} out={out[-900:]}")
        check("E2 被切窗后只补发一次、后续相同新回复不重复催办（nudges=1 未用到 2）→ 超时 rc=2",
              rc == 2 and "补发催办成功（第 1/2 次）" in out and "第 2/2 次" not in out and len(sent_e) == 2,
              f"rc={rc} out={out[-600:]}")

        # E3 --chat-strict：遇 ABORT_WRONG_CHAT 直接 rc=3 暂停
        wsE3, tidE3 = make_ws(tmp, "ws_e3", chat="会话A")
        sent_e3 = []
        cnt3 = {"n": 0}

        def get_state_e3(agent):
            cnt3["n"] += 1
            if cnt3["n"] == 1:
                return T.wb_state("base3", title="已完成 3s", text="基线", busy=False)
            return T.wb_state("new3", title="已完成 5s", text="新回复", busy=False)

        bridge.get_state = get_state_e3
        bridge.send_text = lambda agent, text, expected_chat=None, allow_any_chat=False: (
            sent_e3.append(1) or (False, "ABORT_WRONG_CHAT: 顶栏不含关键词"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_escort(escort_args(wsE3, tidE3, chat="会话A", chat_strict=True))
        out = buf.getvalue()
        check("E3 --chat-strict 遇 ABORT_WRONG_CHAT → 立即 rc=3 暂停，只尝试 1 次",
              rc == 3 and len(sent_e3) == 1 and "--chat-strict" in out, f"rc={rc} out={out[-400:]}")

        # E4 缺 chat（任务/状态均无）→ rc=3 且不调用 bridge.get_state
        wsE4, tidE4 = make_ws(tmp, "ws_e4", chat="")
        touched = []
        bridge.get_state = lambda agent: (touched.append(1) or T.wb_state("z", busy=False))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dab.cmd_escort(escort_args(wsE4, tidE4, chat=""))
        out = buf.getvalue()
        check("E4 escort 缺 --chat 且 state 无 chat → rc=3、不发起任何 CDP 调用",
              rc == 3 and not touched and "缺少会话关键词" in out, f"rc={rc} touched={touched} out={out}")

        print("F. _bridge_send 打桩兼容")
        got = []
        ok_w, det_w = dab._bridge_send("workbuddy", "hi", "会话A", False,
                                       bridge_mod=argparse.Namespace(send_text=lambda a, t: (got.append((a, t)) or (True, "ok2"))))
        check("F1 2 参旧打桩可回退调用", ok_w and got == [("workbuddy", "hi")], str(got))
        got2 = []

        def wide(agent, text, expected_chat="", allow_any_chat=False):
            got2.append((expected_chat, allow_any_chat))
            return True, "okw"

        ok_w, _ = dab._bridge_send("workbuddy", "hi", "会话A", False,
                                   bridge_mod=argparse.Namespace(send_text=wide))
        check("F2 带 expected_chat 的新实现透传会话关键词", ok_w and got2 == [("会话A", False)], str(got2))
    finally:
        restore(save)

    print(f"\ndab 会话/模型离线测试：{PASS} 通过 / {len(FAIL)} 失败" + (f" -> {FAIL}" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
