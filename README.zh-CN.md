# Notion 本机 Agent 执行器

[English](README.md) | **简体中文**

从 Notion 任务看板领取指定给本机的待办，启动本机 Codex、Claude Code 或 macOS 上的 agy，将完整 Markdown 回复渲染写入任务页正文「对话记录」（并在评论区发简短完成通知），再进入「待我验收」或「需处理」。用户决定何时移到「完成」。

![Notion 任务列表，展示展开的子任务、执行人、进度和验收结果](docs/images/all-tasks.png)

<details>
<summary>展开查看同一组任务的看板视图</summary>

![Notion 看板，按待办、执行中、待验收和完成分组展示任务](docs/images/kanban-board.png)

</details>

Python 3.11+，Mac / Linux，使用标准库直接访问官方 Notion API，无运行时第三方依赖。默认 30 秒轮询。任务默认直接在项目目录执行，Git 项目可以启用 worktree 来并行处理同项目的多张卡。CLI 和用户登录沿用本机环境。

### 在任意项目目录使用调度器的 Notion 连接

一次性安装轻量的 `ntn-agent`，并指向调度器运行配置。调度器派出的 Agent 会自动获得配置路径；手动打开的 Agent 也可从任意项目目录使用。它只把配置凭证注入原生 `ntn` 进程，不修改个人 `ntn` 登录状态。

```sh
pipx install /path/to/notion-agent-server
# 确保 ~/.local/bin 在 PATH 中，然后：
export NOTION_AGENT_CONFIG=/path/to/notion-agent-server/config.toml
ntn-agent api /v1/users/me
```

没有 `pipx` 时，使用隔离 venv，不要直接写入系统 Python：

```sh
python3 -m venv ~/.local/share/notion-agent-venv
~/.local/share/notion-agent-venv/bin/python -m pip install /path/to/notion-agent-server
ln -sf ~/.local/share/notion-agent-venv/bin/ntn-agent ~/.local/bin/ntn-agent
```

未设置环境变量时，默认配置路径为 `~/.config/notion-agent/config.toml`。
确保原生 `ntn` 在 `PATH` 中。`ntn-agent` 仅支持 `api`、`pages`、`datasources`、`files` 的看板和文档操作。凭据只取服务的 `env_file`（默认 `.env`）或已配置的 `token_file`，忽略调用会话中的令牌。文件未提供凭据时直接报错，不回退个人登录。调度器自身仍优先使用环境变量。

[看板操作 Skill](skills/notion-board/SKILL.md) 介绍如何用 Notion 工具或 `ntn-agent` 查任务、写草稿、派单和续聊。将 `skills/notion-board` 目录链接到 Agent 的技能目录，可在其他项目中使用。

## 快速开始

在本项目目录运行：

```sh
python3 -m notion_agent init
python3 -m notion_agent machine macbook
python3 -m notion_agent project research /absolute/path/to/materials
python3 -m notion_agent project app /absolute/path/to/repo
```

当前工作目录已生成 `config.toml`，无需重复 init。机器名默认为主机名。修改机器名、状态目录或任务数据源后重启服务。

### 在 Notion 添加项目

