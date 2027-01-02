# 双智能体协同工具包（dab v6.0 = Doubao Agent Bridge）

> **v6.0（2027-01-02，当前版本）**：基于 **WorkBuddy 5.14.3** 实测（最低支持版本见 `version.py` 的 `WB_MIN`）。第一批改动：
> ① **P0-1 会话归属原子闸**：`bridge.send_text(..., expected_chat=...)` 空值 fail-closed 直接拒绝（`ABORT_NO_CHAT_GUARD`）；同一 CDP 连接内写入前早退校验，点发送那次把「读顶栏 + 判 busy + 验 editor 文本 + 点发送按钮」合并进单次 `Runtime.evaluate` 同步 JS，发送后回读仅告警；`wb_chat.py` 空 keyword 拒绝、send 单连接直调原子闸、switch 补多命中/不可见与遮挡拒点/切前打印 busy；`dab.py` 的 `push --live / escort / revise --live / run` 全部透传 `--chat`（默认必须显式有，state 缺省读取，否则 rc=3；仅显式 `--allow-any-chat` 放行并 WARNING；被切窗 `ABORT_WRONG_CHAT` 不重发不耗 nudges，`--chat-strict` 直接 rc=3）。
> ② **P0-2 禁止误杀**：`ensure_agent` 默认 `relaunch=False`；仅 `guard` 与 `status --repair` 显式 `relaunch=True`；`find_page` 连续 3 次探测（间隔 0.5s、单次超时 1.5s）才判离线。
> ③ **P1-9 模型选择**：新增 `bridge.py model get | list | set <名称> [--allow-paid] [--unsafe-busy] | auto [--dry-run] [--unsafe-busy]`（锚点 `.cr-model-selector__trigger`、只认 `role="option"`、`.cr-menu-item` 不支持；幂等/归一化/多命中拒绝、滚动后重算坐标+`elementFromPoint` 命中、回读轮询、finally Esc 关弹层、计费保护、rc=7/3/2、日志 `logs/model_switch.log`）；`dab.py send --model`、`push --live` 发送前比对/切换（失败 rc=7 不发送，成功写 state `last_model` 与任务 `model_switched`）、DONE 可选 `actual_model`。
> ④ **P1-4 版本收敛**：`scripts/version.py` 单一来源（`__version__=6.0.0`、`WB_TESTED=5.14.3`、`WB_MIN`=最低支持版本）；bridge/dab/wb_chat `--version`；`doctor` 探测 WorkBuddy 版本比对（fail-soft）；清理旧版本标注与残留。
> ⑤ **P1-8 报告口校验**：`append_report` 的 `pct` 强制 int 夹取 0–100（非数字报错），`stage` 枚举补 `done`（非法报错）；CLI rc=1、HTTP 400；任务卡模板与 SKILL 同步。
> ⑥ **P2 两项**：`wait_file.py` 默认基线=启动时刻（`--allow-existing` 才接旧文件）；`watch_reply.py` 稳定复扫 + `--ext/--exclude`。
> 回归新增 4 个离线套件（`test_atomic_gate.py`、`test_dab_chat_model.py`、`test_model_switch.py`、`test_version_report.py`），一键回归共 **16 套件**。
> 
> **v6.0 第二批（2027-01-02）**：
> ① **P1-1 页面状态机**：`bridge.check()` 单次 DOM 采样归类 `ready/home/loading/modal/login/page/port/unknown`（只读，不点不写）；`status` 不可用时返回 rc=2 并打印恢复命令（`python bridge.py newchat workbuddy` 等）；`ensure_agent` 以 `check().ok` 为准、`guard` 仅 `stage=port` 才拉起（其余只告警一次+指引）；`escort/wait_reply/ask` 首轮无 editor 立即 rc=2 并给指引；`push` 遇首页提示先 newchat；`wb_chat.py list` 输出 `STATE=...`、非 ready rc=2、`--json` 增 `state`。
> ② **P1-2 通用产物**：`dab send --out-kind csv|text|md`（`--columns/--key` 仅 csv 必填；text/md 用 `--min-bytes`/`--expect` 可多次）；任务卡按 kind 切文案并在第一节内联产物路径/口径、第三节豁免本任务专属报告箱；`verify/collect` 支持 `--expect-sha256`；`verify` 记录 `verified_digests`，`collect` 归档前比对摘要（不一致拒绝归档并报期望/实际 sha 前 16 位、不改状态、可重验覆盖；旧任务缺字段仅 WARN 放行）；`compare` 明确只支持 CSV。
> ③ **P1-3 escort 单实例锁**：`logs/escort_<tid>.lock`（pid+心跳），同 pid 可重入、死 pid 自动接管、活异 pid 拒绝（rc=1）。
> ④ **P1-5 实时看板**：`dab.py board <ws> [--json] [--stale-sec 180]` 即时合成（只读 state 的 `last_model`、不连 CDP、不新增状态文件），停滞标红并给建议；escort 退出打印摘要并追加到 `<ws>/进度.md`。
> ⑤ **P1-6 文档分层**：`SKILL.md` 正文 ≤ 8KB（防停工铁律 / ABORT_WRONG_CHAT / 返回码 / 决策表），细节下沉 `references/操作手册.md`，`test_version_report.py` 加机检。
> ⑥ **P1-7 真机用例隔离**：真机用例放 `tests/live/live_run.py`，仅 `run_all_tests.ps1 -Live` 运行（默认离线 17 套件不碰真机）；离线补测见 `test_v6_batch2.py`（81 项）。

> **v5.0 历史（2026-12-30）**：彻底剔除 Loomy，只支持 WorkBuddy；适配 WorkBuddy 5.14.x 调试端口开启机制（`_launch_env` 注入 `NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223`）；`wb_chat.py` 适配子元素 `_selected_xxx` 选中态；`doctor` 改走 `bridge.check` 真实探测；`bridge._norm_ws` 统一 `realpath` 解析 junction。

> **2026-12-30 变更：已剔除 Loomy，只对接 WorkBuddy。** `dab.py --to` 与 `bridge.py` 的 agent 参数只接受 `workbuddy`；传 `loomy` 会报错拒绝（`--to 只能是 workbuddy`，`只支持 workbuddy（Loomy 支持已剔除）`）。端口 9222、`textarea` 写入、`LOOMY_*` 脚本、`KILL_PREFIX['loomy']`、`DAB_LOOMY_EXE`、`_cdp_push` 等已从代码移除；旧工作区里残留的 `to=loomy` 历史任务，`run` 会跳过不动。下文历史章节里出现的 Loomy 均为当时记录，不再代表现行能力。

**一句话**：豆包当中枢，用一个共享工作区 + 任务卡 + 验收闸门，把 WorkBuddy 这个桌面智能体变成可靠的"乙方"；对话窗口只负责敲门，关键内容全部落盘、可追溯、可复核。

**v2 升级（2026-12-27）**：豆包不光能发，还能**实时收到**——对方边干边推事件（`watch`）、发完等回复（`ask`）、智能体主动往「报告箱」写进度（文件或 HTTP）、开机/掉线自动拉起（`guard` / `autostart`）。

**v3 升级（2026-12-27，三件一起上）**：① **任务专用会话** `bridge.py newchat workbuddy`（一键“新建任务”，老对话不污染新任务）；② **WorkBuddy 结构化回复解析**（`bridge.py reply`；`ask`/`watch`/`wait` 不再读页面尾巴，直接拿「最后一张回复卡片」的 id/状态/标题/正文，回复结束判定准、不重复报）；③ **自动联动闭环** `dab.py escort`（每轮回复一结束就看 DONE：有就自动验收+归档，没有就自动催办；催办里带产物绝对路径）+ `push` 忙闲检查（对方在生成就拒发，rc=3）+ 任务卡“开工必须先报 pct=0”。详见第七节。

**v4 升级（2026-12-27，P0 两件 + 串行队列）**：① 修 escort 两个实锤缺陷——“退回后旧 DONE 被反复当新交卷”的死循环（改用 DONE 指纹判断是否真的改过），以及对方 DONE 写 `status=blocked` 时不再傻催返工、直接升级（**返回码 5**）；② 护航增强：报告箱**按工作区隔离**（`<ws>\报告箱\report.jsonl`）、边护航边播报 `[进度] pct=…`、卡住检测（`--stuck-sec` + `--auto-stop` 自动停手发【续跑】）、超时 80% / 截止提醒、`collect` 自动生成 `验收摘要.md`；③ 新增串行任务队列 `dab.py run`：逐任务 newchat → push → escort，完成一个跑下一个。详见第八节。

**v4.1 审计加固（2026-12-27，WorkBuddy 独立审计后修复 P0+P1）**：修 ① 进入 escort 时已是“待验收”导致旧「已完成」卡片被误当新回复、退回后紧跟多发一条【催办】（S-1）；② 非 UTF-8 结果 CSV（GBK/UTF-16）让 verify 崩溃（S-2，现自动兼容并兜底转退回单）；③ 已归档任务重跑 verify 会降级（G-1）；④ `run` 把被作废任务算完成（G-4，现返回 6）；⑤ `push` 干跑可能杀进程重启（G-5）；⑥ `--to` 拼错不报错（G-6）；⑦ `wait --auto` 验收不过仍返回 0（G-7）。详见 8.6。

**v4.2 复审补丁（2026-12-27，修 WorkBuddy 复审提出的 N-1~N-4）**：① N-1 归档时把 GBK/UTF-16 结果 CSV 统一转成 UTF-8（manifest 记 `source_encoding`），双评 `compare` 不再崩；② N-2 已归档任务 `wait --auto` 直接 rc=0 不重跑，`collect` 幂等，outbox 删了也不抛错；③ N-3 escort 读不到 WorkBuddy 状态时，DONE 已就绪仍走纯文件验收归档；④ N-4 入口对方正忙时流式卡片 id 不作基线，完成后仍能判为新回复并催办。详见 8.7。

**v4.3 Gate1+2（2026-12-27，联合 WB 优化：G0 + G-8 + G-9/J-3）**：① G0：`collect` 遇结果文件缺失给可读报错（`wait --auto` 返回 2 不 traceback，M-1）；manifest `source_encoding` 语义改为 `utf-8 / utf-8-bom / gb18030 / utf-16 / raw-fallback` 并加 `converted`，验收摘要标注“已转码为 UTF-8”（M-2）；② G-8：`state.json` 原子写（临时文件+fsync+replace）+ 保留 `state.json.bak`，损坏给出可读报错与恢复指引，`log_event` 不再用旧 state 快照回写，`push` 长操作期间被作废就不发旧派单；③ G-9：`blocked` 成为独立状态「已阻塞待人工」（不增 attempts、不出退回单、写 `阻塞说明.md`，escort/wait/run 立即返回 5，对方重写 DONE 后才重新验收）；④ J-3：`run` 默认队列自动跳过 blocked 任务、进度写 `logs/queue_state.json`、新增 `--resume` 断点续跑、忙等日志降噪。详见 8.8。

**v4.6 WB v4.5 复核补丁（2026-12-27，P-2r2 + M-7 + P-4r，补齐夜间无人值守最小项）**：① **P-2r2**：`--resume` 在 pending 为空且上次有 `skipped_returned` 时，把已退回任务重新过一遍 plan（DONE 已重写 → 待验收归档 rc=0；未重写 → 再 skip 并 rc=2 等返工，不 newchat/不 push）；② **M-7**：`cmd_send` 的「取号 + 写任务卡/派工单 + 登记 state」整体进 `_state_lock`，并发 send 不再互相覆盖同 tid 任务卡；`cmd_revise` 通过 `_prefer_tid/_result` 协调，抢号落败时修正旧任务 `replaced_by` 并重写作废通知，无悬空指向；③ **P-4r**：`run.lock` 写完 payload 才视为已加锁（flush+fsync），遇空/损坏锁先重读 0.6 秒再判过期；`cmd_run` 捕非 Ctrl-C 未处理异常 → qs 记 `rc=1`/`pause_reason="未处理异常：…"` 后原样抛出；`_state_lock` 超时文案去掉“删除锁文件”的误导。详见 8.11。

**v4.5 Top1+Top2（2026-12-27，修 WB v4.4 复审残留 P-1/P-4/P-2r/M-5/M-6/J-4r）**：① **P-1 跨进程状态锁**：`state.json.lock`（Windows `msvcrt.locking` / 其他 `fcntl.flock`，10 秒超时可读报错），新增 `update_state(ws, fn)` 锁内「重读→改→原子写」；`_sync / ack / abort / revise(替换关系) / verify(退回/阻塞/通过分支) / collect 落盘 / log_event / send 登记` 全部迁入锁；② **P-4 run.lock 与中断**：`run` 先抢 `logs/run.lock`（含 pid/started_at，活进程占锁拒并发 rc=1、过期锁自动回收、退出释放）；Ctrl-C → `queue_state.json` 写 `rc=130`、`paused_at=当前任务`、`pause_reason="用户中断（Ctrl-C）"` 并返回 130，`--resume` 可续跑且已写 DONE 的任务不重推；③ **M-5**：`collect` 不管什么编码都先过 `csv.reader` 解析校验（超长字段 `csv.Error` 拦在归档前）；④ **M-6**：`collect` 改“暂存目录 `shared/.<tid>.staging.<pid>/` 写完文件+manifest+摘要 → 锁内校验仍 passed → `os.replace` 原子改名”，任何失败清理暂存、不留半成品目录；⑤ **P-2r**：默认队列跳过「已退回且 DONE 未重写」的任务（不重开会话/不重推），写 `skipped_returned`，只剩它们时 rc=2；`--tasks` 点名也只 escort 不重推；⑥ **J-4r**：`push` 查忙闲失败返回独立码 **8**（与 3 对方真忙区分），`run` 忙等日志与暂停原因写“无法确认对方忙闲（CDP 异常）/无法确认对方忙闲超时”。详见 8.10。

**v4.4 复审缺口补丁（2026-12-27，修 WB v4.3 复审新发现的 M-3/M-4/P-2/P-3 + M-1r + J-4/Gate4）**：① M-3：`verify` 通过分支落盘前也判 `collected`，验收期间别处已归档不再降级回 `passed`；② M-4：`collect` 先解码校验全部结果文件再建归档目录，编码识别不出直接拒绝归档（`DabError`，不再 `raw-fallback` 把坏文件送进 shared 让 `compare` 崩）；③ P-2：`run` 计划前先对全部任务 `_sync`，blocked 任务重写合格 DONE 后直接 `run` 就能识别；已交卷待验收的任务不 `newchat`/不重推，直接进 escort 验收归档；④ P-3：只剩 blocked / 队列为空早退也写 `queue_state.json`（`rc=5`、`pause_reason`），`--resume` 如实返回 5 并提示人工处理；⑤ M-1r：`wait --auto` 新交卷路径 verify→collect 抛错给可读报错 rc=2，`collect` 的 manifest/摘要写入纳入 OSError→`DabError`，`state.json.bak` 也原子复制；⑥ J-4（Gate4）：`push` 查对方忙闲失败默认**拒发**（rc=3，不再 fail-open 照发），确要硬发加 `--force`。详见 8.9。

目录内容：

