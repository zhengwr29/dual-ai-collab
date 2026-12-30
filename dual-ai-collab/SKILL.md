---
name: dual-ai-collab
description: 豆包作为主控端，通过本机 CDP 后台通道（不抢焦点、可最小化）驱动 WorkBuddy(9223) 桌面 AI 智能体干活：建工作区、发任务卡、敲门派单、自动护航催办、验收归档、中途改派/作废、两轮结果比对、主动进度报告与监控。用户提到「双智能体联动/协作」「让 WorkBuddy 干活」「多轮做再比对」「双评」「后台控制其他 AI agent」「派任务给另一个 AI」「继续跑任务/队列」时使用。仅限本机 Windows，WorkBuddy 已安装且可用 CDP 端口。2026-12-30 起已剔除 Loomy 支持，只对接 WorkBuddy。
---

# 双智能体协同（dab v5.0 = Doubao Agent Bridge）

> 版本：**v5.0（2026-12-30）**。相对 v4.10 的主要变化：① 彻底剔除 Loomy，只对接 WorkBuddy；② 适配 WorkBuddy **5.14.2** 调试端口机制（自动拉起注入 `NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223`）；③ 修复 `wb_chat.py` 在 5.14.2 下当前会话 `★` 漏判、`doctor` 误报、目录联接点（junction）下 HTTP 报告口误判 403；④ 回归扩至 12 套件并经 WorkBuddy 5.14.2 真机全流程联测通过。

用一个纯 Python 标准库工具包，把任务交给本机 WorkBuddy，并全程由豆包（你）后台监控、催办、验收、归档。**对话窗口只负责敲门，关键信息一律落盘。** 已剔除 Loomy：所有 `--to` / `bridge.py` 的 agent 参数只接受 `workbuddy`，传 `loomy` 会被明确拒绝。

## 0. 路径与三条硬规则

脚本在本技能目录的 `scripts\` 下（下文记作 `$S`，执行时替换为实际绝对路径）：

```powershell
$S  = "<本技能目录>\scripts"
$py = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$ws = "<本次工作区绝对路径>"
```

1. **先体检再干活**：`& $py -X utf8 "$S\bridge.py" status`（通道掉线会自动带调试端口拉起）；`& $py -X utf8 "$S\dab.py" doctor`。
2. **准确率优先 + 人机闸门**：工具只调度与验收，不改任何平台数据；改正式文件/删文件前先备份并让用户过目。
3. **单工作区单任务、单 `run` 进程**：不同工作区报告箱天然隔离；`run` 用 `run.lock` 拒绝并发，结果文件须 UTF-8。

## 1. 标准五步（最常用）

```powershell
# 1) 建工作区
& $py -X utf8 "$S\dab.py" init $ws

# 2) 写 brief.md 后派任务卡（--columns/--key/--min-rows 是验收口径）
& $py -X utf8 "$S\dab.py" send $ws --to workbuddy --title "任务名" --brief brief.md --out out.csv --columns "密号,得分" --key 密号 --min-rows 1

# 3) 把敲门语发进对方窗口（不带 --live 只干跑）
& $py -X utf8 "$S\dab.py" push $ws TYYYYMMDD-001 --live

# 4) 护航或等待（二选一）
& $py -X utf8 "$S\dab.py" escort $ws TYYYYMMDD-001 --timeout 1800 --interval 2 --max-nudges 2   # 仅 WorkBuddy
& $py -X utf8 "$S\dab.py" wait   $ws TYYYYMMDD-001 --timeout 1800 --auto                          # WorkBuddy 通用等待

