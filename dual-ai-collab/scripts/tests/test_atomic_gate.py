#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v6.0 P0-1 离线测试：会话归属原子闸 + wb_chat 三缺陷（全部用 fake CDP，不碰真实软件）。
  A. bridge.send_text：expected_chat 为空/纯空白 → ABORT_NO_CHAT_GUARD（不连 CDP）
  B. bridge._send_text_on：单连接内 预检 → 写入 → 原子校验+点击（同一次 Runtime.evaluate）
  C. 预检/原子闸各类 ABORT（WRONG_CHAT / BUSY / TEXT_MISSING）、被切窗不重发不点击
  D. 发送后回读仅告警（残留/顶栏变化 → 仍返回成功 + WARN）
  E. --allow-any-chat 放行并 WARNING
  F. wb_chat.guard_decision 空 keyword fail-closed（rc=1）
  G. wb_chat.cmd_switch 三缺陷：多命中列候选/--exact、visible=False 与 hitInside=False 拒点、切前打印 busy
  H. wb_chat.cmd_send 单连接直调 b.send_text(expected_chat=kw) + 返回码映射
跑法：python -X utf8 tests\\test_atomic_gate.py
"""
import contextlib
import io
import json
import sys
import tempfile
import time
import types
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
import bridge  # noqa: E402
import wb_chat  # noqa: E402

PASS, FAIL = 0, []


def check(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL.append(name)
        print(f"  [FAIL] {name} {extra}")


class GateCDP:
    """fake CDP：按 JS 特征识别 预检 / 原子闸 / 聚焦 / 回读，记录 ev/call 顺序。"""

    def __init__(self, pre=None, atomic=None, pre2=None, read_after="", top="测试会话"):
        self.pre = pre or {"v": "OK", "top": top}
        self.atomic = atomic or {"v": "CLICKED", "top": top}
        self.pre2 = pre2 or {"v": "OK", "top": top}
        self.read_after = read_after
        self.events = []
        self.pre_n = 0
        self.atomic_n = 0

    def ev(self, js):
        if "btn.click()" in js:                       # 原子闸（校验+点击同一次）
            self.events.append(("atomic", js))
            self.atomic_n += 1
            return json.dumps(self.atomic, ensure_ascii=False)
        if "ABORT_NO_BTN" in js and "hasBtn" in js:    # 预检 / 发送后回读（WB_SEND_PRE_JS）
            self.events.append(("pre", js))
            self.pre_n += 1
            return json.dumps(self.pre if self.pre_n == 1 else self.pre2, ensure_ascii=False)
        if "e.focus()" in js:                          # WB_FOCUS
            self.events.append(("focus", js))
            return "FOCUSED"
        if "return e ? e.innerText : ''" in js:        # WB_READ
            self.events.append(("read", js))
            return self.read_after
        self.events.append(("other", js))
        return ""

    def call(self, method, **kw):
        self.events.append(("call", method, kw))

    def close(self):
        pass


class ChatCDP:
    def __init__(self, find=None, tops=None, tail="", busy=False):
        self.find = find or {}
        self.tops = list(tops or ["别的会话"])
        self.tail = tail
        self.busy = busy
        self.evs = []
        self.calls = []
        self.closed = False

    def ev(self, js):
        self.evs.append(js)
        if "elementFromPoint" in js and ".conversation-item" in js:
            return json.dumps(self.find, ensure_ascii=False)
        if ".workbuddy-topbar-title" in js and "innerText" in js:
            return self.tops.pop(0) if len(self.tops) > 1 else self.tops[0]
            # 注意：pop 到只剩一个后固定返回最后一个
        if "document.body.innerText.slice" in js:
            return self.tail
        if "contenteditable" in js:
            return True
        return ""

    def call(self, method, **kw):
        self.calls.append((method, kw))
        if method == "Input.dispatchMouseEvent" and kw.get("type") == "mouseReleased":
            if len(self.tops) == 1:
                self.tops = ["目标会话"]   # 模拟切换后顶栏更新
            else:
                self.tops[-1] = "目标会话"

    def close(self):
        self.closed = True


def main():
    print("A. bridge.send_text 空 expected_chat fail-closed")
    t = Path(tempfile.mkdtemp(prefix="dab_gate_"))
    orig_open = bridge.open_cdp
    orig_time = bridge.time
    opened = []
    try:
        bridge.open_cdp = lambda ag, relaunch=False: (opened.append((ag, relaunch)), GateCDP())[1]
        ok, det = bridge.send_text("workbuddy", "hi", expected_chat=None)
        check("A1 expected_chat=None 直接拒绝 ABORT_NO_CHAT_GUARD 且不连 CDP",
              (not ok) and "ABORT_NO_CHAT_GUARD" in det and not opened, det)
        ok, det = bridge.send_text("workbuddy", "hi", expected_chat="   \t ")
        check("A2 expected_chat 纯空白同样拒绝", (not ok) and "ABORT_NO_CHAT_GUARD" in det and not opened, det)
        ok, det = bridge.send_text("workbuddy", "hi", expected_chat="")
        check("A3 expected_chat 空串同样拒绝", (not ok) and "ABORT_NO_CHAT_GUARD" in det and not opened, det)
        ok, det = bridge.send_text("workbuddy", "hi", expected_chat=" 测试会话 ")
        check("A4 正常 expected_chat（带首尾空白）→ 走 open_cdp(默认 relaunch=False)",
              ok and opened and opened[-1][1] is False, f"{ok} {det} {opened}")

        print("B. 单连接原子闸：校验与点击发生在同一次 ev")
        bridge.time = types.SimpleNamespace(sleep=lambda s: None, time=time.time)
        c = GateCDP(top="测试会话")
        ok, det = bridge._send_text_on(c, "hello world", "测试会话")
        labels = [e[0] for e in c.events]
        js_list = [e[1] for e in c.events if e[0] in ("pre", "atomic")]
        atomic_evs = [e[1] for e in c.events if e[0] == "atomic"]
        pre_evs = [e[1] for e in c.events if e[0] == "pre"]
        ins_idx = next((i for i, e in enumerate(c.events)
                        if e[0] == "call" and e[1] == "Input.insertText"), -1)
        atom_idx = next((i for i, e in enumerate(c.events) if e[0] == "atomic"), -1)
        check("B1 发送成功", ok and "已发送" in det, det)
        check("B2 只有 1 次 atomic ev 且含 btn.click()；预检（2 次 pre 含回读）均不含 click",
              len(atomic_evs) == 1 and "btn.click()" in atomic_evs[0]
              and len(pre_evs) == 2 and all("btn.click()" not in j for j in pre_evs),
              f"atomic={len(atomic_evs)} pre={len(pre_evs)}")
        a = atomic_evs[0]
        order = [a.find(k) for k in (".workbuddy-topbar-title", "if (busy)", "if (!ed)",
                                      "cur.indexOf(need)", "btn.click()")]
        check("B3 原子 JS 顺序：读顶栏→判busy→验editor→验文本→点发送按钮 全在同一次 ev",
              all(x >= 0 for x in order) and order == sorted(order), str(order))
        check("B4 写入(Input.insertText)在原子点击 ev 之前",
              ins_idx >= 0 and atom_idx > ins_idx and labels[0] == "pre", f"{labels}")
        check("B5 预检 JS 同样读顶栏+判busy+验editor+找按钮（共用片段）",
              all(k in pre_evs[0] for k in (".workbuddy-topbar-title", "停止生成",
                                             '[contenteditable="true"]', "hasBtn")))
        focus_idx = next((i for i, e in enumerate(c.events) if e[0] == "focus"), -1)
        check("B6 预检通过后才聚焦/全选/写入（pre 在 focus 前，focus 在 insertText 前）",
              0 <= focus_idx < ins_idx, f"focus={focus_idx} ins={ins_idx}")

        print("C. 各类 ABORT 与防重发")
        c = GateCDP(pre={"v": "ABORT_WRONG_CHAT", "top": "别的会话"})
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        labels = [e[0] for e in c.events]
        check("C1 预检发现顶栏不含关键词 → ABORT_WRONG_CHAT，不聚焦不写入不点击",
              (not ok) and "ABORT_WRONG_CHAT" in det and "atomic" not in labels
              and not any(e[0] == "call" and e[1] in ("Input.insertText", "Input.dispatchKeyEvent")
                          for e in c.events), f"{det} {labels}")

        c = GateCDP(atomic={"v": "ABORT_BUSY", "top": "测试会话"})
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        check("C2 预检 OK 后写入期间对方开始生成 → 原子闸 ABORT_BUSY，不点击",
              (not ok) and "ABORT_BUSY" in det and c.atomic_n == 1 and c.pre_n == 1, f"{det}")

        c = GateCDP(atomic={"v": "ABORT_WRONG_CHAT", "top": "别的会话"})
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        post_after_atomic = c.events[c.events.index(("atomic", c.events[[e[0] for e in c.events].index("atomic")][1])) + 1:]
        check("C3 写入后窗口被切走 → 原子闸 ABORT_WRONG_CHAT：不点击、不重发（仅 1 次原子 ev）、无后续回读",
              (not ok) and "ABORT_WRONG_CHAT" in det and "未点击、不重发" in det
              and c.atomic_n == 1 and c.pre_n == 1 and not post_after_atomic, f"{det} ev={c.events}")

        c = GateCDP(atomic={"v": "ABORT_TEXT_MISSING", "top": "测试会话"}, read_after="旧草稿")
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        check("C4 原子闸发现 editor 文本没写进去 → ABORT_TEXT_MISSING（并回读当前输入框）",
              (not ok) and "ABORT_TEXT_MISSING" in det and "旧草稿" in det and c.atomic_n == 1, det)

        c = GateCDP(atomic={"v": "ABORT_NO_BTN", "top": "测试会话"})
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        check("C5 原子闸找不到发送按钮 → ABORT_NO_BTN 且提示勿重复发送",
              (not ok) and "ABORT_NO_BTN" in det and "勿重复发送" in det, det)

        print("D. 发送后回读仅告警")
        c = GateCDP(pre2={"v": "OK", "top": "别的会话"}, read_after="还有残留")
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        check("D1 点发送后输入框有残留/顶栏已变 → 仍返回成功，但 detail 带 WARN:",
              ok and det.startswith("WorkBuddy 已发送") and "WARN:" in det
              and "残留" in det and "别的会话" in det and c.atomic_n == 1, det)
        c = GateCDP(read_after="", pre2={"v": "OK", "top": "测试会话"})
        ok, det = bridge._send_text_on(c, "hi", "测试会话")
        check("D2 正常发送回读干净 → 无 WARN", ok and "WARN" not in det, det)

        print("E. --allow-any-chat 放行并 WARNING")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            c = GateCDP(top="任意会话")
            ok, det = bridge._send_text_on(c, "hi", "", allow_any_chat=True)
        check("E1 allow_any_chat + 空 kw：打印 WARNING 且跳过会话归属校验（仍校验 busy/editor/按钮）",
              ok and "WARNING" in buf.getvalue() and c.atomic_n == 1, buf.getvalue() + det)

        print("F. wb_chat.guard_decision 空 keyword fail-closed")
        check("F1 空 keyword → (False,1,ABORT_NO_CHAT_GUARD) 优先于 busy",
              wb_chat.guard_decision("任意", True, False, "") == (False, 1, "ABORT_NO_CHAT_GUARD"))
        check("F2 纯空白 keyword → 同样拒绝", wb_chat.guard_decision("任意", False, True, "  \t")[1] == 1)
        check("F3 不匹配 → rc=2", wb_chat.guard_decision("别的", False, True, "目标")[1] == 2)
        check("F4 busy → rc=3", wb_chat.guard_decision("目标", True, True, "目标")[1] == 3)
        check("F5 无 editor → rc=4", wb_chat.guard_decision("目标", False, False, "目标")[1] == 4)
        check("F6 正常 → 0", wb_chat.guard_decision("目标会话", False, True, "目标") == (True, 0, "OK"))

        print("G. wb_chat.cmd_switch 三缺陷")
        orig_connect = wb_chat.connect
        orig_busy = wb_chat.read_busy
        try:
            made = []

            def fake_connect(port):
                c = made[-1]
                return c

            wb_chat.connect = fake_connect

            # G1 多命中列候选
            c = ChatCDP(find={"ok": False, "count": 2, "matches": ["周报-1", "周报-2"]})
            made.append(c)
            wb_chat.read_busy = lambda cc: False
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="周报", exact=False, timeout=1, port=9223))
            out = buf.getvalue()
            check("G1 多命中 → rc=2、AMBIGUOUS_CHAT 列出候选、不点击",
                  rc == 2 and "AMBIGUOUS_CHAT" in out and "周报-1" in out and "周报-2" in out
                  and not any(m.startswith("Input.dispatchMouseEvent") for m, _ in c.calls), out)

            # G2 visible=False 拒点
            c = ChatCDP(find={"ok": True, "count": 1, "name": "目标会话", "x": 10, "y": 20,
                              "visible": False, "hitInside": True, "hitTag": "DIV"})
            made.append(c)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="目标", exact=False, timeout=1, port=9223))
            out = buf.getvalue()
            check("G2 visible=False → rc=2、REFUSE_CLICK、不点击",
                  rc == 2 and "REFUSE_CLICK" in out and "visible=False" in out
                  and not any(m.startswith("Input.dispatchMouseEvent") for m, _ in c.calls), out)

            # G3 hitInside=False 拒点
            c = ChatCDP(find={"ok": True, "count": 1, "name": "目标会话", "x": 10, "y": 20,
                              "visible": True, "hitInside": False, "hitTag": "DIV"})
            made.append(c)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="目标", exact=False, timeout=1, port=9223))
            out = buf.getvalue()
            check("G3 hitInside=False（被遮挡）→ rc=2、REFUSE_CLICK、不点击",
                  rc == 2 and "REFUSE_CLICK" in out and "hitInside=False" in out
                  and not any(m.startswith("Input.dispatchMouseEvent") for m, _ in c.calls), out)

            # G4 切前打印 busy；busy=True 也要告警；成功后确认
            c = ChatCDP(find={"ok": True, "count": 1, "name": "目标会话", "x": 100, "y": 200,
                              "visible": True, "hitInside": True, "hitTag": "DIV"},
                        tops=["别的会话", "目标会话"])
            made.append(c)
            wb_chat.read_busy = lambda cc: True
            buf = io.StringIO()
            # 加速确认轮询
            orig_sleep = wb_chat.time.sleep
            wb_chat.time.sleep = lambda s: None
            try:
                with contextlib.redirect_stdout(buf):
                    rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="目标", exact=False, timeout=2, port=9223))
            finally:
                wb_chat.time.sleep = orig_sleep
            out = buf.getvalue()
            mouse = [(m, k) for m, k in c.calls if m == "Input.dispatchMouseEvent"]
            check("G4 切前打印 BEFORE_SWITCH busy=True + WARNING；点击后顶栏确认 → rc=0",
                  rc == 0 and "BEFORE_SWITCH busy=True" in out and "WARNING" in out and "SWITCHED" in out
                  and len(mouse) == 3 and all(k.get("x") == 100.0 and k.get("y") == 200.0 for _, k in mouse)
                  and out.index("BEFORE_SWITCH") < out.index("SWITCHED"), out)

            # G5 --exact 已在目标会话（精确相等才算已在；包含不算）
            c = ChatCDP(tops=["目标会话-2"])
            made.append(c)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="目标会话", exact=True, timeout=1, port=9223))
            out = buf.getvalue()
            check("G5 --exact 下顶栏「目标会话-2」不算已在目标会话（继续走查找）",
                  "ALREADY_IN_CHAT" not in out and "TARGET_NOT_FOUND" in out and rc == 2, out)

            # G6 空关键词 rc=1 不连 CDP
            before = len(made)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = wb_chat.cmd_switch(wb_chat.argparse.Namespace(keyword="  ", exact=False, timeout=1, port=9223))
            check("G6 switch 空关键词 → rc=1（fail-closed）且不连接",
                  rc == 1 and "ABORT_NO_CHAT_GUARD" in buf.getvalue() and len(made) == before, buf.getvalue())

            print("H. wb_chat.cmd_send 单连接直调 + 返回码映射")
            orig_send = wb_chat.b.send_text
            try:
                msg_file = t / "msg.txt"
                msg_file.write_text("第一行测试消息\n第二行", encoding="utf-8")
                sent = []

                # H1 成功：单次调用 b.send_text(expected_chat=kw)，之后只连一次做回读
                def fake_send_ok(agent, text, expected_chat=None, allow_any_chat=False):
                    sent.append((agent, text, expected_chat, allow_any_chat))
                    return True, "WorkBuddy 已发送（输入框已清空）"

                wb_chat.b.send_text = fake_send_ok
                c = ChatCDP(tops=["目标会话"], tail="...第一行测试消息...")
                made.append(c)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = wb_chat.cmd_send(wb_chat.argparse.Namespace(
                        keyword="目标会话", file=str(msg_file), settle=0, port=9223))
                out = buf.getvalue()
                check("H1 send 直接把 expected_chat=kw 交给 bridge.send_text（无两段式预检连接）",
                      rc == 0 and len(sent) == 1 and sent[0][2] == "目标会话" and sent[0][3] is False
                      and len([m for m in made if m is c]) == 1 and out.index("BEFORE") < out.index("SEND_RESULT"), out)

                # H2 发送后顶栏被切走 / 首行未出现：仅 WARN 仍 rc=0
                def fake_send_ok2(agent, text, expected_chat=None, allow_any_chat=False):
                    return True, "WorkBuddy 已发送（输入框已清空）"

                wb_chat.b.send_text = fake_send_ok2
                c = ChatCDP(tops=["别的会话"], tail="无关内容")
                made.append(c)
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = wb_chat.cmd_send(wb_chat.argparse.Namespace(
                        keyword="目标会话", file=str(msg_file), settle=0, port=9223))
                out = buf.getvalue()
                check("H2 发送后回读异常仅告警（WARN_CHAT_CHANGED_AFTER_SEND / WARN_HEAD_NOT_FOUND）仍 rc=0",
                      rc == 0 and "WARN_CHAT_CHANGED_AFTER_SEND" in out and "WARN_HEAD_NOT_FOUND" in out, out)

                # H3~H6 失败返回码映射
                cases = [("ABORT_WRONG_CHAT: 当前顶栏不含", 2),
                         ("ABORT_BUSY: 正在生成", 3),
                         ("ABORT_NO_EDITOR: 未找到", 4),
                         ("ABORT_BTN_DISABLED: 按钮禁用", 4),
                         ("ABORT_NO_CHAT_GUARD: expected_chat 为空", 4),
                         ("其他未知失败", 5)]
                for i, (detail, want) in enumerate(cases):
                    def fake_fail(agent, text, expected_chat=None, allow_any_chat=False, _d=detail):
                        return False, _d
                    wb_chat.b.send_text = fake_fail
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = wb_chat.cmd_send(wb_chat.argparse.Namespace(
                            keyword="目标会话", file=str(msg_file), settle=0, port=9223))
                    check(f"H{3 + i} 失败映射 {detail.split(':')[0]} → rc={want}", rc == want, f"rc={rc} out={buf.getvalue()}")
            finally:
                wb_chat.b.send_text = orig_send
        finally:
            wb_chat.connect = orig_connect
            wb_chat.read_busy = orig_busy
    finally:
        bridge.open_cdp = orig_open
        bridge.time = orig_time

    print(f"\n原子闸离线测试：{PASS} 通过 / {len(FAIL)} 失败" + (f" -> {FAIL}" if FAIL else ""))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
