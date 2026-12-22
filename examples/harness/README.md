# Harness 项目流程

在 Notion「Agent 项目配置」里为每个项目选择 `Harness`。这个单选字段与 Worktree 独立。内置流程无需配置文件。

| 选项 | 执行人 | 行为 |
| --- | --- | --- |
| 关闭 | 任一 Agent | 只执行收到的任务和评论，不发起下一轮，也不加载项目脚本 |
| [single](../../notion_agent/harnesses/single.py)（默认） | 任一 Agent | 仅在执行正常且验收声明有效时，按可见回复末行 @ 转派 |
| [review](../../notion_agent/harnesses/review.py) | agy | 开发后由 Codex 审查，退回原会话修复，最多审查三轮 |
| [scaffold](../../notion_agent/harnesses/scaffold.py) | Codex | 搭框架后等你单独评论 `@codex 通过`，再实现、验证，由 agy 同步文档 |

空值或缺列按 single 处理。除「关闭」外，项目根目录的 `.notion-agent/harness.py` 优先于所有内置流程。一次只使用一套转派规则。老式项目配置可在服务 `config.toml` 的对应项目下设置 `harness = "review"`。

## 自定义流程

把下面的文件放在项目参考目录的 `.notion-agent/harness.py`。首轮执行人要与任务卡一致。自动流程中，只要 Agent 正常执行并返回有效的验收声明，插件就会收到完成事件。即使返回 `needs_attention`，插件也可以根据结果决定继续执行或暂停。

看板「类型」的选项可以自由添加。插件从 `ctx.issue["kind"]` 读取生效的类型，包含子卡继承的值。下面的项目示例仅对派给 agy 的「开发」任务自动审查，其他任务由指定执行人执行一次。

```python
from notion_agent.harness import on

@on("issue.created")
def develop(ctx):
    if ctx.issue["kind"] != "开发" or ctx.agent != "agy":
        return ctx.run(ctx.agent, "按本卡要求执行一次。", direct=True)
    return ctx.run("agy", "完成开发和测试，保留修改供审查。", node="开发")

@on("agy.completed")
def review(ctx):
    if ctx.result.verdict["task_outcome"] == "needs_attention":
        return ctx.block("请人工确认")
    if ctx.state.get("direct"):
        return ctx.wait("已完成，等你验收")
    return ctx.run("Codex", f"请进行第 {ctx.round} 轮审查，不修改文件。",
                   system_prompt='正式审查结束时，在验收 JSON 中增加 "review":"approved" 或 "review":"rejected"。',
                   node="审查", round=ctx.round)

@on("Codex.completed")
def check(ctx):
    decision = ctx.result.verdict.get("review")
    if ctx.result.verdict["task_outcome"] == "needs_attention" and (ctx.state.get("direct") or decision != "rejected"):
        return ctx.block("请人工确认")
    if ctx.state.get("direct"):
        return ctx.wait("已完成，等你验收")
    if decision == "approved":
        return ctx.wait("审查通过，等待人工验收", outcome_label="通过", node="等待人工验收")
    if decision != "rejected":
        return ctx.block("请人工核对审查结论", node="等待人工处理")
    if ctx.round >= 3:
        return ctx.block("三轮未通过，请人工确认", outcome_label="退回", node="等待人工处理")
    return ctx.run("agy", "根据本轮审查反馈修复并验证。", outcome_label="退回", node="修复", round=ctx.round)
```

**自定义脚本拥有服务账号的权限。** 在执行机上读过脚本并确认可信后，从服务目录使用与服务相同的配置执行一次：

```sh
python3 -m notion_agent trust-harness /absolute/path/to/project
```

信任记录绑定项目绝对路径和脚本内容，保存在本机 state_dir。脚本变更后需重新确认。未信任、插件异常或流转中更换流程都会暂停派单。移除脚本后，新派单恢复项目所选内置流程。插件每次在独立 Python 进程中运行，限时两秒。进程隔离不提供安全沙箱。请只返回决策，避免打印、写文件或调用外部服务。

## 事件和动作

