---
name: cli-manager
description: 管理独立登录的 Claude Code 和 Codex CLI 实例。用户要求通过 CLI 子代理派工、多账户调度、跨 CLI 交接、审核或应用任务成果，或在 CLI 工作流中明确要求单张或批量生图时使用。
---

# cli-manager

## 触发条件

用户点名受管 CLI 实例，或要求建立实例、按额度并行派工、接手续跑、审核交付时，使用本 Skill。在这类工作流中，用户明确要求生图时使用受管 Codex CLI。

## 主流程

1. 用 Python 3.11+ 调用本 Skill 的 `scripts/delegate.py`。先确认 [实例和登录状态](references/instances.md)，按用户授权限定任务可用的实例。
2. 主会话写简报，列清目标、范围、验证要求和依赖。用 `task submit` 入队，后台启动 `queue work`（不带 `--parallel`：全局并发按「可用账户数 × 2」每轮动态计算，禁止任何会话定死；已有队列在跑时它会接手新任务，无需重启），并立即挂上 `queue watch --wait 300`（可按 `--task` 限定批次，单任务细查用 `task watch`）等待任意活动任务出现待批请求或结束事件；不要派工后结束回合把待批请求晾着。被唤醒后先处理全部 `pending`，再继续挂 `queue watch` 直到所有任务收敛。Codex 任务默认运行在智能档：可联网、可生图，工作树里带有项目中被忽略的内容，可读本机技能与工具环境，越出沙箱的例行请求（在任务目录内起本机服务、无头浏览器等）由控制器自动放行并记录，其余作为待批请求交主会话，要全部过目时用 `--access open`。只有提交时写明 `--access sandbox` 才使用封闭沙箱。**待批请求原则上由主会话内部消化，不暴露给用户**：对照任务简报与安全底线直接 `task decide`（`allow` / `allow --always` / `deny --message` / `answer`）；仅在触及不可逆高风险（`floor: irreversible`，如推送、发布、删除工作树外文件）或明显超出用户原始授权边界时才向用户请示。凭据路径在任何档位都拒绝。参数、档位、监控闭环和额度判断见 [任务与调度](references/scheduling.md)。
3. 任务中断时，按任务状态和用户授权决定等待、原会话续跑、重试或交接。由主会话整理交接简报。见 [续跑与交接](references/handoff.md)。
4. 主会话读取报告和实际补丁，审核结果后按依赖顺序预览并应用。生图按同一队列跟踪，审核后导出。见 [审核与应用](references/review-and-apply.md) 和 [生图](references/images.md)。
5. 主会话负责收尾。任务应用、取消或只读审查给出结论后，控制器自动回收它的工作副本；停在 `review`、`approved`、`failed` 等状态的任务不会自己结束，不打算应用的逐个 `task cancel`。一批任务处理完后运行 `task cleanup --all-finished` 查看预览，确认后加 `--confirm`。`task list` 或 `queue work` 提示工作副本占用过大时按提示清理。状态含义、保留规则和关闭开关见 [任务状态与清理](references/scheduling.md#任务状态与清理)。

### 可复制到派工简报的主机资源规则

任务可以并行。游戏截图、Edge/Chrome 和 Electron 共用一个 game 名额，可与 Blender 并行，两类合计最多两路。全量 vitest/tsc 使用独立的两路 test 池。请用简报中给出的 cm-heavy 绝对路径执行，例如 `cm-heavy --class test 全量检查 -- npm test`。查看持有者和等待者用 `cm-heavy --status`。

`task submit --heavy-policy enforce` 为默认值，智能审批拒绝未包装的重负载请求。advise 只注入提示，off 关闭提示。尝试默认 nice 10；并发、识别表达式和优先级的环境变量见[调度配置](references/scheduling.md#主机重负载调度)。
