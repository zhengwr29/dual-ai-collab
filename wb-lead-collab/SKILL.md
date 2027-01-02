---
name: wb-lead-collab
description: 豆包作副手、WorkBuddy 作主控的双智能体协作技能：WorkBuddy 经 CDP(9222) 驱动豆包工作窗口派任务、读回复、验收归档、催办、双评、看板、双向消息箱。当用户明确要求「派任务给豆包当副手」「WorkBuddy 主控的双智能体协作」「和豆包联合开发（WB 主控豆包审核）」时使用；日常提到豆包但无协作意图不触发。
---

# wb-lead-collab：WorkBuddy 主控 · 豆包副手

与 `dual-ai-collab`（豆包主控 → WorkBuddy 副手）角色互换的姊妹技能。工作区文件协议与其完全兼容（任务卡 / 派工单 / outbox / DONE / 验收闸门 / 报告箱 / 双向消息箱），本技能由 **WorkBuddy 跑主控命令**，**豆包按任务卡落盘产物**。

## 何时用

- 用户要派任务给豆包（本机装有「豆包工作」DoubaoWork.exe）
- 需要双智能体协作：WB 主控执行 + 豆包审核/探讨/交叉验证
- 多轮「探讨 → 执行 → 审核」循环的联合开发

## 快速开始

```bash
cd <技能根目录>/scripts    # 即本文件所在技能目录下的 scripts/（以实际安装路径为准）

# 0. 环境自检
python -X utf8 wlb.py doctor

# 1. 通道体检 / 保活拉起（绝不动用户正在用的豆包主窗口！）
python -X utf8 knock.py status
python -X utf8 knock.py spawn --yes        # 独立 profile 第二实例，首跑需登录一次

# 2. 建工作区（目录固定，不要随机新建后删除）
python -X utf8 wlb.py init "D:/<项目>/dual-ws"

# 3. 派任务：建任务卡+派工单 → 敲门送进豆包
python -X utf8 wlb.py send <ws> --title "..." --brief <brief.md> \
    --out result.csv --columns "a,b" --key a --min-rows 5
python -X utf8 wlb.py knock <ws> T20270102-001 --live

# 4. 守卷 / 护航（等 DONE → 自动验收 → 归档；停滞自动催办）
python -X utf8 wlb.py escort <ws> T20270102-001

# 5. 聊天式协作（探讨/审核循环，不经任务卡）
python -X utf8 knock.py send "<文本>"
python -X utf8 knock.py read --baseline "<刚发的文本>" --out reply.txt
```

## 关键铁律

1. **保活**：绝不 `taskkill /IM DoubaoWork.exe` 按镜像名全杀——会误杀用户主窗口。修复通道一律先 `spawn`（保活）；`repair --restart` 只按 PID 精准终止本技能拉起的实例，且必须 `--yes --confirm-pid=<pid>`。
2. **交卷只认 outbox 文件 + DONE 标记**，聊天回复只是通知。任务卡里要写明。
3. **敲门文本带唯一 nonce**（任务 ID + 时间戳），避免基线匹配撞上旧消息。
4. **工作区目录固定**（如 `<项目>/dual-ws`），跑完不清目录，副手要靠它落盘。

## 命令一览

