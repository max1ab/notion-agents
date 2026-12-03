# Windows 部署说明（本机实测）

仓库原版只支持 macOS/Linux。本机（Windows 11，Python 3.12）部署时做了以下适配，让 Notion 看板派发的任务能在 **Codex 桌面 App** 和 **Antigravity App** 的对话列表里直接看到。

## 代码改动

| 文件 | 改动 |
| --- | --- |
| `notion_agent/store.py` | Windows 用 `msvcrt.locking` 代替 `fcntl`，锁目录改为用户临时目录 |
| `notion_agent/runners.py` | 进程身份/终止改为 Windows 实现；Codex 走 `codex_app`，agy 走 `agy_app` |
| `notion_agent/codex_app.py` | **新增**。用 `codex app-server`（JSON-RPC over stdio）执行任务。`codex exec` 产生的会话 `source=exec`，桌面 App 侧边栏不显示；app-server 创建的会话 `source=vscode`，会正常出现在对话列表，支持 `thread/resume` 续聊 |
| `notion_agent/agy_app.py` | **新增**。用 Antigravity App 的本地 agent API（`language_server.exe agentapi new-conversation / send-message`）执行任务。`agy` CLI 的会话存在 `~/.gemini/antigravity-cli`，App 不显示；agentapi 的会话直接出现在 App 侧边栏 |
| `notion_agent/cli.py` / `config.py` / `worker.py` | Windows 信号处理、允许 agy 在 Windows 启用 |

子进程会清掉继承自桌面会话的 `CODEX_*` / `BROWSER_USE_*` 环境变量，否则派生的 Codex 会去连父会话的私有 helper 管道并报 `app runtime provisioning service is unavailable`。

## 本机配置

- `config.toml`：`machine_id = jasper-win`；`data_source_id` / `projects_data_source_id` / `kinds_data_source_id` 指向 Notion 的「任务看板」/「Agent 项目配置」/「Agent 类型配置」数据源；`projects_root = D:\Work`、`auto_create_project_dirs = true`、`claim_unassigned_projects = true`、`sync_ide_projects = true`（在 Notion 新建项目后自动认领到 `jasper-win`、创建 `D:\Work\<项目名>` 文件夹、回写 Notion，并在 Antigravity 与 Codex 中同步创建同名 `Project` 映射该文件夹；在 Notion 新增任务 `类型` 后自动在「Agent 类型配置」与 `prompts/kinds/` 生成对应提示词）；`[agents.Codex]` 指向 `codex.exe`；`[agents.agy]` 指向 `%LOCALAPPDATA%\agy\bin\agy.exe`
- `.env`：`NOTION_TOKEN=...`（integration `notion-agents`，权限含读取/更新/插入内容与评论）
- Notion：页面 `Notion Agents` 下有 `任务看板`、`Agent 项目配置` 和 `Agent 类型配置`

## 常驻服务

计划任务 `notion-agent`（登录自启，隐藏窗口）运行 `deploy/run-worker.ps1`，每 30 秒轮询，日志在 `.state/service.log`（UTF-8）。

```powershell
Get-ScheduledTask -TaskName notion-agent
Stop-ScheduledTask  -TaskName notion-agent
Start-ScheduledTask -TaskName notion-agent
```

## 验证脚本

- `deploy/bootstrap_notion.py`：创建项目表、任务看板和项目行（可 `--projects-source/--tasks-source` 复用已有库）
- `deploy/notion_task.py`：新建/更新任务卡或发评论
- `deploy/probe_execute.py`：不经 Notion，直接跑一次 `runners.execute`（Codex 或 agy）
- `deploy/inspect_codex_threads.py` / `inspect_agy_summaries.py`：只读查看 Codex 线程与 Antigravity 会话索引
- `deploy/list_runs.py <page_id>`：列出某张卡的全部本地运行（触发来源、续聊会话、状态）

## 派发方式（本机默认）

`config.toml` 里 `trigger_source = "both"`，正文和讨论两条路都保留（可改为 `body` / `comments` 只留一条）：

| 来源 | 写法 | 说明 |
| --- | --- | --- |
| 正文编辑区 | 在任务页正文写一段 `@codex 具体要求`（或 `@agy` / `@claude`） | 任意状态都会被扫描（「草稿」除外，避免边写边触发）。同一段落只派发一次；改了段落内容即视为新指令重新派发。新卡没设执行人时，正文里的 `@` 直接作为首次指派 |
| 讨论区评论 | 评论里写 `@codex 具体要求` | 行为与原来一致；机器人自己发的评论不会触发 |

两种来源都会：

- 把回复写进正文「对话记录」，条目分别标注「编辑区」或「评论」；
- 在评论区发开工通知和完成提示；
- 在同一张卡上**始终续同一个 Agent 的同一个 CLI 会话**：首轮任务、评论续聊、正文续聊、以及把卡重置回「待办」后的重派，都走 `resume`。CLI 没有确认恢复到原会话时，这一轮标记「需处理」，不会悄悄另开会话。
