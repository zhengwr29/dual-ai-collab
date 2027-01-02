#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""version.py —— wb-lead-collab 版本单一来源（所有脚本 --version 都从这里取）。"""

__version__ = "1.0.2"
WB_TESTED = "5.14.3"          # 主控侧（WorkBuddy）实测版本
DB_TESTED = "Chrome/147.0.7727.149"   # 副手侧（豆包 DoubaoWork，Electron CDP）实测内核
VERSION_LINE = f"wb-lead-collab v{__version__} (WorkBuddy {WB_TESTED} lead / Doubao {DB_TESTED} follow, CDP 9222)"

if __name__ == "__main__":
    print(VERSION_LINE)