### wlb.py（主控调度器）
| 命令 | 作用 |
|---|---|
| `doctor` | 环境自检（Python/CDP/豆包程序/消息箱库） |
| `init <ws>` | 建工作区（tasks/ inbox/ outbox/ shared/ 报告箱/ 消息箱/ logs/） |
| `send <ws> --title --brief --out ...` | 建任务卡+派工单（`--out-kind csv/md`、`--columns`、`--key`、`--min-rows`、`--min-bytes`、`--expect`、`--deadline-min`、`--priority`、`--model <名称\|auto>` 模型要求、`--allow-paid-model`） |
| `knock <ws> <tid> [--live] [--model ..] [--allow-paid-model]` | 敲门：把派工单送进豆包（默认干跑打印内容）；`--live` 前先做**模型联动**（任务 `model_required` 或 `--model`：auto/set，失败 rc=7 不发送不耗催办） |
| `wait/escort/verify/collect` | 等卷 / 护航自动验收归档 / 验收闸门 / 归档 shared/ |
| `escort <ws> <tid> [--chat-strict] [--allow-any-chat] [--report-stale-sec 180] [--chat-wait-sec 300] [--auto-stop] [--inbox]` | 护航增强：页面被切走/正忙**不扣催办配额**、页面不可用超时暂停 rc=3、`--auto-stop` 至少催过一次才自动停（audit 记 auto_stop）、`--inbox` 只读提示消息箱 |
| `board/status/compare` | 看板 / 简表 / CSV 双评比对 |
| `msg <ws> [--new] [--unread] [--summary] [--watch] [--task ..] [--ack] [--json]` | 主控查收豆包消息（`to_workbuddy`）；`--watch` rc=0 有新事件 / 2 超时；默认只读，`--ack` 才回执并推进游标 |
| `ask <ws> --task --text [--options A\|B] [--default ..] [--timeout 90] [--on-timeout continue\|blocked] [--no-live]` | 主控向豆包提问并阻塞等答（默认 live 投递到豆包窗口；stdout 只输出 JSON；rc=0 已答/按默认继续，3 超时阻塞或 live 失败，1 参数/限额错） |
| `answer <ws> <msg_id> <text> [--live]` / `notify <ws> --task --type stop\|note\|close --text [--live]` | 主控答复豆包 ask / 通知豆包；`--live` 同时投递到豆包窗口（页面状态机守卫 + 会话归属 fail-closed；失败不回滚文件已写） |
| `model <ws> <get\|list\|set\|auto> [名称]` | 豆包**切换模型**（会话取 chat.json；原子切+回读，rc=7；`--dry-run`/`--allow-paid`/`--max-rate`） |
| `chat <ws> <list\|switch\|newchat> [关键词] [--conv-id id] [--exact]` | 会话管理：list 列会话+页面状态机；switch 真实鼠标点击切会话；newchat 点「新工作任务」落 home。**switch 成功同步写回 `<ws>/chat.json`**；newchat 把 chat.json 置 home（未锁定，knock fail-closed） |
| `run <ws> [--tasks "T1,T2"] [--resume] [--newchat\|--no-newchat] [--dry-run]` | **串行任务队列**：逐条 敲门→护航→归档；暂停(6)与失败(2/4)分码；`logs/queue_state.json` 记录进度，`--resume` 续跑（已 sent 的不重发） |
| `report <ws> --task --pct --stage --text` / `reports <ws> [N] [--json]` | 主控补写进度报告（`agent=workbuddy`；pct 越界夹取+warning，非数字/小数或非法 stage rc=1）/ 查看最近 N 条（1..1000） |
| `watch <ws> [--duration 60] [--interval 1] [--with-page] [--out f] [--json]` | 事件流：默认只监听报告箱与 `to_workbuddy.jsonl` 新增；`--with-page` 可选（状态变化且间隔≥5s 才 ping） |
| `serve [--port 18765] [--ws <ws>]... [--root 父目录] [--allow-remote]` | 本地 HTTP 报告口（默认仅 127.0.0.1；未接管带 ws 请求一律 403；非法 pct/stage/缺 task 400；越界夹取+warning+audit） |
| `guard [--watch] [--interval 20] [--log 路径]` | 显式通道拉起：仅 offline 才 `knock.py spawn` 保活；login/modal/home/loading 只告警不杀进程；退避 60→120→300s ±20% 抖动 |
| `autostart install\|uninstall\|status` | 开机自启守护（启动文件夹 .cmd，用真实 Python；不默认开启；uninstall 只删带本技能标记的文件） |
| `doctor [--anchors]` | 环境自检；`--anchors` 静态+在线锚点自检（两次采样：send/break 同时可见标红；连续两次 break 可见且文本未增长仅告警） |
| `abort/revise` | 作废 / `revise <ws> <tid> --brief new.md [--stop] [--live] [--model ..]` 作废旧任务并派新卡；`--stop` 先中断豆包当前生成（audit 记 revise_stop），`--live` = 中断 + 派新卡 + 立即推送新派工单 |
| `collect` `--expect-sha256` | 归档前复核外部期望 sha256（裸 hex 或 `文件名=hex`，统一小写去空白）；失败保持 passed/DONE 不变，打印期望/实际对照 |

### sub.py（副手侧行为镜像，供测试与降级手工模拟）
`say / report / submit / blocked / ask / answer / notify / done` 等，与 dual-ai-collab 的副手协议一致；`answer` 答复主控 ask（→ to_workbuddy），`notify` 发 stop/note/close（→ to_workbuddy）。

