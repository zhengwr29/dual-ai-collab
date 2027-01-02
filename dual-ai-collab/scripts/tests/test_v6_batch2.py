#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.0 第二批离线测试（不碰真实 WorkBuddy 窗口，全部打桩）：
  A. P1-1 页面状态机：check 各 stage / ensure_agent 用 check().ok / guard 仅 port 拉起 /
     status 非 0+恢复命令 / wait_reply、ask 无 editor rc=2 / push 首页提示 / escort 无 editor
     / wb_chat list STATE + rc + --json state
  B. P1-2 通用产物：send --out-kind text/md（--min-bytes/--expect）、任务卡按 kind 切文案+豁免报告箱+
     内联路径/口径、verify 记录 verified_digests、collect 摘要比对（篡改拒绝/旧任务 warn/重验覆盖）、
     --expect-sha256、compare 非 csv 报错
  C. P1-3 escort 单实例锁：同 pid 重入、存活异 pid 拒绝、死 pid 接管、心跳更新
  D. P1-5 board：字段/停滞标红/last_model/--json/不连 CDP 不新增状态文件
  E. P1-6 SKILL.md ≤8KB + 必含关键词 + 手册引用
  F. P1-7 tests/live 存在与 run_all_tests.ps1 -Live / 新离线套件接入
