#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_chat.py — WorkBuddy 多会话安全闸 / 会话切换（dual-ai-collab-doubao-lead v6.0）

背景
----
WorkBuddy 是单页应用，一个 CDP 端口（默认 9223）只对应“当前打开的会话”。
同一窗口并行跑多个任务（课件审核、评卷、排版……）时，直接 ``bridge.send_text``
可能把消息发进另一个任务的会话。本脚本在 bridge.py 之上补三件事，默认 fail-closed，
**绝不点击“停止 / 结束 / 放弃”类按钮**：

::

    python wb_chat.py list [--json] [--tail N]
        只读：先输出 STATE=ready/home/loading/modal/login（v6.0 P1-1 页面状态机，非 ready 返回 rc=2），
        再列顶栏会话名、是否生成中、侧栏会话列表（★为当前）。不点击、不输入。

    python wb_chat.py switch <会话标题关键词> [--exact] [--timeout 12]
        用 CDP 真实鼠标坐标点击侧栏会话项，轮询顶栏确认切换；已在目标会话则不点击。
        v6.0 三处加固：多命中列出候选并要求更长关键词或 --exact（rc=2）；
        hitInside=False/不可见拒点（rc=2）；切换前打印当前 busy 状态。

    python wb_chat.py send <会话标题关键词> <消息文件> [--settle 6]
        v6.0：**单连接直调 bridge.send_text(..., expected_chat=kw) 原子闸**（不再“预检连接 + 发送连接”两段式）。
        原子闸在一次 Runtime.evaluate 内同步完成「读顶栏 + 判 busy + 验 editor 文本 + 点发送按钮」。
        keyword 为空 → fail-closed 拒绝（rc=1）。发送后回读仅作告警（rc=0，WARN 行）。

退出码：0 成功；1 参数/空关键词（ABORT_NO_CHAT_GUARD）；2 会话不匹配 / 找不到 / 多命中 / 命中检查拒点；
3 对方正在生成（ABORT_BUSY）；4 无输入框 / 通道异常；5 发送失败。仅支持 WorkBuddy（已剔除 Loomy）。

