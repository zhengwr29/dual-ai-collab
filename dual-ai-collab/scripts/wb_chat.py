#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_chat.py — WorkBuddy 多会话安全闸 / 会话切换（dual-ai-collab v4.10）

背景
----
WorkBuddy 是单页应用，一个 CDP 端口（默认 9223）只对应“当前打开的会话”。
同一窗口并行跑多个任务（课件审核、评卷、排版……）时，直接 ``bridge.send_text``
可能把消息发进另一个任务的会话。本脚本在 bridge.py 之上补三件事，默认 fail-closed，
**绝不点击“停止 / 结束 / 放弃”类按钮**：

::

    python wb_chat.py list [--json] [--tail N]
        只读：顶栏会话名、是否生成中、侧栏会话列表（★为当前）。不点击、不输入。

    python wb_chat.py switch <会话标题关键词> [--timeout 12]
        用 CDP 真实鼠标坐标点击侧栏会话项，轮询顶栏确认切换；已在目标会话则不点击。

    python wb_chat.py send <会话标题关键词> <消息文件> [--settle 6]
        发送前安全闸（全部满足才发）：
          1) 顶栏标题包含关键词，否则 ABORT_WRONG_CHAT（rc=2）
          2) 当前不在生成（无“停止”按钮），否则 ABORT_BUSY（rc=3）
          3) 输入框存在，否则 ABORT_NO_EDITOR（rc=4）
        发送后回读顶栏与页面尾部，确认消息首行上屏。

退出码：0 成功；2 会话不匹配 / 找不到；3 对方正在生成；4 无输入框 / 通道异常；
5 发送失败。仅支持 WorkBuddy（已剔除 Loomy）。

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

AGENT = "workbuddy"
DEFAULT_PORT = 9223

TOP_JS = r"""(function(){
  var e=document.querySelector('.workbuddy-topbar-title');
  return e ? (e.innerText||'').trim() : '';
})()"""

EDITOR_JS = r"""!!document.querySelector('[contenteditable="true"]')"""

# 侧栏会话项（WorkBuddy 实测类名 .conversation-item）；返回 JSON 字符串
# 5.14.2 选中态是子元素上的 CSS Modules 类 _selected_xxx（不是 .conversation-item 自身的 active），一并识别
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
FIND_JS = r"""
((kw) => {
  const nodes = [...document.querySelectorAll('.conversation-item')];
  const names = nodes.map(e => (e.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 80));
  const t = nodes.find(e => (e.innerText || '').includes(kw));
  if (!t) return JSON.stringify({ok: false, names: names});
  t.scrollIntoView({block: 'center'});
  const r = t.getBoundingClientRect();
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const el = document.elementFromPoint(cx, cy);
  return JSON.stringify({
    ok: true,
    name: (t.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 90),
    x: cx, y: cy,
    hitInside: el ? t.contains(el) : false,
    hitTag: el ? el.tagName : ''
  });
})(%s)
"""


def resolve_port(cli_port=None) -> int:
    if cli_port:
        return int(cli_port)
    env = os.environ.get("DAB_WORKBUDDY_PORT", "").strip()
    if env.isdigit():
        return int(env)
    return int(b.PORTS.get(AGENT, DEFAULT_PORT))


def connect(port: int):
    """连接 WorkBuddy 页面。在线时不杀进程；不在线由 bridge 按其既有策略拉起。"""
    b.PORTS[AGENT] = port
    return b.open_cdp(AGENT)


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
    keyword 为空时不校验标题（不建议在多任务环境留空）。
    """
    top = top or ""
    if keyword and keyword not in top:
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
    c = connect(resolve_port(a.port))
    try:
        top, busy, last_title, items = list_chats(c)
        if a.json:
            print(json.dumps({
                "top": top, "busy": busy, "last_title": last_title,
                "count": len(items), "items": items,
            }, ensure_ascii=False, indent=2))
            return 0
        print(f"TOP: {top or '(未读到顶栏标题)'}")
        print(f"BUSY: {busy}    LAST: {last_title or '-'}")
        print(f"===== 会话列表（{len(items)}，★=当前）=====")
        # 当前项排前，但保留原序号
        for i, it in enumerate(items):
            flag = "★" if it.get("active") else " "
            vis = "" if it.get("visible") else " (不可见)"
            print(f"{flag}[{i}] {it.get('t','')}{vis}")
        if a.tail and a.tail > 0:
            try:
                st = b.read_state_wb(c)
                last = st.get("last") or {}
                txt = (last.get("text") or st.get("tail") or "")
                print("\n===== 最后回复尾部 =====")
                print(txt[-int(a.tail) * 200:][-4000:])
            except Exception as e:
                print(f"(读取尾部失败：{e})")
        return 0
    finally:
        c.close()


def cmd_switch(a) -> int:
    kw = a.keyword.strip()
    c = connect(resolve_port(a.port))
    try:
        top0 = read_top(c)
        if kw and kw in top0:
            print(f"ALREADY_IN_CHAT: {top0!r}")
            return 0
        raw = c.ev(FIND_JS % json.dumps(kw, ensure_ascii=False))
        d = json.loads(raw or "{}")
        if not d.get("ok"):
            print(f"TARGET_NOT_FOUND: 没有标题包含 {kw!r} 的会话")
            names = d.get("names") or []
            for n in names:
                print("  -", n)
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
            if kw in top:
                print(f"SWITCHED: {top!r}")
                return 0
        print(f"SWITCH_NOT_CONFIRMED: 点击后 {a.timeout}s 顶栏仍为 {top!r}")
        return 2
    finally:
        c.close()


def cmd_send(a) -> int:
    kw = a.keyword.strip()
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
    c = connect(port)
    try:
        top = read_top(c)
        busy = read_busy(c)
        editor = read_editor(c)
    finally:
        c.close()

    allowed, rc, tag = guard_decision(top, busy, editor, kw)
    print(f"BEFORE top={top!r} busy={busy} editor={editor} expect~{kw!r} len={len(text)}")
    if not allowed:
        if tag == "ABORT_WRONG_CHAT":
            print(f"{tag}: 当前顶栏 {top!r} 不含 {kw!r}；为防串话未发送。"
                  f"可先 `wb_chat.py list` 确认，再 `wb_chat.py switch {kw!r}`。")
        elif tag == "ABORT_BUSY":
            print(f"{tag}: WorkBuddy 正在生成（有停止按钮），等它结束后再发；不要硬塞。")
        else:
            print(f"{tag}: 未找到可用输入框（通道异常或页面未就绪）。")
        return rc

    ok, detail = b.send_text(AGENT, text)
    print("SEND_RESULT:", ok, detail)
    if not ok:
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
    p.add_argument("--port", type=int, default=None, help="CDP 端口（默认 9223 或 DAB_WORKBUDDY_PORT）")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("list", help="只读列出当前会话与侧栏会话项")
    pl.add_argument("--json", action="store_true", help="输出 JSON")
    pl.add_argument("--tail", type=int, default=0, help="附带最后回复尾部的字符块数（每块约 200 字）")
    pl.set_defaults(func=cmd_list)

    ps = sub.add_parser("switch", help="真实点击切换到标题含关键词的会话")
    ps.add_argument("keyword", help="目标会话标题关键词，如 正弦")
    ps.add_argument("--timeout", type=int, default=12, help="切换后轮询确认秒数")
    ps.set_defaults(func=cmd_switch)

    pse = sub.add_parser("send", help="校验会话/忙闲/输入框后再发送文本文件")
    pse.add_argument("keyword", help="要求当前顶栏标题包含的关键词，如 正弦")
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
