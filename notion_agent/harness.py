"""Public API for project-local .notion-agent/harness.py files."""
from types import SimpleNamespace

_handlers = {}


def on(event):
    """Register one handler for a named event in this decision process."""
    def register(fn):
        key = event.casefold()
        if key in _handlers:
            raise ValueError(f"duplicate handler: {event}")
        _handlers[key] = fn
        return fn
    return register


class Context:
    def __init__(self, data):
        self.agent = data["agent"]
        self.issue = data["issue"]
        self.state = data["state"]
        self.comment = data.get("comment")
        self.human = data.get("human", False)
        self.round = data["round"]
        self.result = SimpleNamespace(reply=data.get("reply", ""), verdict=data.get("verdict", {}))

    def run(self, agent, prompt, *, summary=None, system_prompt="", outcome_label=None, **state):
        return dict(action="run", agent=agent, prompt=prompt, state=state, system_prompt=system_prompt,
                    outcome_label=outcome_label, summary=summary or f"等待 {agent} 执行")

    def manual(self, *, system_prompt=""):
        return dict(action="manual", agent=self.agent, state=self.state, system_prompt=system_prompt,
                    prompt="只处理用户本次评论，不自动流转。")

    def wait(self, summary, *, outcome_label=None, **state):
        return dict(action="wait", summary=summary, state=state, outcome_label=outcome_label)

    def block(self, summary, *, outcome_label=None, **state):
        return dict(action="block", summary=summary, state=state, outcome_label=outcome_label)


def _decide(data):
    ctx = Context(data)
    event = data["event"]
    handler = _handlers.get(event.casefold())
    if handler:
        return handler(ctx)
    if event == "issue.created":
        return ctx.run(ctx.agent, "按任务要求执行。")
    if event == "comment.received":
        return ctx.manual()
    if ctx.result.verdict.get("task_outcome") == "needs_attention":
        return ctx.block("本轮需要人工确认")
    return ctx.wait("已完成，等你验收")