### knock.py（CDP 敲门通道）
| 命令 | 作用 | 返回码 |
|---|---|---|
| `status` | 通道体检（只看不拉起） | 0 在线 / 2 不在线 |
| `pages` | 列页面 targets | — |
| `probe` | 校准输入框/按钮 → doubao_selectors.json（宽松查找，只读场景） | — |
| `send <文本\|文件\|-> --chat <关键词> [--conv-id <id>]` | **会话归属原子闸**：校验在前（标题/会话id/busy/草稿）、清空写入在后、点击前复检，单次 evaluate 原子完成 | 0 / 3 发送被拒 |
| `read [--baseline <文本>] [--chat <关键词>] [--conv-id <id>] ...` | 气泡锚点法读回复；读错窗返回 rc=4 | 0 / 2 超时 / 3 半截 / 4 读错窗 |
| `model get\|list\|set <名称>\|auto [--chat/--conv-id]` | 切换豆包模型（真实鼠标点击菜单、点击前 elementFromPoint 命中才点、点后 100ms 轮询回读 1.5s、finally Esc 收尾 + 写 logs/model_switch.log） | 0 成功/幂等 / 2 未配置会话·命中拒点·锁冲突 / 3 busy·未就绪 / 7 未找到·多命中·超阈·回读不一致 |
| `chat list [--json] [--tail n]` | 列会话 + 页面状态机（`STATE=ready/home/loading/modal/login/unknown`，★当前 ⟳生成中） | 0 / 2 非 ready / 4 离线 |
| `chat switch <关键词>\|--conv-id <id> [--exact]` | 真实鼠标点击切会话（滚到可见→elementFromPoint 命中才点→轮询确认）；已在目标幂等 0 | 0 / 1 空守卫 / 2 找不到·多命中·被遮挡·未确认 / 4 通道 |
| `chat newchat` / `newchat` | 点「新工作任务」→ 落 home（**无 conv id**）；只有 stage=home 才算成功 | 0 / 2 未落到 home / 4 通道 |
| `ping [--chat/--conv-id] [--json]` | 只读页面状态机体检（STATE/会话/标题/是否生成中，带归属校验） | 0 ready / 2 不可用 |
| `reply [--chat/--conv-id] [--tail n] [--out ..] [--json]` | 读目标会话最后一条回复（非 ready 拒读） | 0 / 2 不可用 |
| `stop [--chat/--conv-id] [--wait 15]` | 中断生成：**归属 fail-closed + 页面状态机守卫**（防切窗停掉别人会话）→ `[data-testid="chat_input_local_break_button"]` JS click 优先 → 真实鼠标兜底；判据 busy→False 且文本稳定 | 0 / 2 |
| `interrupt <文本> [--chat/--conv-id]` | 先 stop 再 send（换题/打断重来） | 0 / 2 停止失败 / 3 发送失败 |
| `spawn [--yes]` | **保活**拉起带调试端口的第二实例（独立 profile，首跑需登录一次） | 0 / 2 |
| `converge [--yes] [--allow-main]` | 收敛为单实例（先 dry-run 打印计划与 PID；带安全/后果提醒） | 0 / 1 / 2 |
| `repair [--yes] [--restart --confirm-pid=<pid>]` | 默认=保活 spawn；`--restart` 仅按 PID 终止本技能拉起的实例 | 0 / 1 / 2 |

## 会话归属原子闸（fail-closed，防串话/防弹新窗）

- **发送必带会话配置**：`--chat <标题关键词>` 或 `--conv-id <会话id>`；wlb 路径优先级 `--chat` > `<ws>/chat.json` > 环境变量 `DAB_CHAT_TITLE`，全部缺失 = `ABORT_NO_CHAT_GUARD` 拒发（绝不盲发）。
- **新故障码**：`ABORT_WRONG_CHAT`（页面不是目标会话，未写未点）、`ABORT_BUSY`（正在生成）、`ABORT_COMPOSER_DIRTY`（输入框有用户草稿，已保护不清空）。
- **find_chat_page 严格模式**：只返回匹配的会话页，匹配不上返回 None——绝不退回主页（主页输入框=「新建会话」入口，退回即弹新窗串话）。
- **会话配置文件**：`<ws>/chat.json` = `{"conv_id": "<id>", "title_keyword": "<关键词>"}`；conv_id 来自 `doubaowork://…/chat/<id>`，优先于标题关键词。
- **双实例说明**：主实例无调试端口时 CDP 无法 attach 已运行进程，故默认保活双实例（用户主窗口 + 自动化专用第二实例）。`converge` 可在用户明确同意后收敛为单实例（PID 精准、确认进程全退防单实例锁静默失效）。**安全提醒**：带调试端口的主实例，本机任意进程都能经 CDP 读写它。
- **输入框选择**：聊天页有真编辑器 `div.tiptap`（ProseMirror）与 tiptap 隐藏 IME `textarea`（rect 高=0，可能残留旧字符）。所有编辑元素判定一律「可见 + 尺寸>0 + 优先 contenteditable」；草稿保护只认有内容的真编辑器，且「与自己待发文本归一化后完全相等」的残留可续发（不误报 `ABORT_COMPOSER_DIRTY`）。旧校准文件若选了 TEXTAREA 会自动回退并提示重跑 `probe`。

