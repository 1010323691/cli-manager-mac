# 任务与额度调度

命令中的 `$R` 为 `scripts/delegate.py` 的绝对路径。首次使用先看 [实例管理](instances.md)。

## 提交任务

```bash
python3 "$R" task submit --id patch --project "$PWD" --brief "$HOME/task.md" \
  --instance claude1 --handoff-to codex1 --verify 'python3 -m unittest'
python3 "$R" queue work
```

`task submit` 的输入和授权范围以提交时的参数为准。以下表格列出通用选项，图像参数见 [生图](images.md)。

| 参数 | 行为 |
|---|---|
| `--id` | 可指定唯一任务 ID。省略时自动生成 |
| `--brief`、`--prompt`、`--batch-dir` | 必须三选一。前两项接受 UTF-8 简报文件或直接输入，最后一项仅用于生图 |
| `--kind`、`--project` | `code` 为默认值，`review` 用于只读审查，`image` 用于生图。代码与审查任务都要给有效的项目目录 |
| `--instance`、`--backend` | 代码与审查任务至少提供一项授权范围。可重复给实例。按后端提交时，从已登记的匹配实例生成名单，`auto` 范围包含两个后端。显式实例优先，和指定后端冲突时拒绝提交 |
| `--model`、`--effort` | Codex 默认选择该实例模型列表中版本最新的 Sol，思考强度为 `medium`。两个参数可单独指定，只覆盖对应默认值。实例须支持最终组合才会派发。Claude 使用自身默认，显式参数按其别名和强度检查 |
| `--handoff-to` | 可重复给预授权接手的实例。交接手续见 [续跑与交接](handoff.md) |
| `--depends-on` | 可重复给已存在的同项目上游任务 ID。上游审核通过后，下游可以派发 |
| `--allow-path` | 可重复，限定补丁允许交付的根相对 glob。默认不限。越界路径会触发退回修改，见 [交付范围](review-and-apply.md#兄弟任务与交付范围) |
| `--include` | 可重复给 Git 根目录相对文件路径，把指定的未提交内容纳入基线。文件处理及工作目录见 [审核与应用](review-and-apply.md#工作目录与基线) |
| `--access` | Codex 任务的能力档位，默认 `smart`，见 [能力档位](#能力档位)。`open` 把越界请求全部送主会话，`sandbox` 为封闭沙箱，`full` 需要 `--confirm-full` 并由用户在交互式终端输入确认 |
| `--network` | `on`（默认，外网和本机回环）、`loopback`（只允许 127.0.0.1 / localhost）、`off`。`sandbox` 档强制 `off` |
| `--allow-domain` | 可重复。把外网收窄为域名白名单，回环仍可用。只接受不带协议、端口和通配符的域名，且要求 `--network on` |
| `--read-dir`、`--write-dir` | 可重复，绝对路径。追加只读或可写目录。主会话在简报里指定的工作空间用这两个参数授权。不接受根目录、整个主目录、凭据路径和调度状态目录 |
| `--image` | `on`（默认）或 `off`。代码任务里 Codex 自带的生图工具是否可用。`sandbox` 档关闭 |
| `--parallel` | 当前任务可使用的实例并发额度。要明确允许多路集中到同一实例时，在每路提交指定并发数。全局槽位由队列按可用账户数动态计算，不能也不需要另行设置 |
| `--timeout`、`--approval-timeout` | 单位秒，必须为正整数。默认执行超时 3600 秒，单个审批 1800 秒。等待有效的待批请求时暂停执行计时 |
| `--keep-open` | 只用于 `--kind review`。审查正常结束后停在 `review` 而不是直接结束，见 [任务状态与清理](#任务状态与清理) |
| `--verify`、`--verify-timeout` | 主会话批准时在隔离副本中执行的验证命令及超时，默认 900 秒。验证需要本机 Codex 沙箱 |

队列进程由主会话启动。可以后台运行，随后用另一个终端或工具调用监控。每个状态目录同一时间只有一个队列进程，它为所有会话的任务派工。`queue work --once` 扫描并派发一轮后退出，已启动的尝试继续执行。常驻模式持续处理排队中或等待额度的任务，当两者及活动尝试都为空时退出。

- **禁止任何会话定死全局并发。** 多个会话共用同一个状态目录是常态，先启动队列的会话不能替后来的会话决定总槽位。全局上限由队列每轮按可用账户动态计算，算法见 [并发与选路](#并发与选路)。
- `queue work --parallel` 已停用：仍可传入以免旧脚本报错，但值被忽略并在标准错误输出弃用提示，既不能压低也不能调高全局上限。需要单任务多路时用 `task submit --parallel`，需要单实例更多槽位时用 `instance create --parallel`；二者都不能突破全局上限，例如只有 1 个可用账户时最多同时跑 2 个尝试。
- 已有常驻队列进程在运行时，再执行 `queue work` 不会另起队列，也不报错：标准输出返回 `{"queue": "already_running", "dynamic_limit": true}`，新提交的任务由正在运行的队列在下一轮派发，无需重启。`dynamic_limit` 为 `false` 表示持锁的是本次升级前启动的旧版队列进程，它仍按启动时的 `--parallel` 定死上限；不要杀掉它（会带走运行中的尝试），等它排空退出或由启动它的会话在其任务结束后重启。持锁的是 `queue work --once` 时，本次命令等它结束后自己跑。常驻队列在排空退出前会再看一次排队任务，避免和刚提交的任务擦肩而过。
- `queue limit` 查看按缓存探测结果计算的全局上限、可用账户数、活动与排队数量，以及正在运行的新版队列进程 PID。它本身不探测实例，要最新结果先运行 `quota`。
- 尝试进程各自在独立会话里运行，`queue work` 正常退出或被 `Ctrl-C` 打断不会带走它们。但宿主按进程树回收后台任务时（例如 Claude Code 的后台命令被停止、终端窗口被关闭），正在运行的尝试会一起被杀，任务随后记为 `interrupted`。长批次用 `nohup`、`tmux` 或独立终端启动队列；需要停止队列时发 `SIGINT` 或 `SIGTERM`，不要让宿主强杀整棵进程树。被带走的任务按 [续跑与交接](handoff.md) 续跑或重试。

## 能力档位

档位在提交时确定，写入任务记录。`task resume`、`task retry` 和交接沿用。它适用于 Codex 实例；Claude 实例始终使用封闭沙箱，给只有 Claude 实例的任务显式传 `smart`、`open` 或 `full` 档的选项会被拒绝。

```bash
# 默认：智能档（开放档的能力，例行越界请求自动放行）、联网、生图
python3 "$R" task submit --id model --project "$PWD" --instance codex1 --brief "$HOME/task.md"
# 追加工作空间，外网只放行 npm
python3 "$R" task submit --id deps --project "$PWD" --instance codex1 --brief "$HOME/task.md" \
  --read-dir "$HOME/Projects/shared-assets" --write-dir "$HOME/Projects/exports" \
  --allow-domain registry.npmjs.org
# 明确要求封闭沙箱
python3 "$R" task submit --id audit --project "$PWD" --instance codex1 --brief "$HOME/task.md" --access sandbox
```

| 档位 | 沙箱内可做 | 越出沙箱的请求 |
|---|---|---|
| `smart`（默认） | 读写任务工作树（含带进来的被忽略内容）和 `--write-dir`；只读 `~/.claude/skills`、`~/.cache`、`PATH` 上的工具链、系统框架与应用、`--read-dir`；按 `--network` 联网 | 例行请求由控制器自动放行并记录；其余作为待批请求交主会话，并附上未自动放行的原因（`smart_review`）。见 [智能审批](#智能审批) |
| `open` | 同 `smart` | 作为待批请求经 `task watch` 交主会话，`task decide` 批复后按 Codex 原生审批语义执行 |
| `sandbox` | 只读写任务工作树，禁网，不能生图 | 控制器自动拒绝，不送主会话 |
| `full` | 同 `open` | 自动批准，不逐条询问。不可逆操作仍交主会话，凭据仍拒绝 |

- `smart`、`open` 和 `full` 档的子代理使用用户的真实 `HOME`，无头浏览器等桌面程序才能找到登录钥匙串。CLI 自身的登录仍在实例的 `CODEX_HOME`，Git 不读取用户的全局配置，npm、pip、uv 的缓存放在实例目录。`sandbox` 档和 Claude 实例使用实例独立的 `HOME`。
- 项目里被 `.gitignore` 忽略的内容（原图、贴图、`node_modules`）在建立工作树时用 APFS 克隆带进来，不占额外空间，子代理可以在其中写运行产物，原项目不受影响。原项目主目录本身不授予沙箱：其中的 `.env`、密钥文件不会进入工作树，也不会被子代理读到。凭据类文件名（`.env`、`*.pem`、`.npmrc` 等）和 `.claude`、`.codex` 不带入，克隆目录里的这类文件会被移除；本身是符号链接的被忽略路径也不带入。带进来的内容不进快照、检查点、补丁和应用。克隆要求调度状态目录与项目在同一个 APFS 卷上；无法克隆时任务启动即失败并说明原因，可把状态目录（`CLI_MANAGER_STATE`）移到同卷，或改用 `--access sandbox`。
- 无头浏览器和图形程序无法在沙箱内启动，子代理按规则直接为该命令申请提权。
- `full` 没有关闭沙箱：这样凭据和不可逆操作的底线才能继续生效。它省掉的是逐条审批。

### 智能审批

`smart` 档的沙箱范围与 `open` 相同，区别只在越界请求由谁批。控制器先套安全底线，再判断请求是否例行。下列条件**全部**满足才自动放行，记为 `approval_smart_allowed`，报告的 `approvals` 里 `by` 为 `smart`：

- 没有触及底线。凭据照旧直接拒绝，不可逆操作照旧逐条交主会话。
- 是命令或文件修改，不是额外权限申请，命令也没有附带额外权限。
- 网络目标为空或只有本机回环，命令文本里没有本机之外的地址。
- 命令在任务目录内执行，点名的每个路径都在任务自己的目录（工作树、该次尝试的目录、`--write-dir`）或只读工具位置内。文件修改全部落在任务自己的目录内。
- 命令不改动系统、不访问其他主机、不把控制交给其他程序。`sudo`、`osascript`、`launchctl`、`defaults`、`kill`、`open`、`ssh`、`curl`、`wget`、装包（`npm install`、`pip install`、`brew`、用 `npx` 调项目里没有的包等）、全局配置、命令替换和写到任务目录之外的重定向都不算例行。
- 命令运行任务目录里的脚本时，控制器会读脚本（上限 256 KB）。含改动系统或不可逆的操作、凭据路径、本机之外的地址、`eval` 或经 shell 执行字符串的，不自动放行。

其余请求送主会话，待批请求带 `smart_review` 字段说明原因，并记 `approval_smart_referred`。典型的自动放行是在任务目录里起本机开发服务器和无头浏览器做验证。典型的转交是装依赖、访问外网和动任务目录之外的文件。

这是尽力而为的静态检查：脚本可以在运行时拼出检查看不到的行为。它减少的是例行请求的往返，不是隔离强度。要逐条过目用 `--access open`，要完全隔离用 `--access sandbox`。`smart` 不需要终端确认，因为它自动放行的范围由上面的条件限定，超出的仍交主会话。

### 安全底线

任何档位都生效。

- 凭据路径拒绝读写：`~/.ssh`、钥匙串、`~/.aws`、`~/.netrc`、`~/.npmrc`、各 CLI 的登录文件、其他实例的 `CODEX_HOME` 与 `CLAUDE_CONFIG_DIR`、调度状态库。沙箱内由系统强制，因为授权目录都不包含这些位置。越界请求若涉及这些路径，控制器直接拒绝并记录 `approval_denied_by_floor`，不送主会话。已获批、在沙箱外运行的命令只能按命令文本和路径拦截，主会话批准前应读完整命令。
- `git push`、发布（npm、cargo、twine、gh release 等）、部署、删除或移走工作树与可写目录之外的文件，每次都要单独批准，`--always` 会被拒绝。
- 待批请求带完整命令、工作目录、理由、涉及的路径和网络目标。超过 `--approval-timeout` 按拒绝处理。被拒绝或超时的请求在同一会话内再次出现时由控制器直接拒绝，记录 `approval_repeat_denied`。
- 每个任务生效的档位、网络范围和授权目录写入任务记录、尝试记录的 `capabilities`、报告、`ledger` 和审计事件 `capabilities_applied`。报告的 `approvals` 列出每条请求及结果。

`instance status` 的 `capabilities` 列出该实例的 Codex 支持与缺失的能力。所需能力缺失时提交报错，调度也不会把任务派给这样的实例，不会改用封闭沙箱代替。本功能之前提交、任务记录里没有档位的任务按封闭沙箱执行。

## 查询额度

```bash
python3 "$R" quota
python3 "$R" quota codex1
python3 "$R" ledger patch
```

- `quota` 强制探测全部或指定实例。Codex 从 App Server 读取额度，并保留多额度桶及主次窗口。Claude 对 2.1.329 的 `/usage` 文本做有限解析，无法确认恢复时间时保留 `reset_text`，`resets_at` 留空。
- `quality: observed` 表示取得了有效窗口，`quality: unknown` 表示当前没有可用窗口。时间戳可用于区分本次查询和上次观测，`last_observation` 是历史结果。把服务端明确禁止使用的标志和窗口百分比分开读，未知数据无法推出实际剩余额度。
- `ledger` 返回尝试、实例、结果、模型、用量、费用、可获得的前后额度、实际生效的能力档位和产物。省略任务 ID 可查看所有记录。某些后端或阶段缺少费用、模型、用量或运行后额度时，相应字段为空。

## 并发与选路

队列的全局并发上限 = **可用账户数 × 2**，每轮调度重新计算，单实例设置默认 2。

- 可用账户：已登记实例中绑定了账户、3 小时内的探测确认已登录且身份与绑定一致、探测结构为当前版本、Codex 已按工作区绑定、未在登录或删除中，并且当前有额度（没有新鲜的服务端禁用标志、没有未到重置时间的满额窗口、没有未到期的撞限记录）的账户。
- 按账户去重：账户键由提供方、邮箱和工作区组成，与额度记录和负载归并用的是同一个键。同一账户挂了多个实例只算一次；同一邮箱的个人与 Business 工作区算两个账户。例如 5 个实例登录了 5 个不同账户且都有额度，上限为 10；其中两个实例是同一账户时上限为 8。
- 额度恢复或耗尽、登录或退出、新增实例被首次探测后，下一轮上限自动跟着变化，不需要重启队列。尚未被探测过的实例不计入；有排队任务指向它时，队列即使槽位已满也会探测（探测结果缓存 120 秒）。
- 只有可用账户上的活动尝试占用全局槽位：某账户刚撞限时，它仍在收尾的尝试不挤占其他账户的槽位。
- 可用账户为 0 时上限为 0：不派发、不报错，排队任务的 `blocked_by` 记为 `eligible_instance`，队列继续探测，等账户恢复后再派发。

全局上限先于实例上限生效：实例有空位而全局槽位已满时，任务继续排队。对带 `--parallel N` 的任务，实例上限取实例设置与该任务并发数中的较大值，全局槽位仍按上述动态值。调度器按账户归并同供应商的实例负载与额度，只采用探测身份与绑定账户一致的额度观测。

选路先检查实例名单、登录代次、模型、任务能力、槽位和服务限额。可用候选先按是否有新鲜额度窗口排序，再依次看账户负载、实例负载、最大窗口占用率和实例名。探测与任务收尾共用按工作区账户键保存的额度记录。窗口与服务端禁用标志分别按测量时间更新，迟到的旧值和未知值不覆盖已知测量。一般窗口和禁用标志的新鲜期为 120 秒；有明确重置时间的满额窗口持续阻止派发，直到重置或更新的窗口测量解除满额。额度未知时，同账户已有活动任务便暂停增加并发，除非该任务明确给了大于 1 的 `--parallel`。

运行中撞限会记录 `waiting_quota` 和下一次可尝试时间。队列重新派发时再次检查额度。撞限后的 retry 锁定原实例，换账户须显式交接。主会话有已授权目标时可按 [交接流程](handoff.md#准备和启动交接) 转交。排队停滞先查看 `blocked_by`，它会区分依赖未批准和缺少合格实例。

## 监控、审批和取消

```bash
python3 "$R" task list
python3 "$R" task status patch
python3 "$R" queue watch --wait 300                      # 监听全部活动/排队任务，出 pending 或收敛即返回
python3 "$R" queue watch --wait 300 --task a --task b    # 只监听指定批次任务
python3 "$R" task watch patch --wait 10 --since 0        # 单任务细查事件流
python3 "$R" task decide patch "$REQUEST_ID" allow
python3 "$R" task decide patch "$REQUEST_ID" allow --always
python3 "$R" task decide patch "$REQUEST_ID" deny --message '超出任务授权'
python3 "$R" task decide patch "$REQUEST_ID" answer --answers '{"question_id":"答案"}'
python3 "$R" task cancel patch
```

- **主会话监控闭环**：后台启动 `queue work` 后，不要高频轮询空转，也不要直接结束回合把待批请求晾着。立即运行 `queue watch --wait 300`（在支持后台命令完成唤醒的宿主里作为后台任务挂起），它监听所有活动/排队任务（或 `--task` 指定的任务），一旦任一任务出现待批请求（`reason: "pending"`）或走出运行/排队态（`reason: "settled"`）就立刻返回 JSON；没有活动任务时立刻返回 `reason: "idle"`；无事发生到时返回 `reason: "timeout"`。主会话被唤醒后，先按 `pending` 列表逐条完成 `task decide`，处理 `settled` 任务，只要 `active` 仍非空就再次挂上 `queue watch` 直到本批任务全部收敛。`task watch` 用于单个任务的事件流细查，默认最多等 10 秒，用返回的 `since` 作下一次游标。
- **自主审批原则（默认不暴露给用户）**：待批请求原则上由主会话对照任务简报与安全底线直接裁决，不把常规权限请求或实现细节提问转嫁给用户：
  - **直接放行**：读取完整命令、工作目录、路径、网络目标与 `smart_review` 原因，确认属于任务简报目标或实现/验证所需的常规操作（如安装项目依赖、访问相关文档/包源、读写已授权工作目录、回答子代理的实现细节提问）时直接 `allow` 或 `answer`；同类重复请求可加 `--always` 让本会话自动放行。
  - **直接拒绝**：明显超出任务简报范围、非必要的越界操作，直接 `deny --message` 说明原因并引导子代理改用安全做法。
  - **升级请示用户**：仅当请求触发不可逆底线（`floor: "irreversible"`，如 `git push`、发布、部署、删除工作树外文件），或明显超出用户原始目标/授权边界且主会话无法代为拍板时，才暂停并向用户请示。
- 答案要覆盖每个问题，键可用问题 ID 或原文，值是字符串或非空字符串数组。Claude 的问题没有 ID 时用原文。凭据请走原生终端登录。
- Claude 的工具批准受工作目录和沙箱范围约束。Codex 的越界请求（`kind` 为 `command`、`file_change` 或 `permissions`）在 `open` 档全部交主会话，在 `smart` 档只有非例行的交主会话（带 `smart_review`）：`allow` 批准这一次，`allow --always` 让本会话同类请求放行，`deny --message` 拒绝并把理由告诉子代理。请求的 `floor` 为 `irreversible` 时 `session_allow` 是 `false`，只能逐条批准。`sandbox` 档的扩权请求由控制器拒绝。模型提问在各档位都经主会话。过期或已处理的请求无法重复批复。取消正在运行的任务会先请求停止，之后轮询状态确认完成。
- 取消对 `approved` 也有效，用于放弃已批准但不打算应用的成果。状态含义和结束后的清理见 [任务状态与清理](#任务状态与清理)。
- 任务进入 `review` 后读取报告和实际差异。只读审查任务正常结束时直接进入 `closed`。`needs_report` 需要补齐有效结构化报告。`failed`、`auth`、`timed_out` 或 `interrupted` 可从 `task status` 的尝试与报告中诊断，再选择 [续跑或重试](handoff.md)。

## 任务状态与清理

### 状态

| 状态 | 含义 | 下一步 |
|---|---|---|
| `queued`、`waiting_quota` | 等待派发或等待额度 | 队列派发；可 `task cancel` |
| `starting`、`running`、`stopping` | 有活动尝试 | `task watch`、`task decide`；`task cancel` 先请求停止 |
| `review` | 尝试正常结束，等主会话审核 | `task review approve` 或 `request-changes`；不要了就 `task cancel` |
| `needs_report`、`failed`、`auth`、`timed_out`、`interrupted`、`changes_requested`、`stale` | 尝试已停止，任务未结束 | [续跑、重试或交接](handoff.md)；不要了就 `task cancel` |
| `approved` | 审核通过，补丁**尚未**写入原项目 | `task apply`（图像用 `task export`）；放弃就 `task cancel` |
| `applying` | 应用写到一半 | `task apply --recover` |
| `applied` | 补丁**已经**写入原项目（图像已导出） | 结束 |
| `closed` | 只读审查的结论已记录，没有可应用的内容 | 结束 |
| `cancelled` | 主会话放弃 | 结束 |

- `approved` 和 `applied` 的区别：`approved` 只表示主会话认可了某个报告版本，原项目还没有任何改动，任务仍占着工作副本，下游任务可以基于它派发。`applied` 表示改动已落到原项目并留有应用日志。`approved` 之后要么应用，要么 `task cancel` 放弃。取消会把基于它的未结束下游任务标为 `stale`，包括还没派发的；取消与应用、导出共用任务锁，有应用或导出正在进行时取消会被拒绝。
- 结束状态是 `applied`、`closed`、`cancelled`（以及旧数据中的 `discarded`）。结束的任务不能再续跑、重试、交接或取消。
- 只读审查（`--kind review`，包括验收、探测类任务）没有补丁可应用：尝试正常结束并给出有效报告时，任务直接进入 `closed`，报告就是结论，`approved` 字段记录该报告版本。结束后原会话不能再续跑：预计要在同一会话里追问的审查任务，提交时加 `--keep-open`，它会停在 `review`，可以 `request-changes` 后 `task resume`，由 `task review approve` 确认结论并进入 `closed`。提交时带了 `--verify` 的审查任务同样停在 `review`，`approve` 跑完验证后进入 `closed`。审查任务失败、缺报告或中断时不会自动结束，照常续跑、重试或取消。其他任务可以用 `--depends-on` 等待一个审查任务的结论。
- 对未结束的任务，`task cancel` 是统一的结束动作。除 `applying` 和有未结算图像导出的任务外，任何未结束状态都能取消。

### 自动清理

任务进入结束状态后，控制器立刻回收它的工作副本，不需要再运行 `task cleanup`。

| 删除 | 保留 |
|---|---|
| 每个尝试的 `work`（工作树，含克隆进来的被忽略内容）、`repo.git`、`tmp` | `tasks/<任务>/` 下的简报、报告（`reports/`）、补丁与检查点（`checkpoints/`）、交接资料、参考图、应用日志 `apply.json` |
| `tasks/<任务>/baseline.git`、`integration/` | 每个尝试的运行日志和审批记录（`runs/`）、状态库里的任务、尝试和事件 |
| | 应用时替换下来的原文件（`task apply` 返回的 `retained`），只由 `task cleanup` 核对后删除 |

回收的条件，全部满足才删：

- 任务已结束：`applied`（应用日志状态为已完成）、`cancelled` 或 `closed`，并且是在有自动清理的版本里结束的（任务记录带 `finished` 时间）。升级前结束的任务不会被顺带回收，用 `task cleanup` 处理。
- 任务没有正在启动、运行或停止的尝试。取消运行中的任务时，等工作进程退出后回收。
- 没有未结束的任务用 `--depends-on` 依赖它。下游结束时，上游一并回收。

未结束的任务按下面的规则保留：

- 当前尝试完整保留，包括失败、超时、中断、撞限（待原生续跑）和待审核、已批准待应用的尝试。续跑、重试、交接、审核验证和应用都读它。
- 交接任务还保留作为交接源的那次尝试。
- 同一任务里被更新尝试取代的旧尝试，在新尝试收尾时回收工作副本，日志保留。不按「最近 N 个」保留：能被命令用到的只有当前尝试和交接源。

设置环境变量 `CLI_MANAGER_AUTO_CLEANUP=0`（或 `false`、`off`、`no`）关闭自动清理，之后只有 `task cleanup` 会删除。队列进程和主会话的命令都要带上这个变量：尝试收尾时的回收发生在队列派出的进程里。自动清理是尽力而为，删除失败不会让取消或应用失败，只记审计事件 `auto_cleanup_skipped`；成功记 `auto_cleaned`，带路径和体积。

### 手动和批量清理

```bash
python3 "$R" task cleanup patch                      # 预览单个任务
python3 "$R" task cleanup patch --confirm
python3 "$R" task cleanup --all-finished             # 预览全部已结束任务
python3 "$R" task cleanup --all-finished --state cancelled --older-than 7d
python3 "$R" task cleanup --all-finished --confirm
```

- `task cleanup` 比自动清理删得更彻底：整个尝试目录（含日志）、基线、集成目录、参考图，以及核对无误的应用暂存。报告、补丁和审计记录保留。细节见 [审核与应用](review-and-apply.md#清理)。
- 不加 `--confirm` 只预览：`paths` 是将删除的路径，`bytes` 与 `size` 是合计体积，`tasks` 逐个列出，`skipped` 列出不能清理的任务和原因（仍被依赖、应用暂存有冲突等）。加 `--confirm` 后返回的 `freed_bytes` 是实际删除的体积。
- `--state` 可重复，只接受结束状态。`--older-than` 接受 `30m`、`12h`、`7d` 或秒数，按任务结束时间筛选。未结束的任务不会被批量清理，先应用或 `task cancel`。
- 体积按文件占用的块统计，与 `du` 一致。被忽略内容是 APFS 克隆，和原项目共享存储，但每份克隆都按完整大小计入，所以删除后磁盘实际多出的可用空间可能明显小于这个数字。

### 主会话的清理职责

- 一批任务审核、应用或放弃完之后，主会话运行 `task cleanup --all-finished` 看一眼预览。自动清理开着时这里通常只剩日志；确认后加 `--confirm`。
- 不打算应用的 `review`、`approved`、`failed` 等任务不会自己结束，逐个 `task cancel`。它们的当前尝试一直占着工作副本。
- `task list` 和常驻的 `queue work` 结束时，如果已停止任务的工作副本合计超过 10 GB，会在标准错误输出一行提示和清理命令，标准输出的 JSON 不变。阈值用 `CLI_MANAGER_RESIDUE_WARN_GB` 调整，设为 `0` 关闭。`task list` 的统计最多花 2 秒并缓存 10 分钟。时间内没走完说明文件很多，此时不论是否达到阈值都会提示，并写明数字是下限。

源码对应 [入口、游标和输出](../scripts/delegate.py)、[授权与队列](../scripts/cli_manager/controller.py) 和 [额度与审批协议](../scripts/cli_manager/backend.py)。

### 主机重负载调度

队列继续按账号派发任务。只有重负载命令竞争资源，在工具安装目录执行：

```sh
scripts/cm-heavy --class game 材质截图 -- node game_shot.mjs
scripts/cm-heavy 模型烘焙 -- blender -b scene.blend
scripts/cm-heavy 全量类型检查 -- npx tsc --noEmit
scripts/cm-heavy --status
```

状态目录的 heavy 子目录保存锁与活动记录。状态列表中 holding 为持有者，waiting 为等待者。退出或终止包装进程后，监督进程向整个命令进程组发送 SIGTERM，组退出后释放名额，5 秒后仍有成员才发送 SIGKILL。显式指定类别时可省略标签，默认使用子命令程序名。各会话须共用 CLI_MANAGER_STATE 和同一套上限。尝试内只拿到 `CM_HEAVY_DIR`（指向该 heavy 子目录），不导出 `CLI_MANAGER_STATE`，避免子代理的命令读写真实状态库。审批按每段命令实际启动的程序识别重负载，忽略从词首开始的 shell 注释。单引号内的命令替换标记以及双引号内经过反斜杠转义的标记按字面参数处理。遇到实际命令替换时，回退到原命令文本识别类别，不能据此确认已包装。

在启动队列前设置环境变量。CM_HEAVY_GAME 默认 1，截图浏览器和 Electron 互斥。CM_HEAVY_TOTAL 默认 2，限制 game 和 blender 的总数。CM_HEAVY_TEST 默认 2，独立限制 vitest、tsc 等全量检查。三项均为正整数。CM_HEAVY_PATTERN_GAME、CM_HEAVY_PATTERN_BLENDER、CM_HEAVY_PATTERN_TEST 可分别替换类别识别正则，按上述顺序忽略大小写匹配。未知命令用 --class 指定。CM_ATTEMPT_NICE 默认 10，可设 0 至 19，尝试及后代继承优先级，已处于更低优先级时保留原值。

task submit --heavy-policy 默认为 enforce。在 Codex 智能审批中，未包装的匹配命令直接拒绝并提示用法；使用简报中的绝对路径包装后按内部命令接受例行检查，额外权限和安全底线继续生效。advise 只提示，off 关闭提示。沙箱内直接执行且未触发审批的命令依靠代理遵守简报。

包管理器命令按参数中出现的词保守判断，误拒时可用 `cm-heavy` 包装。`--class` 必须等于命令里命中的最严类别（game > blender > test）：参数中任何位置出现浏览器或 Electron 关键词都只能声明 game，例如测试文件名含 electron 时改用 `--class game`。

## 收集任务产物

提交时可重复指定工作树根目录下的目录或通配模式，例如
`--artifact-dir 'design/shots/{task_id}' --artifact-dir 'design/{task_id}*'`。
控制器用实际任务 ID 替换 `{task_id}`。可在状态目录的 `config.json` 中设置
`{"artifact_dirs":["design/shots/{task_id}"]}`。默认列表为空，显式选项覆盖配置。
每次尝试结束时，控制器将匹配目录中的普通文件按相对路径保存到
`tasks/<任务>/artifacts/<尝试>/`，在报告中列出文件。没有匹配目录时跳过。
目录宜放在项目忽略规则覆盖的位置，以免报告和截图进入代码补丁。
只读审查在收集后自动关闭。工作副本回收和普通清理都会保留这些产物。
`task cleanup <任务> --artifacts` 可预览包含产物的清理范围，加 `--confirm` 执行。

### 批量任务的续跑与监听

- `queue watch --since 0` 返回当前结果和事件序号 `since`，下一次传回该序号即可跳过没有新事件的结束任务。待处理审批持续显示到决策完成。省略游标沿用快照模式。
- 直接引擎和规划会话支持 `task resume --all-interrupted [--note 说明] [--limit N]`。规划会话只恢复归属自己的任务。按任务登记顺序恢复，默认不限数量，限制仅计成功入队项。结果的 `skipped` 列出无法原生续跑的原因。
- 原生续跑明确被原实例阻塞（`blocked_by: eligible_instance`）时，`task status` 提供 `handoff_hint`；只因全局槽位或额度排队不算。可继续等，也可按 `task handoff prepare` 的素材撰写简报再执行 `task handoff start`。目标和能力授权检查沿用交接流程。
- Codex 智能档可在提交时重复指定 `--auto-allow 'python3 tools/render.py --frame [0-9]+'`，默认无规则。完整匹配且工作目录、脚本与命令参数路径均在工作树内时，控制器将脚本审查大小上限从 256 KiB 提高到 4 MiB；安全底线和脚本内容检查继续生效。支持简单的 python3、node、bash 调用，以及 Codex 用 zsh -lc 或 bash -lc 展示的同类单条命令，命中时审计事件为 `approval_rule_allowed`。
