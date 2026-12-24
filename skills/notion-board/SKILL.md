---
name: notion-board
description: 使用 notion-agents 的 Notion 任务看板查进展、创建 Issue 或子任务、派给 Codex / Claude Code / agy / pi、评论续聊、等待本机交付与验收。适用于从本地会话操作任务看板、监测本机任务结果或接收调度器派单。普通 Notion 文档编辑无需此 Skill。
---

# Notion 任务看板

**由调度器派来执行本卡时**，遵循本轮交办和输出协议。把答复交给调度器回写，保留本卡的正文、状态、摘要和运行 ID。未经授权不要另建任务或点名派单。长篇成果放在获准写入的协作文档，回复附链接。

**代用户操作看板时**，先判断用户要查看、拟稿还是执行。查看进展只读。只要草稿就保持「草稿」，也不要在评论里点名。**新评论里出现 Agent 的点名就可能触发执行，即使卡片还在草稿。**

## 找到任务

优先用用户给的卡片链接。找看板时，可从已连接的 Notion 搜索「任务看板」和「Agent 项目配置」，或读取本机服务配置中的 `data_source_id` 和 `projects_data_source_id`。只取所需字段，不输出凭据。核对工作区、项目和标题，重名时以页面 ID 区分。看板视图链接的 `v` 参数是视图 ID。

使用 `ntn-agent` 复用调度器的 Notion 连接。派单会话自动获得配置路径；手动会话可用 `NOTION_AGENT_CONFIG` 指向服务 `config.toml` 的绝对路径。无需读取 `.env`，连接失败时报告错误，不改用个人登录。

下例中 `TASKS` 和 `PROJECTS` 是两张表的数据源 ID，`PROJECT` 和 `CARD` 是项目记录和任务卡的页面 ID。先核对实际字段名和选项。列表有 `has_more` 时按 `next_cursor` 翻页。

```sh
ntn-agent api "/v1/data_sources/$TASKS"
ntn-agent api "/v1/data_sources/$PROJECTS/query" -d '{"page_size":100}'
ntn-agent api "/v1/pages/$CARD"
ntn-agent pages get "$CARD"
ntn-agent api /v1/comments block_id=="$CARD"
```

看「状态」「运行摘要」「流程阶段」了解当前进展，展开正文「对话记录」读实际交付，结合「流程历史」和页面评论判断谁在等谁。若 Markdown 省略折叠内容，用 `ntn-agent api "/v1/blocks/$CARD/children"` 找到对应块，沿子块继续读。

## 新建与派单

先搜索同项目的现有卡片，避免重复。用一句话写清要解决的问题，让接手的人知道预期结果、关键约束和如何验证。只读审查要明确范围及禁止修改。未提交改动不会自动进入新 worktree，先确认目标能看到对应分支、提交或补丁。

| 字段 | 填法 |
| --- | --- |
| 任务 | 具体、可辨认的标题，正文单独写进页面 |
| 项目 | 关联一条项目记录，核对执行机器、目录、Worktree 和 Harness |
| 类型 | 按看板已有选项选择，核对项目插件对该类型的流程约定 |
| 执行人 | Codex、Claude Code、agy、pi 或人工选项 None |
| 状态 | 先建草稿，确认内容和用户的派单意图后改为待办 |

子任务在子卡上关联直接父卡，父项字段名以实际表为准。项目、类型和执行人可逐项留空继承最近的祖先配置，Notion 界面可能仍显示空白。只有直接父卡正文作为父级上下文。每张卡独立派发、独立验收。

下面示例演示给 agy 准备一张调研卡，按用户要求替换内容。创建后用返回的页面 ID 设置 `CARD`，读回检查后再决定是否派出。

```sh
ntn-agent api /v1/pages -X POST "parent[data_source_id]=$TASKS" 'parent[type]=data_source_id' \
  'properties[任务][title][0][text][content]=检查任务续聊行为' \
  "properties[项目][relation][0][id]=$PROJECT" \
  'properties[类型][select][name]=调研' 'properties[执行人][select][name]=agy' \
  'properties[状态][status][name]=草稿' \
  'children[0][type]=paragraph' 'children[0][paragraph][rich_text][0][text][content]=请只读核对续聊是否沿用原会话，给出证据和风险，不改文件。'
```