## 会话管理 / 页面状态机 / 串行队列 / 中断（v1.0.2）

**页面状态机**（`knock.py chat list` 首行 `STATE=`；`_chat_classify`）：

| stage | 判据 | 说明 |
|---|---|---|
| `ready` | 有可见编辑器 **且** URL 有 `/chat/<id>` | 可操作 |
| `home` | 有可见编辑器 **但无 conv id** | 点「新工作任务」后落这里（`has_conv=false`），首条发送只能由 `run --newchat` 走 `allow_home` 闸 |
| `loading` | 有 conv id 但无编辑器 | 等渲染 |
| `modal` | 可见 `[role=dialog]/[aria-modal]/dialog[open]` | 弹窗挡住 → 恢复指引 |
| `login` | login URL 或登录文案且无编辑器 | 需登录 |
| `unknown` / `offline` | 其它 / CDP 离线 | — |

- **生成中判定锚点（实测，重要）**：豆包生成中会在输入区右侧把发送键换成圆形「停止」键 `div[data-testid="chat_input_local_break_button"]`（**不是 button，图标无文本无 aria**）。`CHAT_STATE_JS` / 发送闸 `busyNow()` / `READ_JS` / `STOP_JS` / `STOP_POINT_JS` 都同时认这个锚点 + 旧版文字按钮「停止生成/停止回答」兜底。曾因只看文字按钮导致生成中 busy 恒 False（ABORT_BUSY 失效、stop 说“不在生成”）。
- **会话切换**：侧栏项 `div[data-testid="conversation-list-v2-item"][data-conversation-id]`（外层 `a[href="/chat/<id>"]`）；标题取无换行第一个 span（侧栏有绝对定位克隆 span，innerText 会重复两遍）；选中态以 `href == location.pathname` 为准；滚动 `scrollIntoView({block:'center'})` → 等 0.15s → `elementFromPoint` 命中才点（真实鼠标三步 `Input.dispatchMouseEvent`）；空归属 rc=1、找不到/多命中/被遮挡 rc=2、已在目标幂等 0。
- **`chat switch` 成功后同步 `<ws>/chat.json`**（`conv_id` + `title_keyword`），并打印「已锁定到 <conv>」——否则后续 send 会因 conv 不一致被 fail-closed。`chat newchat` 把 chat.json 置 `home:true`（conv_id/title_keyword 清空 → 后续 knock 报 `ABORT_NO_CHAT_GUARD`，fail-closed）。
- **newchat 成功判据**：只有落到 `home`（有编辑器且无 conv id）才算成功。「ready 且 conv 变了」不算——实测点击瞬间 SPA 可能先回到上一个会话（或被其它会话的后台输出/本地任务拉走）。
- **`run --newchat`（B 模式，显式开启；默认 `--no-newchat` 复用 chat.json 会话 = A 模式）**：每条任务 `chat_newchat` → 首页 `send_from_home`（`ALLOW_HOME` 闸：只允许在无 conv id 的首页发，草稿保护/busy/编辑器检查照旧）→ 5s 内从页面 URL 抓新 conv id → 写回 `chat.json` + 任务 `conv_id` → 该会话护航。日志记 `from_home`。**5s 抓不到 → 暂停 rc=6 `pause_reason=NO_CONV_AFTER_HOME`，不重发、不回滚**；人工 `chat <ws> list` 找到新会话 → `chat switch --conv-id <id>` 锁定 → `run --resume` 直接护航不重发。
- **`run` 返回码**：`0` 全部归档 ｜ `1` 用法/配置（无任务/未配置会话） ｜ `2` 真失败 ｜ `4` 通道异常（CDP 不在线） ｜ `6` **暂停**（可 `--resume`） ｜ `130` Ctrl+C。暂停原因写入 `logs/queue_state.json` 的 `pause_reason`：`TASK_BLOCKED` / `NUDGE_EXHAUSTED` / `CHAT_UNAVAILABLE` / `TIMEOUT` / `MODEL_NOT_READY` / `SEND_REJECTED` / `NEWCHAT_FAILED` / `NO_CONV_AFTER_HOME`。
- **队列状态** `logs/queue_state.json`：`run_id / mode / planned / done / skipped / pending / progress{phase:new|sent|unknown_conv, conv} / paused_at / pause_reason / rc / resume_count / history`。`--resume` 先校验各任务当前 state：已归档→记 done 跳过、已作废→skipped、不存在→跳过；`phase=sent` 的任务**不重发敲门**直接护航。
- **中断**：`knock.py stop` / `interrupt`；`wlb.py revise --stop / --live`（`--live` 隐含先 interrupt 再推新卡）；`escort --auto-stop` 至少已催过一次且仍无进展才停（`audit.jsonl` 记 `auto_stop`）。停止两段式：JS click → 0.8s 看 busy → 仍 busy 用真实鼠标（elementFromPoint 命中才点），最多 2 轮。

