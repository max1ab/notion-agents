"""Develop, review, repeat if needed, then wait for a human."""
from notion_agent.harness import on


@on("issue.created")
def develop(ctx):
    return ctx.run("agy", "实现需求并验证，保留改动供审查，不提交、合并或推送。", node="开发")


@on("agy.completed")
def review(ctx):
    return ctx.run("Codex", "独立审查本卡改动和测试，不修改文件。简述证据和阻塞问题，报告审查结论。",
                   summary=f"等待 Codex 第 {ctx.round} 轮审查", node="审查", round=ctx.round)


@on("Codex.completed")
def check(ctx):
    if ctx.result.approved is None:
        return ctx.block("审查结论缺失或无效，请人工确认", node="等待人工处理")
    if ctx.result.approved:
        return ctx.wait(f"第 {ctx.round} 轮审查通过，等你验收", node="等待人工验收")
    if ctx.round >= 3:
        return ctx.block("已审查 3 轮，仍有阻塞问题", node="等待人工处理")
    return ctx.run("agy", "根据本轮审查反馈修复并验证，不提交、合并或推送。",
                   summary=f"第 {ctx.round} 轮未通过，等待 agy 修复", node="修复", round=ctx.round)
