#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_chat.py 安全闸离线测试（不连接 WorkBuddy，不发送任何消息）。"""
import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))

import wb_chat  # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [通过] {name}")
    else:
        failed += 1
        print(f"  [失败] {name} :: {detail}")


# 1) 标题匹配 + 空闲 + 有输入框 → 放行
ok, rc, tag = wb_chat.guard_decision("正弦新授课课件审核", False, True, "正弦")
check("匹配/空闲/有框 → OK", ok and rc == 0 and tag == "OK", (ok, rc, tag))

# 2) 标题不匹配 → ABORT_WRONG_CHAT rc=2（最高优先级，即使空闲有框）
ok, rc, tag = wb_chat.guard_decision("九年级圆卷排版终审第五轮", False, True, "正弦")
check("错会话 → rc=2 ABORT_WRONG_CHAT", (not ok) and rc == 2 and tag == "ABORT_WRONG_CHAT", (ok, rc, tag))

# 3) 标题对但正在生成 → ABORT_BUSY rc=3
ok, rc, tag = wb_chat.guard_decision("正弦审核", True, True, "正弦")
check("生成中 → rc=3 ABORT_BUSY", (not ok) and rc == 3 and tag == "ABORT_BUSY", (ok, rc, tag))

# 4) 标题对、空闲但无输入框 → ABORT_NO_EDITOR rc=4
ok, rc, tag = wb_chat.guard_decision("正弦审核", False, False, "正弦")
check("无输入框 → rc=4 ABORT_NO_EDITOR", (not ok) and rc == 4 and tag == "ABORT_NO_EDITOR", (ok, rc, tag))

# 5) 优先级：错会话优先于 busy（最该防的是串话）
ok, rc, tag = wb_chat.guard_decision("圆卷第五轮", True, False, "正弦")
check("错会话优先于忙/无框", rc == 2 and tag == "ABORT_WRONG_CHAT", (ok, rc, tag))

# 6) 空/纯空白关键词 → fail-closed 拒绝（v6.0 P0-1：旧断言“空关键词跳过标题校验”已改）
ok, rc, tag = wb_chat.guard_decision("任意会话", False, True, "")
check("空关键词 fail-closed 拒绝 → rc=1 ABORT_NO_CHAT_GUARD",
      (not ok) and rc == 1 and tag == "ABORT_NO_CHAT_GUARD", (ok, rc, tag))
ok, rc, tag = wb_chat.guard_decision("任意会话", True, True, "   ")
check("纯空白关键词同样拒绝（rc=1，且优先于 busy）",
      (not ok) and rc == 1 and tag == "ABORT_NO_CHAT_GUARD", (ok, rc, tag))

# 7) 标题含子串即可（顶栏可能带后缀/任务名）
ok, _, _ = wb_chat.guard_decision("正弦新授课课件审核与共议 — WorkBuddy", False, True, "正弦")
check("子串匹配", ok)

# 8) 端口解析：参数 > 环境变量 > bridge 默认
old_env = os.environ.get("DAB_WORKBUDDY_PORT")
try:
    os.environ["DAB_WORKBUDDY_PORT"] = "9555"
    check("环境变量端口", wb_chat.resolve_port(None) == 9555)
    check("显式端口优先", wb_chat.resolve_port(9666) == 9666)
    del os.environ["DAB_WORKBUDDY_PORT"]
    check("缺省回退 9223", wb_chat.resolve_port(None) == 9223)
finally:
    if old_env is not None:
        os.environ["DAB_WORKBUDDY_PORT"] = old_env
    else:
        os.environ.pop("DAB_WORKBUDDY_PORT", None)

# 9) CLI 可解析、--help 退出 0（不连接 CDP）
r = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "wb_chat.py"), "--help"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
check("--help rc=0 且含 send/list/switch",
      r.returncode == 0 and all(x in (r.stdout + r.stderr) for x in ("send", "list", "switch")),
      f"rc={r.returncode} {r.stdout[-200:]} {r.stderr[-200:]}")

r2 = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "wb_chat.py"), "send", "--help"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
check("send --help 含 keyword/file",
      r2.returncode == 0 and "keyword" in r2.stdout and "file" in r2.stdout,
      f"rc={r2.returncode} {r2.stderr[-200:]}")

# 10) 5.14.2 选中态在子元素 _selected_xxx 上：ITEMS_JS 必须检测子元素 selected 类
check("ITEMS_JS 检测子元素 selected 类以标 ★",
      '[class*="selected"]' in wb_chat.ITEMS_JS and "childCls" in wb_chat.ITEMS_JS)

print(f"\nwb_chat 安全闸测试：{passed} 通过 / {failed} 失败")
sys.exit(1 if failed else 0)