当前已启用 [Agent 项目配置](https://www.notion.so/YOUR_PAGE_ID)。每行填写：

| 项目 | 执行机器 | 本机目录 | Worktree（可选） |
| --- | --- | --- | --- |
| myapp | 与本机 machine_id 一致 | 本机已存在的绝对目录 | 复选框；勾选后新卡强制使用独立 Git worktree，未勾选沿用 `.notion-agent.toml` 或默认 `direct` |

任务卡的「项目」是关联属性，直接选择此表的一条记录，无需复制或同步项目名。每个任务只使用一个生效项目；项目记录决定执行机器、目录、工作区模式和项目指令。改名不会断开关联；同名记录也按页面 ID 区分。机器只领取关联项目属于自己的任务。缺目录或相对路径会阻止接单；运行中改派机器或目录会暂停回写，等待人工核对。`Worktree` 列可选且必须为复选框，可按项目在线切换，无需重启服务。

`config.toml` 的 `projects_data_source_id` 指定项目表。启用后，本机 `[projects]` 不再参与派单；项目表访问失败时暂停接单，不使用旧目录。未配置项目表时仍支持 `[projects]` 和上面的 `project` 命令。

### 给独立服务授权 Notion

桌面 Notion 插件授权属于插件连接，本程序使用独立的 Notion integration token。无需把 token 发到聊天。

1. 打开 [Notion integrations](https://www.notion.so/profile/integrations)，创建 internal integration，选择看板所在工作区。启用读取、更新、插入内容，以及读取和插入评论权限。
2. 在[任务看板](https://www.notion.so/YOUR_PAGE_ID)的 `… → Connections / 连接` 中添加这个 integration。
3. 在配置文件同目录的 `.env` 中填写 token（已创建空白文件）：

```dotenv
NOTION_TOKEN=你的token
```

程序自动读取 `config.toml` 所在目录的 `.env`，因此后台运行也不依赖终端当前目录。可通过 `env_file` 修改路径。支持单行 `KEY=value`、引号、注释和 `export` 前缀，不执行 shell 命令或变量展开。

凭据读取顺序：系统环境变量 → `.env` → 显式配置的旧版 `token_file`（兼容已有配置）。`.env` 已被 Git 忽略，本机文件权限设为 0600；不要提交真实 token，仓库只提供 `.env.example`。文件内容不会被导出到子进程环境。修改 token 后重启服务生效。

```sh
python3 -m notion_agent doctor
python3 -m notion_agent register
python3 -m notion_agent dry-run
python3 -m notion_agent once
python3 -m notion_agent run
```

关联模式无需运行 `register`；该命令只兼容旧版下拉字段。`dry-run` 只读远端并显示候选和拒绝原因，不领取、写状态或启动 Agent；本地会初始化 SQLite。`once` 先恢复待回写任务，再扫描并最多执行一项，执行结束才退出。`run` 常驻。

项目记录正文作为该项目的长期指令。Codex 通过 `developer_instructions` 注入，Claude Code 通过 `--append-system-prompt` 追加，agy 将长期指令放在 stdin 消息的任务正文之前。每个 Agent 在该卡首次建立会话时保存项目正文到运行快照和 `project-instructions.txt`。正文读取失败或读取时发生修改会阻止启动。空白正文不追加指令，工作区、项目和插件指令合计上限 64000 UTF-8 字节。`default` 是普通兜底项目。独立任务须明确选择项目，子卡可沿用父卡的项目。

工作区的 [Agent.md](https://www.notion.so/YOUR_PAGE_ID) 解释任务、项目、文档、评论和验收约定。`agent_guide_page_id` 指定其页面 ID；新会话读取正文并保存为 `workspace-guide.txt`，与项目正文一起传入执行器。配置为空时不读取该页面。如果首次启动拿到会话 ID 后中断，恢复时会补发指令。首轮成功后，续聊沿用会话首轮的工作区、项目、通用协议及插件指令，修改这些指令只对新会话生效。每轮仍核对项目路由和执行权限。`comments = false` 只关闭开始处理通知，最终答复仍通过评论交付。程序通知的评论显示名为「调度程序」，实际回答使用执行 Agent 的名称。真实创建者由 Notion 凭据身份决定。

## 怎么派单

卡片需要有标题、有效正文、状态「待办」、一个关联项目、已启用 Agent 和非空的「类型」。类型选项由看板管理，项目插件可按类型选择流程。任务不再填写执行机器；由关联的项目配置决定。建议先填正文、验收条件与项目，最后设为待办。

「执行人」支持 Codex、Claude Code 和 agy，其中 agy 仅在配置启用它的 macOS 上执行。旧看板的「执行 Agent」字段仍可用。不再限制首次接单的 Agent 永久担任主 Agent：卡片进入「待办」时，按当前生效的「执行人」（含子卡继承值）派单，效果等同于点名该 Agent。同一 Issue 内各 Agent 独立持有会话——首次参与创建会话，再次设为「待办」（无论是否切换执行人）或被评论点名时都会复用该 Agent 的原会话、生成新运行 ID，并带上任务正文变化、新增交付和可见评论（含未点名的补充），同时保留原工作区绑定、锁定会话保护、终态检查和同卡串行。手动处理的卡可选 `None` 或其他人工执行人（没有继承来源的卡也可留空），设为「待办」时不会自动接单；评论 `@` 只指定本轮执行人、不改变卡片默认执行人，手动卡仍可通过评论明确 `@` 一个 Agent。

使用父子卡时，在现有任务表启用 Notion 原生「子项目」。运行 `python3 -m notion_agent doctor` 可查看识别到的父项字段。若父项字段使用了自定义名称，在 `config.toml` 填写 `parent_property = "实际父项字段名"`，选择从子卡指向父卡的那一列。启用或改名后重启服务以重新读取表结构。

子卡的「项目」「执行人」「类型」逐项取值。子卡已填的值优先，留空的字段沿父卡向上寻找最近的已填值。例如，子卡只填「调研」，就使用祖先提供的项目和 Agent，以调研类型执行。要让一张子卡由自己处理，请为「执行人」选择 `None`，以覆盖父卡的 Agent。每次派发和评论续聊都会重新读取直接父卡的标题、正文和链接，写入子卡的运行快照并传给 Agent。多级祖先仅参与配置查找。

每张卡按自己的状态、评论和转派设置独立执行和验收。把父卡设为「完成」不会触发子卡或改变子卡状态。子卡要首次派单，仍需填写自己的正文并设为「待办」，也可以通过本卡评论派发。

新任务可先保留在「草稿」。本机待办校验失败（例如缺少类型、正文为空、项目指令不支持）会退回「草稿」，运行摘要保留未接单原因；修正后需要再次设为「待办」，不会在草稿阶段自动执行。执行已经开始后失败仍进入「需处理」。任务或项目正在编辑时仅跳过当前扫描；网络异常保留状态等待重试。

正文支持普通文本、列表、嵌套、代码块、表格、引用、明确链接以及直接上传到 Notion 的 PNG/JPEG 图片（直接父卡沿用同样的图片处理）；不自动递归读取外链。外链图片、非 PNG/JPEG 图片以及附件、子页面、同步块、嵌入数据库等暂不支持的块会阻止接单，并在运行摘要写明具体块与原因。完整回复以 Markdown 写入任务页的「对话记录」。每条回复和触发续聊的用户评论都有独立的折叠块，可以手动展开。标题显示角色名，时间和轮次信息在首行，用户评论用灰底区分。读取任务需求时只跳过服务创建的对话区块，页面其他位置补写的内容照常读取。原卡评论区继续用于 `@` 派发、开工通知和简短完成提示。开工通知独立发送和重试，任务可以先启动、先交付。写入结果不明时按本地回执对账，同一轮不会盲目补发。运行 ID、会话、进程、日志和协议 JSON 留在本地，任务页面隐藏「最近运行 ID」，运行摘要使用自然语言。长篇成果可另放协作文档。

### 任务正文图片与缓存

- 派单或评论续聊读取任务正文及直接父卡中的 `image` 块，保留正文顺序、图注与块 ID，并通过调度器现有的 Notion API 连接获取下载地址（仅首版支持直接上传到 Notion 的 PNG/JPEG）。
- 下载后的图片按内容 SHA-256 缓存在 `<state_dir>/image-cache/`，并在本地 SQLite 记录「图片块 ID + 最后编辑时间 → 内容哈希」。同一块未修改时直接命中缓存；不同块上传相同字节只保留一份文件；换图或缓存被清理后重新获取地址并下载。
- 缓存保留天数由 `config.toml` 的 `image_cache_days` 控制，默认 30 天，从最后一次使用起算；共用图片的任意一次使用都会刷新最近使用时间。调度器低频清理过期缓存，并保护正在执行任务引用的图片。
- 执行器接入：Codex 通过 App Server `localImage` 传图；Claude Code 通过 `stream-json` 图片内容块传图；macOS 上的 agy 通过 ACP `session/prompt` 图片块传图（启动前校验 `agentCapabilities.promptCapabilities.image` 能力声明）；pi 通过 RPC `prompt.images` 传图（启动后核验 `get_state` 返回的 `model.input`）。若配置关闭了 `live_steer = false`（回退旧版单次 CLI，pi 始终走 RPC 除外）、执行器未声明图片能力或图片下载/校验失败，沿用接单失败流程并在 Notion 写明图片及原因。

### 评论里派发和续聊

在 issue 的页面级评论或已有页面讨论线程中，直接输入 `@codex 请修正反馈`、`@claude review 当前改动`、`@agy 再检查一次` 或 `@pi 补充边界测试`。`@Claude Code` 也是有效写法。大小写不敏感，直接键入文字即可。

- 同一 issue 内各 Agent 独立持有会话：目标 Agent 已有本机会话就通过明确的会话 ID 续聊，首次加入则创建会话。无论由「待办」还是评论 `@` 触发，每轮都会生成新运行 ID，并收到任务及直接父卡正文的变化、新增交付（最后 48000 字符）和新增或修改过的可见评论（最后 24000 字符，含未点名的补充；评论触发附带截至触发评论的可见评论，本次指令完整保留）。
- 评论 `@` 只指定本轮执行人，不改变卡片的默认「执行人」；改派「执行人」后再设为「待办」即可按新执行人派单并复用其已有会话。每轮接单的 Agent 都会更新运行摘要、最近运行 ID 和任务状态：接单后进入「执行中」，交付后按本轮结果进入「待我验收」或「需处理」。
- 评论在草稿、待办、执行中、待我验收、需处理状态都可以派发；卡片处于「完成」或「放弃」时不再扫描评论，评论 `@` 不触发 Agent、不改变状态，也不补发未接单提示。接单前（读正文/指令前、写接单状态前以及图片下载后）会复查最新状态，避免扫描后用户刚关闭任务又被接走。重新打开卡片后允许新的 `@` 指令，调度器会基于关闭观测记录与重开时间推进该卡的评论截止时间，避免自动补跑关闭期间的旧 `@`（以及关闭前残留的待续聊补充和待自动转派）。接单仍需标题、有效项目、本机目录、非空任务类型，以及已启用的目标 CLI；评论可以替代空白任务正文，「执行人」可空。父子卡仍按各自状态独立调度，关闭父卡不影响开放子卡继承配置与正常派发。
- 常驻服务每轮查询一次候选任务，先处理评论，再从同一份列表筛出待办。当同一张卡同时触发「待办」状态与评论 `@` 时，优先由评论接单并跳过同轮待办派发，避免重复执行；若同目标 Agent 的新 `@` 评论恰好在待办接单前短暂窗口内到达，会随本轮待办一并带入并记入触发回执，下轮不再重派。同一 Issue 始终串行；不同 Issue 按实际执行目录判断互斥，普通项目不强制使用 Git：双方都属于 Git 工作区时（兼顾接单前尚未创建的独立 worktree），按 `git rev-parse --show-toplevel` 判断，相同工作区串行（含不同普通子目录），不同工作区可并行（包括同仓库不同 worktree、主工作区与独立 worktree、父仓库与已初始化的 Submodule 或普通嵌套仓库）；若任一方无法确定 Git 工作区，则回退到实际执行目录重叠检查，同目录或父子目录串行（保留符号链接与路径别名识别），独立目录可并行。需要注意，跨仓库操作（例如将 worktree 分支合入主工作区、在父仓库执行 `git submodule update`、修改共享 `.git` 元数据或跨目录读写文件）及项目外共享资源仍可能互相影响。`once` 仍最多执行一项。一条评论可以 @ 多个 Agent，按出现顺序分别派发；相同 Agent 重复出现只派发一次。同一张卡接单前，连续等待且点名同一 Agent 的有效评论会按时间顺序合并进同一轮（最早一条为主指令，后续为接单前补充），并逐条保存评论 ID 与目标 Agent 的派发回执；多目标评论按各目标分别记账，其他 Agent 仍按队列顺序独立执行。机器人作者的 `@` 评论也会正常触发派单与运行中补充；本机发送回执记录的程序评论按评论 ID 排除，不触发新执行（个人 API token 下程序回复可能归属到用户本人，同样按评论 ID 排除，保留该用户真正发送的指令）。
- SQLite 持久保存评论与 Agent 的派发回执、会话记录和回复回执。首次使用新版本初始化本机状态库时设定启用时间，之前的历史评论不补跑；之后服务离线期间的新评论会在恢复轮询后处理。已派发的同一评论对同一 Agent 不因编辑或重启再次执行，请新增评论表达新的请求。
- 配置缺失、原会话已永久锁定或会话 ID 缺失等接单失败，评论触发会在原讨论提示原因，待办触发会退回「草稿」并在运行摘要写明原因；可修正的问题在修正后自动重试（或重新设为「待办」），同一评论原因只通知一次。已接单但确定在 CLI 启动前失败时，回复会说明失败环节和重试方法。后续待办或点名沿用已有会话；如果该 Agent 的历史记录都能确认从未启动，则按首次派单处理。启动结果不明且缺少原会话 ID、项目/目录变化或本地运行记录丢失时，需要人工核对。

例如：Codex 首次「待办」写代码 → 评论 `@claude review 当前改动`（Claude 首次创建独立会话并回复，卡片默认执行人仍为 Codex）→ 补写说明后再把卡片设为「待办」继续原 Codex 会话 → 将执行人改为 Claude Code 后再设「待办」继续原 Claude 会话 → 切回 Codex 仍可继续原 Codex 会话。提交代码仍需用户在本次指令中明确授权，完成状态仍由用户验收后设置。

当前轮询页面级开放评论，不递归读取正文块的行内评论；已解决或删除的评论不可依赖此 API 获取，扫描前被解决的指令可能漏过。请在页面评论中派发，并保留讨论开放。评论读取行为依据 [Notion 官方说明](https://developers.notion.com/guides/data-apis/working-with-comments)。常驻服务与 `once` 均跳过「完成」和「放弃」卡片的评论扫描，以减少无效请求并避免已关闭卡片被重新派单。受限于轮询与 Notion API 语义，存在以下无法判断的边界：（1）两次轮询之间或服务离线期间，若卡片经历了「关闭 → 评论 `@` → 重新打开」且服务从未观测到关闭态，无法识别该评论发生在关闭期间；（2）Notion 的评论 `created_time` 与页面 `last_edited_time` 均为分钟精度，为避免重开后立刻发的 `@` 被吞，同分钟内的关闭期评论与重开后评论无法仅凭时间戳区分；（3）若服务离线期间用户先重开、再发 `@`、又在服务首次扫到重开前再次编辑页面，`last_edited_time` 会晚于该评论导致其被保守跳过，需新发一条评论触发；（4）Notion `PATCH pages` 无条件更新（CAS），在最后一次接单前复查之后、写入「执行中」之前的极短竞态窗口内关闭卡片，状态写入仍可能发生竞态（写入后、启动 CLI 前的关闭会被启动前核对拦截并保留对账，不启动 Agent）。只读请求（`GET` 和数据源查询 `POST .../query`）在遇到网络错误或 5xx 时会短暂重试（15 秒超时；快速网络异常/5xx 最多重试 2 次，超时最多重试 1 次），写请求保持不盲目重试并交由对账机制处理；临时网络异常触发的全局扫描退避上限收紧至 60 秒（限流与显式拒绝仍保持最高 300 秒退避）。

默认的直接目录模式适用于代码和调研任务，可使用非 Git 目录及已有未提交改动。项目指令、MCP、技能和记忆的加载效果需分别实测。

### 按项目启用内置 worktree

在 Notion「Agent 项目配置」中，照常把「本机目录」指向 Git 仓库根目录，机器需能从 `PATH` 找到 Git。推荐直接在项目表添加可选的 `Worktree` 复选框列（字段定义见 [notion/board.json](notion/board.json)）：

- **直接在线切换**：项目表包含 `Worktree` 复选框时，勾选后该项目的每张新卡强制使用独立 Git worktree，同项目不同卡可并行；未勾选时沿用仓库内 `.notion-agent.toml` 的配置，未配置时默认直接在项目目录串行执行。无需在仓库创建配置文件，也无需重启服务，下一轮轮询即生效。
- **优先级与兼容**：新卡首次接单时按以下顺序决定工作区模式：
  1. **Notion 勾选 `Worktree`**：强制使用内置 `worktree`，覆盖仓库内 `.notion-agent.toml` 的 `provider = "direct"`。
  2. **Notion 未勾选 `Worktree`、项目表缺失 `Worktree` 列，或仅使用 `config.toml` 的本地 `[projects]` 配置**：读取项目根目录 `.notion-agent.toml` 的 `workspace.provider`（例如 `provider = "worktree"` 仍沿用内置 worktree）：

```toml
[workspace]
provider = "worktree"
```

  3. **未配置 `.notion-agent.toml` 或未设置 `workspace.provider`**：默认使用 `direct` 直接目录模式。非法配置（例如 `Worktree` 字段类型不是 `checkbox`，或 `.notion-agent.toml` 语法/取值非法）仍会报错拦截。
- **接单与工作区创建**：接单确认后，从项目仓库当前 `HEAD` 的已提交代码创建每卡一个分支和工作区，分别命名为 `notion-agent/<卡片标识>` 和 `<state_dir>/worktrees/<卡片标识>`。工作区从第一次接单时的提交起步，主目录里的未提交改动、未跟踪配置（例如 `.env`）和本地依赖需另行准备。
- **切换只影响首次接单的新卡**：已有卡片在首次实际绑定工作区（创建 worktree 或在直接目录启动会话）后，后续的评论续聊、多 Agent 点名、自动转派以及服务重启后，均继续沿用首次绑定的目录和模式，不会因切换 `Worktree` 或修改 `.notion-agent.toml` 而迁移或中断。仍保留路径、分支安全检查与并发互斥保护：项目归属或「本机目录」变更、原 worktree 被移动/删除/改为符号链接或分支被更换时会拦截并提示核对；同一张卡始终串行；不同卡按实际执行目录的 Git 工作区根目录（`git rev-parse --show-toplevel`）判断互斥，因此主工作区与独立 worktree（含接单前尚未创建的内置 worktree）、同仓库不同 worktree 可并行，同一工作区（含不同普通子目录）仍串行，无法确定 Git 工作区时回退到目录重叠检查。
- **并行边界与产物**：并行仅隔离各自的工作区目录。跨仓库操作（例如将 worktree 分支合入主工作区、更新 Submodule、修改共享 `.git` 元数据或工作区外文件）以及端口、数据库、构建缓存等项目外资源仍可能互相影响；请按项目需要安排并发任务。「运行摘要」显示分支，「对话记录」给出实际路径与起点提交。可在执行机器用 `git -C "<工作区>" diff <起点提交>` 查看当前改动，再用 `git -C "<工作区>" status --short` 查看未跟踪文件。交付后保留工作区和分支（包括移到「完成」之后），提交、推送、合并和清理由用户决定；需要用原会话续聊或通过 `explain` 查看时请保留该目录。
- **已用 `.notion-agent.toml` 启用 worktree 的项目平滑迁移**：在 Notion 中新增 `Worktree` 复选框列时，已有行默认未勾选（`false`），但未勾选不会覆盖本地 `.notion-agent.toml`，因此不会导致原有 `provider = "worktree"` 项目误切回直接目录。建议先运行 `python3 -m notion_agent doctor` 校验字段类型为 `checkbox`；如需改由 Notion 统一控制，可先在对应项目勾选 `Worktree`，确认所有执行机均已升级后再按需移除仓库里的 `.notion-agent.toml`。若要对已配置本地 `provider = "worktree"` 的项目切回直接目录，需保持 Notion 未勾选并移除或修改 `.notion-agent.toml` 中的 `workspace.provider`。

### 运行中补充指令

- 常驻服务下，在**同一卡片**新增 `@正在运行的Agent 实际补充内容`。即使普通并发槽已满，仍会按 `poll_seconds` 检查活跃卡片。指令不撤销已完成的工具动作；轮次比轮询短时，可能来不及送进当前轮。
- 回执在触发评论所在的讨论中区分「补充已送入当前轮」「将沿原会话续聊」「已由原会话的后续输入处理」及「无法确认」。不同 Agent 的点名仍按普通派单处理；不同时运行同一卡的两个 Agent。
- 按评论 ID 和 Agent 持久去重。若服务中断或协议未确认接收，保留不确定状态、不自动重投；先检查原轮结果，再决定是否新发评论。明确没进原轮的补充才能按原会话续聊。已进入原轮的补充不会作为后续评论指令再次送入。
- 接单前记录已有开放评论的 ID，用来区分同一分钟的旧评论和新补充。如果拉取基线失败，则退回保守的时间比较，可能漏过开工同一分钟的补充。若 Agent 在创建会话前启动失败，只尝试续接同卡、同 Agent、同项目目录下可确认的原会话；找不到时会回执说明，不会反复重试。
- 本机验证版本：Codex CLI `0.169.0`（App Server `turn/steer` 绑定线程与轮次）、Claude Code `2.1.308`（Agent SDK 兼容的 CLI 双向 `stream-json`，用结果中的消息 UUID 区分原轮与下一轮；首条结果后最多再等 30 秒确认，仍受全局超时限制）、agy `1.5.23`（`agy acp`）、pi `1.11.0`（`pi --mode rpc`，运行中补充通过 `prompt` + `streamingBehavior: "steer"` 发送，空闲竞态下转为同进程续跑，非实时打断进行中的工具调用）。可对任一 Agent 配置 `live_steer = false` 关闭运行中补充（Codex/Claude Code/agy 回退旧 CLI，pi 保持单轮 RPC）；`once` 不开实时扫描。Codex App Server 支持配置参数 `--sandbox`、`--model`、`-c`、功能开关及 `--strict-config`；其他旧 `exec` 专属参数需先迁移。
- agy 接单取决于本机 Agent 配置及 CLI 是否可执行。权限统一由 `[permissions]` / `[agents.agy.permissions]` 声明：未配置 `profile` 时默认 `workspace_write`（保留沙箱与工作区内限制，拒绝协议审批请求）；如需放开 agy 权限，在 `[agents.agy.permissions]` 显式配置 `profile = "full_access"`。请在服务账号与实际项目路径下核对模型、代理及自定义权限规则。

最终回答须包含完整结果和最后一行验收 JSON（提示词由服务生成）。进程退出码 0、CLI 协议成功、明确声明满足验收条件，才进入「待我验收」；否则「需处理」。Claude Code 和 agy 报告的工具权限拒绝也会阻止交付成功。AI 的声明是交付依据，成果质量和验收仍由用户判断。

### 启用 agy

先用运行服务的账号登录 agy，确认 CLI 的绝对路径。项目配置中的执行机器需与 `machine_id` 一致。在该机器的 `config.toml` 加入以下配置。

```toml
[agents.agy]
command = "/Users/your-user/.local/bin/agy"
enabled = true

[agents.agy.proxy_env]
HTTPS_PROXY = "socks5://127.0.0.1:7890"

# 可选。以下配置只应用于调度器启动的 agy 会话；未配置 profile 时默认 workspace_write。
# 方式 1：如需完全放开 agy 权限，设为 profile = "full_access"（不要同时配置 ask/deny）：
# [agents.agy.permissions]
# profile = "full_access"
#
# 方式 2：保持受限沙箱并配置细粒度规则：
# [agents.agy.permissions]
# profile = "workspace_write"
# deny = ["command(git push)"]
# ask = ["command(npm publish)"]
```

`proxy_env` 支持 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 及其小写写法。调度器启动绝对路径指定的 CLI，配置值只传给 agy 子进程。使用代理时填该机器实际可访问的地址。

权限策略统一通过 `[permissions]`（全局默认）与 `[agents.<name>.permissions]`（单 Agent 覆写）声明，在每次任务接单时解析一次并写入运行快照（正在执行的轮次始终沿用该快照；后续评论续聊按最新配置重新解析并记录到新一轮快照）：

- **能力边界**：各 CLI 语义不同，调度器只接受该 CLI 能可靠表达的档位，不支持的组合会在加载配置与 `doctor` 时直接报错：
  - **Codex**：支持 `read_only`、`workspace_write`、`full_access`、`custom`；统一档位下 `exec`（单次）与 `app-server`（live）均显式传入沙箱参数与 `-c approval_policy="never"`；未配置或 `custom` 模式原样沿用 `args`，快照标记 `tool_approval = "unmanaged"`（不将用户自定义 `args` 误报为已拒绝审批）。
  - **Claude Code**：支持 `full_access`、`custom`（不将 `dontAsk`/`plan` 伪装为等价的工作区或只读沙箱）；未配置时兼容旧 `args`。
  - **agy**：支持 `workspace_write`（默认）与 `full_access`。`workspace_write` 使用 `--sandbox`、`auto` 模式及工作区内设置，可搭配 `allow` / `ask` / `deny` 细粒度规则数组；`full_access` 使用 `--dangerously-skip-permissions`、关闭终端沙箱、允许工作区外访问、设置 `toolPermission = "always-proceed"` 且不切回 `auto` 模式。由于尚未经真实端到端轮次验证 `--dangerously-skip-permissions` 与 `ask`/`deny` 的优先级，当前明确禁止在 `full_access` 下同时配置 `ask`/`deny` 规则，避免误以为拒绝规则有保障。
  - **pi**：支持 `full_access`、`custom`（未配置时沿用 `args`；pi 无内建 OS 沙箱与工具审批回调，以当前 OS 用户权限直接执行工具，不将自身伪装为 `workspace_write` 或 `read_only`）。
- **审批与沙箱约束（跨运行路径一致）**：`tool_approval` 与 `profile` 独立建模，并按各 Agent 在 live 协议路径与单次 CLI 路径上能可靠兑现的范围严格校验，不可靠或跨路径不一致的组合会在启动前报错：
  - `Codex`：统一档位下仅支持 `tool_approval = "deny"`（`exec` 与 `app-server` 均显式注入 `-c approval_policy="never"`，live 路径同时传 `approvalPolicy="never"` 并拒绝未授权回调）；`custom`/`legacy_args` 下标记为 `unmanaged`（由自定义 `args` 决定，且不允许同时声明 `tool_approval`）。
  - `Claude Code`：`not_applicable`（无协议审批回调，不支持配置 `tool_approval`）。
  - `agy`：`workspace_write` 仅支持 `tool_approval = "deny"`（ACP 与单次路径均拒绝审批）；`full_access` 仅支持 `tool_approval = "auto_approve"`（传入 `--dangerously-skip-permissions` 与 `always-proceed`，无法可靠保证拒绝审批，配置 `tool_approval = "deny"` 会直接报错）。
  - `pi`：`not_applicable`（无协议工具审批回调；无人值守模式下收到 `extension_ui_request` 的 `select`/`confirm`/`input`/`editor` 交互弹窗会自动回复 `cancelled: true` 并记录 `notion_permission` 审计日志）。
  - 用户输入（`requestUserInput`）、MCP `elicitation`、动态权限扩展（`item/permissions/requestApproval`）及未识别请求在无人值守模式下始终拒绝，并在 `events.jsonl` 记录 `notion_permission` 审计事件。
- **旧参数兼容与冲突检查**：Codex 与 Claude Code 在未配置 `profile` 时原样保留旧 `args`；若同时配置了统一 `profile` 和冲突或扩展工作区边界的参数（如 Codex 的 `--sandbox`/`-s`/`-s<值>`/`--ask-for-approval`/`-a`/`-a<值>`/`-p`/`--profile`/`-c sandbox_mode=...`/`--add-dir`/`--cd`/`-C`/`-C<值>`/`--worktree` 等，Claude Code 的 `--permission-mode`/`--dangerously-skip-permissions`/`--restricted`/`--add-dir`/`--worktree`/`-w` 等），启动与 `doctor` 会明确报错；如需继续使用自定义目录或参数，可显式设置 `profile = "custom"`。
- **诊断提示**：`python3 -m notion_agent doctor` 展示每个 Agent 的配置意图、来源与调度器生成的权限参数；实际权限仍受各 CLI 版本、账号策略及本机外部配置影响。已检测到的权限拒绝会使该轮交付判为「需处理」，即使 CLI 退出码为 0。参考 [Antigravity ACP](https://antigravity.google/docs/ide/extensions/acp/)、[CLI 非交互模式](https://antigravity.google/docs/cli/headless/) 和 [权限规则](https://antigravity.google/docs/permissions/)。

1. 在部署目录运行 `python3 -m notion_agent doctor`，核对本机 agy 配置和 Notion 看板。
2. 确认任务看板「执行人」和可选执行记录表的 `Agent` 字段包含 `agy`。
3. 用关联到本机项目的测试卡派单，完成后在同一张卡评论 `@agy 请继续`，检查回复和会话是否正常。

### 启用 pi

在已安装并完成本机登录/模型配置的机器上，于 `config.toml` 增加 `[agents.pi]`。调度器统一使用 `pi --mode rpc` 启动，默认沿用本机 pi 的模型、扩展与账号配置（不硬编码模型、不切换账号），并默认附加 `--offline` 与 `--no-approve`（忽略不受信任的项目本地 `.pi/` 配置）。

```toml
[agents.pi]
command = "/Users/your-user/.local/bin/pi"
enabled = true
# args = []

# 如启用了全局 [permissions] 且为 workspace_write/read_only，请为 pi 显式配置：
# [agents.pi.permissions]
# profile = "full_access"
```

- 请勿在 `[agents.pi].args` 中传入 `--mode`、`--print`/`-p`、`--session`、`--session-id`、`--continue`/`-c`、`--resume`/`-r`、`--no-session` 或 `--fork`，这些模式与会话参数由调度器统一接管。
- 续聊前先核验历史记录中的 `session_file` 仍存在，再通过 `--session <session_file>` 启动并用 `get_state` 核验 `sessionId` 一致且 `messageCount > 0`，每轮均持续传入 `--append-system-prompt` 防止 pi 在续聊时清除工作空间说明与调度协议，结束前再复核会话未发生漂移。
- 运行中补充指令通过 `prompt` + `streamingBehavior: "steer"` 发送：流式中排队注入、恰逢空闲时在同一进程转为新一轮继续执行；对 `/` 开头的提示或补充自动加前缀保护，避免被当作斜杠命令吞掉；收到 `extension_ui_request` 交互弹窗自动回复取消，避免无人值守阻塞。
- 仅当 `agent_settled(aborted=false)` 且末条助理 `message_end` 的 `stopReason == "stop"` 时才判定协议成功；遇到工具副作用、截断、中止、非 JSON 污染或进程中断时不误报成功且不自动重跑。
- 启用步骤：运行 `python3 -m notion_agent doctor` 核对配置，确认任务看板「执行人」（及可选执行记录表 `Agent` 字段）包含 `pi`，再用测试卡验证派单、图片与 `@pi` 续聊。

## 按 Issue 禁用 Agent 记忆

任务看板支持可选复选框 `禁用记忆`。旧看板缺少字段或卡片未勾选时，Agent 沿用原 `args` 启动参数。每次派单、评论续聊或转派都会读取本次卡片快照。勾选只作用于即将启动的进程；续聊沿用原会话，之前进入历史的内容仍然可见。

勾选 `禁用记忆` 时附加的参数统一在各执行机的 `config.toml` 中按 Agent 配置为 `disable_memory_args`，调度器按列表顺序追加到 `args` 之后，不再硬编码开关或自动猜测 MCP 名称。有记忆插件的 Agent 需在对应配置段中声明关闭参数；未配置 `disable_memory_args` 时，默认该 Agent 本机无记忆，勾选 `禁用记忆` 后正常启动且不附带额外参数（可用 `doctor` 核对各 Agent 的实际配置）。

```toml
[agents.Codex]
args = ["--sandbox", "workspace-write"]
# 仅在插件/Hook 提供记忆时，关闭三个开关即可；如本机另有独立注册的记忆 MCP，
# 在同一列表中显式追加 "-c", "mcp_servers.<服务名>.enabled=false"。
disable_memory_args = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]

[agents."Claude Code"]
args = ["--permission-mode", "dontAsk"]
disable_memory_args = ["--safe-mode"]
```

- **Codex**：按顺序追加 `[agents.Codex]` 中的 `disable_memory_args`。请在本机服务账号下用 `codex --disable plugins mcp list` 核对是否存在独立注册的记忆 MCP：插件提供的 MCP 会随 `--disable plugins` 关闭，不要再为未独立注册的服务名传入 `mcp_servers.<name>.enabled=false`（否则 Codex 会报 `invalid transport` 退出）；确有独立注册服务时，在同一 `disable_memory_args` 数组中显式追加 `"-c", "mcp_servers.<服务名>.enabled=false"`。
- **Claude Code**：按顺序追加 `[agents."Claude Code"]` 中的 `disable_memory_args`（通常为 `["--safe-mode"]`；本机核对版本会同时关闭内建自动记忆、自定义插件、Hook、MCP、技能和 `CLAUDE.md`，内建终端仍遵循该机原有的工具权限）。
- **agy**：不支持自定义 `disable_memory_args`；未配置时默认无记忆，勾选 `禁用记忆` 的卡片可直接指派、评论 `@agy` 或自动转派给 agy 正常执行。

**从 `memory_mcp_servers` 迁移**

原 `[agents.Codex]` 下的专用字段 `memory_mcp_servers` 已移除；若 `config.toml` 仍保留该字段，加载配置和 `doctor` 会直接报错并提示迁移。迁移步骤：

1. 删除 `[agents.Codex]` 中的 `memory_mcp_servers`。
2. 在各机服务账号下执行 `codex --disable plugins mcp list`：
   - 若无独立记忆 MCP（记忆仅由插件或 Hook 提供）：配置 `disable_memory_args = ["--disable", "plugins", "--disable", "hooks", "--disable", "memories"]`。
   - 若存在独立注册的记忆 MCP（例如 `hindsight`、`openviking`）：在同一数组中显式追加对应的 `"-c", "mcp_servers.<服务名>.enabled=false"`。
3. 如该机需对 Claude Code 使用 `禁用记忆`，在 `[agents."Claude Code"]` 中补充 `disable_memory_args = ["--safe-mode"]`。

**Review 通过后上线**

1. 等各执行机当前任务结束，部署已审阅代码，并按上方迁移步骤更新各机 `config.toml`。
2. 在任务看板新建名为 `禁用记忆` 的 Checkbox 属性，模板默认留空。运行 `python3 -m notion_agent doctor` 检查看板、CLI 和各 Agent 的 `disable_memory_args`。
3. 在空闲时重启服务。Linux 用 `systemctl --user restart notion-agent`，macOS 用 `launchctl kickstart -k gui/$(id -u)/top.mclab.notion-agent`。
4. 用测试卡做一次未勾选派单，然后勾选并在评论 @ 原 Agent。检查同一会话的两次启动参数，并对照记忆插件/Hook 或独立记忆 MCP 的活动记录，确认勾选轮次记忆已隔离；取消勾选后再续聊，确认恢复正常配置。

## 同卡 Agent 转派

默认的 `single` 流程允许 Agent 在未关闭的任务卡上转派，配置启用 agy 的 Mac 可使用 `@agy`。不需要在任务看板配置「禁用 Agent 转派」或「允许 Agent 转派」复选框（如旧看板仍保留该列也会被自动忽略）。

Agent 在可见回复的最后单独写一行交办，验收 JSON 照常放在下一行。例如：

```text
@claude 请审查路由改动，有问题请叫我继续修。
```

Claude 的审查意见会回到同一讨论。如果需要 Codex 继续，Claude 可以在回复末行写 `@codex 请修正上面提到的问题`，由调度器恢复发起方的原会话。只回复审查结果就到此结束。文中引用和带引用标记的示例不会派单。

转派没有次数上限。用户手动 `@` 与外部机器人评论 `@` 始终可用。自动运行的回复标有「自动派单」或「自动续跑」，执行记录中也有对应的触发方式。

## 项目流程插件（实验）

在 Notion 项目表的 `Harness` 单选列选择 `review`（agy 开发、Codex 审查）或 `scaffold`（先确认框架再实现）。留空默认 `single`。受信任的项目脚本 `.notion-agent/harness.py` 优先于内置流程。选择「关闭」停用脚本和自动转派。任务表可选添加文本字段「流程阶段」展示当前节点与实际 Agent，Issue 正文独立维护「流程历史」记录各阶段耗时与结果（缺列或 `single`/「关闭」保持兼容）。[配置与示例](examples/harness/README.md)

## 执行进度

每轮任务执行时，「运行摘要」显示进度条、当前阶段和预计剩余时间。Agent 在开工制定计划后、切换阶段时，或持续工作约三分钟后有机会时刷新本轮报告。服务按配置的轮询间隔（默认 30 秒）扣减预计剩余时间，只在显示内容变化时回写。看板扫描退避期间，进度仍按原间隔尝试更新。超过原估计时显示「已超出预计时间」，任务继续执行。Agent 长时间等工具返回时，阶段更新也会延后。

进度适用于首次派单、评论续聊和自动转派。运行摘要接收当前执行中的运行更新，交付后显示结果摘要。Codex、Claude Code、agy 和 pi 共用提示词，统一通过终端调用本地命令上报进度（例如 `notion-agent progress 35 8 "检查代码"`，预计剩余分钟未知时填 `null`），不再在助理回复正文中输出进度 JSON；最终答复与验收 JSON 协议保持不变。调度器启动执行器时会自动将 `notion-agent` 加入子进程 `PATH` 并注入本轮运行环境变量（`NOTION_AGENT_RUN_DIR`、`NOTION_AGENT_RUN_ID`、`NOTION_AGENT_ATTEMPT`）。命令不需要 Notion 凭据，只向本轮运行目录原子写入 `progress.json`，确保并发任务和重试之间不会串用进度；调度器读取 `progress.json` 按上报时间倒计时并复用现有回写逻辑。若在受限沙箱下无法写入运行目录或命令上报失败，Agent 会忽略错误并继续执行主任务。

Notion API 间歇失败时，「运行摘要」同时区分等待接单、Agent 正在执行与结果待回写重试：

- 评论触发的任务接单时，用触发评论发布时间与实际接单时间计算接单等待时长；原有执行耗时仍单独从实际接单时间算起。全局扫描失败只保存在本地 `network_retries`（可通过 `python3 -m notion_agent status` 查看）和服务日志，不归因到具体任务卡，也不向所有卡片广播错误。
- 已识别到具体任务的接单前失败或结果回写失败会按阶段记录重试次数与等待时间，并在 Notion 写入可用且文案变化时更新运行摘要（如「等待接单 · 已重试 2 次 · 等待 3 分钟」「结果待回写 · 已重试 3 次 · 等待 4 分钟」）。暂时完全连不上 Notion 时仅保留本地记录，恢复后补写归属于当前任务的等待或重试事实。
- 只有当前运行（本地最新且远端最近运行 ID、路由与状态均匹配）可更新自己的运行摘要，旧运行的重试状态不会覆盖新一轮。

## 耗时统计

任务库可添加三个 number 字段：`最近耗时（秒）`、`累计耗时（秒）`、`执行次数`，并在视图和页面布局中隐藏。三者全部存在时，服务在结果交付后单独写入统计，写入失败不影响评论和状态；全部未添加时保持原行为，部分缺失或类型不符时 doctor 报错。

耗时为本地记录的接单时间到执行结束时间之差，包含启动准备，不包含排队、人工等待和结果回写重试。统计包含同一 issue 的首次执行、评论续办和附属 Agent，成功与失败均计入；未接单、缺少有效起止时间的记录不计入。服务从本机保存的运行历史重算绝对值，重试回写不会重复累加；迁移机器时需一起迁移该 issue 的本地历史。历史记录不完整时统计也不完整，服务中断后恢复的结束时间可能晚于实际进程结束时间。

## 解释已交付任务

看完任务交付后，如需直接追问最近已交付的执行人 Agent「为什么这么做」「带我走一遍改动」或「这些测试证明了什么」，可在执行该任务的本机打开只读原生会话分支：

```sh
python3 -m notion_agent explain "<Notion 任务分享链接>"
```

如果不在配置文件所在目录执行，可通过 `--config` 指定配置文件路径：

```sh
python3 -m notion_agent --config /path/to/config.toml explain "<Notion 任务分享链接>"
```

- 链接来源：在 Notion 中打开具体任务卡，点击「分享 → 复制链接」。支持标准页面链接（`notion.so`、`*.notion.site`、`app.notion.com/p/...`）以及看板侧边／居中预览链接（含 `?p=<卡片 ID>`）。
- 记录选择：只读取本机现有运行记录（不访问 Notion API、不持有服务锁，也不影响原任务的派发和交付），自动选取该任务最近一轮已交付的当前执行人运行（切换执行人并经「待办」交付后会跟随新执行人），跳过仅单轮评论点名的协作运行、未交付运行及人工 `resolve` 解除的运行。
- 会话分支：首版支持 fork Codex 和 Claude Code 会话，并在该运行的项目目录启动默认只读的独立交互会话（使用本机仍可用的会话历史）：
  - Codex：`codex fork --sandbox read-only --cd <项目目录> <SESSION_ID>`
  - Claude Code：在 `<项目目录>` 执行 `claude --resume <SESSION_ID> --fork-session --permission-mode plan`
- 错误提示：链接无效、本机没有该任务的已交付主 Agent 记录、该 Agent 不支持 fork（如 `agy`）、运行记录缺少会话 ID、项目目录不存在或 CLI 不可执行时，命令会输出明确提示并以非零状态退出。

## 查看和恢复

可选的 `execution_data_source_id` 指向共用执行记录表。字段为：`执行` title、`任务` relation（关联任务库）、`Agent` select、`执行时间` date、`耗时（秒）` number、`结果` select（执行中／待我验收／需处理）、`触发方式` select（任务派单／评论续聊／自动派单／自动续跑）、`机器` rich_text、`运行 ID` rich_text、`开始时间（原始）` rich_text、`结束时间（原始）` rich_text。可另加分钟公式和原生时间线视图；原始表收纳到后台数据即可。

每次派单或评论续聊创建一行，开始写入时间，结束补齐范围、时长和结果；失败或中断也保留记录。运行记录保存远端行 ID。创建请求被明确拒绝后可以重试；响应丢失时按运行 ID 对账，无法确认时保留在本地待补写队列，不重复建行。

执行记录表不可用时服务仍能启动，`doctor` 会报告问题。执行记录和耗时字段的回写失败不阻止 Agent 执行、评论回复或状态更新，原因记录在本地 SQLite 的 `stats_outbox`，按 60 秒起翻倍、最长 1 小时的间隔重试；`status` 命令会列出待补写项。Notion 日期字段在本次实测中回读到分钟，精确 ISO 起止时间另外保存在隐藏的原始时间字段，耗时数字精确到毫秒；时间线用于看执行分布，不是秒级性能分析图。配置留空不创建执行记录。

```sh
python3 -m notion_agent status
python3 -m notion_agent logs RUN_ID
```

`.state/runs/<run-id>/` 下保留需求快照、提示词、结构化事件、stderr 和最终回答。实际代码及产出保存在对应运行的工作目录（项目目录或卡片 worktree）。会话 ID 来自 CLI 真实输出。自动续聊通过上面的评论指令完成。手工恢复会话可在原工作目录使用 `codex exec resume SESSION_ID`、`claude --resume SESSION_ID` 或 `agy --conversation SESSION_ID`。先停止服务并核对卡片，手动恢复不会自动接回原 worker。

- SQLite 使用 DELETE 日志模式，状态保存在运行目录的 `.state` 下；先记领取，再写 Notion「执行中」和运行 ID，确认成功后启动进程。
- Agent 完成后先在本地保存完整交付，再写入正文「对话记录」，发送简短评论通知并更新状态。写入回执和对账信息保存在本地。响应丢失时先查证写入结果，长回复只续写缺少的区块。无法唯一确认时保留待回写状态。
- 评论对账兼容个人 API token 的用户作者与集成机器人作者，仍要求正文、署名、讨论线程和发送前快照匹配。
- 服务中断后检查 PID 和进程启动时间；旧进程尚在时暂停接单。进程已结束时保留工作区并报告「需处理」，不自动重跑。
- 若恰好崩溃在启动进程和保存 PID 之间，进入本地 `hold`，本机暂停接新任务；旧进程仍存活（包括 Agent 已结束但 PID 仍在）时同样暂停。创建 worktree 期间非正常中断也会进入 `hold`，需核对 Git 进程、目录及分支后再解除。
- 运行已结束且进程确认退出后，回写故障只影响原任务：原卡不可访问、进入回收站、交付写入失败或评论无法确认时保持待交付，失败原因和次数记在本地运行记录（`status`、`logs RUN_ID` 可查），下轮自动重试；运行 ID／路由／状态被人工修改时进入 `hold`。其他待办照常接单。同一任务在对账完成前不会被退回草稿、不提示接单问题，也不会启动新运行。
- `SIGINT`／`SIGTERM` 停止接单，终止所有正在执行的 Agent 进程组并等待清理，保留待回写交付。下次启动补写。
- Notion 网络失败或限流采用退避；旧版结果块回写继续兼容。原生评论没有服务端幂等键，若不确定的评论被解决或删除而无法对账，需要人工核对。Notion 状态不是跨机器原子锁，不承诺全局 exactly-once。

人工核对旧进程、原会话和工作区，确认任务已经结束后，可解除本地阻塞：

```sh
python3 -m notion_agent resolve RUN_ID --confirm-stopped
```

resolve 会保留所有记录与产物，不写 Notion、不杀进程，也不执行任务。若需要重派，先确认旧运行结束和结果已处理，再把原卡移回「待办」，不要清空「最近运行 ID」。同机已结束运行的卡片重置后会生成新 ID，并按当前生效的执行人复用该 Agent 在本卡的已有会话（首次参与则新建会话）。来自另一机器或本地状态丢失的运行不自动接管。

运行约定：每台机器 ID 唯一，每套任务库和机器在本机只运行一个 worker；各机器保留独立的持久状态目录，不共用同一套运行记录或删除状态。状态目录锁和本机按机器/任务库的锁同时约束重复进程。多台机器分别运行同一程序、使用各自项目映射，仅领取指定给自己的任务。

## 后台服务

```sh
python3 -m notion_agent service-files
```

生成包含当前 Python 绝对路径、项目目录和配置路径的服务文件。生成文件本身不安装服务。先通过 doctor、register、dry-run 和真实 once 验证，再安装。

macOS：

```sh
mkdir -p ~/Library/LaunchAgents
cp deploy/generated/top.mclab.notion-agent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/top.mclab.notion-agent.plist
launchctl print gui/$(id -u)/top.mclab.notion-agent
# 停止
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/top.mclab.notion-agent.plist
```

日志在 `.state/service.log`。服务会在用户登录后启动。关闭终端可继续运行；Mac 睡眠或离线时无法接单。改完机器名后重启服务，并在项目配置中填写匹配的执行机器。

Linux（在 Linux 上重新生成服务文件）：

```sh
mkdir -p ~/.config/systemd/user
cp deploy/generated/notion-agent.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now notion-agent
journalctl --user -u notion-agent -f
# 停止
systemctl --user disable --now notion-agent
```

用户退出登录后是否继续运行取决于机器的 systemd lingering 配置。

## 实际验证范围

```sh
python3 -m unittest discover -s tests -v
```

模拟测试覆盖评论续聊与多 Agent 派发、按当前执行轮次更新状态、评论重复扫描与重启去重、原会话缺失与失败重试、非关闭状态评论派发与完成/放弃拦截及重开截止，以及重复领取、写入成功但响应丢失、回写重试不重执行、人工改派、空正文、未知项目、多机筛选、重置重派、进程身份、启动窗口崩溃、子进程超时及项目目录直接执行。

已通过 Notion 插件读需求、读真实 schema 和原卡片，并增量补齐机器、项目、运行 ID、运行摘要及「需处理」状态；已有卡片未修改。本机 Codex 和 Claude Code 参数通过已安装版本 help 核对。

已通过真实 Codex 任务验证接单、执行、测试与结果回写，已安装本机 launchd 服务。Notion 项目表与直接目录执行另有针对性测试。评论功能已实测读取真实 issue 评论和解析作者类型，Codex resume 与 Claude --resume 参数经本机 CLI help 核对，续聊进程调用通过模拟 CLI 子进程验证。尚未完成评论派发的真实双 Agent 跨轮闭环、Claude 真实闭环、后台 MCP/技能/OpenViking 全面验证、第二台机器及 systemd 验收。

agy 1.5.20 已在 Mac 的临时 launchd 作业中通过只读派单、同会话续聊和权限拒绝测试，测试使用真实 CLI 和模拟 Notion 回写。Linux 路由由模拟平台测试覆盖。Codex 与 Claude Code 的本机只读 CLI 回归均通过。正式看板的 agy 闭环在部署后验收。

`explain` 的链接解析、运行筛选、两种 CLI 参数和错误提示已通过单元测试与模拟子进程验证。Codex CLI 已用模拟历史在终端打开分支，并确认源会话记录保持原样。Claude Code 的真实历史会话仍待交互测试。

Notion 接口依据：[数据源查询](https://developers.notion.com/reference/query-a-data-source)、[追加结果块](https://developers.notion.com/reference/patch-block-children)、[数据源 schema](https://developers.notion.com/reference/update-a-data-source)。
