#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""version.py —— dual-ai-collab-doubao-lead（豆包主控版）单一版本源（v6.0 起；v6.1.0 起含双向消息箱；v6.1.1 联合测试缺陷修复）。

所有脚本从这里取版本号，禁止在各脚本/文档里再各自硬编码一份：
  - SKILL_NAME   ：技能名（豆包主控版）
  - __version__  ：技能包版本
  - WB_TESTED    ：本版实测通过的 WorkBuddy 版本
  - WB_MIN       ：最低兼容 WorkBuddy 版本
"""

SKILL_NAME = "dual-ai-collab-doubao-lead"
__version__ = "6.1.1"
WB_TESTED = "5.14.3"
WB_MIN = "5.14.2"

VERSION_LINE = f"{SKILL_NAME} v{__version__} (WorkBuddy {WB_TESTED} tested, >={WB_MIN})"


def info() -> dict:
    return {"version": __version__, "wb_tested": WB_TESTED, "wb_min": WB_MIN, "line": VERSION_LINE}
