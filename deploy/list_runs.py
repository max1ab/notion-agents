"""List local runs for one Notion page: trigger source, resumed session, status (read-only)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from notion_agent.store import Store  # noqa: E402

page_id = sys.argv[1]
runs = Store(Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / ".state").history(page_id)
for run in runs:
    trigger = run.get("trigger") or {}
    source = trigger.get("source") or ("comment" if trigger else "task")
    first = (run.get("answer") or "").strip().splitlines()
    print(f"{run['id'][:8]} | {source:7} | {run['agent']:5} | resume={run.get('resume_session_id')} "
          f"| session={run.get('session_id')} | {run.get('target_status')} | {first[0][:48] if first else ''}")