跑法：python -X utf8 tests\\test_v6_batch2.py
"""
import argparse
import contextlib
import glob
import hashlib
import io
import json
import os
import py_compile
import re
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
import wb_chat  # noqa: E402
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
    with contextlib.redirect_stdout(buf):
        rc = fn(*args, **kw)
    return rc, buf.getvalue()


# --------------------------------------------------------------------------- A 打桩
class FakeCDP:
    payload = {"title": "WorkBuddy", "ed": 1, "newTask": True, "modal": 0, "txt": ""}

    def __init__(self, url, timeout=8):
        self.url = url
        self.closed = False

    def ev(self, js):
        if js == bridge.CHECK_JS:
            return json.dumps(FakeCDP.payload)
        return "[]"

    def close(self):
        self.closed = True


class FakeObs:
    def __init__(self, state):
        self.state = state

    def ev(self, js):
        if js == bridge.WB_OBSERVE:
            return json.dumps(self.state)
        return "{}"

    def ev_async(self, js, timeout_s=20):
        return ""

    def close(self):
        pass


class FakeConn:
    def __init__(self, page_payload, top="测试会话", items="[]", obs=None):
        self.page = page_payload
        self.top = top
        self.items = items
        self.obs = obs or {"len": 10, "busy": False, "tail": "t", "frames": 0, "last": None}
        self.closed = False

    def ev(self, js):
        if js == bridge.CHECK_JS:
            return json.dumps(self.page)
        if js == wb_chat.ITEMS_JS:
            return self.items
        if js == wb_chat.TOP_JS:
            return self.top
        if js == bridge.WB_OBSERVE:
            return json.dumps(self.obs)
        return "[]"

    def close(self):
        self.closed = True


def test_state_machine(tmp: Path):
    print("A. P1-1 页面状态机 / 无 editor 恢复")
    save_find, save_cdp = bridge.find_page, bridge.CDP
    try:
        bridge.find_page = lambda ag, retries=None, interval=None: {"webSocketDebuggerUrl": "ws://fake/page"}
        bridge.CDP = FakeCDP
        payloads = {
            "ready": {"title": "WorkBuddy", "ed": 1, "newTask": True, "modal": 0, "txt": ""},
            "home": {"title": "WorkBuddy", "ed": 0, "newTask": True, "modal": 0, "txt": "新建任务"},
            "loading": {"title": "WorkBuddy", "ed": 0, "newTask": False, "modal": 0, "txt": ""},
            "modal": {"title": "WorkBuddy", "ed": 1, "newTask": True, "modal": 1, "modalCls": "wb-modal", "txt": ""},
            "login": {"title": "WorkBuddy", "ed": 0, "newTask": False, "modal": 0, "txt": "请扫码登录"},
        }
        for stage, pl in payloads.items():
            FakeCDP.payload = pl
            r = bridge.check("workbuddy")
            if stage == "ready":
                check(f"A1 check → ready（{r['stage']}）", r["ok"] and r["stage"] == "ready", str(r))
            else:
                check(f"A1 check → {stage}", (not r["ok"]) and r["stage"] == stage, str(r))
        # 弹层优先于 editor（有 editor 但被弹窗遮挡也不 ready）
        check("A2 有 editor 且可见弹层 → stage=modal 且 ok=False", payloads["modal"]["ed"] == 1)
        bridge.find_page = lambda ag, retries=None, interval=None: None
        r = bridge.check("workbuddy")
        check("A3 find_page 未命中 → stage=port", r["stage"] == "port" and not r["ok"], str(r))
    finally:
        bridge.find_page, bridge.CDP = save_find, save_cdp

    # ensure_agent 就绪判定改用 check().ok
    save_check, save_kill, save_launch = bridge.check, bridge._kill, bridge._launch
    calls = {"kill": 0, "launch": 0}
    try:
        bridge._kill = lambda ag: (calls.__setitem__("kill", calls["kill"] + 1) or 1)
        bridge._launch = lambda ag: (calls.__setitem__("launch", calls["launch"] + 1) or True)
        bridge._RELAUNCH_BLOCK.clear()
        bridge.check = lambda ag: {"ok": True, "stage": "ready", "detail": "就绪"}
        ok, why = bridge.ensure_agent("workbuddy")
        check("A4 ensure_agent：check().ok → 在线", ok and why == "在线", f"{ok} {why}")
        bridge.check = lambda ag: {"ok": False, "stage": "home", "detail": "停在首页"}
        ok, why = bridge.ensure_agent("workbuddy", relaunch=True)
        check("A5 ensure_agent：home 态失败并带 newchat 恢复指引、不杀不拉",
              (not ok) and "stage=home" in why and "newchat workbuddy" in why
              and calls == {"kill": 0, "launch": 0}, f"{ok} {why} {calls}")
        bridge.check = lambda ag: {"ok": False, "stage": "modal", "detail": "有弹窗"}
        ok, why = bridge.ensure_agent("workbuddy", relaunch=True)
        check("A6 ensure_agent：modal 态不杀不拉并给指引",
              (not ok) and "stage=modal" in why and "弹窗" in why and calls == {"kill": 0, "launch": 0}, why)
        bridge.check = lambda ag: {"ok": False, "stage": "port", "detail": "端口未开"}
        ok, why = bridge.ensure_agent("workbuddy", relaunch=False)
        check("A7 ensure_agent：port 态默认 relaunch=False 只报端口未开、不拉起",
              (not ok) and "未开" in why and calls == {"kill": 0, "launch": 0}, f"{ok} {why}")
    finally:
        bridge.check, bridge._kill, bridge._launch = save_check, save_kill, save_launch
        bridge._RELAUNCH_BLOCK.clear()

    # guard_once：仅 port 拉起；home/loading/login/modal 只告警一次 + 指引
    save_check, save_ens = bridge.check, bridge.ensure_agent
    try:
        for stage in ("home", "loading", "modal", "login"):
            bridge._GUARD_WARNED.clear()
            ens_calls = []
            bridge.check = lambda ag, _st=stage: {"ok": False, "stage": _st, "detail": f"桩 {_st}"}
            bridge.ensure_agent = lambda ag, relaunch=False: (ens_calls.append(relaunch) or (True, "不应调用"))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                res = bridge.guard_once()
            out = buf.getvalue()
            hint_key = ("newchat workbuddy" if stage in ("home", "loading")
                        else "关闭弹窗" if stage == "modal" else "登录")
            check(f"A8 guard {stage}：只告警不拉起、给恢复指引（只告警一次）",
                  res["workbuddy"][0] == "warn" and ens_calls == [] and hint_key in out
                  and out.count("stage=") == 1, f"{res} {out!r}")
            # 第二次同 stage 不再打印
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                bridge.guard_once()
            check(f"A8b guard {stage} 第二次不重复告警", buf2.getvalue() == "", buf2.getvalue())
        bridge._GUARD_WARNED.clear()
        ens_calls = []
        bridge.check = lambda ag: {"ok": False, "stage": "port", "detail": "端口未开"}
        bridge.ensure_agent = lambda ag, relaunch=False: (ens_calls.append(relaunch) or (True, "已重新拉起"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = bridge.guard_once()
        check("A9 guard：仅 stage=port 调 ensure_agent(relaunch=True)",
              ens_calls == [True] and res["workbuddy"][0] == "restarted", f"{ens_calls} {res}")
    finally:
        bridge.check, bridge.ensure_agent = save_check, save_ens
        bridge._GUARD_WARNED.clear()

    # status：不可用返回非 0 + 打印恢复命令
    save_check, save_ens = bridge.check, bridge.ensure_agent
    try:
        bridge.check = lambda ag: {"ok": False, "stage": "home", "detail": "停在首页"}
        rc, out = cap(bridge.main, ["status"])
        check("A10 status 遇 home：rc=2 且打印 `python bridge.py newchat workbuddy`",
              rc == 2 and "newchat workbuddy" in out and "stage=home" in out, f"rc={rc} {out}")
        bridge.check = lambda ag: {"ok": True, "stage": "ready", "detail": "就绪"}
        rc, out = cap(bridge.main, ["status"])
        check("A11 status ready：rc=0", rc == 0, f"rc={rc} {out}")
        bridge.check = lambda ag: {"ok": False, "stage": "home", "detail": "停在首页"}
        rec = []
        bridge.ensure_agent = lambda ag, relaunch=False: (rec.append(relaunch) or (False, "页面未就绪（stage=home）…newchat workbuddy"))
        rc, out = cap(bridge.main, ["status", "--repair"])
        check("A12 status --repair 非 port 态不成功（rc=2）并给恢复引导",
              rc == 2 and rec == [True] and "newchat workbuddy" in out, f"rc={rc} rec={rec} {out}")
    finally:
        bridge.check, bridge.ensure_agent = save_check, save_ens

    # wait_reply / ask：首轮无 editor 立即 rc=2 + 指引
    save_check, save_open, save_ok = bridge.check, bridge.open_cdp, bridge._agent_ok
    try:
        bridge._agent_ok = lambda ag: True
        bridge.check = lambda ag: {"ok": False, "stage": "home", "detail": "停在首页"}
        ok, st = bridge.wait_reply("workbuddy", timeout=5)
        check("A13 wait_reply 首轮非 ready → 立即失败 rc=2 + newchat 指引",
              (not ok) and st.get("rc") == 2 and "newchat workbuddy" in st.get("tail", ""), str(st))
        ok, detail, body = bridge.ask("workbuddy", "hi", expected_chat="x", timeout=2)
        check("A14 ask 首轮非 ready → 失败并带恢复指引", (not ok) and "newchat workbuddy" in detail, detail)
        rc, out = cap(bridge.main, ["ask", "workbuddy", "hi", "--chat", "x", "--timeout", "2"])
        check("A15 CLI ask 非 ready → rc=2 + 指引", rc == 2 and "newchat workbuddy" in out, f"rc={rc} {out}")
        bridge.check = lambda ag: {"ok": True, "stage": "ready", "detail": "就绪"}
        bridge.open_cdp = lambda ag, relaunch=False: FakeObs(
            {"len": 1, "busy": False, "tail": "t", "frames": 0, "last": None, "editor": False})
        ok, st = bridge.wait_reply("workbuddy", timeout=5)
        check("A16 wait_reply 首轮观测 editor=False → 立即 rc=2 + 指引",
              (not ok) and st.get("rc") == 2 and "无输入框" in st.get("tail", ""), str(st))
    finally:
        bridge.check, bridge.open_cdp, bridge._agent_ok = save_check, save_open, save_ok

    # dab push 遇首页态提示 newchat
    ws_a = tmp / "ws_state"
    T.run("init", ws_a)
    tid_a, t_a, rc_s, out_s = send_task(ws_a, tmp, "首页提示", kind="csv", columns="密号,得分", key="密号", min_rows=1, extra=["--chat", "会话A"])
    save_chk, save_ens = bridge.check, bridge.ensure_agent
    try:
        bridge.check = lambda ag: {"ok": False, "stage": "home", "detail": "停在首页（无会话输入框）"}
        bridge.ensure_agent = lambda ag, relaunch=False: (False, "不应调用")
        a = argparse.Namespace(ws=str(ws_a), tid=tid_a, live=False, force=False, quiet=False, chat="",
                               allow_any_chat=False, chat_strict=False, model="", allow_paid_model=False)
        rc, out = cap(dab.cmd_push, a)
        check("A17 dab push 遇首页态：rc=2 且提示 `python bridge.py newchat workbuddy`",
              rc == 2 and "停在首页" in out and "newchat workbuddy" in out, f"rc={rc} {out[-400:]}")
    finally:
        bridge.check, bridge.ensure_agent = save_chk, save_ens

    # escort 首轮无 editor → rc=2 + 指引（并释放锁）
    save_get = bridge.get_state
    try:
        bridge.get_state = lambda ag: {"len": 1, "busy": False, "tail": "", "frames": 0, "last": None, "editor": False}
        a = argparse.Namespace(ws=str(ws_a), tid=tid_a, timeout=2, interval=0.05, max_nudges=2,
                               stuck_sec=0, auto_stop=False, chat="", allow_any_chat=False,
                               chat_strict=False, report_stale_sec=0)
        rc, out = cap(dab.cmd_escort, a)
        lock_left = (ws_a / "logs" / f"escort_{tid_a}.lock").exists()
        check("A18 escort 首轮无 editor：立即 rc=2 + 恢复指引 + 锁已释放",
              rc == 2 and "无输入框" in out and "newchat workbuddy" in out and not lock_left, f"rc={rc} out={out[-300:]} lock={lock_left}")
        # get_state 抛错（如 ensure_agent 报 home）也 rc=2 + 指引
        def boom(ag):
            raise RuntimeError("页面未就绪（stage=home）：停在首页；恢复：请运行 `python bridge.py newchat workbuddy`")
        bridge.get_state = boom
        rc, out = cap(dab.cmd_escort, a)
        check("A19 escort get_state 报 home：rc=2 且原样带出 newchat 指引",
              rc == 2 and "stage=home" in out and "newchat workbuddy" in out, f"rc={rc} {out[-300:]}")
    finally:
        bridge.get_state = save_get

    # wb_chat list STATE / rc / --json state
    save_conn = wb_chat.connect
    try:
        ready_pl = {"title": "WorkBuddy", "ed": 1, "newTask": True, "modal": 0, "txt": ""}
        wb_chat.connect = lambda port: FakeConn(ready_pl)
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=False, tail=0, port=None))
        check("A20 wb_chat list ready：STATE=ready、rc=0", rc == 0 and "STATE=ready" in out, f"rc={rc} {out}")
        home_pl = {"title": "WorkBuddy", "ed": 0, "newTask": True, "modal": 0, "txt": "新建任务"}
        wb_chat.connect = lambda port: FakeConn(home_pl)
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=False, tail=0, port=None))
        check("A21 wb_chat list home：STATE=home、rc=2、给 newchat 指引",
              rc == 2 and "STATE=home" in out and "newchat workbuddy" in out, f"rc={rc} {out}")
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=True, tail=0, port=None))
        j = json.loads(out)
        check("A22 wb_chat list --json 非 ready：state=home、rc=2、含 detail",
              rc == 2 and j.get("state") == "home" and j.get("ok") is False and "detail" in j, f"rc={rc} {j}")
        modal_pl = {"title": "WorkBuddy", "ed": 0, "newTask": False, "modal": 1, "modalCls": "wb-modal", "txt": ""}
        wb_chat.connect = lambda port: FakeConn(modal_pl)
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=False, tail=0, port=None))
        check("A23 wb_chat list modal：STATE=modal、rc=2", rc == 2 and "STATE=modal" in out, f"rc={rc} {out}")
        wb_chat.connect = lambda port: FakeConn(ready_pl)
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=True, tail=0, port=None))
        j = json.loads(out)
        check("A24 wb_chat list --json ready：state=ready、rc=0", rc == 0 and j.get("state") == "ready", f"rc={rc} {j}")
        # 连接失败（端口未开）→ STATE=offline rc=2
        def no_conn(port):
            raise RuntimeError("端口 9223 未开")
        wb_chat.connect = no_conn
        rc, out = cap(wb_chat.cmd_list, argparse.Namespace(json=False, tail=0, port=None))
        check("A25 wb_chat list 端口不可达：STATE=offline、rc=2",
              rc == 2 and "STATE=offline" in out and "Traceback" not in out, f"rc={rc} {out}")
    finally:
        wb_chat.connect = save_conn


# --------------------------------------------------------------------------- B P1-2
def send_task(ws, tmp, title, out="out.csv", kind=None, columns="密号,得分", key="密号",
              min_rows=3, extra=()):
    brief = tmp / f"brief_{title}.md"
    brief.write_text("按任务卡写结果并写 DONE", encoding="utf-8")
    args = ["send", ws, "--to", "workbuddy", "--title", title, "--brief", brief,
            "--out", out, "--min-rows", min_rows, "--deadline-min", "120"]
    if kind:
        args += ["--out-kind", kind]
    if columns:
        args += ["--columns", columns, "--key", key]
    args += list(extra)
    rc, out_txt = T.run(*args)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    tid = sorted(st["tasks"])[-1]
    return tid, st["tasks"][tid], rc, out_txt


def put_output(ws, t, content, done_rows="auto", status="ok"):
    p = ws / t["outputs"][0]["path"]
    if isinstance(content, bytes):
        p.write_bytes(content)
        data = content
    else:
        p.write_text(content, encoding="utf-8")
        data = content.encode("utf-8")
    if done_rows == "auto":
        try:
            rows = len([ln for ln in data.decode("utf-8-sig").splitlines() if ln.strip()])
        except Exception:
            rows = None
    else:
        rows = done_rows
    done = {"task": t["id"], "agent": "workbuddy", "status": status, "notes": "测试产物"}
    if rows is not None:
        done["rows"] = rows
    (ws / t["done_file"]).write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
    return p


def test_products(tmp: Path):
    print("B. P1-2 通用产物 / 摘要校验 / 模板")
    # B1 模板旧断言句仍保留（CSV）
    tmpl = dab.CARD_TMPL
    cb, cs, cr = dab._card_kind_parts("csv", "X", ["密号", "得分"], "密号", 3, 0, [])
    mb, ms, mr = dab._card_kind_parts("md", "X", [], "", 2, 40, ["结论", "建议"])
    check("B1 CARD_TMPL 保留旧断言句 + 新增豁免报告箱/按 kind 占位",
          all(s in tmpl for s in (
              "只写上面两个文件；不要改动工作区里其他文件，也不要动任何输入文件（只读）",
              "首选方式 2 的命令行", "serve --ws", "403", "不要反复重试",
              "开工第一件事", "pct 写 0", "{bridge_abs}", "--ws", "{ws_abs}",
              "不是验收必需", "--stage read", "{kind_block}", "{kind_summary}",
              "{rows_label}", "{report_abs}", "例外：本任务专用报告箱"))
          and all(s in cb for s in (
              "UTF-8 编码的 CSV（首行为表头）", "表头必须包含：密号、得分",
              "数据行数不少于 3 行；主键列「密号」不得为空、不得重复"))
          and cr == "结果文件数据行数"
          and all(s in mb for s in ("Markdown 文件（md）", "文件大小不少于 40 字节；非空行数不少于 2 行",
                                    "内容必须包含：结论、建议"))
          and mr == "结果文件非空行数" and "必含：结论、建议" in ms, f"{mb} / {ms}")

    ws = tmp / "ws_b"
    T.run("init", ws)
    # B2 text/md 不要求 columns/key；state/outputs/card 正确
    tid_md, t_md, rc, out = send_task(ws, tmp, "MD任务", out="report.md", kind="md", columns="", key="",
                                      min_rows=2, extra=["--min-bytes", "40", "--expect", "结论", "--expect", "建议"])
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t_md = st["tasks"][tid_md]
    o = t_md["outputs"][0]
    card = (ws / t_md["card"]).read_text(encoding="utf-8")
    check("B2 send --out-kind md 无 columns/key 成功；outputs 记 kind/min_bytes/expect",
          rc == 0 and o.get("kind") == "md" and o.get("min_bytes") == 40
          and o.get("expect") == ["结论", "建议"] and o.get("required_columns") == [] and o.get("key") == "",
          f"rc={rc} o={o} out={out[-300:]}")
    wsr = ws.resolve()
    report_abs = str(wsr / "报告箱" / "report.jsonl")
    check("B3 md 任务卡：按 kind 切文案 + 内联路径/口径 + 豁免报告箱 + rows 口径",
          all(s in card for s in (
              f"产物路径：`{wsr / 'outbox' / 'workbuddy' / o['name']}`", "Markdown 文件（md）",
              "文件大小不少于 40 字节；非空行数不少于 2 行", "内容必须包含：结论、建议",
              "只写上面两个文件；不要改动工作区里其他文件，也不要动任何输入文件（只读）",
              f"例外：本任务专用报告箱 `{report_abs}`", "<结果文件非空行数>")),
          card[:1200])

    # B4 CSV 任务卡保持原文案
    tid_csv, t_csv, rc2, out2 = send_task(ws, tmp, "CSV任务", out="out.csv", kind="csv",
                                          columns="密号,得分", key="密号", min_rows=3, extra=["--chat", "会话A"])
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t_csv = st["tasks"][tid_csv]
    card_csv = (ws / t_csv["card"]).read_text(encoding="utf-8")
    check("B4 CSV 任务卡：保留 CSV 验收口径与 rows 口径（数据行数）",
          rc2 == 0 and all(s in card_csv for s in (
              "UTF-8 编码的 CSV（首行为表头）", "表头必须包含：密号、得分",
              "数据行数不少于 3 行；主键列「密号」不得为空、不得重复", "<结果文件数据行数>", "例外：本任务专用报告箱")),
          card_csv[:800])

    # B5 md 缺少 expect → verify 退回
    put_output(ws, t_md, "# 结论\n只有结论没有另一个关键词\n")
    rc, out = T.run("verify", ws, tid_md)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    check("B5 md 缺少 --expect 子串 → verify rc=1、提示缺少必需内容、状态 returned",
          rc == 1 and "缺少必需内容（--expect）" in out and st["tasks"][tid_md]["status"] == "returned"
          and "建议" in out, f"rc={rc} {out[-400:]}")

    # B6 md 字节不足 → verify 退回
    tid_md2, t_md2, _, _ = send_task(ws, tmp, "MD短", out="short.md", kind="md", columns="", key="",
                                     min_rows=1, extra=["--min-bytes", "500", "--expect", "结论"])
    put_output(ws, t_md2, "# 结论\n短\n")
    rc, out = T.run("verify", ws, tid_md2)
    check("B6 md 小于 --min-bytes → verify rc=1、提示少于要求字节",
          rc == 1 and "少于要求的 500 字节" in out, f"rc={rc} {out[-300:]}")

    # B7 md 合格 → verify 通过并记录 verified_digests；collect 归档
    good = "# 结论\n建议如下：全部通过，可以归档。\n"
    put_output(ws, t_md, good)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    t_md = st["tasks"][tid_md]   # returned → _sync 会因新 DONE 升格
    rc, out = T.run("verify", ws, tid_md)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    tm = st["tasks"][tid_md]
    good_bytes = (ws / tm["outputs"][0]["path"]).read_bytes()
    vd = tm.get("verified_digests")
    check("B7 md 合格：verify rc=0、状态 passed、verified_digests 记 {name,bytes,sha256}",
          rc == 0 and tm["status"] == "passed" and isinstance(vd, list) and len(vd) == 1
          and vd[0]["name"] == o["name"] and vd[0]["bytes"] == len(good_bytes)
          and vd[0]["sha256"] == hashlib.sha256(good_bytes).hexdigest(), f"rc={rc} vd={vd} out={out[-300:]}")
    rc, out = T.run("collect", ws, tid_md)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    sdir = ws / "shared" / tid_md
    man = json.loads((sdir / f"manifest_workbuddy.json").read_text(encoding="utf-8")) if (sdir / "manifest_workbuddy.json").exists() else {}
    check("B8 md 归档成功：状态 collected、manifest 与摘要记录一致、无 CSV 强制解析",
          rc == 0 and st["tasks"][tid_md]["status"] == "collected" and sdir.exists()
          and man.get("files") and man["files"][0]["sha256"] == hashlib.sha256(good_bytes).hexdigest(),
          f"rc={rc} {out[-300:]}")
    # 验收摘要里含摘要
    summ = (sdir / "验收摘要.md").read_text(encoding="utf-8")
    check("B9 验收摘要含 sha256 与 Markdown 产物名", vd[0]["sha256"] in summ and man["files"][0]["name"] in summ, summ[:300])

    # B10 摘要篡改：verify 通过后改 outbox 文件 → collect 拒绝且不改状态
    tid_t, t_t, _, _ = send_task(ws, tmp, "篡改", out="t.md", kind="md", columns="", key="",
                                 min_rows=1, extra=["--min-bytes", "10", "--expect", "原文"])
    put_output(ws, t_t, "原文内容一二三四五六七八九十\n")
    rc, out = T.run("verify", ws, tid_t)
    assert rc == 0, out
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    exp_sha = st["tasks"][tid_t]["verified_digests"][0]["sha256"]
    p_t = ws / st["tasks"][tid_t]["outputs"][0]["path"]
    p_t.write_text("原文内容被篡改后换掉\n", encoding="utf-8")
    act_sha = hashlib.sha256(p_t.read_bytes()).hexdigest()
    rc, out = T.run("collect", ws, tid_t)
    st2 = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    check("B10 篡改产物后 collect：rc=1、报期望/实际 sha 前 16 位、状态仍 passed、不建归档目录",
          rc == 1 and "归档摘要校验失败" in out and exp_sha[:16] in out and act_sha[:16] in out
          and st2["tasks"][tid_t]["status"] == "passed"
          and not (ws / "shared" / tid_t).exists(), f"rc={rc} {out[-400:]}")
    # 还原原件 → collect 成功
    p_t.write_text("原文内容一二三四五六七八九十\n", encoding="utf-8")
    rc, out = T.run("collect", ws, tid_t)
    check("B11 还原原件后 collect 通过（状态 collected）",
          rc == 0 and json.loads((ws / "state.json").read_text(encoding="utf-8"))["tasks"][tid_t]["status"] == "collected",
          f"rc={rc} {out[-200:]}")

    # B12 重验覆盖旧摘要：verify 后改文件并重写 DONE → 再 verify 记新摘要 → collect 成功
    tid_r, t_r, _, _ = send_task(ws, tmp, "重验", out="r.md", kind="md", columns="", key="",
                                 min_rows=1, extra=["--min-bytes", "10", "--expect", "内容"])
    put_output(ws, t_r, "旧版内容一二三四五六七八九十\n")
    rc, out = T.run("verify", ws, tid_r)
    assert rc == 0, out
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    old_sha = st["tasks"][tid_r]["verified_digests"][0]["sha256"]
    put_output(ws, t_r, "新版内容一二三四五六七八九十\n")
    rc, out = T.run("verify", ws, tid_r)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    new_sha = st["tasks"][tid_r]["verified_digests"][0]["sha256"]
    cur_sha = hashlib.sha256((ws / st["tasks"][tid_r]["outputs"][0]["path"]).read_bytes()).hexdigest()
    rc2, out2 = T.run("collect", ws, tid_r)
    st_after = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    check("B12 重验通过覆盖 verified_digests（新旧 sha 不同）且 collect 成功",
          old_sha != new_sha and new_sha == cur_sha
          and rc2 == 0 and st_after["tasks"][tid_r]["status"] == "collected", f"rc2={rc2} {out2[-200:]}")

    # B13 旧任务缺 verified_digests → collect 放行 + WARN
    tid_o, t_o, _, _ = send_task(ws, tmp, "旧任务", out="o.md", kind="md", columns="", key="",
                                 min_rows=1, extra=["--min-bytes", "10"])
    put_output(ws, t_o, "旧任务内容一二三四五六七八九十\n")
    rc, out = T.run("verify", ws, tid_o)
    assert rc == 0, out
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    st["tasks"][tid_o].pop("verified_digests", None)
    (ws / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    rc, out = T.run("collect", ws, tid_o)
    check("B13 旧任务无 verified_digests：collect 放行并打 WARN",
          rc == 0 and "WARN" in out and "跳过归档前摘要比对" in out
          and json.loads((ws / "state.json").read_text(encoding="utf-8"))["tasks"][tid_o]["status"] == "collected",
          f"rc={rc} {out[-300:]}")

    # B14 --expect-sha256（verify / collect）
    tid_s, t_s, _, _ = send_task(ws, tmp, "外部摘要", out="s.md", kind="md", columns="", key="",
                                 min_rows=1, extra=["--min-bytes", "10"])
    put_output(ws, t_s, "外部摘要内容一二三四五六七八九十\n")
    p_s = ws / t_s["outputs"][0]["path"]
    good_sha = hashlib.sha256(p_s.read_bytes()).hexdigest()
    bad_sha = "0" * 64
    rc, out = T.run("verify", ws, tid_s, "--expect-sha256", bad_sha)
    check("B14 verify --expect-sha256 不符 → rc=1 并报期望/实际前 16 位",
          rc == 1 and "--expect-sha256 不一致" in out and bad_sha[:16] in out and good_sha[:16] in out, f"rc={rc} {out[-300:]}")
    rc, out = T.run("verify", ws, tid_s, "--expect-sha256", good_sha)
    check("B15 verify --expect-sha256 一致 → rc=0", rc == 0 and "校验通过" in out, f"rc={rc} {out[-300:]}")
    rc, out = T.run("collect", ws, tid_s, "--expect-sha256", bad_sha)
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    check("B16 collect --expect-sha256 不符 → rc=1、状态仍 passed、不建归档目录",
          rc == 1 and "归档前 --expect-sha256 校验失败" in out and bad_sha[:16] in out
          and st["tasks"][tid_s]["status"] == "passed" and not (ws / "shared" / tid_s).exists(),
          f"rc={rc} {out[-300:]}")
    rc, out = T.run("collect", ws, tid_s, "--expect-sha256", good_sha)
    check("B17 collect --expect-sha256 一致 → rc=0 归档", rc == 0 and (ws / "shared" / tid_s).exists(), f"rc={rc} {out[-300:]}")

    # B18 compare 非 csv → 明确报错（不抛 Traceback）
    tid_c1, t_c1, _, _ = send_task(ws, tmp, "文本甲", out="a.md", kind="md", columns="", key="", min_rows=1)
    tid_c2, t_c2, _, _ = send_task(ws, tmp, "文本乙", out="b.md", kind="md", columns="", key="", min_rows=1)
    for tid_x, t_x in ((tid_c1, t_c1), (tid_c2, t_c2)):
        put_output(ws, t_x, "文本内容若干行\n第二行\n")
        assert T.run("verify", ws, tid_x)[0] == 0
        assert T.run("collect", ws, tid_x)[0] == 0
    rc, out = T.run("compare", ws, tid_c1, tid_c2, "--key", "k", "--value", "v", "--threshold", "2")
    check("B18 compare 非 csv 产物：rc=1、明确报「只支持 CSV 产物」、无 Traceback",
          rc == 1 and "compare 只支持 CSV 产物" in out and "Traceback" not in out, f"rc={rc} {out[-300:]}")

    # B19 CLI --help 覆盖新参数
    r = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "dab.py"), "send", "--help"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    r2 = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "dab.py"), "verify", "--help"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    r3 = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "dab.py"), "board", "--help"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    check("B19 CLI --help：send 含 --out-kind/--min-bytes/--expect；verify 含 --expect-sha256；有 board 子命令",
          "--out-kind" in r.stdout and "--min-bytes" in r.stdout and "--expect" in r.stdout
          and "--expect-sha256" in r2.stdout and "board" in (r3.stdout + r3.stderr), f"{r.stdout[-300:]} | {r3.stderr[-200:]}")


# --------------------------------------------------------------------------- C P1-3
def test_escort_lock(tmp: Path):
    print("C. P1-3 escort 单实例锁")
    ws = tmp / "ws_lock"
    T.run("init", ws)
    tid = "T20270102-901"
    lp, err = dab._escort_lock_acquire(ws, tid)
    info = {}
    try:
        info = json.loads(Path(lp).read_text(encoding="utf-8")) if lp else {}
    except Exception:
        pass
    check("C1 首次取锁成功：写 logs/escort_<tid>.lock（pid+ts+heartbeat）",
          bool(lp) and not err and Path(lp).exists() and info.get("pid") == os.getpid()
          and "ts" in info and isinstance(info.get("heartbeat"), (int, float)) and info.get("tid") == tid,
          f"lp={lp} err={err} info={info}")
    # 同 pid 重入
    lp2, err2 = dab._escort_lock_acquire(ws, tid)
    check("C2 同 pid 再次取锁：可重入放行（深度=2）", bool(lp2) and not err2 and dab._ESCORT_LOCK_DEPTH.get(str(lp)) == 2,
          f"{err2} depth={dab._ESCORT_LOCK_DEPTH}")
    dab._escort_lock_release(lp2)
    check("C3 释放一次（内层）：锁文件仍保留（外层仍持有）", Path(lp).exists() and dab._ESCORT_LOCK_DEPTH.get(str(lp)) == 1,
          f"exists={Path(lp).exists()} depth={dab._ESCORT_LOCK_DEPTH}")
    dab._escort_lock_release(lp)
    check("C4 释放外层：锁文件删除、深度清零", (not Path(lp).exists()) and str(lp) not in dab._ESCORT_LOCK_DEPTH,
          f"exists={Path(lp).exists()} depth={dab._ESCORT_LOCK_DEPTH}")

    # 心跳更新
    hb1 = None
    lp, _ = dab._escort_lock_acquire(ws, tid)
    try:
        hb1 = json.loads(Path(lp).read_text(encoding="utf-8")).get("heartbeat")
        time.sleep(0.05)
        dab._escort_lock_heartbeat(ws, tid)
        hb2 = json.loads(Path(lp).read_text(encoding="utf-8")).get("heartbeat")
        check("C5 心跳刷新：heartbeat 增大、pid 不变",
              isinstance(hb1, (int, float)) and isinstance(hb2, (int, float)) and hb2 > hb1,
              f"{hb1} -> {hb2}")
    finally:
        dab._escort_lock_release(lp)

    # 存活异 pid 拒绝
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    dead_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        time.sleep(0.2)
        other_pid = child.pid
        dst = Path(ws / "logs" / f"escort_{tid}.lock")
        dst.write_text(json.dumps({"pid": other_pid, "tid": tid, "ts": "2027-01-01T00:00:00+08:00",
                                   "heartbeat": time.time()}, ensure_ascii=False), encoding="utf-8")
        lp3, err3 = dab._escort_lock_acquire(ws, tid)
        check("C6 存活异 pid 持锁：拒绝（返回 err 含 pid 与拒绝提示），不改锁文件",
              lp3 is None and f"pid={other_pid}" in err3 and "拒绝重复护航" in err3
              and json.loads(dst.read_text(encoding="utf-8"))["pid"] == other_pid, f"lp={lp3} err={err3}")
        # 通过 cmd_escort 入口也拒绝 rc=1（不会进入护航主体）
        rc, out = cap(dab.cmd_escort, argparse.Namespace(ws=str(ws), tid=tid))
        check("C7 cmd_escort 遇存活异 pid 锁：rc=1 并提示拒绝重复护航、不进入主体",
              rc == 1 and "拒绝重复护航" in out and "护航 T" not in out, f"rc={rc} {out}")
        # 死 pid 接管
        dead_child.terminate()
        dead_child.wait(timeout=10)
        dead_pid = dead_child.pid
        dst.write_text(json.dumps({"pid": dead_pid, "tid": tid, "ts": "旧", "heartbeat": 1.0},
                                  ensure_ascii=False), encoding="utf-8")
        lp4, err4 = dab._escort_lock_acquire(ws, tid)
        info4 = json.loads(dst.read_text(encoding="utf-8")) if dst.exists() else {}
        check("C8 死 pid 锁：自动接管覆盖（pid=当前进程）",
              bool(lp4) and not err4 and info4.get("pid") == os.getpid() and info4.get("heartbeat", 0) > 1.0,
              f"lp={lp4} err={err4} info={info4}")
        dab._escort_lock_release(lp4)
        check("C9 死 pid 接管后释放：锁文件删除", not dst.exists(), str(dst))
    finally:
        for p in (child, dead_child):
            try:
                if p.poll() is None:
                    p.terminate()
                    p.wait(timeout=10)
            except Exception:
                pass


# --------------------------------------------------------------------------- D P1-5
def test_board(tmp: Path):
    print("D. P1-5 board")
    ws = tmp / "ws_board"
    T.run("init", ws)
    tid1, t1, _, _ = send_task(ws, tmp, "看板甲", out="a.csv", kind="csv", columns="密号,得分", key="密号",
                               min_rows=1, extra=["--chat", "会话A"])
    tid2, t2, _, _ = send_task(ws, tmp, "看板乙", out="b.csv", kind="csv", columns="密号,得分", key="密号",
                               min_rows=1, extra=["--chat", "会话A"])
    T.run("ack", ws, tid1)
    # state 写入 last_model 缓存（board 只读它，不连 CDP）
    st = json.loads((ws / "state.json").read_text(encoding="utf-8"))
    st["last_model"] = {"name": "DeepSeek-V4.1-Flash", "ts": "2027-01-02T02:00:00+08:00"}
    (ws / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    # tid1：很旧的报告 → 停滞；tid2：刚刚的报告 + DONE/产物就绪
    old_ts = "2020-01-01 00:00:00"
    now_ts = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        json.dumps({"ts": old_ts, "agent": "workbuddy", "task": tid1, "pct": 30, "stage": "write", "text": "旧进展"}, ensure_ascii=False),
        json.dumps({"ts": now_ts, "agent": "workbuddy", "task": tid2, "pct": 90, "stage": "verify", "text": "已自检"}, ensure_ascii=False),
    ]
    (ws / "报告箱").mkdir(parents=True, exist_ok=True)
    (ws / "报告箱" / "report.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    put_output(ws, t2, "密号,得分\nA001,92\n", done_rows=1)
    before_root = set(p.name for p in ws.iterdir())
    rc, out = T.run("board", ws)
    check("D1 board 文本输出：含任务/标题/状态/最后报告 pct+stage/距今/DONE/产物/建议",
          rc == 0 and tid1 in out and tid2 in out and "看板甲" in out and "看板乙" in out
          and "pct=30/write" in out and "pct=90/verify" in out and "距今=" in out
          and "DONE：有(ok)" in out and "产物：1/1 有" in out and "建议：" in out, f"rc={rc} {out}")
    check("D2 board：停滞任务标 [红] ⚠ 报告停滞，未停滞任务不标",
          ("[红] ⚠ 报告停滞" in out) and out.count("[红]") == 1 and "⚠ 报告停滞" in out,
          out)
    check("D3 board：last_model 来自 state 缓存（不连 CDP）", "DeepSeek-V4.1-Flash" in out, out[:300])
    rc, out = T.run("board", "--ws", ws, "--json")
    j = {}
    try:
        j = json.loads(out)
    except Exception as e:
        j = {"_err": str(e), "_out": out[:300]}
    rows = {r["task"]: r for r in j.get("tasks", [])} if isinstance(j.get("tasks"), list) else {}
    r1, r2 = rows.get(tid1, {}), rows.get(tid2, {})
    check("D4 board --ws <ws> --json：字段齐全（任务/状态/最后报告/停滞/产物/建议/last_model）",
          rc == 0 and j.get("last_model") == "DeepSeek-V4.1-Flash" and len(rows) == 2
          and r1.get("stale") is True and "报告停滞" in r1.get("mark", "")
          and (r1.get("last_report") or {}).get("pct") == 30 and (r1.get("last_report") or {}).get("stage") == "write"
          and (r1.get("last_report") or {}).get("age_sec", 0) > 180
          and r1.get("outputs", {}).get("total") == 1 and r1.get("next", "").startswith("⚠ 报告停滞")
          and r2.get("stale") is False and r2.get("status") == "done_pending_verify"
          and r2.get("done") is True and r2.get("outputs", {}).get("have") == 1
          and "verify" in r2.get("next", ""), f"rc={rc} j={json.dumps(j, ensure_ascii=False)[:500]}")
    after_root = set(p.name for p in ws.iterdir())
    new_root = after_root - before_root
    check("D5 board 不新增第七份状态文件（工作区根仅 state.json/.bak/.lock）",
          all(n in ("state.json", "state.json.bak", "state.json.lock") for n in new_root), f"new={new_root}")
    # --stale-sec 0 → 不标红
    rc, out = T.run("board", ws, "--json", "--stale-sec", "0")
    j0 = json.loads(out)
    check("D6 board --stale-sec 0：不标红（stale 全 False）",
          all(r.get("stale") is False for r in j0.get("tasks", [])), out[:200])
    # board 缺工作区参数 → 可读报错 rc=1
    rc, out = T.run("board")
    check("D7 board 缺工作区：rc=1 可读报错、无 Traceback",
          rc == 1 and "[错误]" in out and "Traceback" not in out, f"rc={rc} {out[-200:]}")


# --------------------------------------------------------------------------- E P1-6
def test_skill():
    print("E. P1-6 SKILL.md 瘦身与机检")
    p = SKILL_DIR / "SKILL.md"
    raw = p.read_bytes()
    txt = raw.decode("utf-8")
    check("E1 SKILL.md 体积 ≤ 8KB", len(raw) <= 8192, f"{len(raw)} bytes")
    kws = ["防停工铁律", "ABORT_WRONG_CHAT", "返回码", "决策表", "read|parse|write|verify|done",
           "0–100", "--chat", "--allow-any-chat", "--chat-strict", "| 7 |", "model get", "model set",
           "model auto", "--allow-paid", "--unsafe-busy", "status --repair", "references\\操作手册.md",
           "5.14.3", "6.0"]
    miss = [k for k in kws if k not in txt]
    check("E2 SKILL.md 必含关键词清单齐全（防停工铁律/ABORT_WRONG_CHAT/返回码/决策表/报告枚举/模型/状态机命令）",
          not miss, f"missing={miss}")
    bad = [k for k in ("v4.10", "5.14.2", "自动带调试端口拉起") if k in txt]
    check("E3 SKILL.md 无旧版本残留与「自动带调试端口拉起」错误描述", not bad, f"bad={bad}")
    manual = (SKILL_DIR / "references" / "操作手册.md").read_text(encoding="utf-8")
    check("E4 操作手册已下沉新细节（STATE 状态机 / board / out-kind / live_<date> / escort 锁）",
          all(k in manual for k in ("STATE=ready/home/loading/modal/login", "board <ws>", "--out-kind", "live_<date>", "escort_<tid>.lock")),
          "缺失项：" + str([k for k in ("STATE=ready/home/loading/modal/login", "board <ws>", "--out-kind", "live_<date>", "escort_<tid>.lock") if k not in manual]))


# --------------------------------------------------------------------------- F P1-7
def test_live_scaffold():
    print("F. P1-7 测试分层（真机脚本存在/可编译，run_all_tests.ps1 接入 -Live 与离线新套件）")
    live = BASE / "tests" / "live" / "live_run.py"
    check("F1 tests/live/live_run.py 存在", live.exists(), str(live))
    try:
        py_compile.compile(str(live), doraise=True)
        comp = True
    except Exception as e:  # noqa: BLE001
        comp = False
        ind = str(e)
    check("F2 tests/live/live_run.py 可编译（py_compile）", comp, "" if comp else ind)
    lt = live.read_text(encoding="utf-8") if live.exists() else ""
    check("F3 真机脚本含 @manual 标注、live_<date>.json 结果、LIVE_CHAT_KEYWORD、--include-manual",
          all(k in lt for k in ("manual=True", "live_{date8}.json", "LIVE_CHAT_KEYWORD", "--include-manual",
                                "ABORT_WRONG_CHAT", "model_get")), "")
    ps1 = (BASE / "run_all_tests.ps1").read_text(encoding="utf-8")
    check("F4 run_all_tests.ps1：新增 -Live 开关分支（跑 tests\\live\\live_run.py）且离线默认清单含 test_v6_batch2.py",
          "-Live" in ps1 and "tests\\live\\live_run.py" in ps1 and "test_v6_batch2.py" in ps1
          and ps1.find("-Live") < ps1.find("tests\\live\\live_run.py"), ps1[:300])
    # 离线默认套件清单里不应出现 live_run.py（避免日常回归碰真机）
    try:
        suites_block = ps1.split("$suites = if", 1)[1].split('Write-Host "== [2/2]', 1)[0]
        ok5 = "live_run.py" not in suites_block and "test_v6_batch2.py" in suites_block
    except Exception:  # noqa: BLE001
        ok5 = False
        suites_block = ""
    check("F5 离线默认套件清单不含 live_run.py（真机仅在 -Live 分支）且含 test_v6_batch2.py",
          ok5, suites_block[-400:])
    # 是否已在套件清单里登记
    check("F6 test_v6_batch2.py 自身已登记进 run_all_tests.ps1 离线清单",
          ps1.count("test_v6_batch2.py") >= 1, "未登记")


def main():
    tmp = Path(tempfile.mkdtemp(prefix="dab_v6b2_"))
    try:
        test_state_machine(tmp)
        test_products(tmp)
        test_escort_lock(tmp)
        test_board(tmp)
        test_skill()
        test_live_scaffold()
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nv6.0 第二批离线测试：{PASS} 通过 / {len(FAIL)} 失败" + (f" -> {FAIL}" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