| 文件 | 作用 |
|---|---|
| `dab.py` | 调度器（单文件，只用 Python 标准库）；任务卡第四节=v3“开工必须先报 pct=0”（v4 指向本工作区专属报告箱）；含 `escort` 自动护航（v4）与 `run` 串行任务队列（v4） |
| `bridge.py` | **后台驱动 v4**：CDP 直接控制 WorkBuddy(9223)（已剔除 Loomy），不抢焦点；WorkBuddy 结构化观测回复卡片、`newchat`/`reply`、看门狗、主动报告服务（v4 支持按工作区 `--ws` 写/读报告箱）、启动守护 |
| `wb_chat.py` | 多会话防串话安全闸（`list`/`switch`/`send`；5.14.3 子元素选中态识别，空关键词 fail-closed，send 单连接原子闸，switch 多命中/不可见/遮挡拒点；**v6.0 第二批** `list` 首行输出 `STATE=<状态>`、非 ready 返回 rc=2 并给恢复指引、`--json` 带 `state`） |
| `version.py` | **v6.0** 版本单一来源（`__version__` / `WB_TESTED` / `WB_MIN` / `VERSION_LINE`） |
| `tests/test_guard_fix.py` | 守护与拉起修复离线测试 **21 项**（默认不杀 D0 + 隐藏窗口/按前缀 taskkill/退避冷却/只巡 WorkBuddy/`_launch_env` 5.14.3 环境变量/NTFS junction realpath） |
| `tests/test_wb_chat_offline.py` | `wb_chat` 多会话安全闸离线测试 **14 项**（空关键词拒绝、错会话/忙/无输入框拒发、5.14.3 子元素 `_selected_` 识别 `★` 等） |
| `tests/test_atomic_gate.py` | **v6.0 P0-1** 原子闸离线测试 **38 项**（fake CDP 断言校验与点击同一次 ev、各类 ABORT 不重发、发送后回读仅告警、switch 三缺陷、send 单连接直调与返回码映射） |
| `tests/test_dab_chat_model.py` | **v6.0 dab** 会话/模型离线测试 **25 项**（`--chat` fail-closed、`--allow-any-chat`、被切窗不耗 nudges/`--chat-strict`、push 模型切换 rc=7、state `last_model` 兼容、`_bridge_send` 打桩兼容） |
| `tests/test_model_switch.py` | **v6.0 P1-9** 模型选择离线测试 **42 项**（幂等、回读延迟归一化、滚动重算坐标+命中检查、菜单项隔离、多命中/未找到、计费保护、busy/非 ready、锚点缺失、回读不一致不二次点击、Esc 关弹层、list 干跑、auto 排序、DONE `actual_model`） |
| `tests/test_version_report.py` | **v6.0 P1-4/P1-8** 版本与报告口离线测试（`--version` 一致、`detect_workbuddy_version` fail-soft、文档残留、`append_report` pct/stage 校验、CLI rc=1、HTTP 400） |
| `tests/test_v6_batch2.py` | **v6.0 第二批** 离线测试 **81 项**（P1-1 页面状态机各 stage 与 list/escort 非 ready、P1-2 通用产物/摘要篡改与重验/旧任务放行/`--expect-sha256`/compare 非 csv、P1-3 escort 锁重入/异 pid/死 pid、P1-5 board 标红与字段、P1-6 SKILL 体积与关键词、P1-7 live 分层与 `-Live` 开关） |
| `tests/live/live_run.py` | **v6.0 第二批** 真机只读/受控用例（`@manual` 标注、结果写 `logs/live_<YYYYMMDD>.json/.log`）；仅 `run_all_tests.ps1 -Live` 调用，默认离线回归不碰真实窗口 |
| `tests/run_demo.py` | 端到端演练脚本（用模拟智能体把全流程跑一遍，不碰真实软件） |
| `tests/test_edge.py` | 边界测试（验收闸门、超时、串单等 12 项） |
| `tests/test_bridge_v2.py` | bridge v2 离线测试（报告箱、事件格式、看门狗 JS 等 16 项，不碰真实软件） |
| `tests/test_revise_offline.py` | 中途改目标（abort / revise）离线测试 14 项，不碰真实软件 |
| `tests/test_v3_offline.py` | **v3** 离线测试 36 项（v4 下适配后）：结构化回复判定、合成卡片过滤、开工报告条款、push 忙闲拒发/`--force`、escort 催办/验收/催尽/send 拒绝 loomy/作废退出（bridge 页面交互全部打桩） |
| `tests/test_v4_offline.py` | **v4** 离线测试 35 项：DONE 指纹防死循环、退回后等待返工不崩不重复催办、blocked→rc5、报告箱按工作区隔离、进度播报、卡住检测+`--auto-stop` 续跑、`验收摘要.md`、`run` 串行队列（全部打桩，不碰真实软件） |
| `tests/test_v4_1_offline.py` | **v4.1 + v4.2 + v4.3 + v4.4 + v4.5 + v4.6** 离线测试 76 项（审计 P0+P1 + 复审 N-1~N-4 + Gate1+2 + v4.4 缺口补丁 + v4.5 Top1+Top2 + v4.6 复核补丁）：S-1 旧卡片不当新回复、GBK/UTF-16 CSV 验收（真坏字节文件走退回单）、collected 重验不降级、`--to` 校验、`wait --auto` 返回码、干跑不拉起/不发送、run 不计完成 rc=6、通过清指纹；N-1~N-4、N-5/N-6（计数断言）；**V 段（v4.3）**：M-1 缺失文件可读报错、M-2 源编码语义+转码标注、G-8 原子写/损坏报错/恢复/旧 state 不回写/推送中被作废不发、G-9 blocked 全链路、J-3 跳过 blocked/queue_state/--resume/忙等降噪；**W 段（v4.4）**：M-3 并发归档不降级、M-4 坏字节拒归档、M-1r 摘要/manifest/等待路径可读报错、J-4 忙闲查询失败拒发/`--force` 硬发、P-2 blocked 修好直接 run 不重推、P-3 早退写 queue_state + `--resume` 返回 5 |
| `tests/test_gate3.py` | 报告服务 / HTTP 403 / 路径接管等 Gate3 测试 65 项（随包发布；本地审计材料与 `_临时_*` 测试目录不随技能包分发） |
| `报告箱/` | 旧版全局报告箱（legacy）；**v4 起任务卡只写各自工作区的 `<ws>\报告箱\report.jsonl`**，互不串台 |
| `guard.log` | 启动守护的巡检日志（装了 `autostart` 后自动写） |
| `示例_双评/` | 演练生成的示例工作区，可直接打开看任务卡、产出、比对报告 |

---

## 一、五步上手（PowerShell）

先设个变量省得敲长路径：

```powershell
$S   = "<技能目录>\scripts"        # 即本 README 所在目录
$dab = "$S\dab.py"
$br  = "$S\bridge.py"
$ws  = "D:\协作\工作区"             # 工作区放哪你自己定
```

**第 0 步：自检**

```powershell
python $dab doctor
python $br status                 # WorkBuddy CDP 通道是否在线（不在会尝试带调试端口拉起）
```

**第 1 步：建工作区**

```powershell
python $dab init $ws
```

**第 2 步：给 WorkBuddy 派任务卡（可连派两张做两轮比对）**

把任务要求（评分口径、输入目录、禁止事项）写成 `brief.md`，然后：

```powershell
python $dab send $ws --to workbuddy --title "32题双评·盲评A" --brief brief.md --columns "密号,得分" --key 密号 --min-rows 450 --deadline-min 240
# 已剔除 Loomy：第二张卡也派给 workbuddy（换一份 brief 即第二轮）
python $dab send $ws --to workbuddy --title "32题双评·盲评B" --brief brief_b.md --columns "密号,得分" --key 密号 --min-rows 450 --deadline-min 240
```

每条命令会告诉你任务号（如 `T20261227-001`），并在工作区里生成：

- `tasks/T…md` —— 任务卡（对方要读的那张，含产出绝对路径、DONE 格式，以及**第四节的进度报告口**）
- `inbox/<agent>/T…md` —— 派工单（4 行"敲门语"，含任务卡路径和报告箱路径）

**第 3 步：敲门**

```powershell
python $dab push $ws T20261227-001            # 干跑：只探通道，不发
python $dab push $ws T20261227-001 --live     # 真发：把敲门语送进 WorkBuddy 窗口
```

或者用 `bridge.py ask` 直接发并等它回一句（见第五节）。

**第 4 步：等交卷 → 自动验收 → 自动归档**

```powershell
python $dab wait $ws T20261227-001 --timeout 1800 --interval 10 --auto
python $dab wait $ws T20261227-002 --timeout 1800 --interval 10 --auto
python $dab status $ws
```

`--auto` 会在发现 DONE 文件后自动跑验收；通过就归档，不通过就生成退回单。也可以分开手动跑：

```powershell
python $dab verify  $ws T20261227-001
python $dab collect $ws T20261227-001
```

**第 5 步：双评比对，出分歧清单**

```powershell
python $dab compare $ws T20261227-001 T20261227-002 --key 密号 --value 得分 --threshold 2
```

