"""Run notion_agent.runners.execute once with a real Codex app-server (no Notion)."""
import asyncio
import json
import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from notion_agent.config import load  # noqa: E402
from notion_agent.runners import execute  # noqa: E402
from notion_agent.store import Store  # noqa: E402


async def main():
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly: EXEC_OK"
    resume = sys.argv[2] if len(sys.argv) > 2 else None
    agent = sys.argv[3] if len(sys.argv) > 3 else "Codex"
    config = load(ROOT / "config.toml")
    workspace = ROOT.parent / "notion-agents-work" / ("codex-smoke" if agent == "Codex" else "")
    state = ROOT / ".state-probe"
    if state.exists():
        shutil.rmtree(state)
    store = Store(state)
    run_id = str(uuid.uuid4())
    run_dir = state / "runs" / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    run = {"id": run_id, "page_id": "probe", "phase": "claimed", "agent": agent,
           "agent_settings": config.agents[agent], "snapshot": {"disable_memory": False, "title": "probe"},
           "workspace": str(workspace), "run_dir": str(run_dir), "resume_session_id": resume}
    store.put(run)
    result = await execute(config, run, store)
    print(json.dumps({k: result.get(k) for k in ("session_id", "answer", "protocol_success", "protocol_error",
                                                  "exit_code", "pid", "process_stamp", "error")}, ensure_ascii=False, indent=2))


asyncio.run(main())
