"""Develop, review, repeat if needed, then wait for a human."""
from notion_agent.harness import on


INSTRUCTIONS = """你和另一位同事共同负责交付。开发时先判断方案能否解决用户的问题，交接时说明关键取舍和验证结果。
审查时只读核对实际改动与测试。只有影响交付的问题才退回，并给出证据。修复时可以提出不同判断，复审时请回应对方的理由。如果分歧需要用户决定，请暂停并说明选项和建议。
只有本轮要求正式审查且已得出结论时，才在末行验收 JSON 中增加 "review":"approved" 或 "review":"rejected"。两种结论都表示审查工作已完成。手动续聊和需要人工决定时省略该字段。"""


@on("issue.created")
def develop(ctx):
    return ctx.run("agy", "请完成这项任务并验证，交给 Codex 审查。", system_prompt=INSTRUCTIONS, node="开发")


@on("comment.received")
def comment(ctx):
    return ctx.manual(system_prompt=INSTRUCTIONS)


@on("agy.completed")
def review(ctx):
    if ctx.result.verdict["task_outcome"] == "needs_attention":
        return ctx.block("开发或修复需要人工确认", node="等待人工处理")
    return ctx.run("Codex", f"请进行第 {ctx.round} 轮正式审查，给出通过或退回的结论。",
                   system_prompt=INSTRUCTIONS, summary=f"等待 Codex 第 {ctx.round} 轮审查",
                   node="审查", round=ctx.round)


@on("Codex.completed")
def check(ctx):
    decision = ctx.result.verdict.get("review")
    if decision != "rejected" and ctx.result.verdict["task_outcome"] == "needs_attention":
        return ctx.block("审查需要人工确认", node="等待人工处理")
    if decision not in ("approved", "rejected"):
        return ctx.block("审查结论缺失或无效，请人工确认", node="等待人工处理")
    if decision == "approved":
        return ctx.wait(f"第 {ctx.round} 轮审查通过，等你验收", outcome_label="通过", node="等待人工验收")
    if ctx.round >= 3:
        return ctx.block("已审查 3 轮，仍有阻塞问题", outcome_label="退回", node="等待人工处理")
    return ctx.run("agy", "请核对审查意见，解决根因并验证。有不同判断时请说明依据，交给 Codex 复审。",
                   system_prompt=INSTRUCTIONS, summary=f"第 {ctx.round} 轮未通过，等待 agy 修复",
                   outcome_label="退回", node="修复", round=ctx.round)