## 模型切换（移植自 dual-ai-collab 的 model 设计）

```bash
python -X utf8 wlb.py model <ws> get                 # 读当前模型（实时读 DOM，不缓存）
python -X utf8 wlb.py model <ws> list [--verbose]    # 枚举菜单（含倍率/标签/是否当前）
python -X utf8 wlb.py model <ws> set "DeepSeek V4.1 Flash"   # 切换（唯一子串匹配）
python -X utf8 wlb.py model <ws> auto --dry-run      # 倍率最低优先，同倍率 DeepSeek > GLM
```

- **锚点**（本机豆包实测，不猜）：触发器 `button[data-testid="chat_input_action_model"]`（文本=模型名+档位，如「DeepSeek V4.1 Flash 高」「豆包 2.1 Lite 自动」）；菜单 `div[data-testid="model-menu-v4"]` 内 `[role="menuitem"]`（首项「自动」；名称行+标签行+倍率行；当前项首个子节点含对勾 svg）。悬停弹出的第二层只是说明面板，不是档位选择器。
- **真实输入通道**：打开/选项点击走 `Input.dispatchMouseEvent`（JS click 打不开 Radix 菜单）；Esc 收尾走 `Input.dispatchKeyEvent`（rawKeyDown+keyUp），回读菜单关闭，未关最多补 1 次。
- **安全闸**：会话归属与 send/read 同源（`--chat`/`--conv-id`/`chat.json`），未配置 fail-closed rc=2；生成中/未就绪/残留弹层关不掉 → rc=3；`logs/model_switch.lock` 单飞锁防并发；计费保护默认阈值 0.1x（读不到倍率按超限），`--allow-paid` 放行、`--max-rate` 调阈；每次尝试追加 `logs/model_switch.log`（ts/from/to/rate/readback/elapsed/result/popover_closed）。
- **模型与任务联动**：`wlb.py send --model <名称|auto> [--allow-paid-model]` 写入任务卡与 state（`model_required`/`allow_paid_model`）；`knock --live` / `run` 在**发送前**切模型：成功写 `state.last_model` + 任务 `model_switched{from,to,mode,result,readback}`；失败 rc=7 **不发送、不消耗催办配额**；幂等只按「auto 胜出模型 == 当前模型 / set 目标 == 当前」判 noop。`verify` 把验收时的实际模型记入 `manifest.actual_model` 与验收摘要（**绝不改 DONE / outbox 产物**，保 `done_fp` 指纹）。`--newchat` 首条前用哨兵 `--conv-id @home` 在首页切模型（首页也有模型触发器）。

## 统一返回码（对齐 dual v6.1）

`0` 成功 ｜ `1` 验收不过 / 参数错（含 argparse）/ 锁占用 / 空会话关键词 ｜ `2` 等待超时 / 窗口没找到 / 会话不匹配 / 页面非 ready ｜ `3` 超截止 / 忙拒发 / 缺会话关键词 / `--chat-strict` / `--live` 守卫 ｜ `4` 催办用尽 / 分歧超阈 ｜ `5` blocked ｜ `6` run 暂停（可 `--resume`） ｜ `7` 模型切换失败（未发送、不消耗催办配额） ｜ `130` Ctrl-C。

> rc=1 与 rc=3 各自承载多类语义：看 stderr 文本；`--json` 输出（如 `ask`）带 `reason` 字段区分。

## 故障码对照

