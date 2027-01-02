---
name: dual-ai-collab-doubao-lead
description: 豆包作主控，经本机 CDP(9223) 后台驱动 WorkBuddy：派任务卡、护航催办、产物验收归档、改派/作废、双评、看板、双向消息箱。用户提到「双智能体/让 WorkBuddy 干活/派任务给另一个 AI/双评/继续跑队列」时用。仅本机 Windows。
---

# 双智能体协同 v6.0→v6.1.1（dab = Doubao Agent Bridge）

> v6.1.1（2027-01-02，消息箱缺陷修复，见手册 10.5）：WorkBuddy 5.14.3 实测（最低版本见 `scripts\version.py` 的 `WB_MIN`）。细节读 `references\操作手册.md`。
> 脚本目录记 `$S`（本技能 `scripts\`），`$py` 为 Python 3.9+，工作区 `$ws`。

## 决策表（该用哪个脚本/命令）

| 你要做的事 | 用这个 |
|---|---|
| 建工作区 / 派任务卡 | `dab.py init $ws` → `dab.py send $ws ... --chat "<会话关键词>"`（产物默认 CSV；也可 `--out-kind text\|md --min-bytes N --expect "必含"`） |
| 把敲门语发给 WorkBuddy | `dab.py push $ws <tid> --live --chat "<会话关键词>"`（不带 `--live` 只干跑） |
| 无人值守守一个/一串任务 | `dab.py escort $ws <tid>` / `dab.py run $ws --tasks "T1,T2"` |
| 手动等交卷/验收/归档 | `dab.py wait\|verify\|collect $ws <tid>` |
| 看实时进度与建议 | `dab.py board $ws`（停滞标红，不连 CDP）/ `bridge.py watch --ws $ws` |
| 双向消息箱 `$ws\消息箱\` | `dab.py check`/`say`/`ask`（WB 侧），`inbox`/`answer`/`notify`（豆包侧）；`--ack` 才回执推游标 |
| 人工协同（审核/返修） | `wait_file.py`（路径确定）/ `watch_reply.py`（文件名漂移）→ 见防停工铁律 |
| 多任务共用窗口防串话 | `wb_chat.py list\|switch\|send`，且所有命令带 `--chat` |
| 切模型/看模型 | `bridge.py model get\|list\|set\|auto`；派单 `send --model`，推送 `push --live` 自动比对切换 |
| 体检/故障/版本 | `bridge.py status`、`dab.py doctor`、各脚本 `--version` |

## 1. 标准五步

```powershell
$S="<技能目录>\scripts"; $py="python"; $ws="<工作区绝对路径>"
& $py -X utf8 "$S\dab.py" init $ws
& $py -X utf8 "$S\dab.py" send $ws --to workbuddy --title "任务名" --brief brief.md --out out.csv --columns "密号,得分" --key 密号 --min-rows 1 --chat "会话标题关键词"
& $py -X utf8 "$S\dab.py" push $ws TYYYYMMDD-001 --live --chat "会话标题关键词"
& $py -X utf8 "$S\dab.py" escort $ws TYYYYMMDD-001 --timeout 1800 --interval 2 --max-nudges 2
& $py -X utf8 "$S\dab.py" board $ws          # 或 verify / collect
```

- 三条硬规则：① 干活前 `bridge.py status` 体检（只检查不拉起；要恢复显式 `bridge.py status --repair` 或 `bridge.py guard`）；② 准确率优先、改正式/删文件先备份并让用户确认；③ 单工作区单任务、单 `run`；结果一律落盘（DONE+结果文件）。
- 通用产物：`--out-kind csv|text|md`（默认 csv）；`--columns/--key` 仅 csv 必填；text/md 用 `--min-bytes`、`--expect`（可多次必含）。verify 记录产物 sha256，collect 归档前比对（不一致拒绝且不改状态、可重验）；可加 `--expect-sha256` 复核。
- `compare` 只支持 CSV；非 csv 报错；归档与摘要以任务卡第二节为准。

## 2. 进度报告

- 执行方开工先报 `pct=0 stage=read`，再按 `read|parse|write|verify|done` 报；追加 `$ws\报告箱\report.jsonl`，或 `bridge.py report workbuddy "…" --task <tid> --pct 60 --stage write --ws $ws`。
- `pct` 必须 0–100 整数（越界夹取并 WARNING；非数字/小数/布尔报错）；`stage` 只认 `read|parse|write|verify|done`；参数错误 CLI rc=1、HTTP 400 不落盘。HTTP 前须 `serve --ws/--root` 接管，未接管 403 不重试。
- 报告只是进度，**不是验收依据**；验收只认 DONE + 结果文件。

## 3. 会话安全（多任务/共用窗口必读）

- `--chat "<会话标题关键词>"` 写入任务与 state；`push --live / escort / revise --live / run` 缺省读任务/state 的 chat，**没有则拒绝 rc=3**（fail-closed）。仅显式 `--allow-any-chat` 可放行并打 WARNING。
- 原子闸：`bridge.send_text(..., expected_chat=)` 在单次 evaluate 内同步完成「读顶栏+判 busy+验 editor+点发送」，被切走/忙/无输入框直接 `ABORT_WRONG_CHAT` / `ABORT_BUSY` / `ABORT_NO_EDITOR`，**不重发**；`--chat-strict` 下被切走直接 rc=3 暂停。
- `wb_chat.py list` 输出 `STATE=ready/home/loading/modal/login`（非 ready rc=2）；`switch` 真实坐标点击、多命中/被遮挡拒点；`send` 单连接原子闸。被 ABORT 不要 `--force` 硬发。
- 页面非 ready（`home`/`loading`/`modal`/`login`）：`bridge.py status` 非 0 并给恢复命令，可用 `bridge.py newchat workbuddy` 新建会话；`ensure_agent` 以 `check().ok` 为准，非 port 态不杀进程；`guard` 只在 `stage=port` 拉起。
- `escort` 同任务单实例锁 `logs/escort_<tid>.lock`（死 pid 接管）；`board` 只读 state 的 `last_model`。

## 4. 切换模型

- `bridge.py model get`（只读当前）；`model list`（干跑枚举，不点击）；`model set "<名称>" [--allow-paid] [--unsafe-busy]`；`model auto [--dry-run] [--unsafe-busy]`（免费/低倍率优先，同档 DeepSeek > GLM）。
- 非 ready/busy 拒绝 rc=3（`--unsafe-busy` 仅人工）；默认拒绝非免费档，`--allow-paid` 才放行；失败/回读不一致 rc=7 且不二次点击；日志 `scripts\logs\model_switch.log`。
- 任务卡 `model_required`（`send --model 名称|auto` 或 `push --model`）：`push --live` 同连接先切再发，失败 rc=7 不发送；成功写 state `last_model`；DONE 可选 `actual_model`（仅记录）。

## 5. 返回码

| 码 | 含义 |
|---|---|
| 0 | 成功 / 验收归档完成 |
| 1 | 验收不过、参数错、`run` 锁被占、护航单实例锁被占 |
| 2 | 等待/护航超时、窗口未找到、会话不匹配、页面非 ready（附恢复指引）、模型命中检查拒点 |
| 3 | 超截止、对方正忙拒发、缺/不匹配 `--chat`、`--chat-strict` 暂停、模型切换时页面非 ready |
| 4 | 达阈值分歧、escort 催办次数用完 |
| 5 | 对方 DONE=blocked（已阻塞待人工，不催办） |
| 6 | `run` 中任务被作废/未归档（队列暂停） |
| 7 | 模型切换失败（未找到/多命中/不支持/回读不一致/计费保护拒绝）；不发送 |
| 8 | `push` 无法确认对方忙闲（CDP 异常）拒发 |
| 130 | `run` 被 Ctrl-C 中断（可 `--resume`） |

## 6. 防停工铁律（重要）

**发出送审/派单后不能只回“等它回传”就结束回合**（等于停工）。必须本回合阻塞等落盘产物：

```powershell
& $py -X utf8 "$S\wait_file.py" "<产出文件绝对路径>" --newer-than "<派工单绝对路径>" --min-size 200 --timeout 1200 --interval 5
& $py -X utf8 "$S\wait_file.py" "<产出文件>" --newer-than-now --expect "结论" --timeout 1800
& $py -X utf8 "$S\watch_reply.py" "<回复目录>" --newer "<派工单>" --keyword "审核|结论" --timeout 1200
```

- 超时（rc=2）必须写清当前状态、对方忙闲、缺什么再交回用户，不得静默停；等待中每 30 秒有 `[wait_file] 等待…` 心跳；长任务调大 `--timeout`。
- 等待对象用任务卡写死的**工作区内绝对路径**；对方“过程消息”不算完成，只认约定文件或 `dab.py verify`。
- 文件名漂移 → `watch_reply.py` 扫目录（默认基线=启动时刻）；路径确定 → `wait_file.py`；两者都本回合阻塞。
- 已交给 `escort/run/wait --auto` 的不用另等；每轮把“已发→等待中→已收→下一步”写入 `进度.md`。

## 7. 自检与回归

```powershell
pwsh -NoProfile -File "$S\run_all_tests.ps1"          # 离线：py_compile + 全部离线套件
pwsh -NoProfile -File "$S\run_all_tests.ps1" -Quick   # 仅编译 + gate3
pwsh -NoProfile -File "$S\run_all_tests.ps1" -Live    # 真机回归（需独占时间窗/专用会话，见手册）
```

- `-Live` 走 `tests\live\`（日志 `scripts\logs\live_<date>.json`）；日常不跑。
- 换电脑带整个技能文件夹；详见 `references\操作手册.md`。
