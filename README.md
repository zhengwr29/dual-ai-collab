# 豆包双智能体协同 / 双智能体协作 / 双智能体联动（dual-ai-collab）

> 关键词：双智能体协作、双智能体协同、双智能体联动、豆包控制 WorkBuddy、Loomy、CDP 后台控制、双评对比、多 Agent 协作技能（Windows）、无人值守、防豆包停工、阻塞等待回复、多会话防串话/防选错对话框。

豆包作为主控端，通过本机 CDP 后台通道（不抢焦点、可最小化）驱动 **WorkBuddy（端口 9223）** 与 **Loomy（端口 9222）** 两个桌面 AI 智能体协同干活：建工作区、发任务卡、敲门派单、自动护航催办、验收归档、中途改派、双评结果比对、主动进度报告与监控。内置**阻塞等待防停工**与**多会话发送安全闸**，支持无人值守自动推进与断点续跑。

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

## 无人值守与防停工（v4.10）

- **阻塞等确定产物 `wait_file.py`**：送审/派单后在同一回合阻塞等待约定文件落盘、大小稳定、可校验关键词，避免“回一句等回复就结束回合”导致停工；支持 `--newer-than` 防止误取上一轮旧文件。
- **文件名漂移用 `watch_reply.py`**：对方不按约定文件名落盘时，扫描回复目录，按“新于基准 + 关键词 + 最小体积 + 大小稳定”捞最新回复。
- **多会话防串话 `wb_chat.py`（仅 WorkBuddy）**：`list` 只读侦察当前顶栏与侧栏会话，`switch` 用真实鼠标坐标切换并轮询确认，`send` 在“顶栏含目标关键词 + 非生成中 + 有输入框”全部满足后才发送；错会话/忙/无输入框分别以返回码 2/3/4 中止（fail-closed），不点击“停止”，不硬发。
- **串行队列与续跑**：`dab.py run --resume` 支持多任务排队、卡住检测、自动催办、`blocked` 升级与中断后续跑；`dab.py escort` / `wait --auto` 可自动验收归档。

> 边界：脚本负责调度、等待与验收；“读懂审核意见→修改→再送审”的智能返修闭环仍由豆包在阻塞等待后继续完成。分歧终裁、修改外部平台数据、删除文件仍保留人工闸门。

## 目录

- `dual-ai-collab/SKILL.md`：技能入口（五步法、WB/Loomy 分工、返回码、防停工 7.5–7.7、迁移说明）
- `dual-ai-collab/scripts/`：`dab.py`、`bridge.py`、`wait_file.py`、`watch_reply.py`、`wb_chat.py`、测试套件与一键回归脚本（11 个离线套件）
- `dual-ai-collab/references/操作手册.md`：完整命令表、任务卡/DONE/报告格式、多会话安全约定、踩坑记录

## 更新记录

- **v4.10（2026-12-30）**：新增 `wb_chat.py` 多会话安全闸（`list/switch/send`，防选错对话框/串话，fail-closed）；`watch_reply.py` 重构为可导入函数并补稳定判定与离线测试；测试增至 11 个套件；`SKILL.md` 新增 7.6/7.7，操作手册新增 3.1、7.1 与串话/文件名漂移踩坑。
- **v4.9（2026-12-28）**：新增 `wait_file.py` 阻塞等待与防停工指南。

## 安全边界

- CDP 与 HTTP 报告口只监听 `127.0.0.1`，不要映射外网。
- 工具只负责任务调度与验收，不改任何外部平台数据；改正式文件/删文件前先备份并经用户确认。
- 多任务共用一个 WorkBuddy 窗口时，发送前必须验明会话；被安全闸中止时不要加 `--force` 硬发，等对方任务落盘、窗口空闲且顶栏正确后再发。