用户已要求启动时，核对生效的项目、执行人和类型，尤其要检查子卡继承的值，再单独执行这一步。只想续聊时看下节。

```sh
ntn-agent api "/v1/pages/$CARD" -X PATCH 'properties[状态][status][name]=待办'
```

## 在原卡继续

- **单次请人看一下**。在开放卡片上新发页面评论，用普通文字只点名一位 Agent，例如 `@agy`，写清具体要求。默认手动评论只处理这一轮，自定义 Harness 可接管评论。不要同时改待办。要完全绕开 Harness，可在正确工作区直接调用目标 CLI。
- **交回原执行人**。有补充时先发普通评论，避免写入 `@codex`、`@claude`、`@agy`、`@pi` 等触发词。读回后再改为「待办」，由当前生效的执行人接单。同卡各 Agent 有独立会话，已有会话会续用。普通评论提供背景，编辑已处理的评论不会重新派发。
- **运行中补充**。新评论点名正在执行的 Agent。能否即时送达取决于执行器，查看回执。点名其他 Agent 会排队，不能打断当前会话。

```sh
ntn-agent api /v1/comments -X POST "parent[page_id]=$CARD" \
  'rich_text[0][text][content]=@agy 请只读复核上轮改动，报告影响交付的问题和证据。'
```

## 等待本机交付

当用户要求“监测一下 / 盯着任务 / 完成后告诉我”，或需要让来源 Agent 在当前会话中等待本机一轮结果时，优先使用只读的 `notion-agent wait`（不要自己循环 `sleep` + `ntn-agent` 轮询）；它不修改 Notion、不创建 SQLite 表，也不触发新的 Agent 轮次：

```sh
notion-agent wait "$CARD_URL" --comment "$COMMENT_ID"
```

如需指定配置，可在命令前加 `--config /绝对路径/config.toml`（未传时自动按 `NOTION_AGENT_CONFIG` → `~/.config/notion-agent/config.toml` → `./config.toml` 查找）。

- **尽量后台运行**：在支持后台任务的会话（如 `agy`、`Claude Code`）中，应把 `notion-agent wait` 放到后台运行并先回复用户，避免前台阻塞对话；需同时监测多条 Issue 时，可并行启动多个后台 `wait`（每条一个）。
- **优先传精确锚点（防旧结果误触发）**：
  - `--comment COMMENT_ID`：发 `@Agent` 评论后取返回中的评论 ID，适合评论派单或续聊；
  - `--after-run RUN_ID`：改「待办」派单前先读卡片原有「最近运行 ID」传入（无历史运行时可省略）；
  - `--run RUN_ID`：精确等待已知运行；已交付时立即返回。
- **退出后处理**：默认等待本轮最终交付（`待我验收` 或 `需处理`），忽略接单、进度和交付重试。命令输出单行 JSON：退出码 `0` 时再读卡片正文「对话记录」向用户汇报结果；退出码 `3` 表示本地进入 `hold` 或任务卡关闭，直接说明原因；退出码 `124` 表示超时（默认 30 分钟，`--timeout 0` 不限时）。

命令只读取当前机器的 `.state/runs.sqlite3`，不跨机器监测，也不直接唤醒 GUI 窗口。卡片刚重新打开但本地调度器尚未扫描时，历史关闭标记可能仍使命令提前退出；请等待下一次扫描后重试。

## 确认结果

写入后读回卡片或评论，给用户卡片链接，区分已派出、已接单和已交付。请求超时先查重，无法确认时停止重发。「需处理」先看失败原因，「待我验收」留给用户决定。标为完成或放弃、覆盖正文、改动执行中卡片的状态或配置，均需用户明确授权。完成和放弃的卡片不响应点名，关卡本身不代表代码已提交、合并或进程已停止。