端口可用 --port 或环境变量 DAB_WORKBUDDY_PORT 覆盖。
"""

import argparse
import json
import os
import pathlib
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bridge as b  # noqa: E402
from version import VERSION_LINE  # noqa: E402

AGENT = "workbuddy"
DEFAULT_PORT = 9223

TOP_JS = r"""(function(){
  var e=document.querySelector('.workbuddy-topbar-title');
  return e ? (e.innerText||'').trim() : '';
})()"""

EDITOR_JS = r"""!!document.querySelector('[contenteditable="true"]')"""

# 侧栏会话项（WorkBuddy 实测类名 .conversation-item）；返回 JSON 字符串
# 5.14.3 实测（5.14.2+ 兼容）选中态是子元素上的 CSS Modules 类 _selected_xxx（不是 .conversation-item 自身的 active），一并识别
ITEMS_JS = r"""
(() => {
  const nodes = [...document.querySelectorAll('.conversation-item')];
  return JSON.stringify(nodes.map(e => {
    const r = e.getBoundingClientRect();
    const cls = String(e.className || '');
    const cur = e.getAttribute('aria-current') || '';
    const childSel = e.querySelector('[class*="selected"], [class*="is-active"], [aria-current="page"]');
    const childCls = childSel ? String(childSel.className || '') : '';
    return {
      t: (e.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80),
      active: /active|selected|current|is-active/i.test(cls + ' ' + cur + ' ' + childCls),
      cur: cur,
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      visible: r.width > 0 && r.height > 0
    };
  }));
})()
"""

# 找到目标会话项：滚动到可视区，返回点击坐标与命中元素（不直接 .click()，DOM click 实测不可靠）
# v6.0：支持 exact；多命中返回 count>1 与候选清单（不点击）；返回 visible 供上层拒点
FIND_JS = r"""
((kw, exact) => {
  const nodes = [...document.querySelectorAll('.conversation-item')];
  const norm = s => String(s || '').replace(/\s+/g, ' ').trim();
  const names = nodes.map(e => norm(e.innerText).slice(0, 80));
  const kwN = norm(kw);
  const hits = nodes.filter(e => {
    const t = norm(e.innerText);
    return exact ? t === kwN : t.indexOf(kw) >= 0;
  });
  if (!hits.length) return JSON.stringify({ok: false, count: 0, matches: names});
  if (hits.length > 1) {
    return JSON.stringify({ok: false, count: hits.length,
                           matches: hits.map(e => norm(e.innerText).slice(0, 90))});
  }
  const t = hits[0];
  t.scrollIntoView({block: 'center'});
  const r = t.getBoundingClientRect();
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  return JSON.stringify({
    ok: true,
    count: 1,
    name: norm(t.innerText).slice(0, 90),
    x: cx, y: cy,
    visible: r.width > 0 && r.height > 0,
    hitInside: el ? (t === el || t.contains(el)) : false,
    hitTag: el ? el.tagName : ''
  });
})(%s, %s)
"""


def resolve_port(cli_port=None) -> int:
    if cli_port:
        return int(cli_port)
    env = os.environ.get("DAB_WORKBUDDY_PORT", "").strip()
    if env.isdigit():
        return int(env)
    return int(b.PORTS.get(AGENT, DEFAULT_PORT))


def connect(port: int):
    """连接 WorkBuddy 页面。v6.0（P0-2）：不隐式杀进程拉起；P1-1：用 open_page 不做 ready 闸门，
    以便 list 在首页/加载/弹窗态也能连上并如实报告 STATE（发送仍由原子闸校验 editor/顶栏）。"""
    b.PORTS[AGENT] = port
    return b.open_page(AGENT)


def read_top(c) -> str:
    try:
        return (c.ev(TOP_JS) or "").strip()
    except Exception:
        return ""


def read_busy(c) -> bool:
    """复用 bridge 与 escort 同一套 busy 判定（逐按钮 aria-label+文本精确匹配）。"""
    try:
        st = b.read_state_wb(c)
        return bool(st.get("busy"))
    except Exception:
        # 结构化观测失败时退回最简单的停止按钮探测
        try:
            return bool(c.ev(
                "!![...document.querySelectorAll('button,[role=button]')].find(x=>"
                "/^(停止|停止生成|停止回答|停止输出|停止响应|正在生成)$/.test("
                "((x.getAttribute('aria-label')||'')+' '+(x.title||'')+' '+(x.innerText||'')).trim()))"
            ))
        except Exception:
            return False


def read_editor(c) -> bool:
    try:
        return bool(c.ev(EDITOR_JS))
    except Exception:
        return False


def guard_decision(top: str, busy: bool, editor: bool, keyword: str):
    """纯函数：发送前安全闸判定，便于离线测试。

    返回 (allowed, return_code, tag)。顺序：先会话身份（最怕串话），再忙闲，再输入框。
    v6.0（P0-1）：keyword 为空/纯空白 → **fail-closed 拒绝**（rc=1，ABORT_NO_CHAT_GUARD），
    不再“空关键词跳过标题校验”。
    """
    top = top or ""
    kw = (keyword or "").strip()
    if not kw:
        return False, 1, "ABORT_NO_CHAT_GUARD"
    if kw not in top:
        return False, 2, "ABORT_WRONG_CHAT"
    if busy:
        return False, 3, "ABORT_BUSY"
    if not editor:
        return False, 4, "ABORT_NO_EDITOR"
    return True, 0, "OK"


def list_chats(c):
    top = read_top(c)
    busy = read_busy(c)
    items = []
    try:
        items = json.loads(c.ev(ITEMS_JS) or "[]")
    except Exception:
        items = []
    last_title = ""
    try:
        st = b.read_state_wb(c)
        last = st.get("last") or {}
        last_title = (last.get("title") or "").strip()
    except Exception:
        pass
    return top, busy, last_title, items


def cmd_list(a) -> int:
    try:
        c = connect(resolve_port(a.port))
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"
        if a.json:
            print(json.dumps({"state": "offline", "ok": False, "error": msg}, ensure_ascii=False, indent=2))
        else:
            print("STATE=offline")
            print(f"DETAIL: 通道不可达：{msg}")
            print("恢复：检查 WorkBuddy 是否在运行并带 9223 调试端口（bridge.py status / status --repair）")
        return 2
    try:
        pst = b.page_state(c)
        state = str(pst.get("stage") or "unknown")
        ok_state = bool(pst.get("ok"))
        top, busy, last_title, items = list_chats(c)
        if a.json:
            out = {"state": state, "ok": ok_state, "top": top, "busy": busy,
                   "last_title": last_title, "count": len(items), "items": items}
            if not ok_state:
                out["detail"] = pst.get("detail", "")
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if ok_state else 2
        print(f"STATE={state}")
        if not ok_state:
            print(f"DETAIL: {pst.get('detail', '')}")
            if state == "home":
                print("恢复：请运行 `python bridge.py newchat workbuddy` 新建任务会话（或在窗口点「新建任务」）")
            else:
                print(f"恢复：{b.RECOVERY_HINT.get(state, '请检查 WorkBuddy 窗口或运行 python bridge.py newchat workbuddy')}")
        print(f"TOP: {top or '(未读到顶栏标题)'}")
        print(f"BUSY: {busy}    LAST: {last_title or '-'}")
        print(f"===== 会话列表（{len(items)}，★=当前）=====")
        # 当前项排前，但保留原序号
        for i, it in enumerate(items):
            flag = "★" if it.get("active") else " "
            vis = "" if it.get("visible") else " (不可见)"
            print(f"{flag}[{i}] {it.get('t', '')}{vis}")
        if getattr(a, "tail", 0) and a.tail > 0:
            try:
                st = b.read_state_wb(c)
                last = st.get("last") or {}
                txt = (last.get("text") or st.get("tail") or "")
                print("\n===== 最后回复尾部 =====")
                print(txt[-int(a.tail) * 200:][-4000:])
            except Exception as e:  # noqa: BLE001
                print(f"(读取尾部失败：{e})")
        return 0 if ok_state else 2
    finally:
        c.close()


def cmd_switch(a) -> int:
    kw = (a.keyword or "").strip()
    if not kw:
        print("ABORT_NO_CHAT_GUARD: 会话关键词为空（fail-closed，拒绝切换）")
        return 1
    exact = bool(getattr(a, "exact", False))
    c = connect(resolve_port(a.port))
    try:
        top0 = read_top(c)
        already = (top0.strip() == kw) if exact else (kw in top0)
        if already:
            print(f"ALREADY_IN_CHAT: {top0!r}")
            return 0
        # v6.0：切前打印目标/当前 busy 状态
        busy0 = read_busy(c)
        print(f"BEFORE_SWITCH busy={busy0}（当前页面生成状态） expect={kw!r} exact={exact}")
        if busy0:
            print("WARNING: 当前页面正在生成（busy=True）；切换视图不打断后台生成，"
                  "但目标会话可能仍在生成，请确认后再操作。")
        raw = c.ev(FIND_JS % (json.dumps(kw, ensure_ascii=False), "true" if exact else "false"))
        d = json.loads(raw or "{}")
        if not d.get("ok"):
            cnt = int(d.get("count") or 0)
            if cnt > 1:
                print(f"AMBIGUOUS_CHAT: 关键词 {kw!r} 命中 {cnt} 个会话，请给更长关键词或加 --exact：")
                for n in (d.get("matches") or []):
                    print("  -", n)
                return 2
            print(f"TARGET_NOT_FOUND: 没有标题{'等于' if exact else '包含'} {kw!r} 的会话")
            for n in (d.get("matches") or []):
                print("  -", n)
            return 2
        if not d.get("visible"):
            print(f"REFUSE_CLICK: 目标会话项不可见（visible=False）→ 未点击：{d.get('name')!r}")
            return 2
        if not d.get("hitInside"):
            print(f"REFUSE_CLICK: 目标会话项中心点被遮挡（hitInside=False，hitTag={d.get('hitTag')!r}）"
                  f"→ 未点击：{d.get('name')!r}")
            return 2
        x, y = float(d["x"]), float(d["y"])
        print(f"SWITCH: {d.get('name')!r} @({x:.0f},{y:.0f}) hitInside={d.get('hitInside')}")
        # CDP 真实鼠标：移动 → 按下 → 抬起（DOM .click() 在该 SPA 实测可能不切换）
        for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
            params = {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1}
            if typ != "mouseMoved":
                params["buttons"] = 1
            c.call("Input.dispatchMouseEvent", **params)
        deadline = time.time() + max(1, int(a.timeout))
        top = top0
        while time.time() < deadline:
            time.sleep(1)
            top = read_top(c)
            ok = (top.strip() == kw) if exact else (kw in top)
            if ok:
                print(f"SWITCHED: {top!r}")
                return 0
        print(f"SWITCH_NOT_CONFIRMED: 点击后 {a.timeout}s 顶栏仍为 {top!r}")
        return 2
    finally:
        c.close()


def cmd_send(a) -> int:
    kw = (a.keyword or "").strip()
    if not kw:
        print("ABORT_NO_CHAT_GUARD: 会话关键词为空（fail-closed，拒绝盲发）")
        return 1
    path = pathlib.Path(a.file)
    if not path.exists():
        print(f"ABORT_NO_FILE: 消息文件不存在：{path}")
        return 1
    # utf-8-sig 兼容记事本/PowerShell 写出的 BOM
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        print("ABORT_EMPTY_FILE: 消息文件为空")
        return 1
    head = text.splitlines()[0][:30]

    port = resolve_port(a.port)
    b.PORTS[AGENT] = port
    # v6.0（P0-1）：去掉“预检连接 + 发送连接”两段式——单连接直调原子闸（校验与点击同一次 evaluate）
    print(f"BEFORE expect~{kw!r} len={len(text)}（原子闸：单连接内早退校验 + 读顶栏/判busy/验editor/点发送同一次 evaluate）")
    ok, detail = b.send_text(AGENT, text, expected_chat=kw)
    print("SEND_RESULT:", ok, detail)
    if not ok:
        if "ABORT_WRONG_CHAT" in detail:
            print(f"ABORT_WRONG_CHAT: 当前顶栏不含 {kw!r}；为防串话未发送。"
                  f"可先 `wb_chat.py list` 确认，再 `wb_chat.py switch {kw!r}`。")
            return 2
        if "ABORT_BUSY" in detail:
            print("ABORT_BUSY: WorkBuddy 正在生成（有停止按钮），等它结束后再发；不要硬塞。")
            return 3
        if ("ABORT_NO_EDITOR" in detail or "ABORT_NO_BTN" in detail or "ABORT_BTN_DISABLED" in detail
                or "ABORT_NO_CHAT_GUARD" in detail or "通道暂不可达" in detail or "端口" in detail):
            print(f"{detail}（通道异常或页面未就绪）")
            return 4
        return 5

    time.sleep(max(0, float(a.settle)))
    c = connect(port)
    try:
        top2 = read_top(c)
        tail = ""
        try:
            tail = c.ev("document.body.innerText.slice(-2000)") or ""
        except Exception:
            pass
    finally:
        c.close()

    on_screen = head in tail
    print(f"AFTER top={top2!r} head_on_screen={on_screen}")
    if kw and kw not in top2:
        # 发送瞬间会话校验通过；发送后若另一主控切走视图，消息仍在原会话，不要重发。
        print("WARN_CHAT_CHANGED_AFTER_SEND: 发送后顶栏已变化；消息应已进入发送时的会话，"
              "请勿重复发送，必要时用 list/switch 回查。")
    if not on_screen:
        print("WARN_HEAD_NOT_FOUND: 回读尾部未见到消息首行，请人工目视确认是否已发出。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="WorkBuddy 多会话安全闸 / 切换（不碰停止按钮）")
    p.add_argument("--version", action="version", version=VERSION_LINE)
    p.add_argument("--port", type=int, default=None, help="CDP 端口（默认 9223 或 DAB_WORKBUDDY_PORT）")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="只读列出当前会话与侧栏会话项")
    pl.add_argument("--json", action="store_true", help="输出 JSON")
    pl.add_argument("--tail", type=int, default=0, help="附带最后回复尾部的字符块数（每块约 200 字）")
    pl.set_defaults(func=cmd_list)

    ps = sub.add_parser("switch", help="真实点击切换到标题含关键词的会话")
    ps.add_argument("keyword", help="目标会话标题关键词，如 正弦")
    ps.add_argument("--exact", action="store_true", help="要求标题与关键词完全相等（默认包含即可）")
    ps.add_argument("--timeout", type=int, default=12, help="切换后轮询确认秒数")
    ps.set_defaults(func=cmd_switch)

    pse = sub.add_parser("send", help="校验会话/忙闲/输入框后再发送文本文件（单连接原子闸）")
    pse.add_argument("keyword", help="要求当前顶栏标题包含的关键词，如 正弦（为空拒绝）")
    pse.add_argument("file", help="消息文本文件路径（UTF-8，可带 BOM）")
    pse.add_argument("--settle", type=float, default=6.0, help="发送后等待回读秒数")
    pse.set_defaults(func=cmd_send)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except SystemExit:
        raise
    except Exception as e:  # 通道异常等：fail-closed，不发送
        print(f"ABORT_ERROR: {type(e).__name__}: {e}")
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
