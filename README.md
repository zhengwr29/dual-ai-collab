# 豆包双智能体协同 / 双智能体协作 / 双智能体联动（dual-ai-collab-doubao-lead）

> 2027-01-02：原技能名 `dual-ai-collab` 已更名为 `dual-ai-collab-doubao-lead`（豆包主控版）。

> 关键词：双智能体协作、双智能体协同、双智能体联动、豆包控制 WorkBuddy、豆包控制智能体、WorkBuddy 5.14.2 CDP 开启、WorkBuddy 远程调试端口 9223、CDP 后台控制、防串话/防选错对话框、多轮独立评分再比对、多 Agent 协作技能（Windows）、无人值守、防豆包停工、阻塞等待回复。

豆包作为主控端，通过本机 CDP 后台通道（不抢焦点、可最小化）驱动 **WorkBuddy（端口 9223）** 桌面 AI 智能体干活：建工作区、发任务卡、敲门派单、自动护航催办、验收归档、中途改派、两轮独立结果比对、主动进度报告与监控。内置**阻塞等待防停工**与**多会话发送安全闸**，支持无人值守自动推进与断点续跑。

纯 Python 标准库，无需安装任何第三方包。**v5.0 起已彻底剔除 Loomy，只支持 WorkBuddy。**

## 安装

1. 把本仓库里的 `dual-ai-collab-doubao-lead/` 文件夹放到用户技能目录：

   ```text
   <…>\workspace\.user_skills\dual-ai-collab-doubao-lead\
   ```

2. 安装 Python 3.9+（纯标准库）。
3. 安装并登录 WorkBuddy（首次手动打开一次；支持 **5.14.2 及以上版本**）。
4. 非默认安装路径可设环境变量 `DAB_WORKBUDDY_EXE` 指向 `WorkBuddy.exe`（或 `WorkBuddy-app.exe`）。

### WorkBuddy 5.14.2 端口说明（重要）

WorkBuddy 5.14.2 打包版会剥掉命令行 `--remote-debugging-port` 参数，单靠 `--remote-debugging-port` 或单独设端口变量都开不出 9223。本技能的 `bridge.py` 自动拉起（`_launch_env`）会同时注入 **`NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223`**，无需手动配参数。手动拉起时也可参照同样两个环境变量启动 `WorkBuddy.exe`。

## 自检

```powershell
pwsh -NoProfile -File "dual-ai-collab-doubao-lead\scripts\run_all_tests.ps1"
& python -X utf8 "dual-ai-collab-doubao-lead\scripts\bridge.py" status
& python -X utf8 "dual-ai-collab-doubao-lead\scripts\dab.py" doctor
```

`run_all_tests.ps1` 跑 `py_compile` + **12 个测试套件**（全绿退出码 0）。

## 怎么用

直接对豆包说：

> 用双智能体协同，让 WorkBuddy 做……

两轮独立做同一任务再比对（双评/两轮复核）时，两张任务卡都用 `--to workbuddy`（分别独立任务或独立会话），`dab.py compare` 出分歧清单。详细步骤见 `dual-ai-collab-doubao-lead/SKILL.md`，完整命令表与格式见 `dual-ai-collab-doubao-lead/references/操作手册.md`。

## 无人值守与防停工

- **阻塞等确定产物 `wait_file.py`**：送审/派单后在同一回合阻塞等待约定文件落盘、大小稳定、可校验关键词，避免“回一句等回复就结束回合”导致停工；支持 `--newer-than` 防止误取上一轮旧文件。
- **文件名漂移用 `watch_reply.py`**：对方不按约定文件名落盘时，扫描回复目录，按“新于基准 + 关键词 + 最小体积 + 大小稳定”捞最新回复。
- **多会话防串话 `wb_chat.py`**：`list` 只读侦察当前顶栏与侧栏会话（含当前会话 `★` 标记），`switch` 用真实鼠标坐标切换并轮询确认，`send` 在“顶栏含目标关键词 + 非生成中 + 有输入框”全部满足后才发送；错会话/忙/无输入框分别以返回码 2/3/4 中止（fail-closed），不点击“停止”，不硬发。
- **串行队列与续跑**：`dab.py run --resume` 支持多任务排队、卡住检测、自动催办、`blocked` 升级与中断后续跑；`dab.py escort` / `wait --auto` 可自动验收归档。旧工作区残留的 `to=loomy` 历史任务在 `run` 中自动跳过。

> 边界：脚本负责调度、等待与验收；“读懂审核意见→修改→再送审”的智能返修闭环仍由豆包在阻塞等待后继续完成。分歧终裁、修改外部平台数据、删除文件仍保留人工闸门。

## 目录

- `dual-ai-collab-doubao-lead/SKILL.md`：技能入口（五步法、执行与守候方式、返回码、防停工 7.5–7.7、迁移说明）
- `dual-ai-collab-doubao-lead/scripts/`：`dab.py`、`bridge.py`、`wait_file.py`、`watch_reply.py`、`wb_chat.py`、`run_all_tests.ps1` 与 `tests/` 测试套件
- `dual-ai-collab-doubao-lead/references/操作手册.md`：完整命令表、任务卡/DONE/报告格式、多会话安全约定、踩坑记录

## 更新记录

- **v5.0（2026-12-30）**：
  - **剔除 Loomy**：只保留 WorkBuddy；删除端口 9222、textarea 写入与 Loomy CDP 推送等代码；`--to loomy` 报错拒绝，旧队列里 `to=loomy` 任务 `run` 自动跳过。
  - **适配 WorkBuddy 5.14.2**：`_launch_env` 自动注入 `NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223`；守护加隐藏窗口与失败指数退避冷却，杜绝黑框弹窗与反复强杀循环。
  - **真机联测修复**：`wb_chat.py` 识别 5.14.2 子元素 `.cb-agent-card` 的 `_selected_` 选中态，`★` 正常显示；`dab.py doctor` 改用 `bridge.check` 真实通道探测；`bridge._norm_ws` 统一 `os.path.realpath` 解析 NTFS junction/符号链接，修复 `C:\…` 与 `E:\…` 路径混用导致 HTTP 报告口误判 403。
  - **测试与真机验证**：新增 `test_guard_fix.py`（20 项），`test_wb_chat_offline.py` 增至 14 项，一键回归 12 套件全绿；在 WorkBuddy 5.14.2 上真机走通 `ping/newchat/ask/wb_chat 安全闸/dab 全流程 escort 自动验收归档/HTTP 跨路径写法上报`。
- **v4.10（2026-12-30）**：新增 `wb_chat.py` 多会话安全闸；`watch_reply.py` 重构；测试 11 个套件。
- **v4.9（2026-12-28）**：新增 `wait_file.py` 阻塞等待与防停工指南。

## 安全边界

- CDP 与 HTTP 报告口只监听 `127.0.0.1`，不要映射外网。
- 工具只负责任务调度与验收，不改任何外部平台数据；改正式文件/删文件前先备份并经用户确认。
- 多任务共用一个 WorkBuddy 窗口时，发送前必须验明会话；被安全闸中止时不要加 `--force` 硬发，等对方任务落盘、窗口空闲且顶栏正确后再发。
