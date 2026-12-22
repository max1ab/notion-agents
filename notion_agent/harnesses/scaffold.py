"""Pause for explicit approval between scaffolding and implementation."""
from notion_agent.harness import on


@on("issue.created")
def scaffold(ctx):
    return ctx.run("Codex", "只完成模块框架和接口，说明设计，等待人工确认。", node="搭框架")


@on("comment.received")
def confirm(ctx):
    if (ctx.human and ctx.state.get("stage") == "approval" and ctx.agent == "Codex"
            and ctx.comment.strip().lower() == "@codex 通过"):
        return ctx.run("Codex", "框架已确认，完成实现与验证，不提交或合并。", stage="implement", node="实现与验证")
    return ctx.manual()


@on("Codex.completed")
def verify(ctx):
    if ctx.result.verdict["task_outcome"] == "needs_attention":
        return ctx.block("开发需要人工确认")
    if ctx.state.get("stage") == "implement":
        return ctx.run("agy", "按实现和验证结果同步文档，不提交、合并或推送。",
                       summary="验证完成，等待 agy 更新文档", node="更新文档")
    return ctx.wait("框架待确认，评论 @codex 通过 后继续", stage="approval", node="等待框架确认")


@on("agy.completed")
def docs(ctx):
    if ctx.result.verdict["task_outcome"] == "needs_attention":
        return ctx.block("文档更新需要人工确认")
    return ctx.wait("文档已更新，等你验收", node="等待人工验收")
