#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_chat.py 安全闸纯逻辑离线测试（不连接 CDP、不切换真实会话）。"""
import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent
BASE = TESTS.parent
sys.path.insert(0, str(BASE))
import wb_chat as wc  # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  [通过] {name}")
    else:
        failed += 1
        print(f"  [失败] {name} :: {detail}")


# 1. 正常：标题匹配 + 空闲 + 有输入框
ok, rc, tag = wc.guard_decision("九年级正弦课件终审", False, True, "正弦")
check("1 匹配/空闲/有框→放行", ok and rc == 0 and tag == "OK", (ok, rc, tag))

# 2. 错会话优先于忙闲：即使空闲有框也必须 ABORT_WRONG_CHAT(2)
ok, rc, tag = wc.guard_decision("圆卷第五轮终审", False, True, "正弦")
check("2 标题不含关键词→ABORT_WRONG_CHAT/2", (not ok) and rc == 2 and tag == "ABORT_WRONG_CHAT", (ok, rc, tag))

# 3. 错会话 + 正在生成：仍优先报 WRONG_CHAT（身份比忙闲更优先）
ok, rc, tag = wc.guard_decision("圆卷第五轮", True, True, "正弦")
check("3 错会话优先于 busy", rc == 2 and tag == "ABORT_WRONG_CHAT", (rc, tag))

# 4. 标题匹配但对方生成中 → ABORT_BUSY(3)
ok, rc, tag = wc.guard_decision("正弦课件", True, True, "正弦")
check("4 匹配但 busy→ABORT_BUSY/3", (not ok) and rc == 3 and tag == "ABORT_BUSY", (ok, rc, tag))

# 5. 匹配且空闲但无输入框 → ABORT_NO_EDITOR(4)
ok, rc, tag = wc.guard_decision("正弦课件", False, False, "正弦")
check("5 无输入框→ABORT_NO_EDITOR/4", (not ok) and rc == 4 and tag == "ABORT_NO_EDITOR", (ok, rc, tag))

# 6. 空关键词不校验标题（兼容旧用法），其余条件正常即放行
ok, rc, tag = wc.guard_decision("任意会话名", False, True, "")
check("6 空关键词跳过标题校验", ok and rc == 0, (ok, rc, tag))

# 7. 空标题 + 关键词 → 错会话（fail-closed，读不到标题不发）
ok, rc, tag = wc.guard_decision("", False, True, "正弦")
check("7 读不到标题且要求关键词→拒绝", rc == 2, (rc, tag))

# 8. 关键词是子串即可（顶栏可能带后缀/状态）
ok, rc, tag = wc.guard_decision("正弦概念课_课件.html — WorkBuddy", False, True, "正弦")
check("8 子串匹配", ok and rc == 0, (ok, rc, tag))

# 9. 端口解析：显式参数 > 环境变量 > bridge 默认
old_env = os.environ.get("DAB_WORKBUDDY_PORT")
try:
    os.environ["DAB_WORKBUDDY_PORT"] = "9333"
    check("9a 环境变量端口", wc.resolve_port(None) == 9333)
    check("9b 显式端口优先", wc.resolve_port(9444) == 9444)
    del os.environ["DAB_WORKBUDDY_PORT"]
    check("9c 缺省回退 bridge.PORTS", wc.resolve_port(None) == int(wc.b.PORTS.get("workbuddy", 9223)))
finally:
    if old_env is not None:
        os.environ["DAB_WORKBUDDY_PORT"] = old_env

# 10. CLI 帮助可用，且含三个子命令
r = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "wb_chat.py"), "--help"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
help_txt = (r.stdout or "") + (r.stderr or "")
check("10 CLI --help rc=0 且列出 list/switch/send",
      r.returncode == 0 and all(x in help_txt for x in ("list", "switch", "send")), r.returncode)

# 11. send 子命令缺文件 → rc=1（不连接 CDP）
r = subprocess.run([sys.executable, "-X", "utf8", str(BASE / "wb_chat.py"),
                    "send", "正弦", "__not_exist_msg__.txt"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
check("11 send 不存在文件→rc=1", r.returncode == 1 and "ABORT_NO_FILE" in (r.stdout or ""),
      (r.returncode, (r.stdout or "")[:200]))

print(f"\nwb_chat 安全闸测试：{passed} 通过 / {failed} 失败")
sys.exit(1 if failed else 0)