- `issue.created` 在「待办」接单时触发，包括重新设置待办。未定义时由当前执行人按任务正文执行。
- `comment.received` 处理新接单的点名评论，提供 `ctx.comment` 和 `ctx.human`（按评论作者类型判断）。默认 `ctx.manual()` 只回复本轮，不启动自动流程。直接进入活跃会话的 steer 不产生新事件。
- `agy.completed`、`Codex.completed`、`Claude Code.completed`、`pi.completed` 按实际执行人触发。单次执行（`ctx.manual()`）不触发完成事件。执行异常、超时、会话错配、声明缺失或无效时暂停，不触发完成事件。未定义处理函数时，`ready_for_review` 默认等待验收，`needs_attention` 默认暂停。`ctx.round` 是本次流程中该 Agent 的完成次数。`ctx.result` 提供回复末尾 48000 字符 `reply` 和验收 JSON `verdict`。插件自行解释业务字段。
- `ctx.run(agent, prompt, *, summary=None, system_prompt="", outcome_label=None, **state)` 在接单时设置本轮要求，在完成时派发下一轮。`ctx.wait(summary, *, outcome_label=None, **state)` 等待人工验收，`ctx.block(summary, *, outcome_label=None, **state)` 暂停流程。完成事件可用 `outcome_label` 指定本轮历史标签，默认由执行结果决定。所有额外关键字（包括 `node`、`round`、`stage`）均原样保存在 `ctx.state`。展示层按 `node`（缺省回退 `stage`）和正整数 `round` 渲染当前阶段，非字符串 `node` 或非正整数 `round` 会静默忽略而不影响流程执行。任务快照在 `ctx.issue`。

## 交接消息与输出协议

每张卡按 Agent 分别建立会话。`ctx.run` 和 `ctx.manual` 可用 `system_prompt` 提供会话指令，可以共用、按角色编写或省略。首次参与可能来自自动派单或用户评论，请在每个可能的入口提供需要的指令。这个参数不进入 `ctx.state`。

首轮运行目录中的 `workspace-guide.txt`、`project-instructions.txt`、`protocol.txt` 和可选的 `harness-instructions.txt` 保存会话指令。Codex 和 Claude Code 使用各自的指令通道，agy 将指令放在首条消息开头，pi 通过 `--append-system-prompt` 文件传入（且续聊时持续附带以避免被清除）。会话建立后若首轮没有成功回执，恢复时会补发指令。正常续聊时忽略新传入的 `system_prompt`（pi 续聊沿用既有指令）。每轮的 `prompt.txt` 记录当轮交办、上下文和执行边界。

插件自己约定额外返回字段，并从 `ctx.result.verdict` 读取。内置 `review` 将正式审查的 `"review":"rejected"` 视为退回，即使同时返回 `needs_attention`，前两轮也会交回原会话修复，第三轮仍未通过则暂停。需要人工决策时返回 `needs_attention` 并省略 `review`。自定义插件应显式处理这两种情况。

## 看板阶段与流程历史

- **任务表可选文本字段「流程阶段」**（见 [board.json](../../notion/board.json)）：启用非 `single`/非「关闭」流程时展示插件定义的当前节点、适用时的轮次和实际执行 Agent（如 `审查 #2 · Codex`、`修复 #1 · agy`、`等待人工验收`）。执行中进度刷新只更新「运行摘要」，不覆盖「流程阶段」，也不改「执行人」。旧看板缺少该列时自动跳过写入。
- **Issue 正文「流程历史」折叠区**：与「对话记录」独立维护，按时间顺序每阶段一行，展示开始时间、结果、节点、Agent 与实际耗时，并在末尾标明当前等待节点（例如 `14:18  退回  审查 #1 · Codex · 4m`、`当前等待  等待人工验收`）。结果区分审查 `通过`/`退回`、普通阶段 `完成`、执行 `失败`、`需处理` 与 `暂停`。读取任务正文时会自动跳过「流程历史」，不回传给 Agent。
- `single` 和「关闭」流程不写「流程阶段」也不创建「流程历史」。

自动步骤之间卡片保持「执行中」，下一轮扫描接续，最多连续派单 20 次。新接单的点名评论会取代尚未启动的自动步骤。失败或需要人工判断时进入「需处理」。两个示例均保留人工提交合并步骤，可在验收后明确评论 `@codex 提交并合并到 main`。移动到「完成」或「放弃」不会触发合并。