# 5) 看板 / 手动验收归档
& $py -X utf8 "$S\dab.py" status $ws
& $py -X utf8 "$S\dab.py" verify  $ws TYYYYMMDD-001
& $py -X utf8 "$S\dab.py" collect $ws TYYYYMMDD-001
```

每个 `send` 会打印任务号，并在工作区生成：`tasks\<tid>.md`（任务卡）、`inbox\<agent>\<tid>.md`（派工单）、`outbox\<agent>\`（结果区）、`报告箱\report.jsonl`、`logs\`。

### 执行方与守候方式（仅 WorkBuddy）

| 执行方 | 派单后怎么守 | 说明 |
|---|---|---|
| **WorkBuddy** | `escort` → 自动验收归档；无产物自动催办；多任务用 `run` | 支持 `newchat` 任务专用会话、结构化 `reply`、`wait --auto` 通用等待 |

**WorkBuddy 串行队列（无人值守，可续跑）**：

```powershell
& $py -X utf8 "$S\dab.py" run $ws --tasks "T1,T2" --timeout 1800 --stuck-sec 600 --log "$ws\logs\run.log"
# 被 Ctrl-C 或暂停后：加 --resume 从 pending 续跑；已归档/已作废/blocked 默认跳过
```

`escort`/`run` 参数另有：`--report-stale-sec 180`（报告停滞只预警不停止）、`--auto-stop`（疑似卡住时停止并催续跑，谨慎用，长思考建议 `--stuck-sec 600` 或 `0`）、`--no-newchat`、`--idle-wait 300`。

## 2. 两轮独立评分再比对（均派给 WorkBuddy）

```powershell
& $py -X utf8 "$S\dab.py" send $ws --to workbuddy --title "盲评A" --brief brief.md --out a.csv --columns "密号,得分" --key 密号
& $py -X utf8 "$S\dab.py" send $ws --to workbuddy --title "盲评B" --brief brief_b.md --out b.csv --columns "密号,得分" --key 密号
& $py -X utf8 "$S\dab.py" compare $ws <tidA> <tidB> --key 密号 --value 得分 --threshold 2
```

`compare` 输出到 `shared\对比_<甲>_<乙>\`（`分歧清单.csv` + `比对报告.md`）；有达阈值分歧返回码 4。**分歧由用户终裁，不要自行改分。**

## 3. 中途改目标 / 作废

```powershell
# 作废旧任务 → 用新 brief 建新任务卡 → 中断对方当前生成 → 推送新派工单（一步到位）
& $py -X utf8 "$S\dab.py" revise $ws <tid> --brief 新说明.md --reason "变更原因" --stop --live
# 只作废
& $py -X utf8 "$S\dab.py" abort $ws <tid> --reason "作废原因"
```

也可直接用 bridge：`bridge.py stop <agent>` 中断当前生成；`bridge.py interrupt <agent> "新消息"` 先停再发。

## 4. 主动报告与监控（执行方干活中也能汇报）

- 执行方首选写本工作区报告箱 `$ws\报告箱\report.jsonl`（追加一行 JSON）：
  `{"agent":"workbuddy","task":"T…","pct":60,"stage":"write","text":"一句话进展"}`
- 或命令行（推荐）：`& $py -X utf8 "$S\bridge.py" report workbuddy "写结果" --task <tid> --pct 60 --stage write --ws $ws`
- 豆包看进度：`& $py -X utf8 "$S\bridge.py" watch --ws $ws`（可多个 `--ws` 或 `--root <父目录>`；不带参数=旧全局箱）；`& $py -X utf8 "$S\bridge.py" reports 20 --ws $ws`。
- **HTTP 仅可选且有前提**：`serve --port 18765 --ws $ws`（或 `--root`）先接管，未接管带 ws 上报返回 403 → 不要重试，改用命令行/文件。`serve` 只绑 127.0.0.1。
- **报告只是进度，不是验收依据**；验收只认 `DONE.json` + 结果文件。`stage` 取 `read|parse|write|verify`。

## 5. 返回码（判断卡在哪）

| 码 | 含义 |
|---|---|
| 0 | 成功 / 验收归档完成 |
| 1 | 验收不过、参数错、`run` 并发锁被占 |
| 2 | 等待/护航超时、窗口没找到 |
| 3 | 超截止、`push` 对方正忙拒发（确要硬发加 `--force`） |
| 4 | 达阈值分歧、escort 催办次数用完 |
| 5 | 对方 DONE 报 `blocked`（已阻塞待人工；不催办，直接升级） |
| 6 | `run` 中任务被作废/未归档（不计完成，队列暂停） |
| 8 | `push` 查对方忙闲失败（CDP 异常），拒发 |
| 130 | `run` 被 Ctrl-C 中断（已记 pending，可 `--resume`） |

## 6. 故障与降级

- 通道不在线：`bridge.py status` → 自动拉起（`_launch_env` 自动注入 `NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223` 以兼容 WorkBuddy 5.14.2；拉起失败会进冷却，不再反复杀进程）；`bridge.py ping` 体检；常驻用 `bridge.py guard --watch`。`DAB_WORKBUDDY_EXE` 可指定非默认路径的 exe。
- 对方回复了但没产物：`escort` 会自动催办（写明结果文件与 DONE 绝对路径）；催完仍无 → rc=4 人工介入。
- 退回后必须**重写 DONE** 才会被重新验收（防死循环）。
- `--live` 遇忙拒发（rc=3）别硬塞；等对方空闲或换新会话（`bridge.py newchat workbuddy`）。
- 验收口径按用户实际要求设 `--columns/--key/--min-rows`，不要默认宽容。
- 改工具包自身前：先备份到独立目录，改完跑一键回归。

## 7. 自检与回归

```powershell
pwsh -NoProfile -File "$S\run_all_tests.ps1"           # py_compile + 12 个套件（全绿退出码 0）
pwsh -NoProfile -File "$S\run_all_tests.ps1" -Quick    # 只跑编译 + gate3
```

在真实智能体上跑前，可先用 `tests\run_demo.py` 模拟跑通全流程（不碰真实软件）。

## 7.5 联合协作防停工（重要）

**铁律：发出派单/送审请求后，不能只回一句“等它回传”就结束回合**——那等于停工，对方写完文件也不会有人接着干。必须在本回合内用**阻塞式等待**等到落盘产物：

```powershell
# 等到审核意见/结果文件出现且稳定（推荐：--newer-than 防止拿上一轮旧文件误判）
& $py -X utf8 "$S\wait_file.py" "<产出文件绝对路径>" --newer-than "<审核单/派工单绝对路径>" --min-size 200 --timeout 1200 --interval 5
# 或：要求文件必须包含某段关键文字（如“结论”）
& $py -X utf8 "$S\wait_file.py" "<产出文件>" --newer-than-now --expect "结论" --timeout 1800
```

- 返回码：0=文件合格；2=超时（必须把当前状态、对方忙闲、缺什么文件写清楚再交回用户，不能静默停）；1=基准文件不存在。
- 等待对象优先用**任务卡指定的绝对路径**，且放在项目工作区内（不要散落到 `F:\` 等外部盘，避免双方找错文件）；派单时就把输出路径、完成信号（DONE/审核意见文件）写死。
- 对方发来的“后台通知/过程消息”不算完成；只认约定文件落盘（或 `dab.py verify` 通过）。
- 等待期间每 30 秒有 `[wait_file] 等待…` 心跳；长任务可把 `--timeout` 调大（如 1800），超时前不要重复向对方发“？”或催办。
- 已经把任务交给 `dab.py escort/run` 或 `wait --auto` 的，直接用它们等；其它人工送审（如 WorkBuddy 审核意见、豆包接手返修）统一用 `wait_file.py`。
- 每轮把“已发→等待中→已收→下一步”写入 `进度.md`，便于用户和下一班次接手。

### 7.6 对方文件名会漂移：盯目录而不是猜死文件名（watch_reply.py）

`wait_file.py` 等的是任务卡写死的确定路径；若 WorkBuddy 常自行改名（约定 `WB_审核.md`，实际写成“给豆包的回复.txt”），改用目录轮询：

```powershell
& $py -X utf8 "$S\watch_reply.py" "<回复目录>" --newer "<派工单绝对路径>" --keyword "审核|结论" --min-size 200 --timeout 1200 --interval 5
```

- 扫描目录下 `.txt/.md`，只取晚于基准、够大、文件名或正文命中关键词的最新文件，大小稳定后打印 `FOUND <路径>` 与全文，rc=0；超时 rc=2；目录/基准不存在 rc=1。
- 路径确定优先 `wait_file.py`（支持 `--expect`、稳定秒数）；文件名不可控用本脚本；两者都在本回合内阻塞，不要结束回合。

### 7.7 一个 WorkBuddy 并行多个任务：发送前先验明会话（wb_chat.py）

WorkBuddy 是单页 SPA，9223 只对应“当前打开的会话”；另一个主控/任务可能正在同一窗口跑别的活（如圆卷排版、评卷）。直接 `send` 可能串话。多任务共用窗口时：

```powershell
& $py -X utf8 "$S\wb_chat.py" list                      # 只读：当前顶栏、是否生成中、侧栏会话
& $py -X utf8 "$S\wb_chat.py" switch "正弦"            # 真实鼠标点击切换并轮询顶栏确认（不碰停止）
& $py -X utf8 "$S\wb_chat.py" send "正弦" 送审单.txt    # 校验 标题匹配+空闲+输入框 后才发，发完回读
```

- `send` 安全闸：标题不含关键词 → `ABORT_WRONG_CHAT`(rc=2)；对方生成中 → `ABORT_BUSY`(rc=3)；无输入框/通道异常 → `ABORT_NO_EDITOR`(rc=4)；发送失败 rc=5。**被 ABORT 不要加 `--force` 硬发**；等对方任务落盘、窗口空闲且顶栏正确后再发。关键词要足够独特，避免匹配到近似会话名。
- 若另一任务明确要求会话隔离（任务书写明勿切换/勿在该会话发消息）且正在生成，在其活跃期**不 switch、不抢通道、不发消息、不停止**；先把本方可交付物与待送材料落盘留痕，等安全窗口（对方报告落盘且长时间无“停止”）再 `list → switch → send`。
- `switch` 用 CDP 真实坐标点击（DOM `.click()` 实测可能不切换），切换后轮询顶栏确认；发送后若顶栏被别的流程切走，只告警、**不要重发**（消息已进入发送时的会话，重发会重复）。
- 已知残余竞态：预检与 `send_text` 是两次 CDP 连接；彻底原子校验（`send_text(expected_chat=...)`）计划在后续版本提供。

## 8. 换电脑迁移

**只喂 SKILL.md 不够**：必须带上整个 `dual-ai-collab\` 文件夹（脚本、测试、参考手册都在里面；GitHub 仓库 `zhengwr99/dual-ai-collab` 内的同名子目录就是完整技能包），然后在新电脑：

1. 把整个文件夹放进新电脑用户技能目录的 `workspace\.user_skills\` 下（新会话会自动发现该技能）。
2. 装 Python 3.9+（纯标准库，无需 pip 安装任何包）。
3. 装好并登录 WorkBuddy（首次可能要手动打开一次；支持 5.14.2 及以上版本，自动拉起已内置所需环境变量）。非默认安装路径时，设环境变量 `DAB_WORKBUDDY_EXE` 指向 exe；脚本也会自动找常见安装路径。（已剔除 Loomy，无需安装 Loomy，也不再读取 `DAB_LOOMY_EXE`。）
4. 自检：`pwsh -NoProfile -File "$S\run_all_tests.ps1"` → `bridge.py status` → `dab.py doctor`。
5. 先用一个小任务冒烟（3 行 CSV），走通再派正式任务。

## 9. 参考

- 需要完整命令表、任务卡/DONE 字段、报告口细节、踩坑记录：读 `references\操作手册.md`。
- 不需要向用户复述内部路径与返回码细节，直接用中文简报结果和需要用户拍板的分歧。