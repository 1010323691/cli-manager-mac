---
name: cli-manager-desktop
description: 查询本机 CLI Manager 的 Codex 与 Claude Code 实例、额度和队列，或按用户授权使用已登记的实例派工、监控和审核。
---

# CLI Manager

用此 Skill 目录内的 `scripts/manager` 访问随 macOS 应用安装的 CLI。桌面应用和 CLI 使用同一个实例与任务库。

- 查状态时先运行 `scripts/manager desktop snapshot`。它返回有版本的 JSON，并标注登录、任务活动、额度和观测时间。需要主动查询某个提供方时，用 `scripts/manager instance status <实例>`。
- 由掌握完整简报的规划会话运行 `scripts/manager planner open`，私下保留返回的 `receipt` 路径。用 `scripts/manager planner --receipt "$RECEIPT" task submit --instance <实例> …` 派工，再运行 `scripts/manager queue work`（不要带 `--parallel`：全局并发按「可用账户数 × 2」每轮动态计算，禁止任何会话定死；已有队列在跑时命令返回 `already_running`，新任务由它派发，无需重启）。项目、任务和实例均须在用户授权范围内。凭证留在规划会话，不写入工作区、子任务、工具输出摘要或交接简报。
- 规划会话在启动 `scripts/manager queue work` 后，立即挂上 `scripts/manager planner --receipt "$RECEIPT" queue watch --wait 300`（可加 `--task` 限定任务，最长 600 秒；单任务看事件流用 `task watch <任务> --since <游标>`）持续等待待批请求或任务收敛，不要派工后放任任务卡在待批状态。收到 `pending` 后，核对完整命令、路径、网络目标与任务简报，使用 `planner --receipt "$RECEIPT" --request-ref "$REF" task decide <任务> <请求ID> answer|allow|deny` 处理，处理完立即续挂 `queue watch` 直到本批任务全部收敛。回答时按 CLI 的 `--answers` 格式提供内容。凭证代表决策归属，权限检查仍由原 CLI 执行。Codex 任务默认运行在智能档（`smart`），例行越界请求由控制器自动放行，非例行请求（如装依赖、访问外网、动任务目录外路径）与子代理提问作为待批请求送回规划会话。**待批请求原则上由规划会话对照任务简报自主判断并消化，不直接抛给用户**：简报授权范围内的批准，同类重复请求可加 `--always`；超出简报授权的拒绝并用 `--message` 说明；仅不可逆操作（推送、发布、删除工作树外文件，须逐条批准）或明显超出用户原始授权边界时才向用户请示。凭据访问由 CLI 直接拒绝。需要逐条过目用 `--access open`，需要封闭沙箱用 `--access sandbox`。
- 让受管请求留在原规划会话，恢复任务时重新读取当前请求引用。规划会话暂时离线时保留原归属，由同一个规划会话用原凭证继续。归属未知的请求不会转到桌面用户。用 `planner --receipt "$RECEIPT" close` 显式撤销不再使用的凭证。
- 登录、退出和切换交给用户在桌面应用或交互式终端完成。汇报时使用实例名、任务 ID 和公开状态。删除先运行 `instance delete <实例>` 查看影响，得到用户授权后再使用 `--confirm`。
- 通过 `scripts/manager docs` 获取已安装参考目录。根据任务阅读 `scheduling.md`、`handoff.md` 或 `review-and-apply.md`。审核报告和实际补丁后再应用任务结果。任务应用、取消或只读审查结束后工作副本自动回收；不打算应用的任务用 `task cancel` 结束，一批任务处理完后用 `task cleanup --all-finished` 预览并确认清理。
