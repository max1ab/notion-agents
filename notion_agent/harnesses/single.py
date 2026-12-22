"""Default final-line delegation, including a return to the original session."""
import re

from ..executors import agent_alias_pattern, agent_aliases


AGENT_ALIASES = agent_aliases()
AGENT_ALIAS_PATTERN = agent_alias_pattern()


def delegation_request(run, answer):
    if not answer:
        return []
    line = answer.splitlines()[-1]
    match = re.fullmatch(rf"@({AGENT_ALIAS_PATTERN})[ \t]+(\S.*)", line, re.I)
    if not match:
        return []
    agent = AGENT_ALIASES[re.sub(r"[ \t]+", " ", match[1].lower())]
    if agent == run["agent"]:
        return []
    action = {"kind": "派单", "agent": agent, "task": match[2]}
    automatic = run.get("automatic", {})
    if agent == automatic.get("sender"):
        action.update(kind="续跑", origin=automatic["source"])
    return [action]