| 码 | 含义 | 处置 |
|---|---|---|
| `ABORT_NO_EDITOR` | 无可见输入框（页面不在聊天界面） | probe 校准；确认已登录 |
| `ABORT_TEXT_MISSING` | 文字没写进去（受控组件拦截） | probe 校准；换 EDITOR_FALLBACK |
| `ABORT_NO_BTN` | 发送按钮未出现（豆包要输入框有内容才渲染） | 已内置 4s 异步轮询；仍失败先 probe |
| `ABORT_BTN_DISABLED` | 发送按钮禁用 | 检查文本是否为空 |
| read 超时 | 豆包未回复 / 流式过长 | 加大 `--wait`；确认会话页未被切走 |

## 消息箱与页面状态机联动

- `wlb.py msg` 支持 `--new`（游标之后新事件）、`--unread`、`--summary`、`--watch`（`--timeout/--interval`）、`--ack`、`--json`；默认只读。游标按「事件折叠」推进，遇未处理消息停住并提示 `blocked_by`。
- `wlb.py answer/notify --live` 与 `ask`（默认 live）统一经 `_live_send`：**会话归属 fail-closed**（`--chat/--conv-id` > `<ws>/chat.json`；`--allow-any-chat` 仅跳过配置、临时锁定当前真实 ready 且带 conv id 的会话页（不回写 chat.json，拒绝盲发））→ `knock.page_ping` 页面状态机守卫（非 ready / 切窗 / busy / home 一律 rc=3，不投递）→ `knock.send_text` 原子闸。失败时**文件事实不回滚**（消息箱已写即已写）。
- `status`/`board` 的 JSON 与文本输出都带 `[页面] STATE=...`；`wlb.py knock --live` / `_knock_once` 在切模型与发送前同样做页面状态机守卫（`allow_home` 的首页首条除外）。`knock.py chat_stop`（含 `escort --auto-stop`、`revise --stop/--live`）同样归属 fail-closed。
- `ask` live 投递失败：**立刻补写 `timeout` 收尾事件**（含失败原因，audit `live_failed`），避免 pending ask 永久挡住游标；`--on-timeout blocked` 时照常写 blocked DONE。`notify --live` 失败不自动重试，打印 msg_id 并提示先 `msg --new` 核对，确需重投加 `--force`。

## 通道与协议要点

- **CDP 端口**：9222（`DAB_DOUBAO_PORT` 可改）；豆包主程序自动探测，或 `DAB_DOUBAO_EXE`。
- **第二实例 profile**：`~/.workbuddy/wb-lead-collab/doubao-profile`（`DAB_DOUBAO_PROFILE` 可改），登录一次持久生效。
- **消息箱方向**：按收件方命名——`to_doubao.jsonl` = 主控→豆包，`to_workbuddy.jsonl` = 豆包→主控。命令类 `assign`、`stop`（主控叫停）**只主控可写**（豆包要表达停下用 note/blocked）；问答类 `ask/answer/close` 双向对称（谁提问谁写 ask，对方写 answer/close）；通知类 `blocked/risk/done` 只豆包写，`note/ping/timeout/receipt` 双向。URGENT 文件由豆包写。`msgbox.append` 对 `note/stop/close` 做 10 分钟内容指纹去重（`--force` 绕过）。
- **读回复实现**：豆包把每条消息渲染为顶层 `container-*` 节点；用户气泡类名含 `relative min-w-0 max-w-full`；一条回复可能是多个并列气泡，读取时拼接至下一条用户消息。
- **锚点自检**：`wlb.py doctor --anchors` 静态核对 9 个锚点 + 在线判据「空闲态发送按钮与 `chat_input_local_break_button` 同时可见 = 锚点漂移标红，提示 `WB_BUSY_ANCHOR=text` 回退」。
- **测试体系**：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run_all_tests.ps1`（离线全量）/ `-Quick`（冒烟）/ `-Live -LiveChatJson <专用会话 chat.json>`（真机回归，**不配直接 rc=2 退出，绝不落到用户协作会话**；结果写 `logs/live_<date>.json`）。

## 与 dual-ai-collab 的分工

| | dual-ai-collab | wb-lead-collab |
|---|---|---|
| 主控 | 豆包（CDP 9223 驱动 WB） | WorkBuddy（CDP 9222 驱动豆包） |
| 副手 | WorkBuddy | 豆包 |
| 工作区协议 | 同一套（互兼容） | 同一套（互兼容） |

两技能不可同时主控同一个工作区；同一工作区谁 init 谁主控。