输出到 `shared\对比_<甲>_<乙>\`：`分歧清单.csv` + `比对报告.md`（差值 ≥ 阈值的单独一张表，等老师终裁）。有达阈值分歧时命令返回码为 4，方便脚本判断。

---

## 二、命令速查

### dab.py

| 命令 | 干什么 |
|---|---|
| `init <ws>` | 建目录和 state.json |
| `send <ws> --to … --title … --brief …` | 建任务卡 + 派工单，状态=已派单。**v6.0 第二批（P1-2）**：`--out-kind csv\|text\|md`（默认 csv）；`--columns/--key` 仅 csv 必填，csv 仍可用 `--min-rows`；text/md 用 `--min-bytes`、`--expect <子串>`（可多次）；任务卡按 kind 切验收口径并在第一节内联产物路径/口径、第三节豁免本任务专用报告箱 |
| **`board <ws> [--json] [--stale-sec 180]`** | **v6.0 第二批（P1-5）** 实时看板：只读 `state.json`（含 `last_model` 缓存）与文件即时合成，不连 CDP、不新增状态文件；每行显示 任务→状态→最后报告 pct/stage/距今→DONE/产物→建议下一步；最后报告超过 `--stale-sec` 秒标红并给催办/检查建议；`--json` 输出结构化 |
| `push <ws> <tid> [--live] [--force]` | 把敲门语送进对方窗口（默认干跑）。**v6.0 第二批**：通道检查遇 `stage=home` 明确提示先 `python bridge.py newchat workbuddy`（modal/loading/login 各有提示）；**v3**：`--live` 前先查对方忙闲，正忙就**拒发**（不塞进正在生成的对话）并返回 rc=3；确要硬塞加 `--force`。**v4.4（J-4）**：查忙闲失败（CDP 超时等）也默认**拒发**，**v4.5（J-4r）** 该失败返回独立码 **8**（与 3 对方真忙区分）；`--force` 跳过忙闲检查 |
| `ack <ws> <tid>` | 手动标记"已接单" |
| `status <ws> [--json]` | 任务看板（自动感应 DONE 文件） |
| `wait <ws> <tid> [--timeout N] [--interval N] [--auto]` | 轮询等交卷；超时/超截止返回码 2/3 |
| **`escort <ws> <tid> [--timeout 1800] [--interval 2] [--max-nudges 2] [--stuck-sec 300] [--auto-stop]`** | **v4 自动护航（仅 WorkBuddy）**：盯对方每轮回复结束 → 看到**新的** DONE 文件就自动 `verify`+`collect`（rc=0）；回复完了还没产物 → 自动发【催办】（带结果文件与 DONE 绝对路径），最多催 `--max-nudges` 次；催完仍无 → rc=4；超时 rc=2。**v4**：退回后必须等 DONE 真的变了才再验收（防死循环）；DONE `status=blocked` → 不催、直接升级 **rc=5**；边跑边播报 `[进度] pct=…`；`--stuck-sec` 秒内 busy 且卡片/页面全无变化 → 告警一次（加 `--auto-stop` 则停手并给它发【续跑】）；超时 80% 与到截止各提醒一次 |
| **`run <ws> [--tasks "T1,T2"] [--timeout 1800] [--interval 2] [--max-nudges 2] [--stuck-sec 300] [--auto-stop] [--no-newchat] [--idle-wait 300] [--resume] [--log 文件]`** | **v4 串行任务队列（仅 WorkBuddy）**：把工作区里未归档的 WorkBuddy 任务按任务号逐个跑——每个先 `newchat`（除非 `--no-newchat`）→ `push --live`（对方忙则等，最多 `--idle-wait` 秒）→ `escort`；rc=0 继续下一个；遇到 blocked(5)/催尽(4)/超时(2)/其他 → 队列暂停并返回该码。日志默认写 `<ws>\logs\run_<YYYYMMDD>.log`（同时打到控制台）。**v4.3**：默认队列自动跳过「已阻塞待人工」任务（`--tasks` 显式点名才重试）；每步进度写 `<ws>\logs\queue_state.json`（planned/done/skipped_blocked/pending/paused_at/pause_reason/rc）；`--resume` 从上次 pending 接着跑；忙等时只打一行等待提示，不再每轮刷整段敲门语。**v4.4**：计划前先 `_sync` 全部任务（blocked 后对方重写 DONE → 自动识别待验收；`--tasks` 点名也先刷状态）；已交卷待验收的任务不 `newchat`/不重推、直接 escort 验收归档；只剩 blocked / 空队列早退也写 `queue_state.json`，`--resume` 遇 blocked-only 返回 5；`--resume` 过滤不存在的 pending 会打印忽略了哪些。**v4.5**：进入队列先抢 `logs/run.lock`（活进程占锁 → 打印“已有另一个 run 在跑”返回 1；过期锁回收；退出释放）；Ctrl-C 中断 → `queue_state.json` 写 `rc=130`/`paused_at=当前任务`/`pause_reason="用户中断（Ctrl-C）"`，返回 130，`--resume` 续跑；默认队列跳过「已退回且 DONE 未重写」任务写 `skipped_returned`（只剩它们时返回 2；`--tasks` 点名只 escort 不重推）；push 遇 rc=3（真忙）/rc=8（查忙闲失败）分别等待重试，暂停原因分别写“对方忙超时/无法确认对方忙闲超时（CDP 异常）”；**v6.0 第二批**：单实例锁 `logs/escort_<tid>.lock`（pid+心跳，同 pid 可重入、死 pid 接管、活异 pid 拒绝 rc=1）；首轮观测无 editor 立即 rc=2+指引；退出打印摘要并追加 `<ws>/进度.md` |
| `verify <ws> <tid>` | 验收闸门：查 DONE、按 kind 验收（csv：表头/行数/主键唯一；text/md：UTF-8、字节数 ≥ `--min-bytes`、非空行 ≥ `--min-rows`、必含全部 `--expect` 子串）；不过就出退回单；**v6.0 第二批** 通过时记录 `verified_digests`（产物名/字节数/sha256），支持 `--expect-sha256 <hex>` 或 `名=hex,...` 校验。**v3**：顺带统计报告箱里属于本任务的进度报告。**v4**：只统计**本工作区**报告箱；DONE `status=blocked` → **v4.3** 起置独立状态 `blocked`（已阻塞待人工）、写 `tasks/<tid>_阻塞说明.md`、attempts 不变、不出退回单、返回 **5** |
| `collect <ws> <tid>` | 验收通过后归档到 `shared/<tid>/`，记 sha256；**v6.0 第二批（P1-2）** 归档前校验 `--expect-sha256`（失败拒绝归档）并比对 `verify` 记录的 `verified_digests`（不一致报期望/实际 sha 前 16 位、拒绝归档、状态保持 passed、可重验后再 collect；旧任务缺该字段只 WARN 放行）；text/md 产物只做 UTF-8 校验与 BOM 处理、不做 CSV 解析；**v4** 写 `验收摘要.md`；**v4.2** 非 UTF-8 源转成 UTF-8 归档；**v4.3** manifest 记 `source_encoding`（utf-8/utf-8-bom/gb18030/utf-16）+ `converted`，结果文件缺失给可读报错（M-1）；**v4.4** 先解码校验全部结果文件再建归档目录，编码识别不出直接拒绝归档（`rc=1` 可读报错、不建 `shared/<tid>/`，不再 raw-fallback）；manifest/摘要写入失败也给可读报错（M-1r）；**v4.5**：先读并过 `csv.reader` 解析校验（超长字段 M-5 也拦下），写到同盘暂存目录 `shared/.<tid>.staging.<pid>/`，锁内校验仍 passed 后 `os.replace` 原子改名为 `shared/<tid>/`（失败清暂存、不留半成品 M-6）；`shared/<tid>` 已存在而状态仍 passed → 报“归档失败：归档目录已存在…请手动清理” |
| `compare <ws> <tidA> <tidB> --key … --value … --threshold N` | 双评比对，出分歧清单与报告（**v6.0 第二批**：仅支持 csv 产物，text/md 明确报错提示人工审阅） |
| **`abort <ws> <tid> [--reason "…"]`** | **v2.1**：作废任务（状态=已作废，写 `tasks/<tid>_作废通知.md`；该任务此后不再验收、wait 立即返回） |
| **`revise <ws> <tid> --brief 新说明.md [--title …] [--reason …] [--stop] [--live]`** | **v2.1 中途改目标一步到位**：旧任务作废 + 用新说明建新任务卡（卡首写【任务变更】、派工单首行写【任务变更·立即停手】）→ `--stop` 中断对方当前生成 → `--live` 再自动推送新派工单（含中断） |
| `doctor` | 环境自检 |

返回码约定：0 成功；1 验收不过/参数错/**v4.5 起 `run` 遇并发锁占用**；2 窗口没找到或等待/护航超时/**v4.5 起队列只剩已退回待返工**；3 超截止或 `push` 遇对方正忙**（v4.5 起只表示真忙）**拒发（确要硬发加 `--force`）；4 比对出达阈值分歧 / escort 催办次数用完仍无产物；**5（v4 新增，v4.3 起独立状态）**对方在 DONE 里报 `status=blocked`：任务置「已阻塞待人工」，escort/wait/run 不催返工、直接返回 5（`run` 队列暂停，下次默认跳过它；**v4.4** 全 blocked 早退会写 `queue_state.json` 且 `--resume` 如实返回 5）；**6（v4.1 新增）**`run` 里某个任务被作废/未归档（escort 返回 0 但任务状态不是 passed/collected）→ 不计完成、队列暂停；**8（v4.5 新增）**`push` 查对方忙闲失败（CDP 异常等）无法确认忙闲 → 拒发（`run` 继续等，暂停原因写“无法确认对方忙闲超时（CDP 异常）”）；**130（v4.5 新增）**`run` 被 Ctrl-C 中断（queue_state 已记 pending，`--resume` 可续跑）；**v4.3**：`wait --auto` 自动归档失败（如 outbox 被清）返回 2；**v4.4**：新交卷路径 verify/collect 抛 `DabError`/`OSError` 同样返回 2。**v6.0 第二批**：`bridge.py status` / `wb_chat list` 页面非 ready 返回 rc=2（附恢复命令/指引）；`escort/wait_reply/ask` 首轮无 editor 返回 rc=2；`escort` 遇存活异 pid 锁返回 rc=1；`collect` 摘要不一致返回 rc=1（状态不变、可重验）。

### bridge.py（v1 保留 + v2 新增 + v3 新增）

| 命令 | 干什么 |
|---|---|
| **`newchat [workbuddy]`** | **v3 任务专用会话**：点 WorkBuddy 侧栏“新建任务”，等到对话清空（frames=0）且输入框可用才返回（实测 0.8 秒；旧对话仍在侧栏“最近”里）。只支持 WorkBuddy |
| **`reply [workbuddy]`** | **v3 读最后一条回复**：返回结构化信息（`ready` / `busy` / `id` / `status` / `title` / `time` / `text`）+ 干净正文（已剔除 Loomy，只接受 workbuddy） |
| `status` | 看 WorkBuddy 通道在不在：**v6.0 第二批** 输出 `可用/不可用（stage=…）`；不可用时返回 rc=2 并给恢复命令（`home/loading/modal/page` → `python bridge.py newchat workbuddy` 等，`port` → `status --repair`/`guard`）；不再自动拉起（仅 `status --repair` 显式拉起） |
| `send workbuddy "消息"` | 只发不等（其他 agent 名直接拒绝） |
| `tail workbuddy [N]` | 读页面最近 N 字 |
| `ping [workbuddy]` | 发"只回复收到"并等回复（通道体检；`both` 亦等同 workbuddy） |
| **`stop workbuddy [--wait 15]`** | **v2.1 立即中断**：点页面上的“停止/停止生成”按钮，确认 busy 变 False 且文字不再变才返回（没在生成时返回“无需停止”） |
| **`interrupt workbuddy "新消息" [--wait 15]`** | **v2.1**：先中断当前生成，确认停下后立刻发新消息（= stop + send） |
| **`watch [--duration N] [--interval S] [--quiet Q] [--out 文件] [--ws <工作区>]... [--root <父目录>]`** | **v2 事件推送**，**v3 对 WorkBuddy 改为结构化签名**（最后一张卡片的 id/状态/标题/正文长度，侧栏历史/建议按钮的页面噪声不再触发假事件；`reply_done` 事件多带 `reply={id,status,title,text,time}`）。`--out` 同时落盘 jsonl；**v4.8** `--ws` 可重复/`--root` 自动发现 `<root>/*/报告箱`，不带参数仍盯全局旧箱。已剔除 Loomy：只监听 WorkBuddy（`--agents` 参数仅兼容保留） |
| **`ask workbuddy "消息" [--timeout N]`** | **v2**：发完等到它回答完才返回；**v3 返回结构化正文**（不再把页面尾巴/历史混进来）；返回码 0 完成 / 2 超时；**v6.0 第二批**：首轮页面非 ready（无 editor 等）立即 rc=2 并给恢复指引 |
| **`report <agent> "<内容>" [--task T…] [--pct 50] [--stage read\|parse\|write\|verify] [--ws <工作区>]`** | **v2**：手工/脚本往报告箱追加一条报告；**v4** 加 `--ws <工作区>` 写该工作区专属报告箱（任务卡第四节就是带 `--ws` 的命令）；**v4.8** 按已有报告箱 BOM（UTF-16 LE/BE 或 UTF-8/UTF-8 BOM）自动选编码追加，不写坏 UTF-16 箱。**推荐执行方一律优先用这条命令或直接追加文件，不依赖 serve** |
| **`reports [N] [--ws <工作区>]`** | **v2**：看报告箱最近 N 条（N 限幅 1..1000）；**v4** 加 `--ws <工作区>` 只看该工作区的 |
| **`serve [--port 18765] [--ws <工作区>]... [--root <父目录>]`** | **v2**：开本地 HTTP 报告口（`POST /report`、`GET /reports?n=`、`GET /health`），只监听 127.0.0.1；**v4.8 起**带 `ws` 的读写只允许落到 `--ws` / `--root` 接管的工作区（未接管返回 **403 + `hint`**；未带 `--ws/--root` 启动时控制台会醒目告警、`/health` 的 `ws_mode=legacy-global-only`）；不带 `ws` 仍读写全局旧箱；**HTTP 仅作可选** |
| **`guard [--watch] [--interval 20] [--log 路径]`** | **v2 启动守护**：巡检 WorkBuddy 通道。**v6.0 第二批**：仅 `stage=port`（调试端口未开）才带端口拉起；`home/loading/modal/login/page` 等页面态只告警一次并给恢复指引，不杀进程不重拉；`--watch` 常驻，日志追加到 `guard.log` |
| **`autostart install\|uninstall\|status`** | **v2 开机自启**：往「启动」文件夹写/删 `双智能体后台通道守护.cmd`（用 pythonw 无窗口跑 `guard --watch --interval 20`） |

> 注：用沙箱里的 `python` 跑 `autostart install` 可能被 Windows 启动文件夹拒写（PermissionError）；请用真实 Python 全路径调用 `bridge.py autostart install`。

### wb_chat.py（多会话防串话）

| 命令 | 干什么 |
|---|---|
| `list [--json] [--tail N]` | 列出 WorkBuddy 会话；**v6.0 第二批** 首行输出 `STATE=<ready\|home\|loading\|modal\|login\|page\|offline>`；非 ready 返回 rc=2 并附 `DETAIL:` 与恢复指引（首页/加载/弹窗/登录）；`--json` 输出含 `state/ok/top/busy/last_title/count/items`；端口不可达时 `STATE=offline` rc=2 不 Traceback |
| `switch <关键词>` | 切到指定会话（5.14.3 子元素 `_selected_` 选中态；多命中/不可见/遮挡拒点；切前打印 busy） |
| `send --chat <关键词> "消息"` | 单连接直调原子闸发送（空关键词拒绝；错会话/忙/无输入框拒发） |

---

## 三、后台控制通道（已实测，2026-12-27）

两个 agent 都是 Electron 应用（现仅保留 WorkBuddy），带 `--remote-debugging-port` 启动后会在本机回环端口开 Chrome DevTools 协议；脚本直接操作页面 DOM，**不抢焦点、不模拟键鼠、窗口最小化也能发**。

| 对象 | 端口 | 怎么发 |
|---|---|---|
| WorkBuddy | 9223 | 聚焦 `contenteditable` → `Input.insertText` 写入 → 点 `aria-label=发送` 按钮 → 复检输入框已清空 |

独立使用：

```powershell
python bridge.py status                 # 看 WorkBuddy 通道在不在（不在会尝试带调试端口拉起）
python bridge.py send workbuddy "消息文本"
python bridge.py tail workbuddy 500     # 读页面最近 500 字看回复/进度
python bridge.py ping                   # 发"只回复收到"并等回复（通道体检）
```

要点：

- **WorkBuddy 是单实例锁**：如果它没带调试端口在跑，`bridge.py` 会先关掉旧进程再带 `--remote-debugging-port=9223` 重启（聊天记录在服务端，不会丢；当前若正在跑任务会被打断）。
- 若停在登录页，`status` 会明确报「停在登录页」，这时候只能你在窗口里手动登录一次。
- 调试端口只监听 127.0.0.1；**任何本机进程在端口开着时都能控制该应用**，用完可以关掉应用或去掉端口参数重启。
- `dab.py push` 已经接上 `bridge.py`：`--live` 就真发，默认干跑只做通道体检。

---

## 四、演练（不需要真实智能体）

```powershell
cd "<技能目录>\scripts"
pwsh -NoProfile -File .\run_all_tests.ps1   # 推荐：py_compile（含 version.py）+ 17 个离线套件一键全跑（不碰真机）
pwsh -NoProfile -File .\run_all_tests.ps1 -Live   # 真机回归：只跑 tests\live\live_run.py（需独占 WorkBuddy 窗口，见操作手册 8.1）
python tests\run_demo.py          # 端到端全流程演练（示例工作区 示例_双评\）
python tests\test_edge.py         # 边界测试 12 项
python tests\test_bridge_v2.py    # bridge v2 离线测试 16 项（用临时报告箱，不碰真实环境）
python tests\test_revise_offline.py  # 中途改目标（abort/revise）离线测试 14 项
python tests\test_v3_offline.py      # v3 离线测试 36 项（结构化回复判定、push 忙闲、escort 催办/验收）
python tests\test_v4_offline.py      # v4 离线测试 35 项（DONE 指纹、退回等待、blocked、报告隔离、进度播报、卡住检测、验收摘要、串行队列）
python tests\test_v4_1_offline.py    # v4.1–v4.6 离线测试 76 项（审计 P0+P1 + 复审 N-1~N-4 + Gate1+2 + 状态锁/原子归档等）
python tests\test_wb_chat_offline.py # wb_chat 多会话安全闸 14 项
python tests\test_guard_fix.py       # 守护与 5.14.3 拉起修复 21 项（含默认不杀 + junction realpath）
python tests\test_atomic_gate.py     # v6.0 会话归属原子闸 + switch 三缺陷 38 项
python tests\test_dab_chat_model.py  # v6.0 dab --chat/--model/被切窗/模型落 state 25 项
python tests\test_model_switch.py    # v6.0 P1-9 模型选择 42 项
python tests\test_version_report.py  # v6.0 P1-4 版本收敛 + P1-8 报告口校验
python tests\test_v6_batch2.py      # v6.0 第二批 P1-1/1-2/1-3/1-5/1-6/1-7 离线测试 81 项
python tests\live\live_run.py      # 真机回归（默认跳过 @manual；需 LIVE_CHAT_KEYWORD 等，见操作手册 8.1）
```

会用模拟智能体把「派单 → 干跑敲门 → 交卷 → 验收 → 归档 → 比对 → 失败退回 → 修好复验」全部跑通。`run_demo.py` 会重建 `示例_双评\`。

---

## 五、v2：双向通道（事件推送 + 主动报告 + 启动守护）——2026-12-27 实测通过

### 5.1 事件推送 `watch`：它一有动静豆包马上知道

```powershell
# 盯 10 分钟，有事件就在控制台逐行打印，同时存成 jsonl
python bridge.py watch --duration 600 --interval 1.2 --out tests\events.jsonl
```

事件四类（每行一个 JSON，字段固定：`ts` `kind` `agent` `busy` `len` `tail` 或 `task` `pct` `text`）：

| kind | 什么时候出 | 说明 |
|---|---|---|
| `progress` | 页面文字变了 | 按 2 秒节流；带 `busy` 表示此刻是否在生成（WorkBuddy 看"停止"按钮 aria-label） |
| `reply_done` | 由"在生成"或"文字在变"转为安静 ≥1.5 秒，且当前不 busy | **一轮回复结束**；同一轮末尾界面小变化（建议按钮出现等）可能再补一条，只是噪声，以文字为准 |
| `report` | 报告箱 `report.jsonl` 新增一行，或 `报告箱\` 里出现新 `.md/.txt` | 智能体主动上报（见 5.2） |

实测样本（`tests/watch_events_live2.jsonl`）：给 WorkBuddy 发一句"写 80 字介绍唐代诗歌成就"→ `progress(busy=False)` → `progress(busy=True)`×2 → `progress(busy=False)` → `reply_done`。Loomy 同样拿到 `progress`×4 → `reply_done`。

### 5.2 主动报告口：它们在干活时也能主动告诉豆包

两条路，任选其一，豆包这边 `watch` 都会作为 `report` 事件收到：

1. **写文件（最稳，任何有文件权限的智能体都能做）**：往 `报告箱\report.jsonl` **追加**一行 JSON（UTF-8）：
   ```json
   {"agent": "workbuddy", "task": "T20261227-RPT", "pct": 60, "text": "WorkBuddy 主动报告测试"}
   ```
   字段：`agent`（固定 `workbuddy`；已剔除 Loomy）、`task`（任务号，可留空）、`pct`（0-100 整数，可留空）、`text`（一句话）。也支持在 `报告箱\` 里新写一个 `.md/.txt` 文件（整份内容当一条报告）。
2. **HTTP（有脚本能力的智能体）**：先开服务 `python bridge.py serve --port 18765 --ws <工作区>`（后台跑；**v4.8 起带 ws 的上报必须先用 `--ws`/`--root` 接管该工作区，否则 403**；不带 ws 的旧示例仍写全局旧箱），再
   ```powershell
   Invoke-RestMethod -Method Post -Uri http://127.0.0.1:18765/report -ContentType "application/json; charset=utf-8" -Body '{"agent":"workbuddy","task":"T20261227-HTTP","pct":40,"text":"HTTP 主动报告测试"}'
   Invoke-RestMethod "http://127.0.0.1:18765/reports?n=20"
   Invoke-RestMethod "http://127.0.0.1:18765/health"
   ```
   `POST /report` 返回 `{"ok":true,"received":{...补齐 ts...}}`；`GET /reports?n=` 按时间倒序返回最近 N 条；`GET /health` 返回 `{"ok":true,"reports":"<report.jsonl 路径>"}`。

**怎么让智能体主动报**：`dab.py send` 生成的任务卡第四节已经写了报告口说明（含报告箱绝对路径、JSON 格式、`pct` 含义、HTTP 地址），派工单第 4 条也提了一句"进度可选上报"。演练过的真实指令：

> 请在 `报告箱\report.jsonl` 末尾追加一行 JSON：`{"agent":"workbuddy","task":"T20261227-RPT","pct":60,"text":"WorkBuddy 主动报告测试"}`，完成后只回复：已报告

WorkBuddy 36 秒完成写入并回复"已报告"，`watch` 在 16:46:27 抓到 `report agent=workbuddy task=T20261227-RPT pct=60`。

> 提醒：报告只是**进度提示**，不是验收依据——完成与否仍以 DONE 文件 + `dab verify` 为准。

### 5.3 发完等回复 `ask`

```powershell
python bridge.py ask workbuddy "只回复：收到-事件测试" --timeout 60
python bridge.py ask workbuddy "用一句话总结这段文字：……" --timeout 120
```

发完不等你催，内部等到 `reply_done` 就返回，并打印页面尾巴。实测：WorkBuddy 5 秒返回；`--timeout` 内没答完返回码 2。适合"敲门前确认它收到"的短确认，长任务仍走 `dab.py wait`。

### 5.4 启动守护 `guard` + 开机自启 `autostart`

- `python bridge.py guard`：巡检一次，WorkBuddy 掉线就拉起，打印 `[guard] workbuddy: 在线 …` 或 `[guard] workbuddy: 已拉起 …`（已剔除 Loomy，只巡 workbuddy 一个通道）。
- **WorkBuddy 5.14.3 自动拉起说明（5.14.3 实测）**：旧版打包态会剥掉命令行 `--remote-debugging-port`，仅设 `WORKBUDDY_REMOTE_DEBUGGING_PORT` 也不生效；`_launch_env` 会自动同时注入 **`NODE_ENV=development` + `WORKBUDDY_REMOTE_DEBUGGING_PORT=9223`**，拉起后 9223 正常监听。**v6.0 起 `ensure_agent` 默认 `relaunch=False`**：仅 `bridge.py guard` 与 `bridge.py status --repair` 显式传入 `relaunch=True` 才会拉起，普通 `status`/`push --live`/`wb_chat` 不会杀进程重启。自定义安装位置可用 `DAB_WORKBUDDY_EXE` 指定 exe。若 WorkBuddy 停在登录页，`status` 会报 `stage=login`，登录后自动恢复可用。
- 路径规范化：`bridge._norm_ws` 与 `dab.ws_root` 均用真实路径（解析 junction / 符号链接），因此 `C:\Users\…\DoubaoWork`（junction）与解析后的 `E:\…` 在报告箱匹配、HTTP `serve --ws` 接管校验中视为同一工作区，不会误报 403。
- `python bridge.py guard --watch --interval 20`：常驻，每 20 秒巡一次，《双智能体协同\guard.log》只在状态变化时记一行（带时间戳）。
- **已装开机自启**（2026-12-27）：`C:\Users\Administrator\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\双智能体后台通道守护.cmd`
  ```bat
  @echo off
  "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\pythonw.exe" "...\双智能体协同\bridge.py" guard --watch --interval 20
  ```
  文件为 GBK（系统 ACP=936）、pythonw 无窗口运行（实测 `pythonw bridge.py guard --watch` 存活且写 guard.log，退出码 0）。
  - 卸载：`& "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe" bridge.py autostart uninstall`
  - 状态：`python bridge.py autostart status`
  - 注意：只有登录这个 Windows 用户后才会执行（启动文件夹本就如此）；如果两个 agent 要**开机免登录**跑，得改用任务计划程序（未做）。

### 5.5 v2 实测记录（2026-12-27）

| 项目 | 结果 |
|---|---|
| `py_compile dab.py bridge.py` | 通过 |
| `tests/test_bridge_v2.py` | 16 通过 / 0 失败 |
| `tests/run_demo.py` | 全部演练通过（示例工作区重建成功） |
| `tests/test_edge.py` | 12/12 通过 |
| `watch` 真实事件（Loomy） | `progress`×4 + `reply_done`（16:43:08） |
| `watch` 真实事件（WorkBuddy） | `progress(busy=True)`×2 + `reply_done`（16:44），修正 busy 判定后复测通过 |
| `ask` Loomy / WorkBuddy | 9 秒 / 5 秒返回回复完成 |
| HTTP `POST /report` → `watch` | 收到 `report agent=loomy task=T20261227-HTTP pct=40`（16:45:36） |
| 真实智能体写报告箱 → `watch` | WorkBuddy 写 `report.jsonl` 成功，抓到 `report agent=workbuddy task=T20261227-RPT pct=60`（16:46:27） |
| `guard` 停 Loomy 后拉起 | "已拉起" → `check` 返回 ready |
| `autostart install` + pythonw 实跑 | 启动项 .cmd 已生成；pythonw 跑 `guard --watch` 存活、`guard.log` 正常写入（随后手动结束了该测试进程） |

### 5.6 中途改目标：立即终止 + 重新发布（2026-12-27 实测）

对方**任务已经开始**、要马上换目标时，按这个顺序；最省事是一条命令：

```powershell
# 一条命令：作废旧任务 → 建新卡（写明原任务作废）→ 中断对方当前生成 → 推送新派工单
python dab.py revise $ws T20261227-001 --brief 新说明.md --title "新任务标题" --reason "老师说目标变了" --live
```

拆开就是 4 步、每步都能单独用：

| 步 | 命令 | 作用 / 实测 |
|---|---|---|
| 1 立即停手 | `python bridge.py stop workbuddy` | 点页面“停止/停止生成”按钮，确认 busy=False 且文字不再变才返回。实测 WorkBuddy 3.9–5.0 秒停下 |
| 2 作废旧任务 | `python dab.py abort $ws T… --reason "…"` | 旧任务状态→已作废（不重派）；写 `tasks/<tid>_作废通知.md`；`verify` 旧号直接拒绝（rc=1）、`wait` 旧号立刻返回不空等 |
| 3 发新卡 | `python dab.py revise $ws T… --brief 新说明.md --title "…" --reason "…"` | 一步完成 2+3：新卡开头写【任务变更】原任务作废，新派工单首行写【任务变更·立即停手】，状态里记 `replaces/replaced_by` 互指 |
| 4 停+推 | 在 `revise` 上加 `--stop`（只停不推）或 `--live`（停+推） | `--live` 会先 `bridge.stop_agent` 再 `dab push --live`；也可 `bridge.py interrupt <agent> "【任务变更】…"` 一条发新指令 |

**实测全过程（WorkBuddy）**：临时工作区 `tests\_临时_改派测试` → 派旧任务 T20261227-001 并 `push --live`（3 秒后 busy=True，正在写 2500 字长文）→ 执行 `dab.py revise … --live --reason "老师说任务目标变了"`：
- `[revise]` 已作废 T20261227-001 → 新任务 T20261227-002
- `[stop] WorkBuddy：已停止（按钮「停止」，用时 5.0 秒）`
- `[push]` 新派工单发送成功（首行【任务变更·立即停手】）
- WorkBuddy 窗口记录：旧任务显示「已取消 8s / 用户已取消」→ 收到新派工单 → **40 秒完成新任务**，回复“已按新任务卡 T20261227-002 完成改派，旧任务未产出任何文件”，outbox 写出 `T20261227-002_old.csv` + `T20261227-002_DONE.json`
- `dab.py verify`：旧任务 → “已作废，不再验收；请验收替代任务 T20261227-002”（rc=1）；新任务 → 通过（rc=0）；`status` 看板一目了然

**bridge.py interrupt 实测**：WorkBuddy 长文生成中 `interrupt_and_send` 3.9 秒停下并发出新指令，5.4 秒后回复“新指令已收到”；Loomy 3.0 秒停下，9.2 秒后回复“新指令已收到”。

**注意**：① 点停止停的是对方当前这一轮生成/工具调用；如果对方已经把工作交给它自己的远端任务（比如 Loomy 任务列表里已新建的任务），是否会随之撤销**未实测**，需另外看一眼；② 旧任务已写到 outbox 的半成品文件不要手工混用，新任务用新任务号的新文件名（revise 默认沿用旧后缀但前缀是新任务号）；③ WorkBuddy 的 `stop` 如果点得太早（刚发出去、页面还没开始流式输出）可能不生效——`stop_agent` 只在 busy 稳定为 False 后才报成功，失败会明说“点了停止按钮但 N 秒后仍在生成”，重试一次即可（复测通过）。

**已知小噪声/边界**：① 一轮回复结束后可能再出几条 `progress(busy=False)` + `reply_done`（建议区/界面重新渲染造成），看内容判断即可；② `serve` 是前台阻塞进程，需要常驻就自己挂后台或用任务计划；③ `autostart` 写入启动文件夹不能用沙箱 python，要用 Python312 的 python。

---

## 六、测试用过的消息（对两个 agent 说过的测试话，方便区分）

- Loomy：「后台通道测试的接收确认」「Cua Driver后台通道对比测试确认」「只回复：收到-事件测试」等
- WorkBuddy：「只回复：收到-事件测试」「宋代科技成就」「唐代诗歌成就」「【后台通道事件测试2】写 80 字介绍唐代诗歌成就」「【后台通道报告测试】往报告箱追加一行 JSON」等

这些只是通道联调，不代表正式任务。正式任务请按 `dab.py` 的任务卡流程走。

v3 联调时对 WorkBuddy 说过的测试话（同样都在**任务专用新会话**里）：`请只回复：结构化解析成功2`、`请只回复两个字：好的（不要写文件，不要调用工具）`、`请用大约 800 字，分五点介绍中国二十四节气的由来…`（测 push 忙闲）。另外 `escort` 的两次实测里，WorkBuddy 按新任务卡自己写了报告箱记录（pct=0 开工 / pct=100 完成），并写出 `T20261227-001_out.csv` + `T20261227-001_DONE.json`（都在 `tests\_临时_护航测试\` 与 `tests\_临时_护航催办测试\` 里，属测试产物）。

---

## 七、v3：任务专用会话 + 结构化回复 + 自动护航闭环（2026-12-27 实测）

### 7.1 为什么改三处

| 卡点 | v2 的做法 | v3 的做法 |
|---|---|---|
| 单会话上下文污染：几个任务都堆在 WorkBuddy 一个对话里，旧任务的口径会串进新任务 | 只能手工点“新建任务” | `bridge.py newchat workbuddy`：一键开空对话，实测 0.8 秒返回“已新建空对话（输入框可用）”；旧对话仍留在侧栏“最近”里 |
| 读回复靠“页面尾巴 400 字”启发式：历史消息、建议按钮、侧栏变化混在一起，`reply_done` 还会重复报 | `read_state` 的 `tail`/`len` | WorkBuddy 走 `WB_OBSERVE` 结构化观测：只取**最后一张助手回复卡片**（`.cr-frame--left` 且含 `.cr-agent`）的 `id/status/title/正文`，`reply` 命令/`ask`/`watch`/`wait` 都用它 |
| 验收靠轮询：对方回复完了没交文件，豆包不知道；交卷了还要人守着 `wait` | `dab.py wait --auto` 等文件 | `dab.py escort`：每轮回复一结束就查 DONE → 有就自动验收+归档，没有就**自动催办**（带产物绝对路径）；任务卡第四节改成“开工必须先报 pct=0” |
| 对方正在生成时硬塞新派工单，消息会插进正在跑的对话 | 直接发 | `push --live` 先查对方忙闲：忙就拒发、rc=3，并提示“先 stop 或等它跑完；确要硬塞加 --force” |

### 7.2 `newchat`：任务专用会话

```powershell
python bridge.py newchat workbuddy     # 点“新建任务”→ 等对话清空且输入框可用 → 返回
python bridge.py status                # 仍显示 ready（输入框可用，权限仍是“允许完全访问”，模型不变）
```

建议每个新任务流程前先跑一次 `newchat`（已剔除 Loomy，不再有免新建会话的执行方）。

### 7.3 `reply`：WorkBuddy 结构化回复

```powershell
python bridge.py reply workbuddy
# [reply] workbuddy busy=False ready=True id=01a2b6cb-843 status=complete title=已完成 5s time=17:18
# —— 最后一条回复正文 ——
# 结构化解析成功2
```

结构（WorkBuddy 回复卡片的两种形态都已兼容）：

- **带过程/工具**：`section.cr-collapse` 里的 `.cr-collapse__title`（如“已完成 40s”）+ `.cr-text-block`（正文）→ 判定完成看标题
- **直接回答**：`.cr-agent__completion-status`（如“已完成 11s”）+ `[data-assistant-content="true"]` 里的 `.cr-markdown` → 判定完成看标题

**两个必须记住的坑（都在真机上踩过并修掉）**：

1. **合成占位卡片**：消息刚发出去，页面会先冒一张 `data-cr-frame-id="cr-synthetic-pending-assistant"` 的卡片，`data-status=complete` 但没有任何内容。不把它过滤掉，`wait_reply` 会立刻返回“正文 0 字”。现在 `WB_OBSERVE` 过滤 `id` 以 `cr-synthetic` 开头、或没有 `.cr-agent` 的 frame。
2. **流式生成期间 `data-status` 已经是 `"complete"`**，没有标题（标题是“深度思考中”）。所以“这一轮回复结束”的判定是：`busy==False` **且** 最后一张卡片标题以 `已完成 / 已取消 / 已停止 / 失败 / 出错` 开头（或 `status ∈ cancelled/canceled/error/failed/stopped`）——见 `bridge.wb_reply_ready`。

修好后 `watch` 实测（`tests/watch_v3_test2.jsonl`）：`ask` 期间只出 4 条事件——旧卡片的 progress、`progress(busy=True, title=深度思考中)`、`progress(busy=False, title=已完成 4s, textLen=56)`、`reply_done(已完成 4s, 56 字)`；之后 12 秒没有重复的 `reply_done`（v2 时代会反复报）。

### 7.4 `escort`：自动护航闭环（联动核心）

```powershell
# 派单、推单之后，让 escort 守着：最多 30 分钟，每 2 秒看一次，最多催 2 次
python dab.py push   $ws T20261227-001 --live
python dab.py escort $ws T20261227-001 --timeout 1800 --interval 2 --max-nudges 2
```

它每轮做三件事：

1. `_sync` 看工作区文件：出现 `DONE.json` → 自动 `verify`；通过就 `collect` 归档 → **rc=0**；不过就自动发【退回待返工】催对方按退回单改（计入催办次数）。
2. 没有 DONE 时读 WorkBuddy 状态：`bridge.get_state('workbuddy')` → 出现**新的**回复卡片（id 不同于开跑时那张）且 `wb_reply_ready` → 再 `_sync` 一次，仍无 DONE → 发【催办】消息（里面写明结果文件、DONE 的绝对路径，并要求“卡住就把 DONE 的 status 写成 blocked，notes 写清缺什么”），`nudges += 1`。
3. 催办次数用完仍没看到 DONE → **rc=4**（人工介入）；超过 `--timeout` → **rc=2**；任务已作废或已归档 → 直接 rc=0 退出。

**真机实测 1（正常路径，`tests\_临时_护航测试`，T20261227-001）**：`newchat` 开新会话 → `send --to workbuddy --columns "密号,得分" --key 密号 --min-rows 3 --out out.csv` → `push --live` → `escort --timeout 200`：

```
[escort] 护航 T20261227-001 → WorkBuddy：起始回复卡片 id=无；每 2.0 秒看一次，最长 200 秒，最多催办 2 次
[escort] 看到 DONE 文件 → 开始验收 T20261227-001
  [通过] 结果文件 T20261227-001_out.csv：3 行数据，表头齐全，主键「密号」唯一性已查
  [通过] 进度报告：收到 1 条（最后 pct=0：开工：读取任务卡后按表头写出3行成绩CSV并写DONE文件）
[collect] 已归档 workbuddy__T20261227-001_out.csv（38 字节，sha256 bc0400fea77fb34c…）
[escort] T20261227-001 验收通过并已归档      ← rc=0
```

**真机实测 2（催办路径，`tests\_临时_护航催办测试`，T20261227-001）**：只给 escort 开了任务，没有推派工单；开跑后用 `bridge.py send workbuddy "请只回复两个字：好的（不要写文件，不要调用工具）"` 让它回了一轮废话：

```
[escort] 护航 T20261227-001 → WorkBuddy：起始回复卡片 id=01a2b6cd-ed8b-…
[escort] WorkBuddy 新回复结束（已完成 8s，2 字）：'好的'
[escort] 没看到任务产物 → 已发催办（第 1/2 次）：成功 — WorkBuddy 已发送（输入框已清空）
[escort] 看到 DONE 文件 → 开始验收 T20261227-001
  [通过] 结果文件 T20261227-001_out.csv：3 行数据，表头齐全，主键「密号」唯一性已查
  [通过] 进度报告：收到 2 条（最后 pct=100：完成：CSV(3行)与DONE已落盘并校验通过）
[escort] T20261227-001 验收通过并已归档      ← rc=0
```

也就是说：对方回了一句没交文件 → escort 自己催办 → WorkBuddy 收到【催办】后按路径补写 CSV+DONE、报了 pct=100 → escort 验收归档，全程没人守着。

**实测 3（push 忙闲拒发）**：先让 WorkBuddy 写 800 字长文（busy=True），0.8 秒后跑 `dab.py push $ws2 T20261227-002 --live` → 打印 `[push] 对方正在生成中（busy=True），这条派工单没有发出…`，**rc=3**，确实没有发出；之后 `bridge.py reply workbuddy` 看到它把长文写完了（未受影响）。`--force` 只做了离线打桩验证（force=True 时绕过忙检并发出 1 条），真机没硬塞。

### 7.5 任务卡的变化（v3）

- 第四节标题改为「进度报告（开工必须先报一条；豆包靠它确认你真的开工了）」：**开工第一件事就报 pct=0**，两种方式任选：往报告箱追加一行 JSON，或运行 `python "<工具包>\bridge.py" report workbuddy "开工：…" --task <tid> --pct 0`（HTTP 地址也写了）。
- 派工单第 4 条同步改成“开工先报一条”。
- 实测有效：两次 escort 实测里 WorkBuddy 都在开工时主动写了 pct=0（第一次还补了 pct=100“完成”），`verify` 会把本任务的报告条数和最后一条打出来——**报告只是进度提示，验收仍以 DONE + 文件为准**。

### 7.6 v3 实测记录（2026-12-27）

| 项目 | 结果 |
|---|---|
| 备份 | v2.1 四文件已备份到 `C:\Users\Administrator\DoubaoWork\tools\backup_v2_1_20261227\*.bak`（改前快照） |
| `py_compile dab.py bridge.py` | 通过 |
| `tests/test_v3_offline.py` | **35 通过 / 0 失败**（A bridge 纯函数 17、B 模板+报告过滤 4、C push 5、D escort 9） |
| 旧回归 | `test_revise_offline.py` 14/14、`run_demo.py` 全过、`test_edge.py` 12/12 |
| `newchat workbuddy`（真机） | 0.8 秒返回“已新建空对话（输入框可用）”；点后 1 秒内对话项=0、输入框仍在、权限仍“允许完全访问”、模型不变 |
| `reply workbuddy`（真机） | 结构化读到 id/status/title/time/正文：“结构化解析成功2” |
| `ask` + `watch` v3（真机） | 4 条事件即收敛，12 秒无重复 `reply_done`（`tests/watch_v3_test2.jsonl`） |
| `escort` 正常路径（真机） | 自动看到 DONE → 验收通过 → 归档，rc=0；并看到 WorkBuddy 主动写的 pct=0 开工报告 |
| `escort` 催办路径（真机） | 新回复“好的”无产物 → 发【催办】第 1/2 次 → WorkBuddy 补写 CSV+DONE（pct=100）→ 验收归档，rc=0 |
| `push --live` 遇忙（真机） | 拒发 + rc=3，WorkBuddy 原任务未受影响 |
| `push --force`、`escort` 的“退回→退还催办”分支 | 仅离线打桩/代码审阅，未做真机验证 |

### 7.7 局限与注意

- `escort` 与 `newchat` **只支持 WorkBuddy**（已剔除 Loomy）。
- `escort` 判定“新回复”靠卡片 `id` 变化；如果用户在 WorkBuddy 窗口里手动发了消息并收到回复，也会被当成“新回复”检查一次 → 没 DONE 就会催办（属预期，但会消耗催办次数）。
- 被用户手动取消的回复（标题“已取消”）也算 `ready`，同样会触发一次检查。
- `escort` 是前台阻塞进程（自己开一个 PowerShell 窗口跑）；要同时护航多个任务就每个任务开一个，或先用 `newchat` 让任务分属不同会话。
- 测试副作用：本轮 WorkBuddy 当前对话里留下了几条测试消息（“回复解析测试”“回复解析测试2”“事件测试v3”“护航测试·正常交卷”“好的”→【催办】等）；Loomy 本轮没有动过。要干净上下文就再跑一次 `newchat workbuddy`。

---

## 八、v4：修退回死循环 + blocked 升级 + 护航增强 + 串行任务队列（2026-12-27 实测）

### 8.1 修掉的两个 P0 缺陷（先离线复现，再修）

| 缺陷 | 根因 | v4 修法 | 验证 |
|---|---|---|---|
| **退回分支死循环**：escort 判不合格 → 发退回催办 → 下一轮又立刻把同一份旧 DONE 当“新交卷”去验收 → 再退回…（催办次数很快被烧光） | v3 `_sync` 只要状态是“已退回”且盘上有 DONE 文件就升格成“待验收”，不管这份 DONE 是不是刚被退回过的那份。离线复现：3 秒内 verify 178 次、attempts=178、退回催办 0 条 | `verify` 退回时把当前 DONE 文件的指纹（`大小:mtime_ns:sha256前16`）记进 state 的 `returned_done_sig`；`_sync` 在“已退回”状态**只有指纹变了才升格**。验收通过时清掉该字段 | 离线：不合格产物 + escort → attempts=1、验收 2 次（第 2 次在对方重写 DONE 之后）、rc=0。真机：见 8.4 退回闭环 |
| **blocked 被当普通不合格无限催**：对方明确报“做不了/缺输入”，escort 仍一遍遍催返工 | v3 verify 不区分 DONE 的 `status`，blocked 只在问题清单里多一行，然后照常走退回催办 | `verify` 识别 `status=blocked`：问题写「对方报告无法完成（blocked）：…」、保存 `blocked_notes`，并提示“escort 不会催它返工，会直接升级”。escort 看到 blocked → 打印「已升级，请人工介入」→ **return 5**，一个消息都不发、不消耗催办次数。`run` 队列遇 5 立即暂停并返回 5 | 离线 G + 真机-lite：0.8 秒返回 5，WorkBuddy 未被打扰 |
| （附带）**报告箱串台**：新工作区 verify 读到别的工作区的进度报告 | 报告箱是工具包目录下全局一份，而各工作区任务号都从 `T…-001` 起，只按任务号过滤必然串 | `bridge.py report/reports` 加 `--ws <工作区>`；`dab.py` 任务卡/派工单/wait 全部改写 `<ws>\报告箱\report.jsonl`（带 `ws` 字段）；`verify`/`escort` 只读本工作区报告箱；`--ws` 缺省仍读写旧全局箱（legacy 兼容，但 v4 工作区不再计入） | 离线 D；真机：退回闭环与队列实测里 WorkBuddy 写的报告都落进了各自工作区 `报告箱\report.jsonl`，互不串台 |

### 8.2 护航增强（`dab.py escort`）

新参数：`--stuck-sec 300`（卡住阈值秒，0=关闭）、`--auto-stop`（疑似卡住时自动停手并给它发【续跑】）。

- **进度播报**：escort 开跑时记下本工作区报告箱已有的条数（只播报新写的）；之后每轮读新行逐条打印 `[escort] [进度] pct=60 :: 正在写第 3 份…`。对方边干边报，豆包边护航边“转播”。
- **卡住检测**：`bridge.get_state` 报 `busy=True`，且指纹 `(卡片id, status, title, 正文长度, 页面字数)` 持续 `--stuck-sec` 秒一字未变 → 打印一次 `⚠ 疑似卡住…`。不加 `--auto-stop` 只告警不动手；加了则 `bridge.stop_agent` 停手、计一次催办并给它发【续跑】消息（告诉它任务号、任务卡、产物路径、做到哪了报 pct 接着干）。之后若它回复了新卡片，不会再多发一次催办。
- **超时/截止提醒**：跑到 `--timeout` 的 80% 时提醒一次，到 DONE 文件里写的截止时间时再提醒一次（各一次）。
- **验收摘要**：`collect` 在 `shared/<tid>/` 里多写一份 `验收摘要.md`——标题、执行方、截止、归档时间、attempts、产出文件+sha256、进度报告轨迹、最近 12 条事件轨迹。给人看/留痕用，不用翻 audit.jsonl。

**真机采样发现（决定阈值怎么设）**：对 WorkBuddy 让它写一篇约 1200 字说明文并每 0.5 秒采样页面，前 **75 秒以上**是 `busy=True、frames=0、last=None、页面字数≈567` 完全不动（它在排队/深度思考，界面没有任何变化）；之后才出现“深度思考中”卡片，3 秒后变“深度思考”（正文 8 字），再过 3 秒直接完成（正文 1178 字，标题“已完成 1m57s”）。所以：卡住检测默认 300 秒只是保守的**告警**阈值，长思考任务可能超过 300 秒无变化 → 深度任务建议 `--stuck-sec 600` 或 `0` 关掉；`--auto-stop` 更适合“明摆着卡死”的场景，常态护航先只用告警。

### 8.3 串行任务队列 `dab.py run`

```powershell
python dab.py run $ws                         # 把工作区里所有未归档的 WorkBuddy 任务按任务号一个个跑
python dab.py run $ws --tasks "T20261227-001,T20261227-002" --timeout 600 --max-nudges 2 --auto-stop
```

每个任务：`newchat`（默认开，`--no-newchat` 关）→ `push --live`（对方正忙就每 2 秒等一次，最长 `--idle-wait` 300 秒）→ `escort`。escort rc=0 → 下一个；遇 5（blocked）/4（催尽）/2（超时）/3 等 → 队列暂停并返回该码；已归档/已作废/非 WorkBuddy 的任务自动跳过。输出同时写到 `<ws>\logs\run_<YYYYMMDD>.log`，结尾一行 `===== [run] 结束：完成 k/n（…）；未完成：…；退出码 x =====`。

**真机实测（`tests\_临时_v4队列测试`，2 个任务）**：T20261227-001「队列1·成绩A班」(3 行)、T20261227-002「队列2·成绩B班」(4 行)，`run` 默认参数，17:49:37 开跑、17:51:2x 结束，全程约 1 分 50 秒：
```
[run] (1/2) T20261227-001 「队列1·成绩A班」→ newchat → push → escort
[escort] [进度] pct=0 :: 开工：把A班3条成绩写成CSV并写DONE文件
[验收] 通过（3 行，表头齐全，主键唯一）→ collect（验收摘要.md）→ [run] T20261227-001 完成（1/2）
[run] (2/2) T20261227-002 「队列2·成绩B班」→ 新建任务会话：成功（0.9 秒）→ push
[escort] [进度] pct=0 :: 开工：按任务卡写入 B 班 4 条成绩的 CSV 结果文件并生成 DONE 标记
[验收] 通过（4 行）→ collect → [run] T20261227-002 完成（2/2）
===== [run] 结束：完成 2/2（T20261227-001, T20261227-002）；未完成：无；退出码 0 =====
```
两任务的进度报告都落在 `tests\_临时_v4队列测试\报告箱\report.jsonl`（本工作区 2 条，没有混入旧全局箱）。

### 8.4 v4 真机实测记录（2026-12-27）

| 项目 | 结果 |
|---|---|
| 备份 | v3 五文件已备份到 `C:\Users\Administrator\DoubaoWork\tools\backup_v3_20261227\*.bak` |
| 离线测试 | `test_v4_offline.py` **35/35**；`test_v3_offline.py` 36/36；其余旧回归全过；`py_compile` 通过 |
| **退回闭环真机**（`tests\_临时_v4护航退回测试`） | 17:47:29 派 T20261227-001 + 模拟一份不合格首版（表头 `密号,分数`）+ DONE ok → 17:47:35 escort 首验不过（表头缺「得分」）→ 写 `tasks\T20261227-001_退回单_1.md` + 发【退回待返工】（含退回单与任务卡路径）第 1/3 次，发送成功；**此处真机暴露一个 v4 新缺陷**：退回后等待对方返工期间，循环里 `base_id` 未赋值 → `UnboundLocalError` 崩掉（离线用例当时只覆盖了“退回后立刻改好”的路径）。已修（`base_id` 预置空串）并补离线用例 B2（退回后对方 busy 一会儿才重写 DONE）。17:48:05 WorkBuddy 按退回单改好：CSV 表头改为 `密号,得分`（3 行）、重写 DONE（notes「按退回单第1次修改…」）、并往**本工作区**报告箱写 pct=0 与 pct=100 两条；17:49:26 重跑 escort → 识别到 DONE 指纹已变 → 验收通过（进度报告 2 条）→ collect → `验收摘要.md` → **rc=0，attempts=1** |
| **串行队列真机**（`tests\_临时_v4队列测试`） | 2/2 collected，rc=0，约 1 分 50 秒；两任务各播报 1 条 `[进度] pct=0`；`newchat` 0.9 秒；日志 `logs\run_20261227.log` 完整 |
| **blocked 真机-lite**（`tests\_临时_v4blocked测试`） | 合法 CSV + DONE `status=blocked` → escort 0.8 秒返回 **5**，打印升级提示，没给 WorkBuddy 发任何消息（事后 `reply` 仍是上一轮回复） |
| 卡住检测 / `--auto-stop` / 超时提醒 / 截止提醒 / 80% 提醒 | 仅离线打桩验证；真机只做了 busy 阶段采样（见 8.2 发现） |

### 8.5 局限与注意

- `escort`、`run`、`newchat` 仍只支持 WorkBuddy（已剔除 Loomy，全部命令都只面向 WorkBuddy）。
- **退回后对方必须重写 DONE 文件**（内容或时间变了）才会被重新验收；只改产物、DONE 原样不动 → escort 不会自动再验，靠它回复完成后触发催办提醒它重写 DONE。
- `--auto-stop` 只做了离线打桩；真机若要开，建议同时把 `--stuck-sec` 调大（长思考任务 UI 可能长时间无变化）。
- 旧全局 `报告箱\report.jsonl`（v2/v3 遗留）不再被 v4 工作区的 `verify` 计入；`bridge.py reports` 不带 `--ws` 仍看旧全局箱。
- v4 真机测试副作用：WorkBuddy 对话里留了退回闭环（含【退回待返工】）与队列两任务共 3 个任务的消息；新建 3 个临时工作区 `tests\_临时_v4*`（证据，可删）。

### 8.6 v4.1：WorkBuddy 独立审计后的修复（2026-12-27）

**过程**：豆包用 `bridge.py ask workbuddy` 把 v4 四个文件 + 两个测试文件交给 WorkBuddy 独立审计（4 分 55 秒，报告 `审计\v4审计_20261227\WB审计意见_v4.md`，28KB）：**真问题 11 条（严重 2 + 一般 9）、建议 8 条**，并指出离线测试有“假通过”盲区。用户拍板先修 P0+P1+补测。

| 编号 | 问题（WB 审计） | v4.1 修法 | 验证 |
|---|---|---|---|
| S-1 严重 | 以“已交卷待验收”进入 escort 时 `base_id` 留空 → 退回后页面上的旧「已完成」卡片被当成新回复 → 发完【退回待返工】紧接着误发一条【催办】 | `cmd_escort` 入口不再按状态分支，统一先读 `get_state` 取 `base_id` 当基线 | 离线 A1/A2（A1 只发 1 条退回；A2 对方真回新卡片仍正常催办）；真机回归：`tests\_临时_v41退回回归测试` T20261227-002 以“待验收 + 旧已完成卡片 + 不 busy”进入 → 只发 1 条【退回待返工】、0 条误催 → WorkBuddy 改好表头 → 归档 rc=0（`escort2_console.txt`） |
| S-2 严重 | 非 UTF-8 结果 CSV（GBK/UTF-16）让 `verify`/`escort`/`run` 抛 `UnicodeDecodeError` 崩溃，不出退回单不落状态 | `read_csv_rows` 改读二进制：UTF-16 BOM→utf-16；否则 utf-8-sig → 失败回退 gb18030；`cmd_verify` 捕获 `(UnicodeDecodeError, csv.Error, OSError)` 转成问题项走退回单 | 离线 B：GBK、UTF-16(BOM) 真文件 verify rc=0；打桩解码失败 → rc=1 出退回单不崩 |
| G-1 | 已归档任务重跑 verify 会把 `collected` 降级回 `passed`/`returned` | `cmd_verify` 入口：`collected` 直接返回 0（打印无需重验） | 离线 C：重验与删掉 outbox 后再 verify 都保持 collected |
| G-4 | `run` 里任务被中途作废 → escort 返回 0 → 被算“完成” | `run` 在 escort rc=0 后重新 load_state，只有 `collected/passed` 才计完成，否则打印“未归档 → 不计完成，队列暂停”并返回 **6** | 离线 G：作废场景 rc=6、“完成 0/2”、第二个任务未被推送 |
| G-5 | `push` 干跑也会 `ensure_agent`，可能杀掉并重启正在干活的 WorkBuddy | 不带 `--live` 时通道不可用只提示“干跑不自动拉起”、rc=2；`--live` 才拉起 | 离线 F：干跑 ensure=0；live 才 ensure=1 并发出 |
| G-6 | `--to` 拼错不报错，`push` 时 `KeyError` 崩、任务永远卡死 | `cmd_send` 校验 `--to ∈ {workbuddy}`（已剔除 Loomy；DabError，rc=1）；`cmd_push` 遇历史坏任务给可读报错 | 离线 D |
| G-7 | `wait --auto` 自动验收不过仍返回 0 | 如实返回 `verify` 的返回码（不过=1，通过=0 并归档） | 离线 E |
| J-2 | verify 通过后没清 `returned_done_sig`（与 8.1 文档不符） | 通过时 pop 掉 | 离线 H |

**离线回归**：`test_v4_1_offline.py` 19/19、`test_v4_offline.py` 35/35、`test_v3_offline.py` 36/36、`test_revise_offline.py` 14/14、`test_bridge_v2.py` 16/16、`test_edge.py` 12/12、`run_demo.py` 全过、`py_compile` 通过（v4 系合计 54 项）。

**暂未修（WB 列为 P2 / J 建议，未在本轮范围）**：G-2（`watch` / HTTP `/reports` 仍只读全局报告箱，v4 工作区报告看不到）、G-3（报告箱读 UTF-8 不带 BOM 兼容）、G-8（state.json 非原子写/并发覆盖窗口）、G-9（blocked 无独立状态，看板仍显示已退回）、J-1/J-3/J-4/J-5/J-6/J-7 与 WB 补测表 2/3/4。README 第 9 行重复残缺已顺手清掉；“README 的 report 命令签名与实际不符”已改。

### 8.7 v4.2：WorkBuddy 复审（N-1~N-4）修复（2026-12-27）

**过程**：v4.1 修完交 WorkBuddy 复审（7 分 17 秒，`审计\v4审计_20261227\WB复审意见_v41.md`，34KB），结论“**有条件放行**”：确认 8 条主场景闭合、19 项测试无空断言、真机证据自洽；但新抓 4 条问题（N-1~N-4），用户拍板立刻修。

| 编号 | 问题（WB 复审） | v4.2 修法 | 验证（`test_v4_1_offline.py` N 段） |
|---|---|---|---|
| N-1 较严重 | verify 放行 GBK/UTF-16 后 collect 原样归档，`cmd_compare.read_map` 仍用 `utf-8-sig` 读 → 双评 compare 崩 | 抽出 `_decode_csv_bytes(raw)`（UTF-16 BOM→utf-16；否则 utf-8-sig→回退 gb18030）；`cmd_collect` 归档时非 utf-8-sig 源用 csv.reader/writer 规范化写 UTF-8，manifest 记 `source_encoding`；解不出则原样拷 | N-1：GBK + UTF-16 真文件 verify→collect 均 rc=0，归档可被 UTF-8 解码、manifest `source_encoding=gb18030`；`dab.py compare` 两归档 rc=0/4 无 Traceback/UnicodeDecodeError |
| N-2 较严重 | `wait --auto` 对已 collected 任务仍进 `cmd_collect` → 覆盖归档或 outbox 已删时 FileNotFoundError | `cmd_wait` 循环遇 `collected` 直接打印“已归档”并 return 0；`passed` 只 break 后 `--auto` 仅补 collect 不重验；`cmd_collect` 入口 `collected` 幂等返回 0（打印“无需重复归档”） | N-2：已归档 wait --auto rc=0 归档字节不变；再 collect 幂等 rc=0；删掉 outbox+DONE 后 wait --auto 仍 rc=0 无异常 |
| N-3 中 | `escort` 入口 `get_state` 失败即 return 2，DONE 已就绪的纯文件验收也被卡死 | 入口 `get_state` 异常时：若 `status == done_pending_verify` 打印“DONE 已就绪 → 先走纯文件验收”继续走循环；否则仍 return 2 | N-3：done_pending_verify + get_state 抛 TimeoutError → escort rc=0、状态 collected、输出含“纯文件验收”；N-3b：未完成状态仍 rc=2 不归档 |
| N-4 中 | 入口 `busy=True` 时流式卡片 id 被当基线，完成后同 id 不被判为新回复、不催办 | 仅当 `not busy and wb_reply_ready(ag_st)` 才取 `_wb_last_id` 作 `base_id`，否则留空（完成后判为新回复去催办） | N-4：入口 busy 同卡片 id，完成后发 1 条【催办】、输出含 `id=无` |

**补充测试**：B 段“解码彻底失败”从函数打桩改为真坏字节文件 `b"\xff\xff\xff\xff\xff"`；新增 N-5（干跑通道就绪 rc=0 不发）、N-6（run 中 escort 返回 0 但状态仍 dispatched → 不计完成 rc=6）。

**离线回归**：`test_v4_1_offline.py` 30/30、`test_v4_offline.py` 35/35、`test_v3_offline.py` 36/36、`test_revise_offline.py` 14/14、`test_bridge_v2.py` 16/16、`test_edge.py` 12/12、`run_demo.py` 全过、`py_compile` 通过。

**仍未修（WB 建议下一批）**：G-8（state.json 原子写 + 禁止旧 state 回写，WB 称“唯一会静默毁状态的数据面”，用户尚未批准）；上 Loomy 前建议先做 G-2/G-3；G-9 与 J 系留 P2。WB 受控试点 4 条护栏：只收 UTF-8 结果；不对已归档任务重跑 wait --auto；escort 在 WB 调试端口可达时跑；不依赖首轮自动催办。

### 8.8 v4.3：联合 WB 优化 —— G0（M-1/M-2）+ G-8（Gate1）+ G-9/J-3（Gate2）（2026-12-27）

**过程**：v4.2 交 WB 核验，结论“N-1~N-4 全部闭合，可放行受控试点”，并抓到 2 个残留（M-1/M-2）与 2 处断言偏弱（T-1 等），给出 Gate 清单（G0→Gate1→Gate2→Gate3→Gate4）。用户拍板本轮做 **Gate1+2**（含 G0）：G-8 + G-9/J-3。改动前备份 `tools\backup_v42_before_v43_20261227\`。

| 编号 | 问题 | v4.3 修法 | 验证（`test_v4_1_offline.py` V 段） |
|---|---|---|---|
| M-1 | `passed` 待归档窗口 outbox 被清理 → `wait --auto` 调 `collect` 抛 FileNotFoundError traceback | `cmd_collect` 归档前检查每个结果文件是否存在，缺失抛 `DabError`（可读原因+建议）；`cmd_wait --auto` 的 `passed` 分支 `try/except (DabError, OSError)` 打印“自动归档失败”并返回 2 | V1：缺失 → wait --auto rc=2、无 Traceback、状态仍 passed；直接 collect rc=1 可读报错 |
| M-2 | manifest `source_encoding` 语义混乱（utf-8 源记 `utf-8-sig`，“copied”几乎不出现）；`except Exception` 兜底过大且静默 | 源编码细分为 `utf-8 / utf-8-bom / gb18030 / utf-16 / raw-fallback`，每文件加 `converted`（是否转码为 UTF-8）；兜底只捕 `(UnicodeDecodeError, csv.Error)` 并打印告警；collect 输出与 `验收摘要.md` 标注“源编码 … 归档时已转码为 UTF-8” | V2：三种源 + UTF-16 + 坏字节 raw-fallback 全部按预期；摘要含转码标注 |
| G-8（Gate1） | `state.json` 直接覆盖写：崩溃留半截 JSON 后所有命令 traceback；`log_event`/`push` 拿旧 state 整体回写会抹掉长操作期间的 abort/revise | 新增 `_atomic_write_text`（同目录 `.tmp.<pid>` + flush + fsync + `os.replace`）；`save_state` 写前把上一版留为 `state.json.bak`；`load_state` 捕获损坏 → `DabError`「state.json 损坏或不可读…可用 state.json.bak 恢复」；`log_event` 改为重新 load 最新 state 只追加 history；`cmd_push` 通道准备（ensure_agent）后重读 state，任务已被作废则不发旧派单（rc=2）；`verify`/`collect` 落盘前重读 state，验收期间被作废/归档则放弃写回；`cmd_ack`/`cmd_collect` 自己落盘状态（不再依赖 log_event 代写） | V5~V7b：无 `.tmp` 残留且 `.bak` 可解析、半截 tmp 不影响读取；损坏 → rc=1 可读报错 + `.bak` 复制恢复；push 期间被 abort → 仍 aborted、send=0、rc=2；旧快照调 log_event 不覆盖 aborted |
| G-9 | `blocked` 落成 `returned`（看板显示退回待返工、attempts+1、wait 继续等超时、run 重跑必再撞同一任务） | `STATUS_TEXT` 加 `blocked: 已阻塞待人工`；`verify` 遇 blocked：不出退回单、不增 attempts，置 `status=blocked` + `blocked_notes` + `blocked_done_sig`，写 `tasks/<tid>_阻塞说明.md`，返回 **5**；`_sync` 只认重写后的 DONE（指纹变化）才放回待验收；`escort`（入口/循环/新回复分支）遇 blocked 直接 rc=5 零发送；`wait` 遇 blocked 立即 rc=5；`status` 显示阻塞说明 | V8：verify rc=5/状态 blocked/attempts=0/无退回单/阻塞说明存在；wait 立即 5；status 显示；同 DONE `_sync` 不复活；escort 入口 5 零发送；重写 DONE → 待验收 → verify 通过并清 blocked 字段 |
| J-3（Gate2） | run 默认队列必撞 blocked 卡死后续任务；无断点续跑；忙等每轮刷整段敲门语 | `cmd_run`：默认队列（不带 `--tasks`）自动跳过 blocked 并打印提示，显式 `--tasks` 才重试；进度写 `logs/queue_state.json`（run_id/planned/skipped_blocked/done/pending/paused_at/pause_reason/rc）；新增 `--resume` 从上次 pending 续跑；`cmd_push` 支持 `quiet=True`（run 忙等不再打印敲门语，每轮只由 run 打一行等待提示） | V9~V11：默认跳过 blocked 跑完后一个 rc=0、queue_state 字段正确；rc=4 暂停 pending=[a,b] → `--resume` 两任务完成 rc=0；一直忙时无“敲门语”刷屏、超时暂停 rc=2 |

**测试改动**：`test_v4_1_offline.py` 30→52 项（N 段加强：N-1 判 UTF-16 `source_encoding`/`converted`、compare 精确 rc=0；N-4 加 rc=2；N-5 加 ensure=0；N-6 改计数桩断言 newchat=1/send=1[WB T-1]；新增 V 段 22 项）。旧测试更新为新状态机口径：`test_v4_offline.py` C（blocked → 状态 blocked + attempts=0 + 无退回单 + 阻塞说明.md）、`test_edge.py` ⑤（blocked → rc=5）。

**离线回归**：`test_v4_1_offline.py` 52/52、`test_v4_offline.py` 35/35、`test_v3_offline.py` 36/36、`test_revise_offline.py` 14/14、`test_bridge_v2.py` 16/16、`test_edge.py` 12/12、`run_demo.py` 全过、`py_compile` 通过。

**仍未做**：Gate3 的 G-2/G-3（报告箱按 ws 进 watch/HTTP、读 BOM/UTF-16）——上 Loomy 前必做；Gate4 的 J-4（push 忙闲查询失败默认拒发）；此外 J-1/J-5/J-6/J-7 与 WB 建议 3/4（precheck、结构化退回单、指导/插话通道、报告 stage 心跳）留待后续。

### 8.9 v4.4：WB v4.3 复审缺口补丁 —— M-3 / M-4 / P-2 / P-3 + M-1r + J-4（Gate4）（2026-12-27）

**过程**：v4.3 送 WB 复审，结论：G0/G-8/G-9/J-3 主场景闭合，可放行「WorkBuddy 小批多任务（有人值守）」；WB 另给出 4 个非阻塞缺口（M-3、M-4、P-2、P-3）、M-1r 与 Top1~Top3 建议。用户拍板本轮只做“4 缺口 + J-4”。改动前备份 `tools\backup_v43_before_v44_20261227\`。

| 编号 | 问题（WB 复审，已复现） | v4.4 修法 | 验证（`test_v4_1_offline.py` W 段） |
|---|---|---|---|
| M-3 | `verify` 通过分支落盘前重读只判 `aborted`，漏判 `collected`；并发验收+归档时会把已归档降级回 `passed` 并多写一条 history | 通过分支落盘前重读后补 `if t["status"] == "collected": 打印“已归档 → 忽略本次验收结果”; return 0`（与 problems 分支一致） | W1：注入验收计算期间被置 `collected` → 最终仍 `collected`、rc=0、history 无 `passed` |
| M-4 | `passed` 后 outbox 被换成解码不出的字节 → `collect` 走 `raw-fallback` 仍 rc=0 归档 → `compare` 读归档 `UnicodeDecodeError` traceback | `collect` 先读出并解码/转码全部结果文件，再创建 `shared/<tid>/`；解码失败直接 `raise DabError("结果文件编码无法识别，无法归档…")`，不再 `raw-fallback` 归档 | V2（改口径）：坏字节源 → rc=1 可读报错、无 Traceback、状态仍 `passed`、未建 `shared/<tid>/` |
| P-2 | `run` 计划前不 `_sync`：blocked 任务已重写合格 DONE 仍被跳过/返回 5；`done_pending_verify` 任务被重新 `newchat+push` | `cmd_run` 开头对全部任务 `_sync`，每轮开始再 `_sync` 一次；`done_pending_verify` 任务不 `newchat`、不 `push`，直接进 `escort` 验收归档；`--tasks` 显式点名同样先刷状态 | W5：blocked → 重写合格 DONE → 不先跑 status 直接 `run`：识别待验收并归档 rc=0、newchat=0、send=0；旧 `test_v4_offline` I 断言改为 newchat=0 |
| P-3 | 只剩 blocked / 空队列早退不写 `queue_state.json`：旧 qs 残留，`--resume` 误报 0 掩盖 rc=5 | 早退前也写 qs（`planned=[]、skipped_blocked、paused_at=首个 blocked、pause_reason、rc=5/0`）；`--resume` 判 `rc==5` 或 `planned空且skipped_blocked非空` → 提示有已阻塞任务并返回 5；过滤不存在的 pending 时打印忽略清单 | W6：旧 rc=0 qs + 唯一任务 blocked → run rc=5 且 qs 已更新（`skipped_blocked=[tid]`）；随后 `--resume` 返回 5 并提示人工处理 |
| M-1r | `wait --auto` 新交卷路径 verify→collect 未包 try；`collect` 的 manifest/摘要写入在 OSError try 之外；`.bak` 复制非原子 | `wait --auto` 新交卷分支 `try/except (DabError, OSError)` → 打印“自动验收/归档失败”返回 2；`collect` 产物/manifest 写入与摘要写入各自包 OSError→`DabError`；`save_state` 的 `.bak` 改“临时文件 + `os.replace`” | W2：manifest 被占成目录 → collect rc=1 可读报错、无 Traceback、状态仍 passed；W3：`wait --auto` 归档抛 `DabError` → rc=2 可读报错 |
| J-4（Gate4） | `push` 查忙闲失败（如夜间深度生成 CDP 求值超时）fail-open 照发，可能把敲门语塞进正在生成的对话 | `cmd_push` 忙闲查询异常分支默认打印“无法确认对方忙闲，已拒发…确要硬发请加 --force”并 `return 3`；`--force` 本来就跳过忙闲检查；`run` 忙等循环把 rc=3 当等待重试 | W4：`get_state` 抛错 → rc=3、send=0、含“无法确认对方忙闲/已拒发”；`force=True` → rc=0、send=1 |

**测试改动**：`test_v4_1_offline.py` 52→60 项（V2 坏字节改判“拒归档”；新增 W 段 8 项）；`test_v4_offline.py` I 段断言随 P-2 更新（DONE 已在不再 newchat/push → newchat 0 次）。

**离线回归**：`test_v4_1_offline.py` 60/60、`test_v4_offline.py` 35/35、`test_v3_offline.py` 36/36、`test_revise_offline.py` 14/14、`test_bridge_v2.py` 16/16、`test_edge.py` 12/12、`run_demo.py` 全过、`py_compile` 通过。

**仍未做（等用户拍板）**：Top1 的 P-1 跨进程状态锁（`state_lock`+`update_state`，把 `_sync/ack/abort/revise/verify/collect/log_event` 全迁进锁、多进程压力测试）；Top2 的 P-4 中断/`run.lock`/续跑去重、P-5 暂停原因；Top3/Gate3（报告箱按 ws 进 watch/HTTP、BOM/UTF-16、stage/心跳，上 Loomy 前必做）；blocked 同 DONE 幂等小项。**并发约束仍在**：同一 ws 跑 `run/escort` 时不要并发手工 `abort/revise/collect/status`。

### 8.10 v4.5：Top1 + Top2 收尾 —— P-1 状态锁 / P-4 run.lock+中断 / P-2r / M-5 / M-6 / J-4r（2026-12-27）

**过程**：WB 复核 v4.4 六项闭合、维持放行「有人值守小批」；用户拍板做 Top1+Top2 全量。备份 `tools\backup_v44_before_v45_20261227\`。

| 编号 | 问题 | v4.5 修法 | 验证（`test_v4_1_offline.py` X 段 11 项） |
|---|---|---|---|
| P-1 | 无跨进程状态锁，读-改-写丢更新（`_sync/ack/abort/revise/verify/collect/log_event` 窄窗） | `_state_lock(ws)`：`<ws>/state.json.lock`，Windows `msvcrt.locking` / 其他 `fcntl.flock`，10s 超时抛可读 `DabError`；`update_state(ws, fn)` 锁内重读→fn 改→原子写；`_sync`（拆 `_sync_one`）、`cmd_ack`、`_abort_task`（含 `cmd_abort`）、`cmd_revise` 替换关系、`cmd_verify` 退回/阻塞/通过分支、`cmd_collect` 落盘、`log_event`、`cmd_send` 登记全部迁入 | X1 多进程压力（子进程 A 30 轮 verify+collect，B 30 轮 abort+`_sync`）：state 可解析、终态 ∈ {collected, aborted}、collected 后无 passed；X1b 持锁进程占用时 0.3s 拿锁超时 → 可读报错 |
| P-4 | 无 `run.lock`、无 Ctrl-C 收尾、续跑可能重复 newchat+push | `cmd_run` 外壳：先 `O_CREAT|O_EXCL` 建 `logs/run.lock`（pid/started_at；活进程占锁打印“已有另一个 run 在跑”返回 1；pid 不存在视为过期回收；finally 核对 pid 后释放；Windows 判断进程存活用 `OpenProcess/GetExitCodeProcess`，不用会杀进程的 `os.kill(pid,0)`）；`KeyboardInterrupt` → qs 写 rc=130/paused_at=当前/`pause_reason=用户中断（Ctrl-C）` 并返回 130；续跑走 `--resume`，DONE 已写的任务由 P-2 逻辑不重推 | X2 活 pid 锁拒并发 rc=1 且不动锁；过期锁回收并释放；X3 第 2 个任务护航时注入 Ctrl-C：rc=130、qs pending/paused_at/done 正确、锁释放；随后 `--resume` rc=0 两任务归档、newchat=0/send=0 |
| M-5 | 重编码阶段 `csv.Error` 未捕获（GBK 超长字段 traceback；UTF-8 超长字段 collect rc=0 后 compare 崩） | `collect` 所有编码统一先 `csv.reader` 解析校验；`(UnicodeDecodeError, csv.Error)` → `DabError("结果文件编码/格式无法解析，无法归档：…")` | X6：GBK 与 UTF-8 的 200000 字符超长字段 → collect rc=1 可读报错、无 Traceback、状态仍 passed、不建归档目录 |
| M-6 | `collect` 写入阶段失败留 `shared/<tid>/` 半成品 | 写同盘暂存目录 `shared/.<tid>.staging.<pid>/`（产物+manifest）；锁内校验仍 passed → 写摘要进暂存 → `os.replace` 原子改名 → 置 collected；任何异常清暂存；`shared/<tid>` 已存在而 passed → 报“归档失败：归档目录已存在…” | X7：monkeypatch `shutil.copy2` 抛 OSError → 可读 `DabError`“归档失败”、无暂存残留、无 `shared/<tid>`、状态仍 passed |
| P-2r | `returned` 且 DONE 未重写时默认队列仍 newchat+push+重复退回通知 | 默认队列跳过 returned 并记 `skipped_returned`（只剩它们时 rc=2、pause_reason 注明待返工）；`--tasks` 点名 returned 不 newchat/不重推只 escort；队列 qs 增 `skipped_returned` 字段 | X4：bad DONE → verify 退回（attempts=1）→ 直接 run：rc=2、newchat=0/send=0、skipped_returned=[tid]、输出含“已退回待返工” |
| J-4r | push 查忙闲失败 rc=3 与“对方真忙”混淆，run 记“对方忙超时”、quiet 下每轮刷 2 行 | 该分支返回独立码 **8**；quiet 下不打印（由 run 统一一行）；run 对 rc 3/8 分别提示“对方忙 / 无法确认对方忙闲（CDP 异常）”，暂停原因分别写“对方忙超时 / 无法确认对方忙闲超时（CDP 异常）” | X5：run 中 get_state 抛错 → rc=2、send=0、输出含“无法确认对方忙闲（CDP 异常）”、pause_reason 为“无法确认对方忙闲超时…”且不含“对方忙超时” |

**测试改动**：`test_v4_1_offline.py` 60→71 项（V2 断言改“无法归档”；W4 J-4 改 rc=8；新增 X 段 11 项，含 P-1 多进程子进程压测与锁超时、P-4 run.lock 活锁/过期锁/Ctrl-C+--resume、P-2r、J-4r、M-5 GBK+UTF-8、M-6 写入失败清理）。

**离线回归**：`test_v4_1_offline.py` 71/71、`test_v4_offline.py` 35/35、`test_v3_offline.py` 36/36、`test_revise_offline.py` 14/14、`test_bridge_v2.py` 16/16、`test_edge.py` 12/12、`run_demo.py` 全过、`py_compile` 通过。

**仍受约束**：`run.lock` 只防同工作区并发 run；人工手工 `dab.py` 命令与 run 并发已由 P-1 锁串行化，但**同一 ws 跑 run 时仍不要手工 revise/abort**（语义上会打断任务，属预期）。Gate3（G-2/G-3 报告箱观察统一、BOM/UTF-16、stage/心跳）仍未做——**扩 Loomy 前必须完成**。

### 8.11 v4.6：WB v4.5 复核补丁 —— P-2r2 / M-7 / P-4r（2026-12-27）

**过程**：v4.5 送 WB 复核，结论：P-1/P-4/M-5/M-6/J-4r 主场景闭合，P-2r 主场景闭合；「有人值守」维持放行；「夜间无人值守」差三项小修（P-2r2、M-7、P-4r）。本轮按 WB 最小补丁清单修完，备份 `tools\backup_v44_before_v45_20261227\` 为 v4.4 基线（v4.5 起改动见本节与 8.10）。

| 编号 | 问题（WB 复现） | v4.6 修法 | 验证（`test_v4_1_offline.py` Y 段 5 项） |
|---|---|---|---|
| P-2r2 | 只剩 returned 早退时 qs `pending=[]`；对方重写 DONE 后 `--resume` 仍报“没有待续跑任务”返回 2，不验收也不归档 | `--resume` 在 `pending_prev` 为空且 `prev.skipped_returned` 非空（`prev_rc in (0,2)`）时，把 skipped_returned 当候选 tids 重新过 plan；已重写 DONE 经 `_sync` 变 done_pending_verify → 直接验收归档，未重写 → 再次 skip 并 rc=2 等返工 | X4 后续两段：未重写 `--resume` rc=2 输出“重新检查已退回任务/已退回待返工”、nc=0/send=0；重写 DONE 后 `--resume` rc=0 归档、nc=0/send=0 |
| M-7 | `cmd_send` 在锁外算 tid 且先写 `tasks/<tid>.md`/`inbox/<tid>.md` 再锁内登记；两进程抢同 tid 时后到者覆盖先到者任务卡（state 与卡不一致） | `cmd_send` 的取号+写卡/派工单+登记+save_state 整体包进一个 `with _state_lock(ws)`；`cmd_revise` 传 `_prefer_tid`（被抢则退 next_tid）并经 `_result["tid"]` 拿实际新任务号，抢号落败时锁内修正旧任务 replaced_by 并重写作废通知 | Y2：两子进程并发各 send 15 次 → 30 个不同 tid、rc 全 0、每份派工单标题与 state 一致（无覆盖） |
| P-4r | run.lock 先 O_EXCL 建空文件再写 pid，空窗口内第二个 run 会当过期锁删掉；非 Ctrl-C 异常 qs 仍 rc=None | 锁文件写入 flush+fsync；遇存在但读不出内容的锁先重读 12×0.05s 再判过期；`cmd_run` 捕非 Ctrl-C `Exception` → qs 记 `rc=1`、`pause_reason="未处理异常：…"` 后原样抛出（锁仍由 finally 释放）；`_state_lock` 超时文案去掉“删除锁文件”的误导 | Y3a：空内容 run.lock → 重读后回收、rc=0、锁释放；Y3b：`_run_body` 抛 RuntimeError → 原样抛出、qs rc=1/未处理异常、锁已释放 |

**测试改动**：`test_v4_1_offline.py` 71→76 项（X4 后补 P-2r2 两段；新增 Y 段 3 条断言组 M-7 并发 send、P-4r 空锁回收、P-4r 异常 qs）。**离线回归**：76/35/36/14/16/12 + run_demo 全过、py_compile 通过。

**放行口径（据 WB v4.5 复核意见）**：WorkBuddy 小批多任务 · 有人值守 = 放行；夜间无人值守 = WB 列出的三项最小补丁（P-2r2/M-7/P-4r）已在 v4.6 补齐并通过对应验收断言（按 WB 意见需其复核确认后正式放行）；扩 Loomy 仍以 Gate3 为硬前置。

---

### 8.12 v4.7（Gate3）：报告箱观察侧统一 + stage/心跳接入卡住检测（2026-12-27）

WB 的 Gate3 是扩 Loomy 前的最后硬前置：报告箱多工作区统一观察、统一解码、阶段/心跳进入护航卡住判断。

- **bridge.py 观察侧**：
  - 解码统一 `_decode_report_bytes / _report_lines`：UTF-16 BOM、UTF-8 BOM、普通 UTF-8 都认，坏字节替换不崩；`read_reports(n, ws="")`、`append_report(..., stage="")` 同一套。
  - `ReportWatcher(ws_list, root)`：可同时盯多个 `--ws <工作区>` 的专用报告箱（也支持 `--root <dir>` 扫 `<root>/*/报告箱/report.jsonl`）；按行数增量、初始旧行不重报、不混入全局旧箱。
  - HTTP：`GET /reports?ws=<工作区>&n=` 读指定箱；`GET /health` 返回 `{ok, reports, boxes, ws, root}`；`POST /report` 收 `stage` 字段；`serve --ws ...` / `watch --ws ...`（`--ws` 可重复）。
  - `report ... --stage <阶段>`；`format_event` 显示 `[阶段 stage]`。
- **dab.py 接入**：
  - `_task_reports` 改统一解码（UTF-8 BOM / UTF-16 / 坏字节不崩），行首 BOM 清理。
  - `escort` 卡住指纹 = 页面/卡片指纹 + 本任务报告指纹 `(条数, 最后一条 ts, pct, stage)`：**对方只要按阶段写了新报告，卡住计时立即重置**；`[进度]` 播报与卡住告警都带 `阶段=`。
  - 新增 `--report-stale-sec`（escort / run，默认 180 秒，0=关闭）：对方 busy 且页面内容**仍在变化**、但本任务报告超过该秒数没有新增 → 只打一行 `⚠ 报告停滞` 预警，**绝不触发 auto-stop**；有新报告自动复位。
  - `verify` 的通过行与 `shared/<tid>/验收摘要.md` 的进度轨迹都带 `阶段=`。
  - 任务卡第四节 / 派工单模板：要求每个阶段 `report --pct --stage --ws`（read / parse / write / verify），并注明**报告仍不是验收必需项**。
- **测试**：新增 `tests\test_gate3.py` 33 项（A 编码统一/B watcher 多箱/C HTTP 多箱/D escort 报告重置卡住+只预警不 auto-stop/E verify 与摘要 stage）；全量回归：v4.1 76、v4 35、v3 36、revise 14、bridge_v2 16、edge 12、gate3 33、run_demo 全绿。
- **放行口径**：Gate3 按 WB 验收 4 条逐项覆盖，待 WB 复核确认后正式解锁扩 Loomy。

### 8.13 v4.8（WB Top1）：HTTP 白名单 + 报告箱读写一致 + P2 批次（2026-12-27）

按 WB `WB确认_gate3.md` 的 Top1 清单收口，扩 Loomy 放量前建议项已修。

- **P1-1 HTTP 白名单**：`GET /reports?ws=` 与 `POST /report`（带 `ws` 时）用规范化路径校验 `ws` 必须命中当前接管清单 `_served_boxes()`（`--ws` 或 `--root` 展开），未接管/`..` 越权一律 **403 `{"error":"ws not served"}`**；不带 `ws` 的旧格式仍兼容（读写全局旧箱）。`n` 限幅 1..1000（HTTP 与 `read_reports` 同步限幅）。`/health` 仍返回 boxes/ws/root 绝对路径（仅本机 127.0.0.1 工具用，已在此声明）。
- **P1-2 报告箱写读一致**：`append_report` 探测已有文件 BOM → UTF-16 LE/BE 箱继续按 UTF-16 追加（不带新 BOM）、UTF-8/UTF-8 BOM 按 UTF-8 追加，末尾缺换行自动补；`ReportWatcher` 改为 `(size, sha256[:16], 行数)` 签名：纯追加只发尾部新增行，**同条数重写/UTF-16 转码/截断** → 整份重发并带 `rewritten: true`，不再静默漏报。
- **P2-1 报告停滞误报**：`escort` 增加 `prev_busy`，空闲→忙跳变时重置 `rep_since/rep_stale_warned/page_changed_flag/last_page_key`，空闲期间不累计；文案改为“本轮 busy 已 X 秒无新报告（本轮 busy 期间页面曾有变化）”。
- **P2-2 root 动态/空目录**：`ReportWatcher(root=)` 每次 poll 重扫新建工作区（新箱现有行首轮发出）；显式 `--ws/--root` 但无箱时 `boxes=[]` 不回落全局旧箱；`bridge.py watch` 不带 `--ws/--root` 的旧用法仍盯全局箱。
- **P2-3** `format_event` 人类可读行带 `ws=<basename>`（如 `【报告】workbuddy ws=wsA task=...`）。
- **P2-4** `escort` 报告箱被截断/重写：条数减少提示“报告箱被重写（条数 a→b）”并重置播报游标；同条数改写也播报“报告箱内容被改写”最新条。
- **P2-5** 测试收紧：A5 改为断言坏行前后好行字段完整、A6b/A6d 覆盖 UTF-16 与 UTF-8 BOM 实际追加、B 段补同条数改编码/改内容重写与截断、C 段补未接管与 `..` 403 及 `n` 限幅、D 段每个子用例显式设桩并补空闲→忙边界。
- **P2-6** `revise` 并发抢号落败时，`tasks/<首选号>_变更说明.md` 改名为 `<实际任务号>_变更说明.md`，不再残留首选号文件。
- **测试**：`tests\test_gate3.py` 59 项全绿；全量回归 v4.1 76、v4 35、v3 36、revise 14、bridge_v2 16、edge 12、gate3 59、run_demo 全过。

### 8.14 v4.8.1（WB v4.8 复核热修）：默认 serve 与任务卡/文档对齐（P1-3，2026-12-27）

WB 复核 `WB确认_v48.md` 结论：**P1-1、P1-2、P2-1~P2-6 全部闭合，扩 Loomy 正式放行（原两项前置解除），WorkBuddy 夜间无人值守继续放行**；另指出 1 个随版本热修的 P1-3 与 P2-7/P2-8/P2-9 观察面打磨项。本热修处理 P1-3：

- `bridge.py`：`serve_reports` 未带 `--ws/--root` 时启动打印醒目警告“未接管任何工作区…带 ws 的 HTTP 上报/查询一律 403…”；带 `ws` 的 403 响应加 `hint`（指明改 CLI `report --ws` / 直接追加文件 / 重启 serve 带 `--ws/--root`）；`/health` 增加 `ws_mode`：`scoped`（已接管）或 `legacy-global-only`（默认全局）。
- `dab.py` 任务卡第四节：明确 **首选方式 2 的命令行**；HTTP 仅可选且必须 `serve --ws <本工作区>`/`--root` 接管；HTTP 返回 403 不要重试，改用命令行或文件追加。
- `README.md`：命令表 `serve/report/reports/watch` 行同步为 v4.8 实际行为与推荐用法。
- **测试**：`test_gate3.py` 59 → 65 项（C6/C6b/C6c 默认 serve 403+hint 与 `ws_mode`，C7/C7b 文档与行为一致性，C8 启动警告）；全量回归 76/35/36/14/16/12/65 + run_demo 全绿。
- **未纳入本批（WB 列为 P2，下一迭代观察面打磨）**：P2-7 watcher “整文件重写且增行还改旧行”前缀判定与删除重建 `rewritten` 标记；P2-8 escort 全量摘要信号（含 text）与截断双提示去重；P2-9 `_ws_served` 改用 `realpath` 减少链接别名假阴性（当前 fail-closed 不构成绕过）。

---

### 8.15 守护修复：反复强杀 WorkBuddy + 弹控制台黑框（2026-12-30，用户报告）

**现象**：本机命令行黑框每隔约 1 分钟闪一下，WorkBuddy 同时反复被重启。排查（进程采样 + `guard.log`）定位到常驻守护 `bridge.py guard --watch`：旧版 WorkBuddy 5.14.x 带 `--remote-debugging-port=9223` 启动后 9223 不监听 → `guard_once` 每 20 秒判掉线 → `ensure_agent` 强杀 WorkBuddy 全部进程再重拉 → 45 秒等不到端口 → 下一轮再杀，每轮约 65 秒。

| 编号 | 缺陷 | 修法 | 验证 |
|---|---|---|---|
| GF-1 | `_kill` 对任何 agent 都跑 `powershell ... Stop-Process -Force` 杀 `^(WorkBuddy\|workbuddy)`；从 pythonw 守护（无控制台）调用未隐藏窗口，每轮弹一个黑框；且 `_kill("loomy")` 也会误杀 WorkBuddy | `_hidden_kwargs()`（`CREATE_NO_WINDOW` + `STARTUPINFO.SW_HIDE`）；`_kill` 改用 `taskkill /F /T /IM` 按 `KILL_PREFIX[agent]` 逐名结束，返回成功映像数 | `test_guard_fix.py` F1~F4 |
| GF-2 | `ensure_agent` 拉起失败无退避：guard 每轮无条件重杀重拉，形成死循环 | 失败冷却 `_RELAUNCH_BLOCK`：workbuddy 300s 起指数退避（上限 1800s）；连续 3 次失败转 6 小时长暂停并提示人工检查版本是否支持调试端口；冷却期内直接返回「冷却中」不杀不拉；页面在线（含 `guard_once`/`ensure_agent`）即清零（原 loomy 120s 项随剔除 Loomy 一并移除） | `test_guard_fix.py` B1~B5、C1~C2、D1、E1、G1 |
| GF-3 | `_launch` 的 `Popen` 未隐藏窗口、未关 stdin | 增加 `stdin=DEVNULL`、`close_fds=True`、`_hidden_kwargs()` | py_compile + 回归 |

**处置记录**：当天以用户确认停掉了本机守护进程并改名启动项（`.cmd.bak`）；旧聊天目录副本 `chats\2026-12-27\new-chat\双智能体协同\bridge.py` 同步同版修复（原文件留 `.bak`）。**遗留**：旧版 WorkBuddy 5.14.x 带 `--remote-debugging-port=9223` 仍不监听，属 WorkBuddy 侧兼容问题，与本工具无关；恢复守护前需先确认 9223 能开。

**测试**：新增 `tests\test_guard_fix.py`（离线打桩，16 项），`run_all_tests.ps1` 套件 11 → 12 个，全绿。

### 8.16 v6.0 第二批（2027-01-02）：页面状态机 + 通用产物 + escort 锁 + 实时看板 + 文档分层 + 真机分层

只动工作副本（正式目录、`_backup`、讨论工作区输入文件未改），未执行任何真实 WorkBuddy 窗口写操作（仅 9223 只读 DOM 采样）。

| 方案项 | 改动 | 关键行为 | 离线验证 |
|---|---|---|---|
| P1-1 | `bridge.py` / `wb_chat.py` / `dab.py` push | 新增 `CHECK_JS` 单次 evaluate + `_classify_page` 纯函数 + `page_state`/`open_page`；`check()` 归 `ready/home/loading/modal/login/page/port/unknown`；`status` 不可用 rc=2 + 恢复命令（`newchat workbuddy` 等）；`ensure_agent` 就绪看 `check().ok`；`guard` 仅 `port` 拉起、其余告警一次+指引；`wait_reply/ask/escort` 首轮无 editor 立即 rc=2+指引；`push` 按 stage 提示；`wb_chat list` `STATE=…`/非 ready rc=2/`--json.state` | `test_v6_batch2.py` A 段 25 项 |
| P1-2 | `dab.py` send/verify/collect/compare/模板 | `--out-kind csv\|text\|md`、`--min-bytes`、`--expect`（多次）；`--columns/--key` 仅 csv 必填；`CARD_TMPL` 占位 `{kind_block}{kind_summary}{rows_label}`、第一节内联路径/口径、第三节豁免专属报告箱（保留原断言句）；verify 按 kind 校验并写 `verified_digests`；collect 比对摘要（不一致拒绝、报期望/实际 sha 前 16 位、状态仍 passed、重验覆盖；旧任务缺字段 WARN 放行）、`--expect-sha256`；compare 非 csv 报错 | B 段 19 项（含篡改/还原/重验/旧任务） |
| P1-3 | `dab.py` | `logs/escort_<tid>.lock`（pid+ts+heartbeat，原子写）；同 pid 深度重入、死 pid 接管、活异 pid 拒绝（含 `cmd_escort` rc=1）、心跳刷新、退出/异常 finally 释放 | C 段 9 项 |
| P1-5 | `dab.py board` + escort 摘要 | `board <ws>`（位置参数或 `--ws`）只读 state+文件即时合成，不新增状态文件、不连 CDP；停滞（默认 180s，可 `--stale-sec`）标 `[红] ⚠` 并给建议；`--json` 字段齐全；escort 退出打印摘要并追加 `ws/进度.md` | D 段 7 项 |
| P1-6 | `SKILL.md` / `references/操作手册.md` | SKILL 正文 8126 字节 ≤ 8KB：决策表、五步、防停工铁律、ABORT_WRONG_CHAT、返回码、状态机命令；细节下沉操作手册（目录树/命令表/通用产物/返回码/状态机/真机 8.1） | E 段 4 项 + `test_version_report.py` |
| P1-7 | `tests/live/live_run.py` / `run_all_tests.ps1` / `test_v6_batch2.py` | 真机用例独立 `tests\live\`，仅 `run_all_tests.ps1 -Live` 运行（默认离线 17 套件不碰真机）；含 `@manual`、`LIVE_CHAT_KEYWORD`/`LIVE_WRONG_KEYWORD`、结果 `logs/live_<date>.json/.log`；离线补测覆盖状态机/list 非 ready/各 kind 验收/摘要篡改/board/escort 锁 | F 段 6 项 |

**离线回归**：`test_v6_batch2.py` 81/81，旧 16 套件全绿，`run_all_tests.ps1` 默认模式全绿（详见交付清单 C99 汇总）。

**真机准备**（`-Live`，操作手册 8.1）：独占 WorkBuddy 窗口时间窗；建议先 `newchat` 开专用会话；发 `LIVE_CHAT_KEYWORD` 做原子闸自检（忙时拒发）、`LIVE_WRONG_KEYWORD` 验 `ABORT_WRONG_CHAT`；首页/弹窗等不可自动制造的态标 `@manual`，需加 `--include-manual` 由人配合。

---

## 九、安全与边界

- CDP 只监听 127.0.0.1，报告口也只用 `127.0.0.1:18765`；任何本机进程都能访问，不用时请关掉对应进程/端口。
- `guard` 对 WorkBuddy 掉线时会**先杀旧进程再拉起**（单实例锁），正在跑的任务会被打断——只在通道掉线时用；拉起失败后按 300s→600s→6 小时退避，不会连续反复强杀。
- 报告箱和 HTTP 口只收文本，不做权限校验，别把端口映射到外网。

---

## 十、v6.1.0 双向消息箱（check / say / ask / inbox / answer / notify，2027-01-02；v6.1.1 修复见 10.4）

方案：`双智能体_v6.1_双向协同升级方案_v2`（消息层先升级，唤醒留后续）。实现：新增 `scripts\msgbox.py`（仅标准库）+ `dab.py` 六个子命令 + 既有命令衔接；不动正式目录、不建定时任务、不操作真实 WorkBuddy 窗口。

### 10.1 消息箱文件（`$ws\消息箱\`）

| 文件 | 写者 | 内容 |
|---|---|---|
| `to_workbuddy.jsonl` | 豆包单写者 | `assign/answer/stop/close/note/receipt` |
| `to_doubao.jsonl` | WorkBuddy 单写者 | `ask/blocked/risk/done/note/ping/timeout/receipt` |
| `cursors/doubao.json`、`cursors/workbuddy.json` | 各自读取方 | `{"offset":int,"last_id":"","updated":ts}`（offset 只对活动文件） |
| `URGENT` | WorkBuddy 追加写 | 每行 `{"msg_id","task","type","ts"}`（ask/blocked/urgency=urgent；不覆盖） |
| `.lock` | 短锁 | msvcrt/fcntl；持锁只做单行追加+flush / 游标原子替换 |
| `*.jsonl.1` | 轮转备份 | 活动文件 >5000 行或 >30 天时改名（audit `rotate`） |

- 消息 schema=1：`schema/id/ts/from/to/task/type/reply_to/text/urgency(options: info|normal|urgent)/options/default/deadline/meta`；单行 ≤2KB（超长 `text` 截断并记 audit `truncated`）。
- id 全局唯一 `<WB|DB>-<tid>-<毫秒十六进制><4位随机hex>`；**同 id 幂等**（重复忽略 + audit `duplicate`）。
- 状态不放消息体：`answer/timeout/close/receipt` 均为新行（`reply_to`），读取端折叠 `pending/acked/answered/closed/timeout/receipt`。
- 日志：`$ws\logs\msg_audit.jsonl`（`send/urgent/duplicate/truncated/receipt/timeout/cross_task_reject/late_answer/ask_limit_exceeded/ask_write_failed/rotate/cursor_reset/allow_other_task/...`）。
- 游标损坏/越界/不在行边界 → 归零重放按 id 去重 + audit `cursor_reset`（`corrupt`/`offset_overflow`/`offset_not_boundary`）；轮转后先读 `.1` 再读活动文件，`reply_to` 跨文件匹配仍生效。

### 10.2 新命令（dab.py）

| 命令 | 要点 |
|---|---|
| `check <ws> [--task T] [--json] [--ack] [--allow-other-task]` | WorkBuddy 查收 `to_workbuddy` 未读；默认只读；`--ack` 写 receipt 并推进 workbuddy 游标；旧工作区无箱返回空 rc=0 且不建目录 |
| `say <ws> --task T --type risk\|blocked\|done\|note\|ping --text "…" [--urgency …]` | WorkBuddy 写 `to_doubao`；写失败 rc=2 |
| `ask <ws> --task T --text "…" [--default "<值>\|continue\|blocked"] [--options "A\|B"] [--timeout 90] [--on-timeout continue\|blocked] [--urgency …]` | 阻塞等答；stdout 仅 JSON `{ask_id,answered,used_default,answer_text}`；rc=0 已答/按默认继续、rc=3 超时阻塞（写 blocked DONE + timeout 行）、rc=1 参数/限额（每任务 5 次，`--timeout` 硬上限 600s）；写失败自动按 default continue（`ask_write_failed`）；多条 answer 只认第一条；迟到 answer 记 `late_answer` |
| `inbox <ws> [--task T] [--unread] [--new] [--summary] [--json] [--ack] [--allow-other-task] [--watch] [--timeout 240] [--interval 2]` | 豆包收件箱；默认只读不推进；`--ack` 才写 receipt 并推进豆包游标；`--watch` rc=0 有新事件 / rc=2 超时 / rc=1 错误 |
| `answer <ws> <msg_id> "答复" [--task T] [--allow-other-task] [--live] [--chat …] [--allow-any-chat] [--chat-strict]` | 追加 answer 并推进豆包游标；重复答 rc=1；`--live` 失败不回滚“文件已答”（rc=3 切窗/缺 chat、2 其他失败） |
| `notify <ws> --task T --type stop\|note\|close --text "…" [--reply-to ID] [--live] [--chat …]` | 写 `to_workbuddy`；`assign` 只由 `send`/`push --live` 成功自动记账；`close` 省略 `--reply-to` 自动挂最新未关闭 ask |

- `--live` 统一：优先 state 中任务 `chat` → 显式 `--chat` → 空 rc=3（仅 `--allow-any-chat` 放行并 WARNING）；沿用 `--chat-strict`；前缀 `[M-<id>][task <tid>][from doubao]`；经 `_bridge_send` 原子闸 fail-closed。
- 衔接：`send`/`push --live` 成功自动记 `assign`（同任务去重，`assign_exists`）；`abort/revise` 记 `stop`；`board` 增只读提示行 + `--json.msgbox`；`escort --inbox` 增 `[inbox]` 提示行（只读）；`wait` 超时前提示待回 ask（不改 rc）；`report.jsonl`/DONE/verify/collect/原子闸/`dab.py ack` 保持。
- 错 task：`inbox/check --task` 与 `answer --task` 不符即拒收/拒答并记 `cross_task_reject`；`--allow-other-task` 仅 inbox/check/answer 支持且必记 `allow_other_task`。

### 10.3 版本与测试（v6.1.0）

- `version.py` → `6.1.0`；`SKILL.md`（≤8KB）增消息箱入口；`references\操作手册.md` 增第十节；`run_all_tests.ps1` 编译含 `msgbox.py`，离线套件 17→18（新增 `tests\test_v6_1_offline.py`，A–J 十段覆盖方案 v2 §7 验收 8 条 + 衔接/版本/文档/`v6.0.1` 预检语义）。
- 手测：`python -X utf8 scripts\tests\test_v6_1_offline.py`（全离线、打桩 `_bridge_send`，不碰真实窗口）。

### 10.4 v6.1.1 联合测试缺陷修复（2027-01-02）

- 版本：`version.py` → `6.1.1`；`tests\test_v6_1_offline.py` 增 K 段 38 项回归（版本断言同步 6.1.1；离线套件仍 18 套件）。
- `msgbox.py`：`MAX_ID_BYTES=256`/`MAX_TASK_CHARS=120`/`MAX_DEFAULT_CHARS=100`；`_encode_fit` 重写（id/reply_to 超长 fail-fast；task 截 120；meta/options 清空；default 截 100；text UTF-8 字节精确二分截断；落盘前 JSON 自校验）；`bad_line` audit_once；`unique_reply` 锁内业务判重（receipt/answer 同 reply_to）；`derive_status` close 优先；游标 `last_id` 校验（`last_id_missing`/`last_id_mismatch`）、`write_cursor` 防呆、`read_new_ex` 返回 `reset_reason`；超时 ask 视为已消费；`advance_cursor` 返回 `blocked_by`；`digest` 增 `pending_urgent`。
- `dab.py`：`inbox --new` 支持 `--task` 过滤 + bad_to 审计；`--new --ack` 游标被挡 WARNING；`answer` 仅 ask、close 后拒答、并发重复 rc=1；`cmd_ask` 等待 close 优先、options 保序去重、default 不在 options 仅 WARNING、timeout/interval 的 `math.isfinite` 校验（rc=1）与 argparse 中文类型错误（rc=2）；`notify close` 轻量校验（no_open_ask/reply_to_not_found/reply_to_not_ask/cross_task/already_closed）；`board`/`escort --inbox` 文案改为 `URGENT 累计 N（待处理 P）`。
- 会签依据：`_联合测试_v61\outbox\workbuddy\T20270102-003_会签_v611.md`（D1–D8 + S1–S5）；返回码速查见 `references\操作手册.md` 10.5。
