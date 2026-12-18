# Harness 项目流程

在 Notion「Agent 项目配置」里为每个项目选择 `Harness`。这个单选字段与 Worktree 独立。内置流程无需配置文件。

| 选项 | 执行人 | 行为 |
| --- | --- | --- |
| 关闭 | 任一 Agent | 只执行收到的任务和评论，不发起下一轮，也不加载项目脚本 |
| [single](../../notion_agent/harnesses/single.py)（默认） | 任一 Agent | 保留回复末行 @ 转派 |
| [review](../../notion_agent/harnesses/review.py) | agy | 开发后由 Codex 审查，退回原会话修复，最多审查三轮 |
| [scaffold](../../notion_agent/harnesses/scaffold.py) | Codex | 搭框架后等你单独评论 `@codex 通过`，再实现、验证，由 agy 同步文档 |

空值或缺列按 single 处理。除「关闭」外，项目根目录的 `.notion-agent/harness.py` 优先于所有内置流程。一次只使用一套转派规则。老式项目配置可在服务 `config.toml` 的对应项目下设置 `harness = "review"`。

## 自定义流程

把下面的文件放在项目参考目录的 `.notion-agent/harness.py`。首轮执行人要与任务卡一致，后续由插件决定。只处理成功完成且验收 JSON 声明 ready_for_review 的轮次。

```python
from notion_agent.harness import on

@on("issue.created")
def develop(ctx):
    return ctx.run("agy", "完成开发和测试，保留修改供审查。")

@on("agy.completed")
def review(ctx):
    return ctx.run("Codex", "审查本次修改，报告阻塞问题，不修改文件。")

@on("Codex.completed")
def check(ctx):
    if ctx.result.approved:
        return ctx.wait("审查通过，等待人工验收")
    if ctx.result.approved is None or ctx.round >= 3:
        return ctx.block("请人工核对审查结论")
    return ctx.run("agy", "根据本轮审查反馈修复并验证。")
```

**自定义脚本拥有服务账号的权限。** 在执行机上读过脚本并确认可信后，从服务目录使用与服务相同的配置执行一次：

```sh
python3 -m notion_agent trust-harness /absolute/path/to/project
```

信任记录绑定项目绝对路径和脚本内容，保存在本机 state_dir。脚本变更后需重新确认。未信任、插件异常或流转中更换流程都会暂停派单。移除脚本后，新派单恢复项目所选内置流程。插件每次在独立 Python 进程中运行，限时两秒。进程隔离不提供安全沙箱。请只返回决策，避免打印、写文件或调用外部服务。

## 事件和动作

- `issue.created` 在「待办」接单时触发，包括重新设置待办。未定义时由当前执行人按任务正文执行。
- `comment.received` 处理新接单的点名评论，提供 `ctx.comment` 和 `ctx.human`（按评论作者类型判断）。默认 `ctx.manual()` 只回复本轮，不启动自动流程。直接进入活跃会话的 steer 不产生新事件。
- `agy.completed`、`Codex.completed`、`Claude Code.completed` 按实际执行人触发。未定义时默认等待验收。`ctx.round` 是本次流程中该 Agent 的完成次数。`ctx.result` 提供回复末尾 48000 字符 `reply` 和验收 JSON `verdict`。`review` 为 approved 或 rejected 时，`approved` 对应 True 或 False，缺失或无效时为 None。
- `ctx.run(agent, prompt, stage="...")` 在接单时设置本轮要求，在完成时派发下一轮。`ctx.wait(summary, stage="...")` 等待人工验收，`ctx.block(summary)` 暂停流程。可用额外关键字传递 JSON 状态，在下一事件通过 `ctx.state` 读取。任务快照在 `ctx.issue`。

自动步骤之间卡片保持「执行中」，下一轮扫描接续，最多连续派单 20 次。新接单的点名评论会取代尚未启动的自动步骤。失败或需要人工判断时进入「需处理」。两个示例均保留人工提交合并步骤，可在验收后明确评论 `@codex 提交并合并到 main`。移动到「完成」或「放弃」不会触发合并。
