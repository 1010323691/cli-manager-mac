# cli-manager 原生协议验证记录

## 本机已验证

- macOS 上 Claude Code 2.1.329 与 Codex 0.171.0 的版本和帮助。两个空 `CLAUDE_CONFIG_DIR` 均返回匹配的目录和未登录状态。两个空 `CODEX_HOME` 均返回未登录。
- 本机 Codex App Server 的 `initialize`、`account/read`、`model/list` 及协议 schema。免登录临时线程确认启用了名为 `delegate` 的权限配置，使用隔离工作目录，网络关闭。
- 本机 Codex 沙箱夹具中任务目录可写，外部测试文件与凭据标记不可读，原项目测试文件不可写。
- 模拟 CLI 子进程从公开命令验证 Git 和非 Git 派工、结构化结果、主会话应答、取消、跨后端交接、审核应用及图像交付。

## Codex 0.172.0 升级验收（2026-11-29）

门槛从 0.171.x 放开为 0.171.x 与 0.172.x（`backend.CODEX_VALIDATED`，两处检查共用），其他版本仍保持任务关闭。

**静态对比**（临时空 `CODEX_HOME`，0.171.0 对 0.172.0）

- `--help`、`app-server --help`、`sandbox --help` 输出完全相同。
- `features list`：`network_proxy`、`image_generation` 状态不变。`code_mode_host_grpc` 移除、`mcp_lazy_stdio_startup` 转为稳定、新增两个开发中特性，本工具都不使用。
- `app-server generate-json-schema`：24 个文件有差异，全部为增量或与本工具无关。新增 Bedrock 登录字段、模型列表的 Daybreak 可用性字段、配置读取的审批字段；错误码新增 `apiKeySpendLimitExceeded`、`organizationSpendLimitExceeded`、`projectSpendLimitExceeded`（只出现在 API key 或组织消费上限，本工具只接受 ChatGPT 登录，按一般失败处理）；实时会话条目改名（本工具不用）。审批请求、`thread/start`、`thread/resume`、`turn/start`、`turn/steer`、`turn/interrupt`、`account/read`、`account/rateLimits/read` 的结构无变化。

**同一份权限配置直接调用 `codex sandbox`**（不经模型，`codex_profile` 生成的封闭档与智能档配置）

| 路径 | 0.171.0 | 0.172.0 |
|---|---|---|
| 系统临时目录 `/private/tmp` 下、工作区外的文件 | 可读可写 | 可读可写 |
| 主目录内未授权的项目目录、`~/Documents` | 拒绝 | 拒绝 |
| `~/.ssh/config` | 拒绝 | 拒绝 |
| 工作区内写入 | 成功 | 成功 |

两个版本一致。系统临时目录可读写是两版共有的既有属性（Codex 沙箱配置放行临时目录），不是本次升级引入；主目录内的隔离正常。

**真实订阅任务**（codex5，team 工作区，智能档，握手用户代理均为 `cli-manager/0.172.0`）

- 能力探测：12 项能力全部支持，模型列表与额度读取正常。
- 只读审查任务：提交、排队、执行到「待审核」，工作树零改动。
- 写入与边界任务：工作区内写入成功；工作区外写入经沙箱拦截后由智能档转交、主会话拒绝，目标文件未出现；读取凭据未执行；本机回环 HTTP 服务在沙箱内完成且未打扰主会话；`npm install` 由智能档转交、主会话拒绝；报告的 `approvals` 记录两条 `planner` 拒绝。
- 退回修改后原会话续跑：`native_resume` 为真，日志出现 `thread/resume`，同一线程记得上一轮上下文，补丁只含任务改动。
- 生图任务：与上面两个任务在同一实例上排队执行，产出一张图并通过产物检查。
- 每次任务启动前的 `validate_platform` 沙箱探针（私有标记不可读、工作目录可写）均通过。

**未验收**：两个实例分别登录、切换和退出后的互不影响（会改动真实账户登录状态，未做）；Claude Code 侧不在本次范围。桌面版 CLI Manager 包内自带一份引擎副本（`Resources/Legacy`），它的门槛仍是 0.171.x，会定期把实例能力缓存刷回「不支持」；放开门槛要同时更新这份副本（重新打包安装应用）。

## 实际订阅仍需验收

1. 在两个独立实例分别登录。切换或退出一个实例后，检查另一个实例和桌面登录仍有效。
2. 分别运行只读和写入任务。准备外部标记文件，检查原工作目录、其他实例、账户目录、工具提权、文件编辑和后台子进程边界。Claude 的限制模式与强制 Bash 沙箱须在真实模型工具调用中验收。
3. 捕获脱敏的报告、用户提问、正常中断、恢复和额度样本。Claude 文本窗口若无法可靠解析恢复时间，保留原文本及未知时间。Codex 采用服务返回的窗口和百分比。
4. 用一张参考图完成生图，在同实例同时运行只读任务，核对线程、模型、文件哈希、额度和交付产物。
5. 在预期发布的 CLI 版本、平台和组织设置上重复验证。版本不匹配或权限探针失败时保持任务关闭。

官方接口参考 [Claude 非交互模式](https://code.claude.com/docs/en/headless)、[Claude 沙箱](https://code.claude.com/docs/en/sandboxing)、[Codex App Server](https://learn.chatgpt.com/docs/app-server)、[Codex 权限](https://learn.chatgpt.com/docs/permissions)。
