# 豆包双智能体协同 / 双智能体协作 / 双智能体联动（dual-ai-collab）

> 关键词：双智能体协作、双智能体协同、双智能体联动、豆包控制 WorkBuddy、Loomy、CDP 后台控制、双评对比、多 Agent 协作技能（Windows）。

豆包作为主控端，通过本机 CDP 后台通道（不抢焦点、可最小化）驱动 **WorkBuddy（端口 9223）** 与 **Loomy（端口 9222）** 两个桌面 AI 智能体协同干活：建工作区、发任务卡、敲门派单、自动护航催办、验收归档、中途改派、双评结果比对、主动进度报告与监控。

纯 Python 标准库，无需安装任何第三方包。

## 安装

1. 把本仓库里的 `dual-ai-collab/` 文件夹放到用户技能目录：

   ```text
   <…>\workspace\.user_skills\dual-ai-collab\
   ```

2. 安装 Python 3.9+。
3. 安装并登录 WorkBuddy、Loomy（首次各手动打开一次）。
4. 非默认安装路径可设环境变量 `DAB_WORKBUDDY_EXE`、`DAB_LOOMY_EXE` 指向各自 exe。

## 自检

```powershell
pwsh -NoProfile -File "dual-ai-collab\scripts\run_all_tests.ps1"
& python -X utf8 "dual-ai-collab\scripts\bridge.py" status
& python -X utf8 "dual-ai-collab\scripts\dab.py" doctor
```

## 怎么用

直接对豆包说：

> 用双智能体协同，让 WorkBuddy 做……

或让 WorkBuddy 与 Loomy 分别做同一任务再比对（双评）。技能会自动触发，详细步骤见 `dual-ai-collab/SKILL.md`，完整命令表与格式见 `dual-ai-collab/references/操作手册.md`。

## 目录

- `dual-ai-collab/SKILL.md`：技能入口（五步法、WB/Loomy 分工、返回码、迁移说明）
- `dual-ai-collab/scripts/`：`dab.py`、`bridge.py`、测试套件、一键回归脚本
- `dual-ai-collab/references/操作手册.md`：完整命令表、任务卡/DONE/报告格式、踩坑说明

## 安全边界

- CDP 与 HTTP 报告口只监听 `127.0.0.1`，不要映射外网。
- 工具只负责任务调度与验收，不改任何外部平台数据；改正式文件/删文件前先备份并经用户确认。